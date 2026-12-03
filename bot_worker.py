"""Dedicated persistent process for the Syndicate Discord bot.

Run with: python bot_worker.py

This imports the same Discord extensions as app.py so commands, listeners,
scheduled loops, music, tickets, security and status hooks are registered.
The web process can be run with RUN_DISCORD_BOT=false after this worker is
deployed and verified. Do not run two workers with the same Discord token.
"""
import asyncio
import logging
import os

from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("syndicate.bot_worker")

import db  # noqa: E402
import discord_bot  # noqa: E402
from app import _whop_campaign_monitor  # noqa: E402

# Import every module that registers Discord commands, listeners or startup
# hooks. Keep this list aligned with the Discord-related imports in app.py.
import upload_reports  # noqa: E402,F401
import security  # noqa: E402,F401
import music  # noqa: E402,F401
import botstatus  # noqa: E402,F401
import unsent  # noqa: E402,F401
import linkguard  # noqa: E402,F401
import name_history  # noqa: E402,F401
import antinuke  # noqa: E402,F401
import prompt_commands  # noqa: E402,F401
import tickets  # noqa: E402,F401
import verify  # noqa: E402,F401
import feedback  # noqa: E402,F401
import devreset  # noqa: E402,F401
import prompts as promptlib  # noqa: E402
import daily_word  # noqa: E402,F401
import autoedit  # noqa: E402,F401
import autoclip  # noqa: E402,F401
import voice_over  # noqa: E402,F401


async def main() -> None:
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise SystemExit("DISCORD_TOKEN is required to run bot_worker.py")

    await asyncio.to_thread(db.init)
    await asyncio.to_thread(db.seed_niches, promptlib.PROMPT_NICHES)

    # Match app.py: explicitly configured guild IDs are approved on startup.
    raw_guild_ids = (
        os.getenv("ALLOWED_GUILD_IDS", "")
        + ","
        + os.getenv("APPROVED_SERVER_IDS", "")
    )
    guild_ids = {
        int(value)
        for value in (part.strip() for part in raw_guild_ids.split(","))
        if value.isdigit() and 15 <= len(value) <= 20
    }
    for guild_id in guild_ids:
        await asyncio.to_thread(db.add_server, guild_id, "")

    await asyncio.to_thread(upload_reports.load_settings_sync)

    saved = await asyncio.to_thread(db.get_setting, "image_enabled", "")
    if saved:
        discord_bot.IMAGE_STATE["enabled"] = saved == "1"

    log.info("Starting dedicated Syndicate Discord worker")
    whop_task = asyncio.create_task(_whop_campaign_monitor())
    try:
        await discord_bot.start_with_backoff(token)
    finally:
        whop_task.cancel()
        try:
            await whop_task
        except asyncio.CancelledError:
            pass
        try:
            await asyncio.wait_for(botstatus.post_offline(), timeout=8)
        except Exception:
            log.exception("Could not publish bot offline status")
        if not discord_bot.bot.is_closed():
            await discord_bot.bot.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Discord worker stopped")
