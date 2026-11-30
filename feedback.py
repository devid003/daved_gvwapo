"""$yndicate feedback - a button members tap to send feedback / concerns.

Flow:
  1. Member taps **Send feedback** on the panel -> a popup opens.
  2. They type their feedback (and optionally an email) and submit.
  3. It is saved to the dashboard (/feedback) AND emailed to the owner.

Config (dashboard /feedback, or /feedbacksetup): the channel the panel goes in.
Every message shows the name "$yndicate".
"""
import asyncio
import logging

import discord
from discord import app_commands

import db
import mailer
from discord_bot import bot, OWNER_IDS

log = logging.getLogger("feedback")
run = asyncio.to_thread

BRAND = "$yndicate"
COLOR = 0x2747C7


def _set(name: str, gid: int, val) -> None:
    db.set_setting(f"{name}:{gid}", str(val))


def _get_id(name: str, gid: int) -> int:
    v = db.get_setting(f"{name}:{gid}", "")
    return int(v) if v.isdigit() else 0


def panel_ch(gid: int) -> int:
    return _get_id("fbk_channel", gid)


# ------------------------- the panel -------------------------
def panel_message():
    e = discord.Embed(
        title="Send feedback or a concern",
        description=("Tap **Send feedback** and tell us what's on your mind - a suggestion, a "
                     "problem, or anything you want the team to know.\n\n"
                     "It goes straight to the owner. Add your email if you'd like a reply."),
        color=COLOR)
    e.set_author(name=BRAND)
    v = discord.ui.View(timeout=None)
    v.add_item(discord.ui.Button(label="Send feedback", style=discord.ButtonStyle.primary,
                                 emoji="\U0001F4EC", custom_id="fbk:open"))
    return e, v


class _FeedbackModal(discord.ui.Modal):
    def __init__(self):
        super().__init__(title="Send feedback", timeout=None)
        self.message = discord.ui.TextInput(
            label="Your feedback or concern",
            style=discord.TextStyle.paragraph,
            placeholder="Tell us what's working, what's not, or what you'd like to see.",
            min_length=3, max_length=2000, required=True)
        self.contact = discord.ui.TextInput(
            label="Your email (optional, for a reply)",
            style=discord.TextStyle.short,
            placeholder="you@example.com", required=False, max_length=254)
        self.add_item(self.message)
        self.add_item(self.contact)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        user = interaction.user
        gid = interaction.guild_id or 0
        text = str(self.message.value).strip()
        contact = str(self.contact.value).strip()
        try:
            fid = await run(db.add_feedback, "discord", f"{user} ({user.id})", text,
                            str(user.id), gid, "", contact, False)
        except Exception:
            log.exception("could not save discord feedback")
            fid = 0
        subject = f"[Feedback] Discord from {user}"
        guild_name = interaction.guild.name if interaction.guild else str(gid)
        body = (f"New feedback from Discord\n\n"
                f"From: {user} (ID {user.id})\n"
                f"Server: {guild_name}\n"
                f"Reply-to: {contact or '(none given)'}\n\n"
                f"{text}")
        ok, err = await mailer.send_feedback_email(subject, body)
        if ok and fid:
            await run(db.mark_feedback_emailed, fid, True)
        elif not ok:
            log.warning("feedback email not sent: %s", err)
        await _notify_owners(interaction, user, text, contact)
        note = "Thanks! Your feedback was sent to the team."
        if not ok and not mailer.configured():
            note = "Thanks! Your feedback was saved for the team."
        await interaction.followup.send(note, ephemeral=True)


async def _notify_owners(interaction, user, text: str, contact: str) -> None:
    """DM the owner(s) the feedback right away, as a backup to email."""
    guild_name = interaction.guild.name if interaction.guild else ""
    e = discord.Embed(title="New feedback", color=COLOR,
                      description=text[:3800])
    e.set_author(name=BRAND)
    e.add_field(name="From", value=f"{user} (`{user.id}`)", inline=False)
    if guild_name:
        e.add_field(name="Server", value=guild_name, inline=True)
    if contact:
        e.add_field(name="Reply-to", value=contact[:200], inline=True)
    e.timestamp = discord.utils.utcnow()
    for oid in OWNER_IDS:
        try:
            owner = bot.get_user(oid) or await bot.fetch_user(oid)
            await owner.send(embed=e)
        except (discord.Forbidden, discord.HTTPException, discord.NotFound):
            pass


# ------------------------- dispatch (from prompt_commands.on_interaction for "fbk:" ids) -------------------------
async def on_component(interaction: discord.Interaction, cid: str):
    try:
        if cid == "fbk:open":
            await interaction.response.send_modal(_FeedbackModal())
    except Exception:
        log.exception("feedback component %s failed", cid)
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


@bot.tree.command(name="feedbacksetup", description="Set the channel for the feedback panel (owner/admin)")
@app_commands.guild_only()
@app_commands.describe(channel="Where the Send feedback panel is posted")
async def feedbacksetup_cmd(interaction: discord.Interaction, channel: discord.TextChannel):
    if not _is_staff(interaction.user):
        await interaction.response.send_message("Only the owner or an admin can use this.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    await run(_set, "fbk_channel", interaction.guild_id, channel.id)
    await interaction.followup.send(
        f"Saved. Panel channel: {channel.mention}. Run **/feedbackpanel** to post the panel.",
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="feedbackpanel", description="Post the feedback panel (owner/admin)")
@app_commands.guild_only()
async def feedbackpanel_cmd(interaction: discord.Interaction):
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
