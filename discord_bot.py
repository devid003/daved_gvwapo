
"""Discord bot: only works in servers and for members approved in the dashboard."""
import asyncio
import json
from datetime import datetime
import base64
import io
import logging
import os
import re
import time
import urllib.parse

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv


import db

load_dotenv()
log = logging.getLogger("imagebot")

TOKEN = os.getenv("DISCORD_TOKEN", "")
TOKEN_SETTING = "discord_bot_token"  # saved from the dashboard Overview; used before DISCORD_TOKEN
TOKEN_STATE = {"source": "none", "rejected": False}
_TOKEN_WAKE = asyncio.Event()
_RESTART = {"requested": False}


def current_token() -> tuple:
    """(token, source). A token saved on the dashboard wins over the DISCORD_TOKEN env var."""
    try:
        saved = str(db.get_setting(TOKEN_SETTING, "") or "").strip()
    except Exception:
        saved = ""
    if saved:
        return saved, "dashboard"
    if TOKEN:
        return TOKEN, "render"
    return "", "none"


CONN_STATE = {"last_error": ""}  # shown on the dashboard while offline
LOGIN_TIMEOUT = 120  # seconds to wait for Discord to finish logging in before trying again
LOGIN_BLOCK_KEY = "discord_login_block"  # {"until": unix time, "delay": seconds}; survives redeploys


# Discord blocks by IP address, so a block hit on Render says nothing about another
# host sharing the same database. Each host only obeys its own blocks.
HOST_NAME = "render" if os.getenv("RENDER") else "other"


def _login_block() -> dict:
    try:
        v = json.loads(db.get_setting(LOGIN_BLOCK_KEY, "") or "{}")
        if not isinstance(v, dict):
            return {}
        if v and v.get("host", "render") != HOST_NAME:  # older records were all saved on Render
            return {}
        return v
    except Exception:
        return {}


def _save_login_block(until: float, delay: int, asked: bool = False) -> None:
    try:
        db.set_setting(LOGIN_BLOCK_KEY, json.dumps({"until": until, "delay": delay, "asked": asked, "host": HOST_NAME}))
    except Exception:
        log.exception("Could not save the Discord login block time")


def connection_reason() -> str:
    """Plain-language reason the bot isn't connected, for the dashboard."""
    tok, _src = current_token()
    if not tok:
        return "No bot token set"
    if TOKEN_STATE.get("rejected"):
        return "Discord rejected the token"
    until = float(_login_block().get("until") or 0)
    if until > time.time():
        try:
            from zoneinfo import ZoneInfo
            when = datetime.fromtimestamp(until, tz=ZoneInfo(os.getenv("DISPLAY_TZ", "Asia/Manila"))).strftime("%I:%M %p").lstrip("0")
        except Exception:
            when = f"in {int((until - time.time()) // 60)} min"
        return f"Discord is blocking this server · next try {when}"
    err = CONN_STATE.get("last_error")
    if err:
        return f"Last try failed: {err} · retrying"
    return "Connecting to Discord…"


def discord_wait_active() -> float:
    """Seconds left on a wait Discord itself asked for (Retry-After). 0 if none."""
    block = _login_block()
    left = float(block.get("until") or 0) - time.time()
    return left if left > 0 and block.get("asked") else 0.0


async def request_token_reconnect() -> bool:
    """The dashboard saved a token or asked to retry: reconnect with the current token.
    Returns False if Discord told us to wait; the token is then used at the next allowed try."""
    TOKEN_STATE["rejected"] = False
    if discord_wait_active():
        return False  # knocking early during a Discord-set wait only extends the block
    _RESTART["requested"] = True
    if bot.is_ready() and not bot.is_closed():
        try:
            await bot.close()  # finish closing first, so it can't kill the new login's session
        except Exception:
            log.exception("Closing the Discord client for a token change failed")
    _TOKEN_WAKE.set()
    return True


OWNER_IDS = {
    int(x) for x in os.getenv("OWNER_IDS", "").split(",")
    if x.strip().isdigit()
}
PROVIDER = os.getenv("IMAGE_PROVIDER", "pollinations").lower()
POLLINATIONS_TOKEN = os.getenv("POLLINATIONS_TOKEN", "").strip()
POLLINATIONS_MODEL = os.getenv("POLLINATIONS_MODEL", "flux")
POLLINATIONS_URL = os.getenv("POLLINATIONS_URL", "").strip()
POLLINATIONS_BASES = ["https://gen.pollinations.ai/image", "https://image.pollinations.ai/prompt"]
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_IMAGE_MODEL", "gpt-image-1")
MIN_INTERVAL_MIN = int(os.getenv("MIN_INTERVAL_MINUTES", "10"))
DAILY_LIMIT = int(os.getenv("DAILY_LIMIT_PER_USER", "0"))

run = asyncio.to_thread

# Short-lived access cache keeps database latency out of Discord's 3-second
# interaction acknowledgement window. Refreshed in the background.
ALLOWED_GUILDS_CACHE: set[int] = set()
MEMBER_STATUS_CACHE: dict[int, str] = {}

# Image generation ON/OFF switch (changed from the dashboard, saved in the database)
IMAGE_STATE = {"enabled": os.getenv("IMAGE_ENABLED", "true").lower() not in ("0", "false", "no", "off")}
DISABLED_MSG = "🔒 Image generation is temporarily disabled by the owner. Please try again later."


def clean(msg: str) -> str:
    """Never let a secret end up in logs or the dashboard."""
    for secret in (POLLINATIONS_TOKEN, OPENAI_API_KEY, TOKEN):
        if secret:
            msg = msg.replace(secret, "***")
    return msg[:300]


async def deny(interaction: discord.Interaction, text: str):
    if not interaction.response.is_done():
        await interaction.response.send_message(text, ephemeral=True)


async def log_use(interaction, command, prompt, status, ms, error=""):
    g = interaction.guild
    await run(
        db.log_usage,
        interaction.user.id,
        str(interaction.user),
        interaction.guild_id,
        g.name if g else "",
        command,
        prompt,
        status,
        ms,
        error,
    )


# ---------- access control ----------
class LockedTree(app_commands.CommandTree):
    """Runs before every command: server must be allowed AND member approved."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        allowed = ALLOWED_GUILDS_CACHE
        if interaction.guild_id is None or interaction.guild_id not in allowed:
            await deny(interaction, "This bot is private and isn't available in this server.")
            return False

        uid = interaction.user.id
        if uid in OWNER_IDS:
            return True

        status = MEMBER_STATUS_CACHE.get(uid)
        if status == "approved":
            return True

        cmd = interaction.command.qualified_name if interaction.command else "?"
        if status == "denied":
            await deny(interaction, "Your access to this bot was declined by the owner.")
            asyncio.create_task(log_use(interaction, cmd, "", "denied", 0, "access denied"))
            return False

        if status is None:
            MEMBER_STATUS_CACHE[uid] = "pending"
            asyncio.create_task(run(db.request_access, uid, str(interaction.user), interaction.guild_id))
        await deny(
            interaction,
            "🔒 You're not approved for image generation yet. "
            "Run **/register** and choose Image generation, then wait for the owner to approve you.",
        )
        asyncio.create_task(log_use(interaction, cmd, "", "denied", 0, "awaiting approval"))
        return False


# Set to True when Discord refuses the Server Members Intent (join gate needs it)
GATE_STATE = {"intent_missing": False, "content_missing": False}

# Other modules (e.g. upload_reports) add start-up functions here
EXTRA_SETUP: list = []

# ---------- "The application did not respond" safety net ----------
# Discord gives a command/button 3 seconds to answer. On a slow host or database some handlers
# take longer, so after AUTO_DEFER_AFTER seconds we tell Discord "working on it" (defer), and
# make the handler's later reply go through as a follow-up instead of failing.
AUTO_DEFER_AFTER = 2.4

_orig_send_message = discord.InteractionResponse.send_message
_orig_edit_message = discord.InteractionResponse.edit_message
_orig_defer = discord.InteractionResponse.defer


async def _send_message_safe(self, *args, **kwargs):
    if self.is_done():
        kwargs.pop("delete_after", None)
        return await self._parent.followup.send(*args, **kwargs)
    return await _orig_send_message(self, *args, **kwargs)


async def _edit_message_safe(self, *args, **kwargs):
    if self.is_done():
        kwargs.pop("delete_after", None)
        return await self._parent.edit_original_response(*args, **kwargs)
    return await _orig_edit_message(self, *args, **kwargs)


async def _defer_safe(self, *args, **kwargs):
    if self.is_done():
        return None
    return await _orig_defer(self, *args, **kwargs)


discord.InteractionResponse.send_message = _send_message_safe
discord.InteractionResponse.edit_message = _edit_message_safe
discord.InteractionResponse.defer = _defer_safe


async def _auto_defer(interaction: discord.Interaction) -> None:
    await asyncio.sleep(AUTO_DEFER_AFTER)
    if interaction.response.is_done() or interaction.is_expired():
        return
    try:
        if interaction.type == discord.InteractionType.application_command:
            await _orig_defer(interaction.response, ephemeral=True, thinking=True)
        elif interaction.type in (discord.InteractionType.component, discord.InteractionType.modal_submit):
            await _orig_defer(interaction.response)  # keeps the message as is; the reply follows
        else:
            return
        log.info("Auto-deferred slow interaction %s (%s)", interaction.id,
                 (interaction.data or {}).get("name") or (interaction.data or {}).get("custom_id"))
    except (discord.InteractionResponded, discord.HTTPException):
        pass


async def _watch_interaction(interaction: discord.Interaction) -> None:
    if interaction.type in (discord.InteractionType.application_command, discord.InteractionType.component,
                            discord.InteractionType.modal_submit):
        asyncio.create_task(_auto_defer(interaction))


HEARTBEAT_KEY = "bot_heartbeat"  # lets a website running in another process show this bot's status


@tasks.loop(seconds=20, reconnect=True)
async def _heartbeat():
    if not bot.is_ready():
        return
    ping = bot.latency
    data = {"t": time.time(), "name": str(bot.user), "guilds": len(bot.guilds),
            "ping": round(ping * 1000) if ping == ping else None,
            "host": "render" if os.getenv("RENDER") else "other"}
    try:
        await asyncio.to_thread(db.set_setting, HEARTBEAT_KEY, json.dumps(data))
    except Exception:
        log.exception("Could not save the bot heartbeat")


def _start_heartbeat():
    if not _heartbeat.is_running():
        _heartbeat.start()


EXTRA_SETUP.append(_start_heartbeat)


class ImageBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        # Needed to see who joins (join gate). Turn on "Server Members Intent" in the Developer Portal.
        intents.members = os.getenv("MEMBERS_INTENT", "true").lower() not in ("0", "false", "no", "off")
        # Invite create/delete gateway events keep the invite-use snapshot accurate.
        intents.invites = True
        # Needed to read message text so the link filter can see links. Turn on "Message Content Intent" too.
        intents.message_content = os.getenv("MESSAGE_CONTENT_INTENT", "true").lower() not in ("0", "false", "no", "off")
        super().__init__(intents=intents)
        self.tree = LockedTree(self)

    async def setup_hook(self):
        await refresh_access_cache()
        if not reconcile.is_running():
            reconcile.start()
        if not access_cache_refresh.is_running():
            access_cache_refresh.start()
        if not redeem_id_enforcement.is_running():
            redeem_id_enforcement.start()
        for fn in EXTRA_SETUP:
            fn()

    async def on_ready(self):
        log.info("Bot logged in as %s", self.user)
        TOKEN_STATE["rejected"] = False
        try:
            await asyncio.to_thread(db.set_setting, LOGIN_BLOCK_KEY, "")
        except Exception:
            log.exception("Could not clear the saved Discord login block")
        try:
            import prompt_commands
            await prompt_commands.remove_legacy_prompt_panels()
        except Exception:
            log.exception("Could not clean up legacy Discord prompt panels")
        try:
            import partnership
            partnership.register_persistent_view()
        except Exception:
            log.exception("Could not register persistent partnership panel view")

    async def on_guild_join(self, guild: discord.Guild):
        await do_reconcile()

    async def on_message(self, message: discord.Message):
        """Audit public HTTP(S) links posted in guild messages to a configured mod log channel."""
        if message.webhook_id and message.guild:
            # Followed announcement channels (e.g. Vyro campaigns) arrive as webhook messages.
            try:
                import vyro_relay
                await vyro_relay.handle(message, self)
            except Exception:
                log.exception("Vyro relay failed for message %s", message.id)
        if message.author.bot or message.webhook_id or not message.guild:
            return
        # Inspect message text plus URL-bearing embed metadata and attachments.
        raw_urls = re.findall(r"https?://[^\s<>]+|www\.[^\s<>]+", message.content or "", flags=re.IGNORECASE)
        for embed_item in message.embeds:
            candidates = [getattr(embed_item, "url", None), getattr(embed_item, "title", None),
                          getattr(embed_item, "description", None)]
            candidates.extend(field.value for field in embed_item.fields)
            for candidate_text in candidates:
                if candidate_text:
                    raw_urls.extend(re.findall(r"https?://[^\s<>]+|www\.[^\s<>]+", str(candidate_text), flags=re.IGNORECASE))
            for media in (embed_item.image, embed_item.thumbnail, embed_item.video):
                media_url = getattr(media, "url", None)
                if media_url:
                    raw_urls.append(str(media_url))
        raw_urls.extend(str(a.url) for a in message.attachments if getattr(a, "url", None))
        # Deduplicate while preserving order.
        raw_urls = list(dict.fromkeys(raw_urls))
        if not raw_urls:
            return
        log_channel_id = (await run(db.get_setting, "share_link_log_channel_id", "") or os.getenv("SHARE_LINK_LOG_CHANNEL_ID", "1578263649154502736")).strip()
        if not log_channel_id.isdigit():
            return
        try:
            log_channel = bot.get_channel(int(log_channel_id))
            if log_channel is None:
                log_channel = await bot.fetch_channel(int(log_channel_id))
            # Remove query strings/fragments from the audit display to avoid
            # accidentally logging tokens or private tracking parameters.
            safe_urls = []
            for raw in raw_urls[:12]:
                candidate = raw.rstrip(".,);]}>")
                parsed = urllib.parse.urlsplit(candidate if candidate.startswith("http") else "https://" + candidate)
                safe_urls.append(urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", "")))
            embed = discord.Embed(title="🔗 Link share detected", color=0x5865F2, timestamp=message.created_at)
            embed.add_field(name="Member", value=f"{message.author} ({message.author.id})", inline=False)
            embed.add_field(name="Server / Channel", value=f"{message.guild.name} ({message.guild.id})\n#{getattr(message.channel, 'name', 'unknown')} ({message.channel.id})", inline=False)
            embed.add_field(name="Detected URLs (query strings hidden)", value="\n".join(f"• {u}" for u in safe_urls)[:1024], inline=False)
            embed.add_field(name="Original message", value=f"[Jump to message]({message.jump_url})", inline=False)
            await log_channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.Forbidden:
            log.warning("Link-share audit can't send to configured log channel (Forbidden).")
        except discord.HTTPException as exc:
            log.warning("Link-share audit Discord API error: %s", exc)
        except Exception:
            log.exception("Link-share audit failed")

    async def on_member_join(self, member: discord.Member):
        try:
            await asyncio.to_thread(db.record_member_trace, member.guild.id, member.id, str(member),
                member.display_name, str(member.display_avatar.url), "JOIN", member.created_at, member.joined_at)
        except Exception:
            log.exception("Could not persist member JOIN trace")

    async def on_member_remove(self, member: discord.Member):
        try:
            await asyncio.to_thread(db.record_member_trace, member.guild.id, member.id, str(member),
                member.display_name, str(member.display_avatar.url), "LEAVE", member.created_at, member.joined_at)
        except Exception:
            log.exception("Could not persist member LEAVE trace")



_orig_dispatch = ImageBot.dispatch


def _dispatch_with_watch(self, event_name, /, *args, **kwargs):
    if event_name == "interaction" and args:
        asyncio.create_task(_watch_interaction(args[0]))  # auto-defer safety net
    return _orig_dispatch(self, event_name, *args, **kwargs)


ImageBot.dispatch = _dispatch_with_watch
bot = ImageBot()
synced: set[int] = set()


async def refresh_access_cache():
    """Refresh access data outside the interaction hot path."""
    global ALLOWED_GUILDS_CACHE, MEMBER_STATUS_CACHE
    try:
        allowed, statuses = await asyncio.gather(
            run(db.allowed_guild_ids),
            run(db.member_statuses),
        )
        ALLOWED_GUILDS_CACHE = set(allowed)
        MEMBER_STATUS_CACHE = dict(statuses)
    except Exception:
        log.exception("Could not refresh Discord access cache")


@tasks.loop(seconds=10)
async def access_cache_refresh():
    await refresh_access_cache()


@access_cache_refresh.before_loop
async def _wait_access_cache():
    await bot.wait_until_ready()


async def do_reconcile():
    """Leave servers that aren't approved; sync commands into approved ones."""
    allowed = await run(db.allowed_guild_ids)
    ALLOWED_GUILDS_CACHE.clear()
    ALLOWED_GUILDS_CACHE.update(allowed)

    for g in list(bot.guilds):
        if g.id not in allowed:
            log.warning(
                "Leaving unapproved server %s (%s)", g.name, g.id
            )
            await g.leave()
            continue

        if g.id not in synced:
            try:
                obj = discord.Object(id=g.id)
                bot.tree.copy_global_to(guild=obj)
                await bot.tree.sync(guild=obj)
                synced.add(g.id)
                await run(db.set_guild_name, g.id, g.name)
                log.info("Commands synced to %s", g.name)
            except Exception:
                log.exception("Could not sync commands to %s", g.name)

    synced.intersection_update(allowed)


@tasks.loop(seconds=60)
async def redeem_id_enforcement():
    """Kick only post-enable joins that have not redeemed a numbered access ID within grace."""
    try:
        if (await run(db.get_setting, "redeem_auto_kick_enabled", "0")) != "1":
            return
        enabled_at = float(await run(db.get_setting, "redeem_auto_kick_enabled_at", "0") or "0")
        grace_hours = max(1, min(168, int(await run(db.get_setting, "redeem_auto_kick_grace_hours", "24") or "24")))
        now = time.time()
        for guild in list(bot.guilds):
            if guild.id not in ALLOWED_GUILDS_CACHE:
                continue
            # Redeemed IDs are guild-specific: redemption in another server must
            # not exempt a member from this server's configured enforcement.
            redeemed = await run(db.redeemed_user_ids, guild.id)
            for member in list(guild.members):
                if member.bot or member.id in OWNER_IDS:
                    continue
                # A correctly tagged server nickname (e.g. "Alex ID0027") is
                # accepted as an ID key even if historical redeem logs are absent.
                has_id_tag = bool(__import__("re").search(r"\bID\s*0*\d+\b", member.display_name, __import__("re").IGNORECASE))
                if member.id in redeemed or has_id_tag:
                    continue
                joined = member.joined_at
                if not joined:
                    continue
                joined_ts = joined.timestamp()
                # Never retroactively enforce against members who joined before feature enablement.
                if joined_ts < enabled_at:
                    continue
                if now - joined_ts < grace_hours * 3600:
                    continue
                reason = f"No redeemed access ID/member number within {grace_hours} hours after joining."
                try:
                    await member.send(f"You were removed from **{guild.name}**. Reason: {reason}")
                except (discord.Forbidden, discord.HTTPException):
                    pass
                try:
                    await guild.kick(member, reason=reason)
                    log.info("Redeem-ID enforcement kicked %s (%s) from %s", member, member.id, guild.id)
                except discord.Forbidden:
                    log.warning("Auto-kick lacks Kick Members permission in guild %s", guild.id)
                except discord.HTTPException:
                    log.exception("Auto-kick API failure for member %s", member.id)
    except Exception:
        log.exception("Redeemed-ID auto-kick enforcement failed")


@redeem_id_enforcement.before_loop
async def _wait_redeem_enforcement():
    await bot.wait_until_ready()


# ---------- manual "kick everyone without a redeemed ID" (dashboard button) ----------
_ID_TAG_RE = re.compile(r"\bID\s*0*\d+\b", re.IGNORECASE)
MANUAL_KICK_JOBS: dict[int, dict] = {}


def _is_protected_member(member, guild) -> bool:
    """Bots, owners and staff are never kicked by the manual button."""
    if member.bot or member.id in OWNER_IDS or member.id == guild.owner_id:
        return True
    perms = member.guild_permissions
    return bool(perms.administrator or perms.manage_guild or perms.kick_members or perms.ban_members)


async def unredeemed_members(guild) -> list:
    """Members with no numbered redemption and no ID tag (e.g. "Alex ID0027") in their nickname."""
    redeemed = await run(db.redeemed_user_ids, guild.id)
    targets = []
    for member in list(guild.members):
        if _is_protected_member(member, guild):
            continue
        if member.id in redeemed or _ID_TAG_RE.search(member.display_name or ""):
            continue
        targets.append(member)
    return targets


async def _run_manual_kick(guild_id: int, reason: str, delay_s: int) -> None:
    job = MANUAL_KICK_JOBS[guild_id]
    try:
        await asyncio.sleep(delay_s)
        guild = bot.get_guild(guild_id)
        if guild is None:
            job.update(state="failed", note="The bot is not in this server.", finished_at=time.time())
            return
        # Re-check after the countdown, so anyone who redeemed in the meantime is spared.
        targets = await unredeemed_members(guild)
        job.update(state="running", total=len(targets))
        for member in targets:
            try:
                await member.send(f"You were removed from **{guild.name}**.\nReason: {reason}")
            except (discord.Forbidden, discord.HTTPException):
                pass
            try:
                await guild.kick(member, reason=f"No redeemed ID: {reason}"[:512])
                job["kicked"] += 1
            except (discord.Forbidden, discord.HTTPException):
                job["failed"] += 1
            await asyncio.sleep(0.6)  # stay well under Discord's rate limits
        job.update(state="done", finished_at=time.time())
        log.info("Manual no-ID kick in %s: %s kicked, %s failed", guild_id, job["kicked"], job["failed"])
    except asyncio.CancelledError:
        job.update(state="cancelled", finished_at=time.time())
        raise
    except Exception:
        log.exception("Manual no-ID kick failed for guild %s", guild_id)
        job.update(state="failed", note="Unexpected error. Check the server logs.", finished_at=time.time())


def schedule_manual_kick(guild_id: int, reason: str, delay_s: int) -> tuple[bool, str]:
    current = MANUAL_KICK_JOBS.get(guild_id)
    if current and current.get("state") in ("scheduled", "running"):
        return False, "A kick is already counting down or running for this server."
    MANUAL_KICK_JOBS[guild_id] = {
        "state": "scheduled", "reason": reason, "delay": delay_s, "run_at": time.time() + delay_s,
        "kicked": 0, "failed": 0, "total": 0, "note": "",
    }
    MANUAL_KICK_JOBS[guild_id]["task"] = asyncio.create_task(_run_manual_kick(guild_id, reason, delay_s))
    return True, f"Kick scheduled. Members without a redeemed ID will be removed in {delay_s} seconds."


def cancel_manual_kick(guild_id: int) -> bool:
    job = MANUAL_KICK_JOBS.get(guild_id)
    if not job or job.get("state") not in ("scheduled", "running"):
        return False
    job["task"].cancel()
    job.update(state="cancelled", finished_at=time.time())
    return True


@tasks.loop(seconds=30)
async def reconcile():
    try:
        await do_reconcile()
    except Exception:
        log.exception("reconcile failed")


@reconcile.before_loop
async def _wait_reconcile():
    await bot.wait_until_ready()


# ---------- image generation ----------
async def generate_image(prompt: str) -> bytes:
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=120)
    ) as s:

        if PROVIDER == "openai":
            async with s.post(
                "https://api.openai.com/v1/images/generations",
                headers={
                    "Authorization": f"Bearer {OPENAI_API_KEY}"
                },
                json={
                    "model": OPENAI_MODEL,
                    "prompt": prompt,
                    "size": "1024x1024",
                },
            ) as r:
                data = await r.json()

                if r.status != 200:
                    raise RuntimeError(
                        f"Image service returned {r.status}"
                    )

                item = data["data"][0]

                if "b64_json" in item:
                    return base64.b64decode(item["b64_json"])

                async with s.get(item["url"]) as img:
                    return await img.read()

        # Pollinations: the token MUST be sent, otherwise requests count as
        # anonymous and get a watermark. Tries the newer API first, then the
        # classic one. POLLINATIONS_URL in .env overrides both.
        headers = {"Authorization": f"Bearer {POLLINATIONS_TOKEN}"} if POLLINATIONS_TOKEN else {}
        params = {"width": 1024, "height": 1024, "nologo": "true", "private": "true",
                  "model": POLLINATIONS_MODEL}
        bases = [POLLINATIONS_URL] if POLLINATIONS_URL else POLLINATIONS_BASES
        last = "no endpoint"
        for base in bases:
            url = base.rstrip("/") + "/" + urllib.parse.quote(prompt)
            try:
                async with s.get(url, params=params, headers=headers) as r:
                    ctype = r.headers.get("Content-Type", "")
                    if r.status == 200 and ctype.startswith("image/"):
                        return await r.read()
                    last = f"Image service returned {r.status}"
                    log.warning("Pollinations %s -> %s (%s)", base, r.status, ctype)
            except aiohttp.ClientError as e:
                last = f"Image service unreachable ({type(e).__name__})"
        raise RuntimeError(last)


def to_file(data: bytes) -> discord.File:
    return discord.File(
        io.BytesIO(data),
        filename="image.png",
    )


def ms_since(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


# ---------- commands ----------
@bot.tree.command(
    name="imagine",
    description="Generate a picture from a prompt",
)
@app_commands.guild_only()
@app_commands.describe(prompt="What should the picture show?")
@app_commands.checks.cooldown(
    1, 15.0, key=lambda i: (i.guild_id, i.user.id)
)
async def imagine(
    interaction: discord.Interaction,
    prompt: app_commands.Range[str, 1, 1000],
):
    if not IMAGE_STATE["enabled"]:
        await interaction.response.send_message(DISABLED_MSG, ephemeral=True)
        return
    uid = interaction.user.id

    if DAILY_LIMIT and uid not in OWNER_IDS:
        used = await run(db.count_recent_ok, uid, 24)

        if used >= DAILY_LIMIT:
            await log_use(
                interaction,
                "imagine",
                prompt,
                "denied",
                0,
                "daily limit",
            )
            await interaction.response.send_message(
                f"You've reached the limit of "
                f"{DAILY_LIMIT} images per 24 hours.",
                ephemeral=True,
            )
            return

    await interaction.response.defer(thinking=True)
    t0 = time.monotonic()

    try:
        data = await generate_image(prompt)
    except Exception as e:
        await log_use(
            interaction,
            "imagine",
            prompt,
            "error",
            ms_since(t0),
            clean(repr(e)),
        )
        reason = f" ({e})" if isinstance(e, RuntimeError) else ""
        await interaction.followup.send(
            f"Generation failed{reason}. Please try again in a moment."
        )
        return

    await interaction.followup.send(
        f"**Prompt:** {prompt[:500]}",
        file=to_file(data),
    )
    await log_use(
        interaction, "imagine", prompt, "ok", ms_since(t0)
    )


auto = app_commands.Group(
    name="autoimage",
    description="Automatic scheduled image posting",
    guild_only=True,
    default_permissions=discord.Permissions(manage_guild=True),
)


@auto.command(
    name="start",
    description="Post a generated image on a schedule",
)
@app_commands.describe(
    channel="Where to post",
    prompt="Prompt used for every image",
    every_minutes="Interval in minutes",
)
async def auto_start(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    prompt: app_commands.Range[str, 1, 1000],
    every_minutes: app_commands.Range[int, 1, 10080],
):
    if not IMAGE_STATE["enabled"]:
        await interaction.response.send_message(DISABLED_MSG, ephemeral=True)
        return

    if every_minutes < MIN_INTERVAL_MIN:
        await interaction.response.send_message(
            f"Minimum interval is {MIN_INTERVAL_MIN} minutes.",
            ephemeral=True,
        )
        return

    perms = channel.permissions_for(interaction.guild.me)

    if not (perms.send_messages and perms.attach_files):
        await interaction.response.send_message(
            f"I need Send Messages and Attach Files in {channel.mention}.",
            ephemeral=True,
        )
        return

    await run(
        db.upsert_job,
        interaction.guild_id,
        channel.id,
        prompt,
        every_minutes * 60,
        interaction.user.id,
    )
    await interaction.response.send_message(
        f"Automation set: posting in {channel.mention} "
        f"every {every_minutes} min."
    )


@auto.command(
    name="stop",
    description="Stop the automation in a channel",
)
async def auto_stop(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
):
    if await run(db.remove_job, interaction.guild_id, channel.id):
        await interaction.response.send_message(
            f"Stopped automation in {channel.mention}."
        )
    else:
        await interaction.response.send_message(
            "No automation in that channel.",
            ephemeral=True,
        )


@auto.command(
    name="list",
    description="Show active automations",
)
async def auto_list(interaction: discord.Interaction):
    jobs = await run(db.list_jobs, interaction.guild_id)

    if not jobs:
        await interaction.response.send_message(
            "No active automations.",
            ephemeral=True,
        )
        return

    lines = [
        f"<#{j.channel_id}> every {j.interval_s // 60} min: "
        f"{j.prompt[:80]}"
        for j in jobs
    ]
    await interaction.response.send_message(
        "\n".join(lines),
        ephemeral=True,
    )


bot.tree.add_command(auto)

# ---- image generator removed from the bot (kept in code, just not exposed) ----
try:
    bot.tree.remove_command("imagine")
    bot.tree.remove_command("autoimage")
except Exception:
    pass


@bot.tree.error
async def on_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
):
    if isinstance(error, app_commands.CommandOnCooldown):
        msg = f"Slow down, try again in {error.retry_after:.0f}s."
    else:
        log.exception("Command error", exc_info=error)
        msg = "Something went wrong."

    if interaction.response.is_done():
        await interaction.followup.send(msg, ephemeral=True)
    else:
        await interaction.response.send_message(
            msg, ephemeral=True
        )


# ---------- scheduler ----------
@tasks.loop(seconds=30)
async def scheduler():
    try:
        allowed = await run(db.allowed_guild_ids)
        now = time.time()

        for job in await run(db.due_jobs, now):
            await run(db.bump_job, job.id, now + job.interval_s)

            if not IMAGE_STATE["enabled"]:
                continue  # image generation switched off: skip this run

            if job.guild_id not in allowed:
                continue

            if (
                job.created_by not in OWNER_IDS
                and await run(db.member_status, job.created_by)
                != "approved"
            ):
                continue  # creator lost access, so skip

            channel = bot.get_channel(job.channel_id)

            if channel is None:
                continue

            t0 = time.monotonic()

            try:
                data = await generate_image(job.prompt)
                await channel.send(
                    f"**Auto:** {job.prompt[:500]}",
                    file=to_file(data),
                )
                status, err = "ok", ""
            except Exception as e:
                status, err = "error", clean(repr(e))

            await run(
                db.log_usage,
                job.created_by,
                "automation",
                job.guild_id,
                channel.guild.name,
                "auto",
                job.prompt,
                status,
                ms_since(t0),
                err,
            )

    except Exception:
        log.exception("scheduler failed")


@scheduler.before_loop
async def _wait_scheduler():
    await bot.wait_until_ready()


# ---------- start-up with rate-limit protection ----------
async def _prepare_retry() -> None:
    """Dispose of the failed login's HTTP session and reset discord.py state.

    Client.close() is not sufficient after a failed static_login: the client may
    not be marked closed even though its aiohttp session is. Client.clear()
    resets the connection caches and lets HTTPClient.clear replace a closed
    session with MISSING so the next login creates a fresh ClientSession.
    """
    try:
        await bot.http.close()
    except Exception:
        log.debug("Closing stale Discord HTTP session raised", exc_info=True)
    # Closing the session also closed its aiohttp connector, but HTTPClient keeps reusing it, so the
    # next login would build a session on a dead pool and fail with "Session is closed". Drop it.
    bot.http.connector = discord.utils.MISSING
    try:
        bot.clear()
    except Exception:
        log.exception("Could not reset Discord client state after failed connection")


async def _sleep_or_token_change(seconds: float) -> bool:
    """Wait, but wake early when the dashboard saves a new token. True if woken by a token change."""
    try:
        await asyncio.wait_for(_TOKEN_WAKE.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        return False
    _TOKEN_WAKE.clear()
    return True


async def _start_with_watchdog(tok: str) -> None:
    """bot.start(), but give up if Discord hasn't finished the login within LOGIN_TIMEOUT.
    Without this a connection that hangs (no error, no answer) stays "Connecting" forever."""
    start = asyncio.ensure_future(bot.start(tok, reconnect=True))
    deadline = time.monotonic() + LOGIN_TIMEOUT
    while not start.done() and not bot.is_ready():
        if time.monotonic() > deadline:
            log.warning("Discord didn't finish logging in within %ss; restarting the connection.", LOGIN_TIMEOUT)
            start.cancel()
            try:
                await asyncio.wait_for(bot.close(), 15)
            except BaseException:
                pass
            raise TimeoutError(f"Discord didn't answer within {LOGIN_TIMEOUT}s "
                               "(this host may not allow the bot's live connection)")
        await asyncio.sleep(1)
    if bot.is_ready():
        CONN_STATE["last_error"] = ""
    await start  # runs for as long as the bot stays connected; re-raises its errors


async def start_with_backoff(token: str = ""):
    """Keep the bot connected. Retries any connection failure with backoff (30s doubling to 30 min),
    resets the backoff after a long good connection, waits for a new token if Discord rejects one,
    and reconnects immediately when a new token is saved on the dashboard. Never exits on its own
    unless the client is shut down."""
    delay = 30
    force_attempt = False
    while True:
        tok, source = await asyncio.to_thread(current_token)
        if not tok and token:
            tok, source = token, "render"
        TOKEN_STATE["source"] = source
        if not tok:
            log.error("No Discord bot token yet. Paste one on the dashboard Overview (or set DISCORD_TOKEN).")
            await _sleep_or_token_change(3600)
            _RESTART["requested"] = False
            continue
        block = await asyncio.to_thread(_login_block)
        wait_left = float(block.get("until") or 0) - time.time()
        if wait_left > 1 and not force_attempt:
            # Discord blocked this server's IP earlier (maybe before a redeploy). Logging in again
            # before the block ends only extends it, so wait it out (a token save still forces a try).
            log.warning("Discord is blocking this server's IP; next login attempt in %ss.", int(wait_left))
            force_attempt = await _sleep_or_token_change(wait_left)
            _RESTART["requested"] = False
            continue
        force_attempt = False
        if bot.is_closed():
            bot.clear()  # a token save may have closed the client while we were waiting
        attempt_started = time.monotonic()
        try:
            await _start_with_watchdog(tok)
            if bot.is_closed() and not _RESTART["requested"]:
                log.info("Discord client was closed; supervisor exiting.")
                return
        except asyncio.CancelledError:
            raise
        except discord.PrivilegedIntentsRequired:
            intents = bot._connection._intents
            if intents.message_content:
                GATE_STATE["content_missing"] = True
                log.error("Message Content Intent disabled in Developer Portal; retrying without it.")
                intents.message_content = False
            elif intents.members:
                GATE_STATE["intent_missing"] = True
                log.error("Server Members Intent disabled in Developer Portal; retrying without it.")
                intents.members = False
            else:
                log.error("Discord refused the requested gateway intents; retrying in %ss", delay)
        except discord.LoginFailure:
            TOKEN_STATE["rejected"] = True
            log.error("Discord rejected the bot token (from %s).", source)
            await _prepare_retry()
            # A dashboard token save can close the in-flight login. If that
            # interruption surfaces as LoginFailure, don't sleep for an hour:
            # immediately read the newly persisted token and retry it.
            if _RESTART["requested"] or _TOKEN_WAKE.is_set():
                _RESTART["requested"] = False
                _TOKEN_WAKE.clear()
                TOKEN_STATE["rejected"] = False
                delay = 30
                log.info("Token changed during login; retrying with the latest dashboard token.")
                continue
            log.error("Discord rejected the configured token. Save a freshly reset token on the dashboard to retry.")
            force_attempt = await _sleep_or_token_change(3600)
            _RESTART["requested"] = False
            delay = 30
            continue
        except discord.HTTPException as exc:
            retry_delay = delay
            if exc.status == 429:
                headers = getattr(getattr(exc, "response", None), "headers", {}) or {}
                raw_wait = headers.get("Retry-After") or headers.get("X-RateLimit-Reset-After")
                previous = int((await asyncio.to_thread(_login_block)).get("delay") or 0)
                try:
                    asked = int(float(raw_wait) + 2) if raw_wait else 0
                except (TypeError, ValueError):
                    asked = 0
                # Wait what Discord asks for; otherwise double the last wait (60s up to 2h).
                retry_delay = min(7200, max(60, asked, previous * 2 if previous else delay))
                await asyncio.to_thread(_save_login_block, time.time() + retry_delay, retry_delay, bool(asked))
                log.warning("Discord is blocking this server's IP (429). Next login attempt in %ss "
                            "(saved, so redeploys wait too).", retry_delay)
            else:
                log.warning("Discord HTTP %s during startup/reconnect; retrying in %ss", exc.status, retry_delay)
            delay = retry_delay
        except Exception as exc:
            CONN_STATE["last_error"] = f"{type(exc).__name__}: {str(exc)[:120]}".rstrip(": ")
            log.warning("Discord connection failure (%s: %s); retrying in %ss",
                        type(exc).__name__, str(exc)[:180], delay)
        await _prepare_retry()
        if _RESTART["requested"]:
            _RESTART["requested"] = False
            _TOKEN_WAKE.clear()
            force_attempt = True  # a token change always reconnects right away
            delay = 30
            log.info("Reconnecting to Discord with the newly saved token.")
            continue
        if time.monotonic() - attempt_started > 300:
            delay = 30  # we were connected for a while, so start the backoff over
        if await _sleep_or_token_change(delay):
            _RESTART["requested"] = False
            force_attempt = True  # a token save / retry press means "try once now"
            delay = 30
            continue
        delay = min(delay * 2, 1800)
