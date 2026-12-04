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
CODE_TTL = 600  # manual code lifetime
GATE_CODE_TTL = 3600  # gateway-issued code lifetime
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


def gateway_guild(community_gid: int) -> int:
    return _get_id("vrf_gateway", community_gid)


def community_for_gateway(gateway_gid: int) -> int:
    return _get_id("vrf_gatecom", gateway_gid)


# ------------------------- codes (per member, short-lived) -------------------------
def _pend_key(gid: int, uid: int) -> str:
    return f"vrf_pend:{gid}:{uid}"


def _new_code() -> str:
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))


def _store_code(gid: int, uid: int, code: str, ttl: int = CODE_TTL) -> None:
    db.set_setting(_pend_key(gid, uid), f"{code}|{int(time.time()) + ttl}")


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
        description=("Tap **Verify** to receive your one-time code by DM.\n"
                    "Then tap **Redeem** and enter the code to receive the configured Hustler role.\n\n"
                    "Keep DMs open so the code can be delivered."),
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
        typed = str(self.code.value).strip().upper()
        redeemed_gid = interaction.guild_id or 0
        community_gid = await run(community_for_gateway, redeemed_gid) or redeemed_gid
        if redeemed_gid != community_gid:
            await interaction.followup.send("Redeem this verification code in the configured Community server.", ephemeral=True)
            return
        ok = await run(_check_code, community_gid, interaction.user.id, typed)
        if not ok:
            await interaction.followup.send("That code is incorrect or expired. Tap **Verify** to request a new code.", ephemeral=True)
            await _send_verification_log(interaction, "FAILED", "Invalid, expired, or account-mismatched gateway code.")
            return
        ok_grant, detail = await grant_and_clear(community_gid, interaction.user.id)
        if ok_grant:
            await interaction.followup.send("Verification complete. Your configured role has been granted!", ephemeral=True)
            await _send_verification_log(interaction, "SUCCESS", f"Matched code: `{typed}` · One-time code redeemed - {detail}.", code=typed)
        else:
            await run(_store_code, community_gid, interaction.user.id, typed, GATE_CODE_TTL)
            await interaction.followup.send("Code is valid, but role grant failed. Admin must fix the role/bot permissions; your code is preserved for retry.", ephemeral=True)
            await _send_verification_log(interaction, "FAILED", f"Role grant failed - {detail}.")


async def _send_verification_log(interaction: discord.Interaction, status: str, details: str, code: str = "") -> None:
    """Persist every verification event for dashboard, then optionally send channel log."""
    guild = interaction.guild
    if guild is None:
        return
    user = interaction.user
    avatar = str(getattr(getattr(user, "display_avatar", None), "url", "") or "")
    try:
        await run(db.record_verification_audit, guild.id, user.id, str(user),
                  getattr(user, "display_name", user.name), avatar, status, code, details)
    except Exception:
        log.exception("Could not persist verification audit for dashboard")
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
    color = {"SUCCESS": 0x1F9D4D, "PENDING": 0xE0A800}.get(status, 0xD64545)
    embed = discord.Embed(title="Verification " + status, color=color, timestamp=discord.utils.utcnow())
    embed.add_field(name="Discord Username", value=f"{user} ({getattr(user, 'display_name', user.name)})", inline=False)
    embed.add_field(name="Discord ID", value=str(user.id), inline=True)
    embed.add_field(name="Profile", value=f"<@{user.id}>", inline=True)
    embed.add_field(name="Server", value=f"{guild.name} ({guild.id})", inline=False)
    embed.add_field(name="Result / Code", value=details[:1000] + (f"\\nCode: `{code}`" if code else ""), inline=False)
    embed.set_author(name=BRAND)
    if avatar:
        embed.set_thumbnail(url=avatar)
    try:
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except (discord.Forbidden, discord.HTTPException):
        log.exception("Could not send verifier audit event to channel %s", cid)

async def send_dashboard_approval_log(gid: int, uid: int, status: str, details: str = "") -> None:
    """Audit an admin dashboard approval with the member's Discord identity and avatar."""
    guild = bot.get_guild(gid)
    if guild is None:
        return
    cid = await run(_get_id, "vrf_log_channel", gid)
    if not cid:
        return
    channel = bot.get_channel(cid)
    if channel is None:
        try:
            channel = await bot.fetch_channel(cid)
        except (discord.Forbidden, discord.HTTPException, discord.NotFound):
            return
    member = guild.get_member(uid)
    if member is None:
        try:
            member = await guild.fetch_member(uid)
        except (discord.NotFound, discord.HTTPException):
            member = None
    username = str(member) if member else f"Discord user {uid}"
    display = getattr(member, "display_name", username) if member else username
    avatar = getattr(getattr(member, "display_avatar", None), "url", None) if member else None
    try:
        await run(db.record_verification_audit, gid, uid, username, display, str(avatar or ""), status, "", details)
    except Exception:
        log.exception("Could not persist dashboard approval audit")
    embed = discord.Embed(title="Verification " + status, color=0x1F9D4D if status == "APPROVED" else 0xD64545,
                          timestamp=discord.utils.utcnow())
    embed.add_field(name="Discord Username", value=f"{username} ({display})", inline=False)
    embed.add_field(name="Discord ID", value=str(uid), inline=True)
    embed.add_field(name="Profile", value=f"<@{uid}>", inline=True)
    embed.add_field(name="Server", value=f"{guild.name} ({gid})", inline=False)
    embed.add_field(name="Admin action / details", value=(details or "Dashboard approval")[:1000], inline=False)
    if avatar:
        embed.set_thumbnail(url=avatar)
    await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())


async def _notify_owner_pending(guild, member, code: str) -> None:
    """DM the owner(s) that a member redeemed and is waiting for approval."""
    if guild is None:
        return
    e = discord.Embed(
        title="Verification waiting for approval",
        description=(f"**{member}** (`{member.id}`) redeemed code **{code}** in **{guild.name}**.\n\n"
                     "Approve them on your dashboard (Verification page)."),
        color=0xE0A800)
    e.set_author(name=BRAND)
    for oid in OWNER_IDS:
        try:
            owner = bot.get_user(oid) or await bot.fetch_user(oid)
            await owner.send(embed=e)
        except (discord.Forbidden, discord.HTTPException, discord.NotFound):
            pass


async def grant_and_clear(gid: int, uid: int) -> tuple:
    """Grant the role in the Community, then remove the member from Gateway."""
    community_gid = gid
    guild = bot.get_guild(community_gid)
    if guild is None:
        return False, "I'm not in that server (or it's unavailable)."
    rid = await run(role_id, gid)
    role = guild.get_role(rid) if rid else None
    member = guild.get_member(uid)
    if member is None:
        try:
            member = await guild.fetch_member(uid)
        except (discord.NotFound, discord.HTTPException):
            member = None
    detail = []
    if role is None:
        detail.append("role not set on the dashboard")
    elif member is None:
        detail.append("member isn't in the server")
    else:
        try:
            await member.add_roles(role, reason="Verified via David_5522 Verifier")
            detail.append(f"granted @{role.name}")
        except discord.Forbidden:
            detail.append("couldn't grant the role (check Manage Roles and role order)")
        except discord.HTTPException:
            detail.append("role grant error")
    # On successful role grant, remove the member from the configured gateway.
    if any("granted" in d for d in detail):
        gwid = await run(gateway_guild, community_gid)
        gateway = bot.get_guild(gwid) if gwid else None
        if gateway:
            gm = gateway.get_member(uid)
            if gm is None:
                try:
                    gm = await gateway.fetch_member(uid)
                except (discord.NotFound, discord.HTTPException):
                    gm = None
            if gm:
                try:
                    await gm.kick(reason="Verified in Community server")
                    detail.append("removed from Gateway")
                except discord.Forbidden:
                    detail.append("couldn't remove from Gateway (bot needs Kick Members)")
                except discord.HTTPException:
                    detail.append("Gateway removal failed")
    # let the member know
    if member is not None and any("granted" in d for d in detail):
        try:
            e = discord.Embed(title="You're verified!", color=0x1F9D4D,
                              description="You now have access. Welcome!")
            e.set_author(name=BRAND)
            await member.send(embed=e)
        except (discord.Forbidden, discord.HTTPException):
            pass
    ok = any("granted" in d for d in detail)
    return ok, "; ".join(detail) or "nothing to do"


# ------------------------- dispatch (called from prompt_commands.on_interaction for "vrf:" ids) -------------------------
async def _already_verified(interaction: discord.Interaction) -> bool:
    """True if the member already holds the verified role here (so they can't re-verify)."""
    rid = await run(role_id, interaction.guild_id or 0)
    if not rid:
        return False
    roles = getattr(interaction.user, "roles", [])
    return any(getattr(r, "id", 0) == rid for r in roles)


async def on_component(interaction: discord.Interaction, cid: str):
    try:
        if cid in ("vrf:start", "vrf:redeem") and await _already_verified(interaction):
            await interaction.response.send_message(
                "You already have the configured member role and are verified.", ephemeral=True)
            return
        if cid == "vrf:start":
            gid = interaction.guild_id or 0
            code = await run(create_admin_code, gid, interaction.user.id)
            try:
                embed = discord.Embed(
                    title="Your one-time verification code",
                    description=f"Code: **{code}**\n\nReturn to this server and tap **Redeem**. Enter this code to receive the configured Hustler role. It expires in 10 minutes.",
                    color=BLURPLE)
                embed.set_author(name=BRAND)
                await interaction.user.send(embed=embed)
                await interaction.response.send_message(
                    "I've sent your verification code by DM. Check your messages, then tap **Redeem** here.", ephemeral=True)
            except discord.Forbidden:
                await run(_store_code, gid, interaction.user.id, "", 0)
                await interaction.response.send_message(
                    "I couldn't DM you. Enable DMs from server members, then tap **Verify** again.", ephemeral=True)
        elif cid == "vrf:redeem":
            await interaction.response.send_modal(_CodeModal())
        else:
            return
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
