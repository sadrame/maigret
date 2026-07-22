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
from maigret.sites import MaigretDatabase

# ── Config ────────────────────────────────────────────────────────────────────

DB_PATH = os.path.join(os.path.dirname(__file__), "maigret", "resources", "data.json")

logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("maigret-bot")

# ── Discord client ─────────────────────────────────────────────────────────────

intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


# ── Helpers ────────────────────────────────────────────────────────────────────

def _chunk_list(lst: list, size: int):
    for i in range(0, len(lst), size):
        yield lst[i : i + size]


def build_results_embeds(username: str, claimed: list[tuple[str, str]], total_sites: int) -> list[discord.Embed]:
    """Build one or more Discord embeds from a list of (site_name, url) tuples."""
    colour = discord.Color.green() if claimed else discord.Color.red()

    if not claimed:
        embed = discord.Embed(
            title=f"🔍 Maigret — `{username}`",
            description=f"No accounts found across **{total_sites}** sites.",
            color=colour,
        )
        embed.set_footer(text="Powered by Maigret")
        return [embed]

    # Build lines like "[GitHub](https://github.com/user)" or just "SiteName"
    lines = [
        f"[{name}]({url})" if url else name
        for name, url in claimed
    ]

    embeds: list[discord.Embed] = []
    chunks = list(_chunk_list(lines, 20))   # 20 sites per embed field

    for idx, chunk in enumerate(chunks):
        if idx == 0:
            embed = discord.Embed(
                title=f"🔍 Maigret — `{username}`",
                description=(
                    f"Found **{len(claimed)}** account(s) across **{total_sites}** sites."
                    + (f" Showing all {len(claimed)}." if len(claimed) <= len(lines) else "")
                ),
                color=colour,
            )
        else:
            embed = discord.Embed(color=colour)

        embed.add_field(
            name=f"Accounts ({idx * 20 + 1}–{idx * 20 + len(chunk)})",
            value="\n".join(chunk),
            inline=False,
        )

        if idx == len(chunks) - 1:
            embed.set_footer(text="Powered by Maigret")

        embeds.append(embed)

    # Discord allows max 10 embeds per message
    return embeds[:10]


async def run_search(username: str, top_sites: int, tags: list[str]) -> list[tuple[str, str]]:
    """Run maigret search and return list of (site_name, url) for claimed profiles."""
    settings = maigret.settings.Settings()
    settings.load()

    db = MaigretDatabase().load_from_path(DB_PATH)
    site_dict = db.ranked_sites_dict(
        top=top_sites,
        tags=tags if tags else [],
        disabled=False,
        id_type="username",
    )

    results = await maigret.search(
        username=username,
        site_dict=site_dict,
        timeout=30,
        logger=logger,
        id_type="username",
        is_parsing_enabled=True,
        recursive_search_enabled=True,
        no_progressbar=True,
    )

    claimed = []
    for site_name, site_data in results.items():
        status = site_data.get("status")
        if status and status.status == maigret.result.MaigretCheckStatus.CLAIMED:
            url = site_data.get("url_user", "")
            claimed.append((site_name, url))

    return claimed, len(site_dict)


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

    await interaction.response.defer(thinking=True)

    try:
        claimed, total_sites = await run_search(username, top_sites, tag_list)
        embeds = build_results_embeds(username, claimed, total_sites)
        await interaction.followup.send(embeds=embeds)
    except Exception as exc:
        logger.exception("Search failed for %s", username)
        await interaction.followup.send(f"❌ Search failed: {exc}")


@tree.command(name="ping", description="Check if the bot is online")
async def ping_command(interaction: discord.Interaction):
    await interaction.response.send_message("🟢 Maigret bot is online and ready.")


# ── Startup ────────────────────────────────────────────────────────────────────

@client.event
async def on_ready():
    await tree.sync()
    print(f"✅ Logged in as {client.user} (ID: {client.user.id})")
    print(f"   Slash commands synced to Discord.")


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
        pass  # silence access logs


def _run_health_server():
    port = int(os.environ.get("PORT", 8080))
    HTTPServer(("0.0.0.0", port), _HealthHandler).serve_forever()


# ── Entry point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    token = os.environ.get("DISCORD_BOT_TOKEN")
    if not token:
        raise SystemExit("❌  DISCORD_BOT_TOKEN environment variable is not set.")

    # Start health-check server in background thread
    threading.Thread(target=_run_health_server, daemon=True).start()

    client.run(token, log_handler=None)
