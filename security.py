"""
Join gate: new members wait for approval before they can see the server.

- When someone joins an approved server with the gate ON, the bot gives them the
  "Pending approval" role. That role is denied "View Channel" on every channel,
  so they see nothing until the owner approves them in the panel.
- Every join is logged with account age, avatar and risk flags.
- While pending, any OTHER role they get (Onboarding, auto-role or verification
  bots) is taken away and remembered, because a role that allows a channel beats
  the Pending deny. Approve gives those roles back.
- The bot DMs each new member a 6-character code. They give it to the owner, who
  types it in the panel to approve them (the panel never shows the code).
- Approve = remove the role. Deny = kick. Ban = ban.
Needs: "Server Members Intent" ON in the Developer Portal, and the bot role needs
Manage Roles, Manage Channels, Kick Members and Ban Members, placed ABOVE the
"Pending approval" role.
"""
import asyncio
import datetime as dt
import logging
import secrets
import hashlib
import hmac
import os

import discord
from zoneinfo import ZoneInfo

import db
import discord_bot
from discord_bot import bot

log = logging.getLogger("security")
run = asyncio.to_thread

ROLE_NAME = "Pending approval"


# ------------------------- settings -------------------------
def _key(name: str, gid: int) -> str:
    return f"{name}:{gid}"


def gate_on_sync(gid: int) -> bool:
    return db.get_setting(_key("gate", gid), "0") == "1"


def log_channel_sync(gid: int) -> int:
    v = db.get_setting(_key("gate_log", gid), "")
    return int(v) if v.isdigit() else 0


def members_intent_ok() -> bool:
    return bot._connection._intents.members and not discord_bot.GATE_STATE["intent_missing"]


# ------------------------- helpers -------------------------
def risk_flags(member: discord.abc.User) -> list[str]:
    flags = []
    age_days = (discord.utils.utcnow() - member.created_at).days
    if age_days < 7:
        flags.append(f"New account ({age_days}d old)")
    elif age_days < 30:
        flags.append(f"Young account ({age_days}d old)")
    if member.avatar is None:
        flags.append("No profile picture")
    if member.bot:
        flags.append("Bot")
    return flags


def _naive_utc(t: dt.datetime) -> dt.datetime:
    return t.astimezone(dt.timezone.utc).replace(tzinfo=None)


async def find_role(guild: discord.Guild) -> discord.Role | None:
    rid = await run(db.get_setting, _key("gate_role", guild.id), "")
    role = guild.get_role(int(rid)) if rid.isdigit() else None
    return role or discord.utils.get(guild.roles, name=ROLE_NAME)


async def ensure_role(guild: discord.Guild) -> discord.Role:
    role = await find_role(guild)
    if role is None:
        role = await guild.create_role(name=ROLE_NAME, permissions=discord.Permissions.none(),
                                       reason="Join gate: members waiting for approval")
    await run(db.set_setting, _key("gate_role", guild.id), role.id)
    return role


async def hide_channel(channel, role: discord.Role) -> bool:
    if str(channel.id) == await run(db.get_setting, f"vpanel_ch:{channel.guild.id}", ""):
        return True          # the verification panel channel stays visible to new members
    if channel.overwrites_for(role).view_channel is False:
        return True
    try:
        await channel.set_permissions(role, view_channel=False,
                                      reason="Join gate: hide from members waiting for approval")
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


async def notify(guild: discord.Guild, embed: discord.Embed):
    cid = await run(log_channel_sync, guild.id)
    if not cid:
        return
    ch = guild.get_channel(cid)
    if ch is None:
        return
    try:
        await ch.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except (discord.Forbidden, discord.HTTPException) as e:
        log.warning("Join gate log message failed in %s: %s", guild.id, e)


async def dm_owners(embed: discord.Embed) -> None:
    """DM each bot owner directly, on top of the mod-channel notice."""
    for oid in discord_bot.OWNER_IDS:
        try:
            owner = bot.get_user(oid) or await bot.fetch_user(oid)
            await owner.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException, discord.NotFound):
            pass


# ------------------------- holding extra roles while pending -------------------------
_STRIPS: dict[tuple[int, int, int], int] = {}   # (guild, user, role) -> times removed


def _held_key(gid: int, uid: int) -> str:
    return f"held:{gid}:{uid}"


def held_roles_sync(gid: int, uid: int) -> list[int]:
    v = db.get_setting(_held_key(gid, uid), "")
    return [int(x) for x in v.split(",") if x.isdigit()]


def _save_held_sync(gid: int, uid: int, ids: list[int]) -> None:
    db.set_setting(_held_key(gid, uid), ",".join(str(i) for i in dict.fromkeys(ids)))


async def strip_roles(member: discord.Member, pending: discord.Role, only=None) -> list[str]:
    """Take away every role except Pending (or just `only`), remember them for approval."""
    guild = member.guild
    top = guild.me.top_role if guild.me else None
    candidates = only if only is not None else member.roles
    removable = []
    for r in candidates:
        if r.is_default() or r.id == pending.id or r.managed or (top is not None and not r < top):
            continue
        key = (guild.id, member.id, r.id)
        _STRIPS[key] = _STRIPS.get(key, 0) + 1
        if _STRIPS[key] > 3:          # another bot keeps re-adding it: stop fighting
            log.warning("Role %s keeps coming back on %s; leaving it.", r.name, member)
            continue
        removable.append(r)
    if not removable:
        return []
    try:
        await member.remove_roles(*removable, reason="Join gate: roles held until approved")
    except (discord.Forbidden, discord.HTTPException) as e:
        log.warning("Could not hold roles for %s: %s", member, e)
        return []
    held = await run(held_roles_sync, guild.id, member.id)
    await run(_save_held_sync, guild.id, member.id, held + [r.id for r in removable])
    names = [r.name for r in removable]
    log.info("Join gate: holding roles %s from %s until approved", names, member)
    return names


async def restore_roles(member: discord.Member) -> list[str]:
    guild = member.guild
    ids = await run(held_roles_sync, guild.id, member.id)
    await run(db.set_setting, _held_key(guild.id, member.id), "")
    top = guild.me.top_role if guild.me else None
    roles = [r for r in (guild.get_role(i) for i in ids)
             if r is not None and not r.managed and (top is None or r < top)]
    if roles:
        try:
            await member.add_roles(*roles, reason="Join gate: approved, roles given back")
        except (discord.Forbidden, discord.HTTPException) as e:
            log.warning("Could not give back roles to %s: %s", member, e)
            return []
    return [r.name for r in roles]


# ------------------------- verification codes -------------------------
CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O or 1/I to avoid mix-ups
MAX_TRIES = 5
_CODE_KEY = (os.getenv("SECRET_KEY") or "dabid-bots-code-key").encode()


def _hash_code(code: str) -> str:
    """Codes are stored hashed, so a database dump does not reveal them."""
    return hmac.new(_CODE_KEY, code.encode(), hashlib.sha256).hexdigest()


def _code_matches(saved: str, code: str) -> bool:
    if len(saved) == 64:                      # hashed (new)
        return hmac.compare_digest(saved, _hash_code(code))
    return hmac.compare_digest(saved, code)   # plain codes saved before this update


def new_code() -> str:
    return "".join(secrets.choice(CODE_CHARS) for _ in range(6))


def code_status_sync(join_id: int) -> str:
    """'sent', 'dm_closed' or '' (no code)."""
    if not db.get_setting(f"code:{join_id}", ""):
        return ""
    return "sent" if db.get_setting(f"dm:{join_id}", "") == "ok" else "dm_closed"


def _clear_code_sync(join_id: int) -> None:
    db.set_setting(f"code:{join_id}", "")
    db.set_setting(f"dm:{join_id}", "")
    tok = db.get_setting(f"vtok_for:{join_id}", "")
    if tok:
        db.set_setting(f"vtok:{tok}", "")


# ------------------------- website signup code (for members videos) -------------------------
def new_web_signup_code_sync(user_id: int, username: str) -> str:
    code = new_code()
    db.set_setting(f"ws:{_hash_code(code)[:40]}", f"{user_id}|{username}"[:480])
    return code


def consume_web_signup_code_sync(code: str):
    """Return (user_id, discord_name) if the code is valid, then delete it. Else None."""
    key = f"ws:{_hash_code(code)[:40]}"
    val = db.get_setting(key, "")
    if not val:
        return None
    db.set_setting(key, "")
    uid, _, name = val.partition("|")
    return (int(uid), name) if uid.isdigit() else None


# ------------------------- access code (owner-issued unlock for prompts + tutorials) -------------------------
# Ambiguous characters (0/O, 1/I/L) are left out so a code is easy to read and type.
_ACCESS_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
# A code must be redeemed within this many seconds of being generated.
ACCESS_CODE_TTL = 180


def normalize_access_code(code: str) -> str:
    """Accept the code however the person typed it (spaces, lowercase, missing dashes)."""
    return "".join(ch for ch in (code or "").upper() if ch.isalnum())


def new_access_code() -> str:
    """A strong, readable code like SYND-7K3P-9QXM-4T2R (about 10^18 combinations)."""
    groups = ["".join(secrets.choice(_ACCESS_ALPHABET) for _ in range(4)) for _ in range(3)]
    return "SYND-" + "-".join(groups)


def new_access_code_sync(label: str, guild_id: int, for_uid: int = 0) -> str:
    """Create a code, store only its hash, and return the plain code once for the owner to copy.
    If for_uid is set, only that Discord user can redeem the code."""
    code = new_access_code()
    db.add_access_code(_hash_code(normalize_access_code(code)), label, guild_id, for_uid)
    return code


def redeem_access_code_sync(code: str, uid: int, name: str, guild_id: int):
    """Redeem an unlock code: grant prompt access (approved) on this server. Returns (ok, message)."""
    norm = normalize_access_code(code)
    if len(norm) < 8:
        return (False, "Enter the full code the admin gave you (for example SYND-7K3P-9QXM-4T2R).", 0)
    # One redemption per member: if they already have access, don't let them use another code.
    if uid not in discord_bot.OWNER_IDS and db.is_registered_approved(guild_id, uid):
        return (False, "You already have access - you don't need to redeem another code.", 0)
    ch = _hash_code(norm)
    status = db.redeem_access_code(ch, uid, name, max_age_seconds=ACCESS_CODE_TTL)
    if status == "wrong_user":
        return (False, "This code isn't for your Discord account. Ask the admin for your own code.", 0)
    if status == "expired":
        return (False, "That code expired - codes work for 3 minutes after the admin makes them. "
                       "Ask the admin for a fresh code.", 0)
    if status != "ok":
        return (False, "That code is invalid or was already used. Contact the admin to get your own code.", 0)
    reg, _ = db.register_user(guild_id, uid, name)
    db.set_registration_status(reg.id, "approved")
    db.set_access_code_number(ch, reg.number)
    suffix = norm[-4:] if len(norm) >= 4 else "****"
    masked_code = f"SYND-****-****-{suffix}"
    try:
        db.add_redeem_log(guild_id, uid, name, masked_code, reg.number)
    except Exception:
        log.exception("Could not save successful redeem Logcat for user %s", uid)
    tag = f"ID{reg.number:04d}"
    return (True, f"Unlocked! You're **{name} {tag}**. Tap **Get prompt access** for the prompt panel, "
                  "or **Open tutorials** to watch on the website.", reg.number)


# ------------------------- device check (web link) -------------------------
# The site members open from Discord links. Render sets RENDER_EXTERNAL_URL itself; elsewhere
# (Wasmer) fall back to the Wasmer domain unless PUBLIC_URL says otherwise.
PUBLIC_URL = (os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL")
              or "https://daved-gvwapo.wasmer.app").strip().rstrip("/")
_TOKEN_TRIES: dict[str, int] = {}

_UA_OS = [("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows"),
          ("Mac OS X", "Mac"), ("CrOS", "ChromeOS"), ("Linux", "Linux")]
_UA_BR = [("Edg/", "Edge"), ("OPR/", "Opera"), ("SamsungBrowser", "Samsung Internet"), ("CriOS", "Chrome"),
          ("FxiOS", "Firefox"), ("Firefox/", "Firefox"), ("Chrome/", "Chrome"), ("Safari/", "Safari")]


def _h(value: str) -> str:
    """One-way hash, so raw IPs and fingerprints are never stored."""
    return hmac.new(_CODE_KEY, value.encode(), hashlib.sha256).hexdigest() if value else ""


def describe_ua(ua: str) -> str:
    os_name = next((n for k, n in _UA_OS if k in ua), "Unknown device")
    browser = next((n for k, n in _UA_BR if k in ua), "browser")
    model = describe_device_model(ua)
    return f"{model}, {browser}" if model else f"{os_name}, {browser}"


def describe_device_model(ua: str) -> str:
    """Return a model only when the browser actually exposes one; never guess."""
    import re
    android = re.search(r"Android[^;)]*;\\s*([^;)]+)", ua, re.I)
    if android:
        candidate = android.group(1).strip()
        candidate = re.sub(r"\\s+Build/.*$", "", candidate, flags=re.I).strip()
        if candidate and not candidate.lower().startswith(("wv", "linux")):
            return candidate[:120]
    # iOS Safari deliberately hides the exact iPhone/iPad model in its UA.
    if "iPhone" in ua:
        return "iPhone — exact model unavailable"
    if "iPad" in ua:
        return "iPad — exact model unavailable"
    if "Android" in ua:
        return "Android — exact model unavailable"
    return ""


def _new_token_sync(join_id: int) -> str:
    old = db.get_setting(f"vtok_for:{join_id}", "")
    if old:
        db.set_setting(f"vtok:{old}", "")
    tok = secrets.token_urlsafe(24)
    db.set_setting(f"vtok:{tok}", str(join_id))
    db.set_setting(f"vtok_for:{join_id}", tok)
    return tok


def join_for_token_sync(token: str):
    if not token or len(token) > 64:
        return None
    jid = db.get_setting(f"vtok:{token}", "")
    if not jid.isdigit():
        return None
    req = db.get_join(int(jid))
    return req if req is not None and req.status == "pending" else None


def panel_status_sync(join_id: int) -> dict:
    """What the panel shows in the Code column for a waiting member."""
    dev = db.latest_device(join_id)
    has_code = bool(db.get_setting(f"code:{join_id}", ""))
    dm = db.get_setting(f"dm:{join_id}", "")
    if dev is not None:
        state = "code_shown" if has_code else "blocked"
    elif dm == "fail":
        state = "dm_closed"
    elif dm == "ok":
        state = "link_sent" if PUBLIC_URL else ("sent" if has_code else "")
    else:
        state = ""
    return {"state": state, "device": f"{dev.device}, {dev.tz}" if dev else ""}


async def check_device(token: str, cookie_id: str, fp: dict, ip: str, ua: str) -> dict:
    """Called by the verification web page. Returns the code only for a clean device."""
    _TOKEN_TRIES[token] = _TOKEN_TRIES.get(token, 0) + 1
    if _TOKEN_TRIES[token] > 10:
        return {"ok": False, "msg": "Too many tries. Ask the server owner to send you a new link."}
    req = await run(join_for_token_sync, token)
    if req is None:
        return {"ok": False, "msg": "This link has expired or was already used. Ask the server owner for a new one."}
    keys = ("platform", "tz", "langs", "screen", "depth", "ratio", "cores", "mem", "touch", "canvas", "gpu")
    fp_h = _h("|".join(str(fp.get(k, ""))[:300] for k in keys))
    cookie_h, ip_h = _h(cookie_id or ""), _h(ip or "")
    device, tz = describe_ua(ua or ""), str(fp.get("tz", ""))[:64]
    matches = await run(db.device_matches, req.guild_id, req.user_id, cookie_h, fp_h, ip_h)
    await run(lambda: db.add_device_check(
        guild_id=req.guild_id, user_id=req.user_id, username=req.username, join_id=req.id,
        cookie_hash=cookie_h, fp_hash=fp_h, ip_hash=ip_h, device=device, tz=tz,
        screen=str(fp.get("screen", ""))[:32], ip_address=(ip or "")[:64],
        user_agent=(ua or "")[:500], device_model=describe_device_model(ua or ""),
        result="duplicate_blocked" if any(m["rank"] >= 2 for m in matches) else "checked"))
    strong = [m for m in matches if m["rank"] >= 2]
    keep = [f for f in (req.flags or "").split(", ")
            if f and not f.startswith(("Same device as", "Same browser as", "Same network as"))]
    keep += [f"{m['kind'].capitalize()} as {m['username'] or m['user_id']}" for m in matches]
    await run(db.set_join_flags, req.id, ", ".join(keep))
    guild = bot.get_guild(req.guild_id)
    if strong:
        log.warning("Duplicate device: %s matches %s", req.username, [m["username"] for m in strong])
        if guild is not None:
            e = discord.Embed(title="\u26a0\ufe0f Possible duplicate account", color=0xB42318,
                              description=(f"**{req.username}** opened the verification link on a device "
                                           f"already used by **{strong[0]['username'] or strong[0]['user_id']}**. "
                                           "Their code was not shown."))
            e.set_footer(text="Review in the bot panel \u2192 Security")
            await notify(guild, e)
        return {"ok": False, "msg": "This device is already linked to another account in this server. "
                                    "Please contact the server owner."}
    code = new_code()
    await run(db.set_setting, f"code:{req.id}", _hash_code(code))
    if guild is not None:
        done = discord.Embed(
            title="Member passed the device check", color=0x1F9D4D,
            description=(f"**{req.username}** (`{req.user_id}`) finished the device check in **{guild.name}** "
                         "and received their code. Approve them in the bot panel -> Security."))
        await dm_owners(done)
    return {"ok": True, "code": code, "server": guild.name if guild else ""}


# ------------------------- tap to verify: /register and /weblogin -------------------------
def new_register_token_sync(reg_id: int) -> str:
    """A one-time 'Tap to verify' link token for a prompt registration (valid 24 hours)."""
    import time
    old = db.get_setting(f"rtok_for:{reg_id}", "")
    if old:
        db.set_setting(f"rtok:{old}", "")
    tok = secrets.token_urlsafe(24)
    db.set_setting(f"rtok:{tok}", f"{reg_id}|{int(time.time())}")
    db.set_setting(f"rtok_for:{reg_id}", tok)
    return tok


def reg_for_token_sync(token: str):
    import time
    if not token or len(token) > 64:
        return None
    rid, _, ts = db.get_setting(f"rtok:{token}", "").partition("|")
    if not rid.isdigit() or (ts.isdigit() and time.time() - int(ts) > 86400):
        return None
    reg = db.get_registration_by_id(int(rid))
    return reg if reg is not None and reg.status == "pending" else None


async def check_register_device(token: str, cookie_id: str, fp: dict, ip: str, ua: str) -> dict:
    """Prompt access: one device check, then approved right away (no code, no waiting)."""
    key = "r:" + token
    _TOKEN_TRIES[key] = _TOKEN_TRIES.get(key, 0) + 1
    if _TOKEN_TRIES[key] > 10:
        return {"ok": False, "msg": "Too many tries. Tap Get prompt access in Discord again for a new link."}
    reg = await run(reg_for_token_sync, token)
    if reg is None:
        return {"ok": False, "msg": "This link has expired or was already used. Tap Get prompt access in Discord again."}
    keys = ("platform", "tz", "langs", "screen", "depth", "ratio", "cores", "mem", "touch", "canvas", "gpu")
    fp_h = _h("|".join(str(fp.get(k, ""))[:300] for k in keys))
    cookie_h, ip_h = _h(cookie_id or ""), _h(ip or "")
    device, tz = describe_ua(ua or ""), str(fp.get("tz", ""))[:64]
    matches = await run(db.device_matches, reg.guild_id, reg.user_id, cookie_h, fp_h, ip_h)
    await run(lambda: db.add_device_check(
        guild_id=reg.guild_id, user_id=reg.user_id, username=reg.username, join_id=-reg.id,
        cookie_hash=cookie_h, fp_hash=fp_h, ip_hash=ip_h, device=device, tz=tz,
        screen=str(fp.get("screen", ""))[:32], ip_address=(ip or "")[:64],
        user_agent=(ua or "")[:500], device_model=describe_device_model(ua or ""),
        result="duplicate_blocked" if any(m["rank"] >= 2 for m in matches) else "checked"))
    strong = [m for m in matches if m["rank"] >= 2]
    guild = bot.get_guild(reg.guild_id)
    base = (reg.username or "").split("#")[0].split(" ID")[0] or str(reg.user_id)
    if strong:
        other = strong[0]["username"] or strong[0]["user_id"]
        log.warning("Prompt register blocked, duplicate device: %s matches %s", reg.username, other)
        if guild is not None:
            e = discord.Embed(title="\u26a0\ufe0f Prompt access blocked", color=0xB42318,
                              description=(f"**{reg.username}** tried to get prompt access on a device "
                                           f"already used by **{other}**. They were not approved."))
            e.set_footer(text="You can still approve them by hand in the bot panel \u2192 Prompts")
            await notify(guild, e)
        return {"ok": False, "msg": "This device is already linked to another account in this server. "
                                    "Please contact the server owner."}
    await run(db.set_registration_status, reg.id, "approved")
    await run(db.set_setting, f"rtok:{token}", "")
    await run(db.set_setting, f"rtok_for:{reg.id}", "")
    await set_member_number_nick(reg.guild_id, reg.user_id, base, reg.number)
    if guild is not None:
        e = discord.Embed(title="Prompt access approved", color=0x2E7D32,
                          description=f"**{base} ID{reg.number:04d}** verified their device and can now get prompts.")
        await notify(guild, e)
    return {"ok": True, "name": f"{base} ID{reg.number:04d}"}


def new_web_login_token_sync(user_id: int, username: str) -> str:
    """A one-time 'Open tutorials' login link for /weblogin (valid 15 minutes)."""
    import time
    tok = secrets.token_urlsafe(32)
    db.set_setting(f"wl:{_hash_code(tok)[:40]}", f"{int(time.time())}|{user_id}|{username}"[:480])
    return tok


def consume_web_login_token_sync(token: str):
    """Return (discord_user_id, discord_name) once for a valid login link, else None."""
    import time
    if not token or len(token) > 80:
        return None
    key = f"wl:{_hash_code(token)[:40]}"
    val = db.get_setting(key, "")
    if not val:
        return None
    db.set_setting(key, "")
    ts, _, rest = val.partition("|")
    uid, _, name = rest.partition("|")
    if not ts.isdigit() or time.time() - int(ts) > 900 or not uid.isdigit():
        return None
    return int(uid), name


async def send_code(guild: discord.Guild, member, join_id: int) -> bool:
    """DM a verification link (device check first). Falls back to a plain code without PUBLIC_URL."""
    if not PUBLIC_URL:
        return await _send_code_dm_only(guild, member, join_id)
    tok = await run(_new_token_sync, join_id)
    e = discord.Embed(
        title=f"Verify your access to {guild.name}",
        description=("To keep the server safe, please verify your device first.\n\n"
                     "**1.** Tap **Verify now** below.\n"
                     "**2.** Your 6-character code will appear on the page.\n"
                     "**3.** Tap **Send code to owner** on that page. Done!\n\n"
                     "This link works only for you. Don't share it."),
        color=0x2747C7,
    )
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Verify now", url=f"{PUBLIC_URL}/v/{tok}"))
    try:
        await member.send(embed=e, view=view)
        await run(db.set_setting, f"dm:{join_id}", "ok")
        return True
    except (discord.Forbidden, discord.HTTPException):
        await run(db.set_setting, f"dm:{join_id}", "fail")
        log.info("Could not DM verification link to %s (DMs closed)", member)
        return False


# ------------------------- verified phone (Discord setting) -------------------------
def phone_required(guild: discord.Guild) -> bool:
    return guild.verification_level == discord.VerificationLevel.highest


async def set_phone_required(guild: discord.Guild, on: bool) -> str:
    level = discord.VerificationLevel.highest if on else discord.VerificationLevel.medium
    try:
        await guild.edit(verification_level=level, reason="Set from the bot panel")
    except discord.Forbidden:
        return "The bot needs the Manage Server permission to change this."
    except discord.HTTPException as e:
        return f"Discord error: {e.status}. Try again."
    return ("Verified phone is now required. Accounts without a phone number can't chat in the server."
            if on else "Verified phone is no longer required.")


async def _send_code_dm_only(guild: discord.Guild, member, join_id: int) -> bool:
    code = new_code()
    await run(db.set_setting, f"code:{join_id}", _hash_code(code))
    e = discord.Embed(
        title=f"Verification code for {guild.name}",
        description=(f"Your code is **`{code}`**\n\n"
                     "Send this code to the server owner. They will enter it to let you in.\n"
                     "Don't share it with anyone else."),
        color=0x2747C7,
    )
    try:
        await member.send(embed=e)
        await run(db.set_setting, f"dm:{join_id}", "ok")
        return True
    except (discord.Forbidden, discord.HTTPException):
        await run(db.set_setting, f"dm:{join_id}", "fail")
        log.info("Could not DM code to %s (DMs closed)", member)
        return False


async def resend_code(join_id: int) -> str:
    req = await run(db.get_join, join_id)
    if req is None or req.status != "pending":
        return "That member is no longer waiting."
    guild = bot.get_guild(req.guild_id)
    member = guild.get_member(req.user_id) if guild else None
    if member is None:
        return "That member is not in the server anymore."
    ok = await send_code(guild, member, join_id)
    return (f"New code sent to {req.username} by DM." if ok else
            f"{req.username} has DMs closed. Ask them to allow DMs from server members, then resend.")


_TRIES: dict[str, int] = {"n": 0}


async def verify_code(raw: str) -> str:
    code = "".join(ch for ch in (raw or "").upper() if ch.isalnum())
    if len(code) != 6:
        return "Codes are 6 characters, like K7MQ2X."
    _TRIES["n"] += 1
    for j in await run(db.list_joins, None, True, 500):
        saved = await run(db.get_setting, f"code:{j.id}", "")
        if saved and _code_matches(saved, code):
            _TRIES["n"] = 0
            return await decide(j.id, "approve")
    if _TRIES["n"] >= MAX_TRIES:
        await asyncio.sleep(2)        # slow down repeated wrong guesses
    return "No one waiting has that code. Check it and try again."


# ------------------------- turning the gate on/off -------------------------
async def enable_gate(guild: discord.Guild) -> str:
    """Create the role, hide every channel from it, switch the gate on. Returns a short report."""
    role = await ensure_role(guild)
    ok = failed = 0
    for ch in guild.channels:
        if await hide_channel(ch, role):
            ok += 1
        else:
            failed += 1
        await asyncio.sleep(0.25)
    await run(db.set_setting, _key("gate", guild.id), "1")
    msg = f"Join gate is ON for {guild.name}. Hidden {ok} channel(s) from new members."
    if failed:
        msg += f" Could not change {failed} channel(s): give the bot Manage Channels there."
    log.info(msg)
    return msg


async def disable_gate(guild_id: int):
    await run(db.set_setting, _key("gate", guild_id), "0")


# ------------------------- member nickname -------------------------
async def set_member_number_nick(guild_id: int, user_id: int, base_name: str, number: int) -> str:
    """Rename the member to 'Name ID 01'. Returns a short status for the panel."""
    guild = bot.get_guild(guild_id)
    if guild is None:
        return ""
    member = guild.get_member(user_id)
    if member is None:
        try:
            member = await guild.fetch_member(user_id)
        except (discord.NotFound, discord.HTTPException):
            return ""
    clean = (base_name or member.name).split(" ID")[0].strip()
    nick = f"{clean} ID{number:04d}"[:32]
    try:
        await member.edit(nick=nick, reason="Registered member number")
        return f" Renamed to {nick}."
    except discord.Forbidden:
        return " (Could not rename: give the bot Manage Nicknames and put its role above theirs.)"
    except discord.HTTPException:
        return ""


# ------------------------- warning message -------------------------
MOD_NAME = os.getenv("MOD_NAME", "Syndicate Moderation")
MOD_AVATAR = os.getenv("MOD_AVATAR", "").strip()


def _ordinal(n: int) -> str:
    return f"{n}th" if 11 <= n % 100 <= 13 else f"{n}{ {1:'st',2:'nd',3:'rd'}.get(n % 10, 'th') }"


def _warn_fields(reason: str, total: int, when):
    tz = ZoneInfo(os.getenv("DISPLAY_TZ", "Asia/Manila"))
    local = when.astimezone(tz)
    return {
        "reason": reason,
        "date": local.strftime("%A, %B ") + f"{local.day}, {local.year}",
        "time": local.strftime("%I:%M %p").lstrip("0") + f" ({os.getenv('DISPLAY_TZ', 'Asia/Manila')})",
        "total": total,
    }


def _warn_embed(guild_name: str, member_name: str, f: dict) -> discord.Embed:
    e = discord.Embed(
        title=f"\u26a0\ufe0f Warning from {guild_name}",
        description="You have received a warning from the server moderators.",
        color=0xC98A00, timestamp=discord.utils.utcnow(),
    )
    e.add_field(name="Member", value=member_name, inline=False)
    e.add_field(name="Reason", value=f["reason"], inline=False)
    e.add_field(name="Date", value=f["date"], inline=True)
    e.add_field(name="Time", value=f["time"], inline=True)
    e.add_field(name="Total warnings", value=str(f["total"]), inline=True)
    e.set_footer(text=f"{MOD_NAME} \u2022 Please follow the server rules to avoid further action.")
    return e


async def send_warning(guild_id: int, user_id: int, member_name: str, reason: str, total: int, when) -> dict:
    """DM the member AND post to the mod-log webhook/channel under the moderation name. Returns what worked."""
    guild = bot.get_guild(guild_id)
    f = _warn_fields(reason, total, when)
    result = {"dm": False, "log": False}
    if guild is None:
        return result

    # 1) real DM to the member
    member = guild.get_member(user_id)
    if member is None:
        try:
            member = await guild.fetch_member(user_id)
        except (discord.NotFound, discord.HTTPException):
            member = None
    if member is not None:
        try:
            await member.send(embed=_warn_embed(guild.name, member_name, f))
            result["dm"] = True
        except (discord.Forbidden, discord.HTTPException):
            pass

    # 2) mod-log: webhook (named + avatar) if we can, else a normal message
    cid = await run(log_channel_sync, guild_id)
    channel = guild.get_channel(cid) if cid else None
    if channel is not None:
        embed = _warn_embed(guild.name, member_name, f)
        mention = member.mention if member is not None else f"<@{user_id}>"
        try:
            hook = await _mod_webhook(channel)
            if hook is not None:
                await hook.send(content=f"{mention}", embed=embed, username=MOD_NAME,
                                avatar_url=MOD_AVATAR or None,
                                allowed_mentions=discord.AllowedMentions(users=True))
            else:
                await channel.send(content=mention, embed=embed,
                                   allowed_mentions=discord.AllowedMentions(users=True))
            result["log"] = True
        except (discord.Forbidden, discord.HTTPException) as e:
            log.warning("Warning mod-log failed in %s: %s", guild_id, e)
    return result


async def _mod_webhook(channel):
    """Find or create a reusable webhook named after the moderation identity."""
    try:
        hooks = await channel.webhooks()
        for h in hooks:
            if h.name == MOD_NAME and h.token:
                return h
        return await channel.create_webhook(name=MOD_NAME, reason="Moderation messages")
    except (discord.Forbidden, discord.HTTPException):
        return None


# ------------------------- approval message -------------------------
async def send_welcome(guild: discord.Guild, member: discord.Member) -> bool:
    """Tell the member they are in. Fails quietly if their DMs are closed."""
    e = discord.Embed(
        title="\u2705 You're approved",
        description=(f"Welcome to **{guild.name}**.\n\n"
                     "Your verification code was confirmed and your access has been approved. "
                     "All channels are now open to you.\n\n"
                     "Please take a moment to read the server rules before you start. "
                     "We're glad to have you here."),
        color=0x12805A, timestamp=discord.utils.utcnow(),
    )
    if guild.icon:
        e.set_thumbnail(url=guild.icon.url)
    e.set_footer(text=f"{guild.name} \u2022 Member verification")
    try:
        await member.send(embed=e)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


# ------------------------- deny reason -------------------------
NO_PERMISSION = ("The bot is missing permission. Give its role Manage Roles, Kick Members and "
                 "Ban Members, and drag it above the \u201cPending approval\u201d role.")
REASON_PART = 3800        # Discord fits about 4000 characters in one message box; longer reasons go in more messages


def deny_reason_key(join_id: int) -> str:
    """Settings key where the first deny reasons were kept (up to 400 characters). New ones go in db.DenyReason."""
    return f"deny_reason:{join_id}"


def _chunks(text: str, size: int) -> list:
    """Split text into pieces of at most `size` characters, at a line break or space where possible."""
    out = []
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        if cut < size // 2:
            cut = text.rfind(" ", 0, size)
        if cut < size // 2:
            cut = size
        out.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        out.append(text)
    return out


def _reason_embeds(head: str, reason: str, title: str = "") -> list:
    """One embed per message: the first has the head and the start of the reason, the rest carry on with it."""
    parts = _chunks(reason, REASON_PART) if reason else [""]
    embeds = []
    for i, part in enumerate(parts):
        text = (head + (f"\n\n**Reason:** {part}" if part else "")) if i == 0 else part
        e = discord.Embed(description=text, color=0xB42318)
        if i == 0 and title:
            e.title = title
        embeds.append(e)
    return embeds


async def send_denied(guild: discord.Guild, member: discord.Member, reason: str, banned: bool = False) -> bool:
    """Tell the member they weren't approved and why, before they're removed. Fails quietly if their DMs are closed."""
    if banned:
        head = f"Your request to join **{guild.name}** was not approved, and you've been banned from the server."
    else:
        head = f"Your request to join **{guild.name}** was not approved, so you've been removed from the server."
    embeds = _reason_embeds(head, reason, "\u26d4 Banned" if banned else "\U0001f6ab Not approved")
    if guild.icon:
        embeds[0].set_thumbnail(url=guild.icon.url)
    embeds[-1].set_footer(text=f"{guild.name} \u2022 Member verification")
    embeds[-1].timestamp = discord.utils.utcnow()
    sent = False
    try:
        for e in embeds:
            await member.send(embed=e)
            sent = True
    except (discord.Forbidden, discord.HTTPException):
        pass
    return sent


def _can_kick(guild: discord.Guild, member: discord.Member) -> bool:
    me = guild.me
    return bool(me and me.guild_permissions.kick_members and me.top_role > member.top_role)


# ------------------------- report channels (Deny reasons / Ban reasons / Recent joins pages) -------------------------
REPORT_KINDS = ("deny", "ban", "join")
_JOIN_REPORT_LOCK = asyncio.Lock()
JOIN_LOOK = {
    "pending": ("\u23f3 Waiting for approval", 0xA35C00),
    "approved": ("\u2705 Approved", 0x12805A),
    "allowed": ("\u2705 Joined (gate off)", 0x12805A),
    "denied": ("\U0001f6ab Denied", 0xB42318),
    "banned": ("\u26d4 Banned", 0xB42318),
    "left": ("\U0001f6aa Left before a decision", 0x5E6878),
}


def report_key(kind: str, guild_id: int) -> str:
    """Settings key for the channel a report goes to: kind is deny, ban or join."""
    return f"rep_ch:{kind}:{guild_id}"


async def _report_channel(guild: discord.Guild, kind: str):
    raw = await run(db.get_setting, report_key(kind, guild.id), "")
    return guild.get_channel(int(raw)) if raw.isdigit() else None


def _aware(t):
    return t.replace(tzinfo=dt.timezone.utc) if t else None


async def post_decision_report(guild: discord.Guild, kind: str, req, reason: str, sent: bool) -> None:
    """Deny / Ban report: one post per decision in the chosen channel, with the full reason."""
    try:
        ch = await _report_channel(guild, kind)
        if ch is None:
            return
        name = req.username or str(req.user_id)
        icon, verb, foot = ("\u26d4", "banned", "Ban report") if kind == "ban" else ("\U0001f6ab", "denied", "Deny report")
        head = (f"{icon} **{name}** was {verb}.\nMember: <@{req.user_id}> (`{req.user_id}`)\n"
                f"Told them by DM: {'Yes' if sent else 'No'}")
        if not reason:
            head += "\nReason: none given"
        embeds = _reason_embeds(head, reason)
        if req.avatar_url:
            embeds[0].set_thumbnail(url=req.avatar_url)
        embeds[-1].set_footer(text=foot)
        embeds[-1].timestamp = discord.utils.utcnow()
        for e in embeds:
            await ch.send(embed=e, allowed_mentions=discord.AllowedMentions.none())
    except Exception as e:  # noqa: BLE001 - a report must never break the decision itself
        log.warning("%s report failed in %s: %s", kind, guild.id, e)


async def sync_join_report(join_id: int) -> None:
    """Join report: one post per person who joins, edited as their status changes."""
    try:
        async with _JOIN_REPORT_LOCK:
            req = await run(db.get_join, join_id)
            guild = bot.get_guild(req.guild_id) if req else None
            ch = await _report_channel(guild, "join") if guild else None
            if ch is None:
                return
            label, color = JOIN_LOOK.get(req.status, (req.status.capitalize(), 0x5E6878))
            name = req.username or str(req.user_id)
            e = discord.Embed(description=f"<@{req.user_id}> (`{req.user_id}`)", color=color)
            e.set_author(name=f"{name} joined", icon_url=req.avatar_url or None)
            e.add_field(name="Status", value=label, inline=True)
            e.add_field(name="Joined", value=discord.utils.format_dt(_aware(req.joined_at), "f")
                        if req.joined_at else "?", inline=True)
            e.add_field(name="Account created", value=discord.utils.format_dt(_aware(req.account_created), "R")
                        if req.account_created else "?", inline=True)
            if req.flags:
                e.add_field(name="Flags", value=req.flags[:1024], inline=False)
            if req.status in ("denied", "banned"):
                text = ((await run(db.deny_reasons, [join_id])).get(join_id) or {}).get("text", "")
                if text:
                    e.add_field(name="Reason", inline=False,
                                value=text if len(text) <= 1000 else text[:990].rstrip() + "\u2026")
            if req.decided_at and req.status != "pending":
                e.add_field(name="Decided", value=discord.utils.format_dt(_aware(req.decided_at), "f"), inline=True)
            e.set_footer(text="Join report")
            ch_id, _, msg_id = (await run(db.get_setting, f"jrep:{join_id}", "")).partition(":")
            if ch_id == str(ch.id) and msg_id.isdigit():      # same channel: update their post
                try:
                    await ch.get_partial_message(int(msg_id)).edit(embed=e)
                    return
                except discord.NotFound:
                    pass                                         # post was deleted: post it again
            m = await ch.send(embed=e, allowed_mentions=discord.AllowedMentions.none())
            await run(db.set_setting, f"jrep:{join_id}", f"{ch.id}:{m.id}")
    except Exception as e:  # noqa: BLE001
        log.warning("Join report failed for #%s: %s", join_id, e)


# ------------------------- decisions -------------------------
async def decide(join_id: int, action: str, reason: str = "", dm: bool = False) -> str:
    """action: approve | deny | ban. For deny: an optional reason, and dm=True sends it to them first.
    Returns a message for the panel."""
    req = await run(db.get_join, join_id)
    if req is None:
        return "That request no longer exists."
    if req.status != "pending":
        return f"Already handled ({req.status})."
    guild = bot.get_guild(req.guild_id)
    if guild is None:
        return "The bot is not connected to that server right now."
    member = guild.get_member(req.user_id)
    if member is None:
        try:
            member = await guild.fetch_member(req.user_id)
        except discord.NotFound:
            member = None
        except discord.HTTPException:
            return "Discord did not answer. Try again in a moment."
    name = req.username or str(req.user_id)
    await run(_clear_code_sync, join_id)
    discord_ban_succeeded = False

    try:
        if action == "approve":
            if member is None:
                await run(db.set_join_status, join_id, "left")
                await sync_join_report(join_id)
                return f"{name} already left the server."
            role = await find_role(guild)
            if role and role in member.roles:
                await member.remove_roles(role, reason="Join gate: approved in panel")
            back = await restore_roles(member)
            await send_welcome(guild, member)
            await run(db.set_join_status, join_id, "approved")
            await notify(guild, discord.Embed(description=f"\u2705 **{name}** was approved.", color=0x12805A))
            await sync_join_report(join_id)
            extra = f" Gave back: {', '.join(back)}." if back else ""
            return f"\u2705 {name} approved. They can see the server now.{extra}"

        if action == "deny":
            reason = (reason or "").strip()
            sent = False
            if member is not None:
                if not _can_kick(guild, member):      # check first, so they never get a DM and then stay
                    return NO_PERMISSION
                if dm:
                    sent = await send_denied(guild, member, reason)
                audit = "Join gate: denied in panel" + (": " + " ".join(reason.split()) if reason else "")
                await member.kick(reason=audit[:500])
            await run(db.set_setting, _held_key(guild.id, req.user_id), "")
            await run(db.set_join_status, join_id, "denied")
            if reason or sent:
                await run(db.save_deny_reason, join_id, reason, sent)
            for e in _reason_embeds(f"\U0001f6ab **{name}** was denied and removed.", reason):
                await notify(guild, e)
            await post_decision_report(guild, "deny", req, reason, sent)
            await sync_join_report(join_id)
            told = ""
            if dm and member is not None:
                told = (" They got the reason by DM." if sent and reason else " They got a DM." if sent
                        else " Their DMs are closed, so they didn't get the message.")
            return f"\U0001f6ab {name} denied and removed from the server.{told}"

        if action == "ban":
            reason = (reason or "").strip()
            sent = False
            if member is not None and dm:
                me = guild.me                     # check first, so they never get a DM and then stay
                if not (me and me.guild_permissions.ban_members and me.top_role > member.top_role):
                    return NO_PERMISSION
                sent = await send_denied(guild, member, reason, banned=True)   # before: banned people can't get DMs
            audit = "Join gate: banned in panel" + (": " + " ".join(reason.split()) if reason else "")
            await guild.ban(discord.Object(id=req.user_id), reason=audit[:500], delete_message_seconds=0)
            discord_ban_succeeded = True
            # Persist the decision immediately after Discord confirms the ban. Later
            # report/notification failures must not leave the request looking pending.
            await run(db.set_join_status, join_id, "banned")
            if reason or sent:
                await run(db.save_deny_reason, join_id, reason, sent)
            await run(db.set_setting, _held_key(guild.id, req.user_id), "")
            for e in _reason_embeds(f"\u26d4 **{name}** was banned.", reason):
                await notify(guild, e)
            await post_decision_report(guild, "ban", req, reason, sent)
            await sync_join_report(join_id)
            told = ""
            if dm and member is not None:
                told = (" They got the reason by DM." if sent and reason else " They got a DM." if sent
                        else " Their DMs are closed, so they didn't get the message.")
            return f"\u26d4 {name} banned.{told}"
    except discord.Forbidden:
        return NO_PERMISSION
    except discord.HTTPException as e:
        log.warning("Discord decision HTTP error join_id=%s action=%s status=%s", join_id, action, e.status)
        return f"Discord error: {e.status}. Try again."
    except Exception:
        log.exception("Unhandled join-gate decision failure join_id=%s action=%s ban_succeeded=%s", join_id, action, discord_ban_succeeded)
        if discord_ban_succeeded:
            return "Discord ban succeeded, but a follow-up dashboard/logging step failed. Check Render logs; the member is banned."
        return "Internal error while processing this action. Check Render logs; no ban success was confirmed."
    return "Unknown action."


# ------------------------- Discord events -------------------------
@bot.event
async def on_member_join(member: discord.Member):
    guild = member.guild
    if guild.id not in await run(db.allowed_guild_ids):
        return

    # TAG BAN: only exact Discord Server Tag matches configured by the server owner.
    if not member.bot and await run(db.get_setting, f"tag_ban_on:{guild.id}", "0") == "1":
        raw_tags = await run(db.get_setting, f"tag_ban_tags:{guild.id}", "")
        blocked = {x.strip().lstrip("#").casefold() for x in raw_tags.replace(",", "\n").splitlines() if x.strip()}
        primary = getattr(member, "primary_guild", None)
        member_tag = str(getattr(primary, "tag", "") or "").strip()
        if member_tag and member_tag.casefold() in blocked:
            template = await run(db.get_setting, f"tag_ban_dm:{guild.id}", "Your account was automatically banned from {server} because your Discord Server Tag ({tag}) is not allowed.")
            message = template.replace("{user}", str(member)).replace("{tag}", member_tag).replace("{server}", guild.name)
            try:
                await member.send(message[:1900])
            except (discord.Forbidden, discord.HTTPException):
                log.info("TAG BAN: Could not DM %s (DMs closed or unavailable)", member)
            action = await run(db.get_setting, f"tag_ban_action:{guild.id}", "kick")
            action = action if action in ("kick", "ban") else "kick"
            try:
                if action == "ban":
                    await member.ban(reason=f"TAG BAN: blocked Discord Server Tag '{member_tag}'")
                    status = "banned"
                    action_label = "banned"
                else:
                    await member.kick(reason=f"TAG BAN: blocked Discord Server Tag '{member_tag}'")
                    status = "kicked"
                    action_label = "kicked"
            except (discord.Forbidden, discord.HTTPException) as exc:
                log.warning("TAG BAN %s failed for %s in %s: %s; continuing normal join security", action, member, guild.name, exc)
            else:
                join_id = await run(db.add_join, guild.id, member.id, str(member),
                                    member.display_avatar.url if member.display_avatar else "",
                                    _naive_utc(member.created_at), f"Auto-{action_label}: blocked Server Tag {member_tag}", status)
                log.warning("TAG BAN: %s %s from %s for Server Tag %s", action_label, member, guild.name, member_tag)
                await sync_join_report(join_id)
                embed = discord.Embed(title=f"TAG BAN — Member automatically {action_label}", color=0xB42318)
                embed.add_field(name="Member", value=f"{member} ({member.id})", inline=False)
                embed.add_field(name="Matched tag", value=f"{member_tag}", inline=True)
                embed.add_field(name="Action", value=action_label.title(), inline=True)
                embed.add_field(name="Server", value=guild.name, inline=True)
                await notify(guild, embed)
                return

    flags = risk_flags(member)
    created = _naive_utc(member.created_at)
    avatar = member.display_avatar.url if member.display_avatar else ""
    gate = await run(gate_on_sync, guild.id)

    if not gate or member.bot:
        join_id = await run(db.add_join, guild.id, member.id, str(member), avatar, created,
                            ", ".join(flags), "allowed")
        log.info("Join logged (gate %s): %s in %s", "off" if not gate else "bot", member, guild.name)
        await sync_join_report(join_id)
        return

    if await run(db.was_approved_before, guild.id, member.id):
        flags.append("Approved before")
    role = None
    try:
        role = await ensure_role(guild)
        await member.add_roles(role, reason="Join gate: waiting for approval")
    except (discord.Forbidden, discord.HTTPException) as e:
        flags.append("Could not lock (check bot permissions)")
        log.warning("Could not give Pending role to %s in %s: %s", member, guild.id, e)
    if role is not None:
        await strip_roles(member, role)

    join_id = await run(db.add_join, guild.id, member.id, str(member), avatar, created,
                        ", ".join(flags), "pending")
    log.info("Join gate: %s is waiting for approval in %s (#%s)", member, guild.name, join_id)
    dm_ok = await send_code(guild, member, join_id)

    e = discord.Embed(title="\U0001f6c2 New member waiting for approval", color=0xA35C00)
    e.add_field(name="Member", value=f"{member.mention}\n`{member}`", inline=True)
    e.add_field(name="Account created", value=discord.utils.format_dt(member.created_at, "R"), inline=True)
    e.add_field(name="Flags", value=", ".join(flags) if flags else "None", inline=False)
    e.add_field(name="Code", inline=False,
                value="Sent by DM. Ask them for it and enter it in the panel." if dm_ok else
                "Their DMs are closed. Use Resend code in the panel after they open DMs.")
    e.set_thumbnail(url=avatar or None)
    e.set_footer(text="Verify the code or decide in the bot panel \u2192 Security")
    await notify(guild, e)
    await dm_owners(e)
    await sync_join_report(join_id)

    if role is not None:              # other bots often add roles a few seconds later
        await asyncio.sleep(4)
        fresh = guild.get_member(member.id)
        if fresh is not None and role in fresh.roles:
            await strip_roles(fresh, role)


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    """If a pending member gets any new role, hold it until they are approved."""
    added = [r for r in after.roles if r not in before.roles]
    if not added:
        return
    guild = after.guild
    pending = await find_role(guild)
    if pending is None or pending not in after.roles:
        return
    if not await run(gate_on_sync, guild.id):
        return
    await strip_roles(after, pending, only=[r for r in added if r.id != pending.id])


@bot.event
async def on_member_remove(member: discord.Member):
    for join_id in await run(db.mark_join_left, member.guild.id, member.id) or []:
        await sync_join_report(join_id)


@bot.event
async def on_guild_channel_create(channel):
    """Keep new channels hidden from pending members too."""
    guild = channel.guild
    if not await run(gate_on_sync, guild.id):
        return
    role = await find_role(guild)
    if role:
        await hide_channel(channel, role)
