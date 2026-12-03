"""Invite attribution and scheduled Top Inviters leaderboard notifications."""
import asyncio
import logging
import time

import discord
from discord.ext import tasks

import db
from discord_bot import bot

log = logging.getLogger("invite_tracker")
run = asyncio.to_thread
_invite_cache: dict[int, dict[str, tuple[int, int]]] = {}
_guild_locks: dict[int, asyncio.Lock] = {}
_sync_status: dict[int, dict] = {}


async def _fetch_invites(guild: discord.Guild):
    try:
        invites = await guild.invites()
    except discord.Forbidden:
        _sync_status[guild.id] = {"ok": False, "message": "Discord denied invite-list access. Grant the bot Manage Server permission.", "at": time.time()}
        log.warning("Forbidden reading invites for %s (%s)", guild.name, guild.id)
        return None
    except discord.HTTPException as exc:
        _sync_status[guild.id] = {"ok": False, "message": f"Discord API error while fetching invites (HTTP {exc.status}).", "at": time.time()}
        log.warning("Invite fetch failed for %s (%s): %s", guild.name, guild.id, exc)
        return None
    result = {i.code: (int(i.uses or 0), int(i.inviter.id)) for i in invites if i.inviter}
    _sync_status[guild.id] = {"ok": True, "message": f"Discord invite API reachable; {len(result)} attributable invite(s) loaded.", "at": time.time()}
    return result


async def manual_sync(guild: discord.Guild):
    """Refresh baseline without falsely crediting historical invite uses."""
    lock = _guild_locks.setdefault(guild.id, asyncio.Lock())
    async with lock:
        snapshot = await _fetch_invites(guild)
        if snapshot is None:
            return False, _sync_status.get(guild.id, {}).get("message", "Invite fetch failed.")
        _invite_cache[guild.id] = snapshot
        return True, f"Baseline synced: {len(snapshot)} invite(s). New joins will be attributed; past joins are not retroactive."


def diagnostic(guild: discord.Guild):
    me = guild.me
    perms = me.guild_permissions if me else None
    state = _sync_status.get(guild.id, {})
    return {
        "manage_guild": bool(perms and perms.manage_guild),
        "invites_intent": bool(bot.intents.invites),
        "cached": guild.id in _invite_cache,
        "invite_count": len(_invite_cache.get(guild.id, {})),
        "api_ok": state.get("ok"),
        "message": state.get("message", "No successful invite fetch recorded yet; use Manual Sync."),
        "last_sync": state.get("at"),
    }


async def _prime_guild(guild: discord.Guild):
    snapshot = await _fetch_invites(guild)
    if snapshot is not None:
        _invite_cache[guild.id] = snapshot


async def on_ready():
    for guild in list(bot.guilds):
        await _prime_guild(guild)
    if not top_invites_scheduler.is_running():
        top_invites_scheduler.start()


async def on_guild_join(guild: discord.Guild):
    await _prime_guild(guild)


async def on_invite_create(invite: discord.Invite):
    if invite.guild:
        await _prime_guild(invite.guild)


async def on_invite_delete(invite: discord.Invite):
    if invite.guild:
        await _prime_guild(invite.guild)


async def on_member_join(member: discord.Member):
    guild = member.guild
    lock = _guild_locks.setdefault(guild.id, asyncio.Lock())
    async with lock:
        previous = _invite_cache.get(guild.id)
        current = await _fetch_invites(guild)
        if current is None:
            return
        _invite_cache[guild.id] = current
        if previous is None:
            return
        used = []
        for code, (uses, inviter_id) in current.items():
            old_uses = previous.get(code, (0, inviter_id))[0]
            if uses > old_uses:
                used.append((uses - old_uses, code, inviter_id))
        for amount, code, inviter_id in used:
            inviter = guild.get_member(inviter_id)
            inviter_name = str(inviter) if inviter else str(inviter_id)
            try:
                await run(db.record_invite_use, guild.id, inviter_id, inviter_name, code, amount)
            except Exception:
                log.exception("Could not save invite attribution for guild %s", guild.id)


async def _post_leaderboard(guild: discord.Guild, channel_id: int):
    channel = guild.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            log.warning("Top Inviters channel %s is unavailable in guild %s", channel_id, guild.id)
            return False
    if getattr(getattr(channel, "guild", None), "id", None) != guild.id:
        return False
    rows = await run(db.top_inviters, guild.id, 10)
    lines = [
        f"**{i}.** <@{row['inviter_id']}> — **{row['total']}** invite{'s' if row['total'] != 1 else ''}"
        for i, row in enumerate(rows, 1)
    ]
    description = "\n".join(lines) if lines else "No invite activity has been tracked yet."
    embed = discord.Embed(title="TOP INVITERS", description=description, color=0x2747C7,
                          timestamp=discord.utils.utcnow())
    embed.set_footer(text=f"{guild.name} • Updated automatically")
    try:
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        return True
    except (discord.Forbidden, discord.HTTPException) as exc:
        log.warning("Could not post Top Inviters for guild %s: %s", guild.id, exc)
        return False


@tasks.loop(seconds=30)
async def top_invites_scheduler():
    now = time.time()
    for guild in list(bot.guilds):
        try:
            enabled = await run(db.get_setting, f"top_invites_on:{guild.id}", "0")
            channel_raw = await run(db.get_setting, f"top_invites_channel:{guild.id}", "")
            interval_raw = await run(db.get_setting, f"top_invites_interval:{guild.id}", "60")
            if enabled != "1" or not channel_raw.isdigit():
                continue
            interval_s = max(60, int(interval_raw) * 60)
            last_sent = float(await run(db.get_setting, f"top_invites_last_sent:{guild.id}", "0"))
            if now - last_sent < interval_s:
                continue
            if await _post_leaderboard(guild, int(channel_raw)):
                await run(db.set_setting, f"top_invites_last_sent:{guild.id}", str(now))
        except Exception:
            log.exception("Top Inviters scheduler failed for guild %s", guild.id)


@top_invites_scheduler.before_loop
async def _wait_ready():
    await bot.wait_until_ready()

