"""
Maigret Discord Bot
Search for accounts across thousands of sites via slash commands.

Required env vars:
  DISCORD_BOT_TOKEN  — your Discord bot token
"""

import asyncio
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import discord
from discord import app_commands

import maigret
import maigret.result
import maigret.settings
from maigret.notify import QueryNotifyPrint
from maigret.result import MaigretCheckStatus
from maigret.sites import MaigretDatabase

# ── Config ────────────────────────────────────────────────────────────────────

DB_PATH = os.path.join(os.path.dirname(__file__), "maigret", "resources", "data.json")

logging.basicConfig(level=logging.WARNING)
logger = logging.getLogger("maigret-bot")

# ── Discord client ─────────────────────────────────────────────────────────────

intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


# ── Progress notifier ──────────────────────────────────────────────────────────

class DiscordProgressNotifier(QueryNotifyPrint):
    """Hooks into maigret's result callbacks to live-update a Discord embed."""

    UPDATE_EVERY = 30  # edit the embed every N sites (avoids rate limits)

    def __init__(self, message: discord.Message, total: int, username: str):
        super().__init__(silent=True)
        self.message = message
        self.total = total
        self.username = username
        self.checked = 0
        self.claimed: list[tuple[str, str]] = []
        self._loop = asyncio.get_event_loop()

    # Called by maigret for every site result
    def update(self, result, is_similar=False):
        self.checked += 1
        if result.status == MaigretCheckStatus.CLAIMED:
            url = getattr(result, "site_url_user", "") or ""
            self.claimed.append((result.site_name, url))

        # Edit every N sites, always on the last one
        if self.checked % self.UPDATE_EVERY == 0 or self.checked == self.total:
            self._loop.create_task(self._push_update())

    async def _push_update(self):
        try:
            await self.message.edit(embed=self._progress_embed())
        except discord.HTTPException:
            pass  # ignore transient rate-limit errors

    def _progress_embed(self, done=False) -> discord.Embed:
        pct = int((self.checked / self.total) * 100) if self.total else 0
        filled = int(pct / 5)
        bar = "█" * filled + "░" * (20 - filled)

        if done:
            colour = discord.Color.green() if self.claimed else discord.Color.red()
            title = f"✅ Search complete — `{self.username}`"
        else:
            colour = discord.Color.yellow()
            title = f"🔍 Searching — `{self.username}`"

        embed = discord.Embed(title=title, color=colour)
        embed.add_field(
            name="Progress",
            value=f"`{bar}` **{pct}%**\nChecked **{self.checked:,}** / **{self.total:,}** sites",
            inline=False,
        )

        found_count = len(self.claimed)
        if found_count:
            # Show up to last 10 finds during search, all at the end
            preview = self.claimed if done else self.claimed[-10:]
            lines = [f"[{name}]({url})" if url else name for name, url in preview]
            label = (
                f"Found {found_count} account(s)"
                if done
                else f"Found so far ({found_count}) — last {len(preview)}"
            )
            embed.add_field(name=label, value="\n".join(lines), inline=False)
        elif done:
            embed.add_field(name="Result", value="No accounts found.", inline=False)

        if not done:
            embed.set_footer(text="Updates every 30 sites · Results shown when complete")
        else:
            embed.set_footer(text="Powered by Maigret")

        return embed

    def final_embeds(self) -> list[discord.Embed]:
        """Build paginated final result embeds (all claimed sites)."""
        if not self.claimed:
            return [self._progress_embed(done=True)]

        embeds = []
        chunk_size = 20
        chunks = [self.claimed[i:i+chunk_size] for i in range(0, len(self.claimed), chunk_size)]

        for idx, chunk in enumerate(chunks):
            if idx == 0:
                embed = self._progress_embed(done=True)
                # Replace the partial "found so far" field with the full first page
                embed.clear_fields()
                pct = int((self.checked / self.total) * 100) if self.total else 0
                filled = int(pct / 5)
                bar = "█" * filled + "░" * (20 - filled)
                embed.add_field(
                    name="Progress",
                    value=f"`{bar}` **{pct}%**\nChecked **{self.checked:,}** / **{self.total:,}** sites",
                    inline=False,
                )
            else:
                embed = discord.Embed(color=discord.Color.green())

            lines = [f"[{name}]({url})" if url else name for name, url in chunk]
            label = f"Accounts ({idx*chunk_size + 1}–{idx*chunk_size + len(chunk)}) of {len(self.claimed)}"
            embed.add_field(name=label, value="\n".join(lines), inline=False)

            if idx == len(chunks) - 1:
                embed.set_footer(text="Powered by Maigret")

            embeds.append(embed)

        return embeds[:10]  # Discord max 10 embeds per message


# ── Search runner ──────────────────────────────────────────────────────────────

async def run_search(username: str, top_sites: int, tags: list[str], notifier):
    db = MaigretDatabase().load_from_path(DB_PATH)
    site_dict = db.ranked_sites_dict(
        top=top_sites,
        tags=tags,
        disabled=False,
        id_type="username",
    )

    settings = maigret.settings.Settings()
    settings.load()

    await maigret.search(
        username=username,
        site_dict=site_dict,
        timeout=30,
        logger=logger,
        id_type="username",
        is_parsing_enabled=True,
        recursive_search_enabled=True,
        no_progressbar=True,
        query_notify=notifier,
    )

    return len(site_dict)


# ── Commands ───────────────────────────────────────────────────────────────────

@tree.command(name="search", description="Search for social accounts by username across thousands of sites")
@app_commands.describe(
    username="Username to search for",
    top_sites="How many top sites to check (default 500, max 3000)",
    tags="Comma-separated site tags to filter by, e.g. social,photo",
)
async def search_command(
    interaction: discord.Interaction,
    username: str,
    top_sites: int = 500,
    tags: str = "",
):
    top_sites = max(1, min(top_sites, 3000))
    tag_list = [t.strip() for t in tags.split(",") if t.strip()]

    await interaction.response.defer(thinking=False)

    # Send initial "starting" embed so we have a message to edit
    initial_embed = discord.Embed(
        title=f"🔍 Starting search — `{username}`",
        description=f"Loading site database and queuing **{top_sites:,}** sites…",
        color=discord.Color.yellow(),
    )
    msg = await interaction.followup.send(embed=initial_embed, wait=True)

    try:
        # Count total sites first so the notifier knows the denominator
        db = MaigretDatabase().load_from_path(DB_PATH)
        site_dict = db.ranked_sites_dict(
            top=top_sites, tags=tag_list, disabled=False, id_type="username"
        )
        total = len(site_dict)

        notifier = DiscordProgressNotifier(msg, total, username)

        settings = maigret.settings.Settings()
        settings.load()

        await maigret.search(
            username=username,
            site_dict=site_dict,
            timeout=30,
            logger=logger,
            id_type="username",
            is_parsing_enabled=True,
            recursive_search_enabled=True,
            no_progressbar=True,
            query_notify=notifier,
        )

        # Final edit with all results
        final = notifier.final_embeds()
        await msg.edit(embed=final[0])
        for extra in final[1:]:
            await interaction.followup.send(embed=extra)

    except Exception as exc:
        logger.exception("Search failed for %s", username)
        err_embed = discord.Embed(
            title="❌ Search failed",
            description=str(exc),
            color=discord.Color.red(),
        )
        await msg.edit(embed=err_embed)


@tree.command(name="ping", description="Check if the bot is online")
async def ping_command(interaction: discord.Interaction):
    await interaction.response.send_message("🟢 Maigret bot is online and ready.")


# ── Startup ────────────────────────────────────────────────────────────────────

@client.event
async def on_ready():
    await tree.sync()
    print(f"✅ Logged in as {client.user} (ID: {client.user.id})")


# ── Health-check server (keeps Render free web service alive) ──────────────────

class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


def _run_health_server():
    port = int(os.environ.get("PORT", 8080))
    HTTPServer(("0.0.0.0", port), _HealthHandler).serve_forever()


# ── Entry point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    token = os.environ.get("DISCORD_BOT_TOKEN")
    if not token:
        raise SystemExit("❌  DISCORD_BOT_TOKEN environment variable is not set.")

    threading.Thread(target=_run_health_server, daemon=True).start()
    client.run(token, log_handler=None)
