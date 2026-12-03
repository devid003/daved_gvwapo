"""
David_5522 Verifier - a Dyno-style verification bot.

Flow:
  1. Member taps **Verify** on the panel -> the bot DMs them a one-time code.
  2. Member taps **Redeem**, enters the code -> the bot gives them the configured role.

Config (dashboard /verify, or /verifysetup): the channel the panel goes in, and the role to grant.
All of the verifier's messages show the name "David_5522 Verifier".
"""
import asyncio
import logging
import secrets
import time

import discord
from discord import app_commands

import db
from discord_bot import bot, OWNER_IDS

log = logging.getLogger("verify")
run = asyncio.to_thread

BRAND = "David_5522 Verifier"
BLURPLE = 0x2747C7
CODE_TTL = 600  # a DM'd code stays valid for 10 minutes
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no confusing 0/O/1/I/L


# ------------------------- config (per guild, stored in settings) -------------------------
def _set(name: str, gid: int, val) -> None:
    db.set_setting(f"{name}:{gid}", str(val))


def _get_id(name: str, gid: int) -> int:
    v = db.get_setting(f"{name}:{gid}", "")
    return int(v) if v.isdigit() else 0


def panel_ch(gid: int) -> int:
    return _get_id("vrf_channel", gid)


def role_id(gid: int) -> int:
    return _get_id("vrf_role", gid)


# ------------------------- codes (per member, short-lived) -------------------------
def _pend_key(gid: int, uid: int) -> str:
    return f"vrf_pend:{gid}:{uid}"


def _new_code() -> str:
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))


def _store_code(gid: int, uid: int, code: str) -> None:
    db.set_setting(_pend_key(gid, uid), f"{code}|{int(time.time()) + CODE_TTL}")


def create_admin_code(gid: int, uid: int) -> str:
    """Create a one-time code bound to this exact Discord user and server."""
    code = _new_code()
    _store_code(gid, uid, code)
    return code


def _check_code(gid: int, uid: int, typed: str) -> bool:
    """True if the typed code matches the DM'd one and has not expired. Consumes it either way on success."""
    raw = db.get_setting(_pend_key(gid, uid), "")
    if "|" not in raw:
        return False
    stored, _, exp = raw.partition("|")
    if not exp.isdigit() or time.time() > int(exp):
        db.set_setting(_pend_key(gid, uid), "")
        return False
    ok = secrets.compare_digest(stored.upper(), (typed or "").strip().upper())
    if ok:
        db.set_setting(_pend_key(gid, uid), "")
    return ok


# ------------------------- the panel -------------------------
def panel_message():
    e = discord.Embed(
        title="Verify to get access",
        description=("Tap **Verify** and I'll DM you a one-time code.\n"
                     "Then tap **Redeem**, enter the code, and you'll get your member role.\n\n"
                     "Open your DMs so you can receive the code."),
        color=BLURPLE)
    e.set_author(name=BRAND)
    v = discord.ui.View(timeout=None)
    v.add_item(discord.ui.Button(label="Verify", style=discord.ButtonStyle.success, custom_id="vrf:start"))
    v.add_item(discord.ui.Button(label="Redeem", style=discord.ButtonStyle.primary, custom_id="vrf:redeem"))
    return e, v


class _CodeModal(discord.ui.Modal):
    def __init__(self):
        super().__init__(title="Enter your verification code", timeout=None)
        self.code = discord.ui.TextInput(
            label="Verification code", placeholder="The 6-character code I DMed you",
            min_length=4, max_length=12, required=True)
        self.add_item(self.code)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        ok = await run(_check_code, interaction.guild_id, interaction.user.id, str(self.code.value))
        if not ok:
            await interaction.followup.send(
                "That code is wrong or expired. Tap **Verify** to get a fresh one.", ephemeral=True)
            await _send_verification_log(interaction, "FAILED", "Invalid, expired, or account-mismatched code.")
            return
        result = await _grant_role(interaction)
        await interaction.followup.send(result, ephemeral=True)
        rid = await run(role_id, interaction.guild_id)
        role = interaction.guild.get_role(rid) if (rid and interaction.guild) else None
        got_role = result.startswith("Verified! You now have")
        details = "Role: " + (role.name if role else "Not configured") + " | " + result
        await _send_verification_log(interaction, "SUCCESS" if got_role else "FAILED", details)
        await _notify_owner(interaction.guild, interaction.user, got_role)


async def _grant_role(interaction: discord.Interaction) -> str:
    guild = interaction.guild
    rid = await run(role_id, guild.id)
    role = guild.get_role(rid) if rid else None
    if role is None:
        return "You're verified! (The admin hasn't set the role yet - tell them to pick it on the dashboard.)"
    try:
        await interaction.user.add_roles(role, reason="Verified via David_5522 Verifier")
        return f"Verified! You now have the **{role.name}** role. Welcome!"
    except discord.Forbidden:
        return ("You entered the right code, but I couldn't give you the role. My role has to be ABOVE "
                f"**{role.name}** and I need Manage Roles. Please tell the admin.")
    except discord.HTTPException:
        return "You're verified, but something went wrong giving the role. Try again or tell the admin."


async def _send_verification_log(interaction: discord.Interaction, status: str, details: str) -> None:
    """Send a redemption audit event to the dashboard-configured channel."""
    guild = interaction.guild
    if guild is None:
        return
    cid = await run(_get_id, "vrf_log_channel", guild.id)
    if not cid:
        return
    channel = bot.get_channel(cid)
    if channel is None:
        try:
            channel = await bot.fetch_channel(cid)
        except (discord.Forbidden, discord.HTTPException, discord.NotFound):
            log.warning("Verifier log channel %s is unavailable", cid)
            return
    color = 0x1F9D4D if status == "SUCCESS" else 0xD64545
    embed = discord.Embed(title="Verification " + status, color=color,
        description="**Member:** {} (`{}`)\\n**Server:** {} (`{}`)\\n**Result:** {}\\n**Details:** {}".format(interaction.user.mention, interaction.user.id, guild.name, guild.id, status, details[:900]))
    embed.set_author(name=BRAND)
    embed.timestamp = discord.utils.utcnow()
    try:
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except (discord.Forbidden, discord.HTTPException):
        log.exception("Could not send verifier audit event to channel %s", cid)

async def _notify_owner(guild, member, got_role: bool) -> None:
    """DM the owner(s) that a member just redeemed their verification code."""
    if guild is None:
        return
    e = discord.Embed(
        title="Verification redeemed",
        description=(f"**{member}** (`{member.id}`) redeemed their verification code in **{guild.name}**.\n\n"
                     + ("They now have the member role." if got_role
                        else "Heads up: I could NOT give them the role - check my Manage Roles permission "
                             "and that my role sits above it.")),
        color=0x1F9D4D if got_role else 0xE0A800)
    e.set_author(name=BRAND)
    for oid in OWNER_IDS:
        try:
            owner = bot.get_user(oid) or await bot.fetch_user(oid)
            await owner.send(embed=e)
        except (discord.Forbidden, discord.HTTPException, discord.NotFound):
            pass


# ------------------------- dispatch (called from prompt_commands.on_interaction for "vrf:" ids) -------------------------
async def _already_verified(interaction: discord.Interaction) -> bool:
    """True if the member already has the configured verification role."""
    rid = await run(role_id, interaction.guild_id or 0)
    if not rid:
        return False
    roles = getattr(interaction.user, "roles", [])
    return any(getattr(r, "id", 0) == rid for r in roles)


async def on_component(interaction: discord.Interaction, cid: str):
    try:
        if cid in ("vrf:start", "vrf:redeem") and await _already_verified(interaction):
            await interaction.response.send_message(
                "You cannot generate a code because you already have the role now - you're verified.",
                ephemeral=True)
            return
        if cid == "vrf:start":
            await interaction.response.defer(ephemeral=True, thinking=True)
            code = _new_code()
            await run(_store_code, interaction.guild_id, interaction.user.id, code)
            e = discord.Embed(
                title="Your verification code",
                description=(f"**{code}**\n\nGo back to the server, tap **Redeem**, and enter this code.\n"
                             "It expires in 10 minutes. Don't share it."),
                color=BLURPLE)
            e.set_author(name=BRAND)
            try:
                await interaction.user.send(embed=e)
                await interaction.followup.send("I DMed you a code. Tap **Redeem** and enter it.", ephemeral=True)
            except discord.Forbidden:
                await interaction.followup.send(
                    "I couldn't DM you. Open your DMs (Privacy Settings -> Allow direct messages from "
                    "server members), then tap **Verify** again.", ephemeral=True)
        elif cid == "vrf:redeem":
            await interaction.response.send_modal(_CodeModal())
    except Exception:
        log.exception("verify component %s failed", cid)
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


@bot.tree.command(name="verifysetup", description="Set up the verification bot (owner/admin)")
@app_commands.guild_only()
@app_commands.describe(channel="Where the Verify panel is posted", role="Role to grant once verified")
async def verifysetup_cmd(interaction: discord.Interaction, channel: discord.TextChannel, role: discord.Role):
    if not _is_staff(interaction.user):
        await interaction.response.send_message("Only the owner or an admin can use this.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    gid = interaction.guild_id
    await run(_set, "vrf_channel", gid, channel.id)
    await run(_set, "vrf_role", gid, role.id)
    await interaction.followup.send(
        f"✅ Saved. Panel channel: {channel.mention}, role: {role.mention}. "
        "Run **/verifypanel** to post the panel.",
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="verifypanel", description="Post the verification panel (owner/admin)")
@app_commands.guild_only()
async def verifypanel_cmd(interaction: discord.Interaction):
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
            "❌ I can't post there. Check View Channel, Send Messages and Embed Links.", ephemeral=True)
        return
    await interaction.followup.send(f"✅ Panel posted in {ch.mention}.", ephemeral=True)
