"""$yndicate Device Reset - members request a one-device-lock reset, and redeem a code to do it themselves.

Flow:
  1. Member taps **Request device reset** on the panel -> a request appears on the
     dashboard (/device-resets).
  2. The admin either taps **Reset now** (direct) or **Send reset code** (DMs a code).
  3. If they got a code, the member taps **Redeem reset code**, enters it, and their
     website device lock is cleared instantly so they can log in on a new device.

Config (dashboard /device-resets, or /devresetsetup): the channel the panel goes in.
All of its messages show the name "$yndicate Device Reset".
"""
import asyncio
import logging
import secrets
import time

import discord
from discord import app_commands

import db
from discord_bot import bot, OWNER_IDS

log = logging.getLogger("devreset")
run = asyncio.to_thread

BRAND = "$yndicate Device Reset"
COLOR = 0x2747C7
CODE_TTL = 900  # a DM'd reset code stays valid for 15 minutes
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no confusing 0/O/1/I/L


# ------------------------- config -------------------------
def _set(name: str, gid: int, val) -> None:
    db.set_setting(f"{name}:{gid}", str(val))


def _get_id(name: str, gid: int) -> int:
    v = db.get_setting(f"{name}:{gid}", "")
    return int(v) if v.isdigit() else 0


def panel_ch(gid: int) -> int:
    return _get_id("dvr_channel", gid)


# ------------------------- codes (bound to one Discord user, short-lived) -------------------------
def _pend_key(gid: int, uid: int) -> str:
    return f"dvr_pend:{gid}:{uid}"


def _new_code() -> str:
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))


def _store_code(gid: int, uid: int, code: str, admin_unlimited: bool = False) -> None:
    db.set_setting(_pend_key(gid, uid), f"{code}|{int(time.time()) + CODE_TTL}|{1 if admin_unlimited else 0}")


def create_reset_code_sync(gid: int, uid: int) -> str:
    """Member-flow reset code; subject to member cooldown when redeemed."""
    code = _new_code()
    _store_code(gid, uid, code, admin_unlimited=False)
    return code


def create_admin_reset_code_sync(gid: int, uid: int) -> str:
    """Owner dashboard-issued one-time code that authorizes a cooldown-free reset."""
    code = _new_code()
    _store_code(gid, uid, code, admin_unlimited=True)
    return code


def _check_code(gid: int, uid: int, typed: str) -> tuple[bool, bool]:
    """Validate and consume a one-time code; return (valid, admin_unlimited)."""
    raw = db.get_setting(_pend_key(gid, uid), "")
    parts = raw.split("|")
    if len(parts) < 2:
        return False, False
    stored, exp = parts[0], parts[1]
    admin_unlimited = len(parts) >= 3 and parts[2] == "1"
    if not exp.isdigit() or time.time() > int(exp):
        db.set_setting(_pend_key(gid, uid), "")
        return False, False
    ok = secrets.compare_digest(stored.upper(), (typed or "").strip().upper())
    if ok:
        db.set_setting(_pend_key(gid, uid), "")
    return ok, admin_unlimited


def _cooldown_message(seconds: int) -> str:
    total_minutes = max(0, (int(seconds) + 59) // 60)
    hours, minutes = divmod(total_minutes, 60)
    return f"Reset blocked. You can reset this device again in {hours}h {minutes}m. The reset interval is 17 hours."


def _reset_device_admin_sync(uid: int, name: str = "") -> tuple:
    """Owner-issued admin code: clear lock and cooldown, log the override."""
    username = db.resolve_web_user_for_discord(uid, name)
    if not username:
        return False, "no_account"
    db.admin_device_reset(username)
    db.mark_device_requests_done(uid)
    db.add_device_log("discord", "", "", "device_reset",
        f"STATUS: DONE | ADMIN CODE USED | Cooldown bypassed for {username} (Discord {name or uid}, ID {uid})",
        "device-reset", "Admin-issued unlimited code", "")
    return True, username


def _reset_device_sync(uid: int, name: str = "", reason: str = "") -> tuple:
    """Clear the one-device lock and persist a completed reset audit entry."""
    username = db.resolve_web_user_for_discord(uid, name)
    if not username:
        return False, "no_account"
    remaining = db.device_reset_cooldown_seconds(username, 17)
    if remaining:
        return False, f"cooldown:{remaining}"
    request = next((r for r in db.list_device_reset_requests(150) if r.discord_id == uid and r.status != "done"), None)
    clean_reason = " ".join(((request.reason if request else "") or reason or "Member did not provide a request reason").split())[:500]
    db.device_reset(username)
    db.mark_device_requests_done(uid)
    db.add_device_log(
        "discord", "", "", "device_reset",
        f"STATUS: DONE | CODE: USED | Device reset completed for {username} "
        f"(Discord {name or uid}, ID {uid}) | NEXT RESET: 17 HOURS | REASON: {clean_reason}",
        "device-reset", "Discord redeem", ""
    )
    return True, username


# ------------------------- the panel -------------------------
def panel_message():
    e = discord.Embed(
        title="Reset your device",
        description=("Locked out because you switched phone or browser? Tap **Request device reset** "
                     "and the admin will reset your access or DM you a code.\n\n"
                     "Already have a reset code? Tap **Redeem reset code** and enter it.\n\n"
                     "Open your DMs so you can receive a code."),
        color=COLOR)
    e.set_author(name=BRAND)
    v = discord.ui.View(timeout=None)
    v.add_item(discord.ui.Button(label="Request device reset", style=discord.ButtonStyle.primary,
                                 emoji="\U0001F501", custom_id="dvr:request"))
    v.add_item(discord.ui.Button(label="Redeem reset code", style=discord.ButtonStyle.success,
                                 custom_id="dvr:redeem"))
    return e, v


class _CodeModal(discord.ui.Modal):
    def __init__(self):
        super().__init__(title="Redeem device-reset code", timeout=None)
        self.code = discord.ui.TextInput(
            label="Reset code", placeholder="The 6-character code the admin DMed you",
            min_length=4, max_length=16, required=True)
        self.add_item(self.code)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        username = await run(db.resolve_web_user_for_discord, interaction.user.id, str(interaction.user))
        if not username:
            await interaction.followup.send("No website account is linked to your Discord ID.", ephemeral=True)
            return
        ok, admin_unlimited = await run(_check_code, interaction.guild_id, interaction.user.id, str(self.code.value))
        if not ok:
            await interaction.followup.send(
                "That code is wrong or expired. Ask the admin to send you a new one.", ephemeral=True)
            return
        remaining = 0 if admin_unlimited else await run(db.device_reset_cooldown_seconds, username, 17)
        if remaining:
            await interaction.followup.send(_cooldown_message(remaining), ephemeral=True)
            return
        if admin_unlimited:
            done, info = await run(_reset_device_admin_sync, interaction.user.id, str(interaction.user))
        else:
            done, info = await run(_reset_device_sync, interaction.user.id, str(interaction.user), "")
        if done:
            await interaction.followup.send(
                "Done! Your device lock was reset. This request is marked DONE and your code is USED. "
                "You can reset again after 17 hours.", ephemeral=True)
            await _notify_owners(interaction.user, "redeemed a reset code - device cleared (code USED, request DONE)")
        elif info.startswith("cooldown:"):
            await interaction.followup.send(_cooldown_message(int(info.split(":", 1)[1])), ephemeral=True)
        elif info == "no_account":
            await interaction.followup.send(
                "Your code worked, but I couldn't find a website account linked to your Discord. "
                "Tell the admin so they can sort it out.", ephemeral=True)
        else:
            await interaction.followup.send(
                "Something went wrong resetting your device. Please tell the admin.", ephemeral=True)


class _RequestModal(discord.ui.Modal):
    def __init__(self):
        super().__init__(title="Request a device reset", timeout=None)
        self.reason = discord.ui.TextInput(
            label="Why do you need a device reset?",
            placeholder="Example: I changed my phone or reinstalled my browser.",
            style=discord.TextStyle.paragraph, min_length=5, max_length=500, required=True)
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        uid = interaction.user.id
        username = await run(db.resolve_web_user_for_discord, uid, str(interaction.user))
        if username:
            remaining = await run(db.device_reset_cooldown_seconds, username, 17)
            if remaining:
                await interaction.followup.send(_cooldown_message(remaining), ephemeral=True)
                return
        reason = " ".join(str(self.reason.value).split())[:500]
        await run(db.add_device_reset_request, interaction.guild_id or 0, uid,
                  str(interaction.user), username, reason)
        if not username:
            await interaction.followup.send(
                "Your reason was sent to the admin. No website account is linked to this Discord yet.", ephemeral=True)
        else:
            await interaction.followup.send(
                "Your device-reset request and reason were sent to the admin.", ephemeral=True)
        await _notify_owners(interaction.user, "requested a device reset")


async def _notify_owners(user, what: str) -> None:
    e = discord.Embed(title="Device reset", color=COLOR,
                      description=f"**{user}** (`{user.id}`) {what}.")
    e.set_author(name=BRAND)
    e.timestamp = discord.utils.utcnow()
    for oid in OWNER_IDS:
        try:
            owner = bot.get_user(oid) or await bot.fetch_user(oid)
            await owner.send(embed=e)
        except (discord.Forbidden, discord.HTTPException, discord.NotFound):
            pass


# ------------------------- dispatch (from prompt_commands.on_interaction for "dvr:" ids) -------------------------
async def _member_has_access(gid: int, uid: int) -> bool:
    """Only members who unlocked the website prompts (or an owner) may use the reset panel."""
    if uid in OWNER_IDS:
        return True
    return bool(await run(db.is_registered_approved, gid, uid))


async def on_component(interaction: discord.Interaction, cid: str):
    try:
        if cid in ("dvr:request", "dvr:redeem"):
            if not await _member_has_access(interaction.guild_id or 0, interaction.user.id):
                await interaction.response.send_message(
                    "This is only for members who have website prompt access. Unlock access first with your "
                    "access code (tap **Get prompt access** and redeem your code), then come back.", ephemeral=True)
                return
        if cid == "dvr:request":
            # The member's reason and confirmation are handled in _RequestModal.on_submit.
            await interaction.response.send_modal(_RequestModal())
        elif cid == "dvr:redeem":
            await interaction.response.send_modal(_CodeModal())
    except Exception:
        log.exception("devreset component %s failed", cid)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("Something went wrong. Please try again.", ephemeral=True)
        except Exception:
            pass


# ------------------------- owner / admin commands -------------------------
def _is_staff(user) -> bool:
    if user.id in OWNER_IDS:
        return True
    perms = getattr(user, "guild_permissions", None)
    return bool(perms and (perms.administrator or perms.manage_guild))


@bot.tree.command(name="devresetsetup", description="Set the channel for the device-reset panel (owner/admin)")
@app_commands.guild_only()
@app_commands.describe(channel="Where the device-reset panel is posted")
async def devresetsetup_cmd(interaction: discord.Interaction, channel: discord.TextChannel):
    if not _is_staff(interaction.user):
        await interaction.response.send_message("Only the owner or an admin can use this.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    await run(_set, "dvr_channel", interaction.guild_id, channel.id)
    await interaction.followup.send(
        f"Saved. Panel channel: {channel.mention}. Run **/devresetpanel** to post the panel.",
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="devresetpanel", description="Post the device-reset panel (owner/admin)")
@app_commands.guild_only()
async def devresetpanel_cmd(interaction: discord.Interaction):
    if not _is_staff(interaction.user):
        await interaction.response.send_message("Only the owner or an admin can use this.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    cid = panel_ch(interaction.guild_id)
    ch = interaction.guild.get_channel(cid) if cid else interaction.channel
    e, v = panel_message()
    try:
        await ch.send(embed=e, view=v)
    except (discord.Forbidden, discord.HTTPException):
        await interaction.followup.send(
            "I can't post there. Check View Channel, Send Messages and Embed Links.", ephemeral=True)
        return
    await interaction.followup.send(f"Panel posted in {ch.mention}.", ephemeral=True)
