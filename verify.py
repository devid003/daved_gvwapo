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
GATE_CODE_TTL = 3600  # a code auto-DMed on joining the gateway lasts 60 min (time to hop servers + redeem)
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


def _store_code(gid: int, uid: int, code: str, ttl: int = CODE_TTL) -> None:
    db.set_setting(_pend_key(gid, uid), f"{code}|{int(time.time()) + ttl}")


def gateway_guild(community_gid: int) -> int:
    """The gateway server set for this community (0 if none)."""
    return _get_id("vrf_gateway", community_gid)


def community_for_gateway(gateway_gid: int) -> int:
    """The community server a gateway feeds into (0 if this guild isn't a gateway)."""
    return _get_id("vrf_gatecom", gateway_gid)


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
        typed = str(self.code.value).strip().upper()
        # When they redeem inside the gateway/verifier server, the code and the pending both belong to
        # its destination community (where the role is granted). Redeeming in the community uses it directly.
        redeemed_in = interaction.guild_id or 0
        target = await run(community_for_gateway, redeemed_in) or redeemed_in
        ok = await run(_check_code, target, interaction.user.id, typed)
        if not ok:
            await interaction.followup.send(
                "That code is wrong or expired. Get a fresh one by rejoining the verifier (or tap **Verify**).",
                ephemeral=True)
            await _send_verification_log(interaction, "FAILED", "Invalid, expired, or account-mismatched code.")
            return
        # Code is valid - the code itself is the approval, so grant access right away. No second step.
        ok_grant, detail = await grant_and_clear(target, interaction.user.id)
        if ok_grant:
            await interaction.followup.send(
                "Verified! You now have access in the community. Welcome!", ephemeral=True)
            await _send_verification_log(interaction, "SUCCESS", f"Code {typed} redeemed - {detail}.")
        else:
            await interaction.followup.send(
                "Your code is valid, but I couldn't finish giving you the role automatically. "
                "Make sure you've already joined the community server with the invite I DMed you, then tap "
                f"Redeem again. If it still fails, message the admin. (Details: {detail})", ephemeral=True)
            await _send_verification_log(interaction, "FAILED", f"Code {typed} redeemed but grant failed - {detail}.")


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
    color = {"SUCCESS": 0x1F9D4D, "PENDING": 0xE0A800}.get(status, 0xD64545)
    embed = discord.Embed(title="Verification " + status, color=color,
        description="**Member:** {} (`{}`)\\n**Server:** {} (`{}`)\\n**Result:** {}\\n**Details:** {}".format(interaction.user.mention, interaction.user.id, guild.name, guild.id, status, details[:900]))
    embed.set_author(name=BRAND)
    embed.timestamp = discord.utils.utcnow()
    try:
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except (discord.Forbidden, discord.HTTPException):
        log.exception("Could not send verifier audit event to channel %s", cid)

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


async def grant_and_clear(community_gid: int, uid: int) -> tuple:
    """Approve a pending member: grant the role in the community and kick them from the gateway. (ok, detail)."""
    community = bot.get_guild(community_gid)
    if community is None:
        return False, "I'm not in the community server (or it's unavailable)."
    rid = await run(role_id, community_gid)
    role = community.get_role(rid) if rid else None
    member = community.get_member(uid)
    if member is None:
        try:
            member = await community.fetch_member(uid)
        except (discord.NotFound, discord.HTTPException):
            member = None
    detail = []
    if role is None:
        detail.append("role not set on the dashboard")
    elif member is None:
        detail.append("member isn't in the community server")
    else:
        try:
            await member.add_roles(role, reason="Approved via David_5522 Verifier")
            detail.append(f"granted @{role.name}")
        except discord.Forbidden:
            detail.append("couldn't grant the role (check Manage Roles and role order)")
        except discord.HTTPException:
            detail.append("role grant error")
    # remove them from the gateway server
    gid = await run(gateway_guild, community_gid)
    gateway = bot.get_guild(gid) if gid else None
    if gateway is not None:
        gm = gateway.get_member(uid)
        if gm is None:
            try:
                gm = await gateway.fetch_member(uid)
            except (discord.NotFound, discord.HTTPException):
                gm = None
        if gm is not None:
            try:
                await gm.kick(reason="Approved - moved to the community")
                detail.append("removed from gateway")
            except discord.Forbidden:
                detail.append("couldn't kick from gateway (need Kick Members)")
            except discord.HTTPException:
                detail.append("gateway kick error")
    # let the member know
    if member is not None:
        try:
            e = discord.Embed(title="You're approved!", color=0x1F9D4D,
                              description="You've been approved and now have access in the community. Welcome!")
            e.set_author(name=BRAND)
            await member.send(embed=e)
        except (discord.Forbidden, discord.HTTPException):
            pass
    ok = any("granted" in d for d in detail)
    return ok, "; ".join(detail) or "nothing to do"


async def _on_gateway_join(member) -> None:
    """When someone joins a configured GATEWAY server, DM them a code to redeem in the community."""
    try:
        community_gid = await run(community_for_gateway, member.guild.id)
        if not community_gid:
            return
        code = _new_code()
        await run(_store_code, community_gid, member.id, code, GATE_CODE_TTL)
        invite = await run(db.get_setting, f"vrf_invite:{community_gid}", "")
        body = [f"Welcome! Here's your one-time access code:\n\n**{code}**\n"]
        if invite:
            body.append(f"Join the community here: {invite}\n")
        body.append("In the community server, tap **Redeem** and enter this code. It expires in 60 minutes.")
        e = discord.Embed(title="Your access code", description="\n".join(body), color=BLURPLE)
        e.set_author(name=BRAND)
        try:
            await member.send(embed=e)
        except (discord.Forbidden, discord.HTTPException):
            log.warning("gateway join: couldn't DM %s (DMs closed)", member.id)
    except Exception:
        log.exception("gateway join handler failed")


def _install(name: str, fn) -> None:
    existing = getattr(bot, name, None)
    if existing is None:
        setattr(bot, name, fn)
        return

    async def chained(*args, **kwargs):
        try:
            await existing(*args, **kwargs)
        except Exception:
            log.exception("%s (prior handler) failed", name)
        try:
            await fn(*args, **kwargs)
        except Exception:
            log.exception("%s (verify handler) failed", name)
    setattr(bot, name, chained)


_install("on_member_join", _on_gateway_join)


# ------------------------- dispatch (called from prompt_commands.on_interaction for "vrf:" ids) -------------------------
async def _already_verified(interaction: discord.Interaction) -> bool:
    """Check the configured member role in the destination community, including gateway interactions."""
    redeemed_in = interaction.guild_id or 0
    community = await run(community_for_gateway, redeemed_in) or redeemed_in
    rid = await run(role_id, community)
    if not rid:
        return False

    # If the interaction is in the destination server, Discord supplies the member's live roles.
    if community == redeemed_in:
        roles = getattr(interaction.user, "roles", [])
        return any(getattr(r, "id", 0) == rid for r in roles)

    # Gateway flow: check the member in the actual community server, fetching if not cached.
    guild = bot.get_guild(community)
    if guild is None:
        return False
    member = guild.get_member(interaction.user.id)
    if member is None:
        try:
            member = await guild.fetch_member(interaction.user.id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return False
    return any(getattr(r, "id", 0) == rid for r in member.roles)


async def on_component(interaction: discord.Interaction, cid: str):
    try:
        if cid in ("vrf:start", "vrf:redeem") and await _already_verified(interaction):
            await interaction.response.send_message(
                "You cannot reverify because you already have the member role. You're already verified!",
                ephemeral=True)
            return
        if cid == "vrf:start":
            await interaction.response.defer(ephemeral=True, thinking=True)
            code = _new_code()
            # Key the code to the destination community so Redeem finds it, whether tapped in the gateway or community.
            target = await run(community_for_gateway, interaction.guild_id or 0) or (interaction.guild_id or 0)
            await run(_store_code, target, interaction.user.id, code)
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
