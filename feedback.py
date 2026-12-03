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
            label="Your Gmail address (required)",
            style=discord.TextStyle.short,
            placeholder="you@gmail.com", required=True, max_length=254)
        self.add_item(self.message)
        self.add_item(self.contact)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        user = interaction.user
        gid = interaction.guild_id or 0
        text = str(self.message.value).strip()
        contact = str(self.contact.value).strip()
        if not contact.lower().endswith("@gmail.com") or "@" not in contact or "." not in contact.rsplit("@", 1)[-1]:
            await interaction.followup.send("Please enter a valid Gmail address ending in @gmail.com.", ephemeral=True)
            return
        try:
            fid = await run(db.add_feedback, "discord", f"{user} ({user.id})", text,
                            str(user.id), gid, "", contact, False)
        except Exception:
            log.exception("could not save discord feedback")
            fid = 0
        # Optional owner-selected Logcat channel configured on dashboard /feedback.
        try:
            raw_log_ch = await run(db.get_setting, f"fbk_log_channel:{gid}", "") if gid else ""
            if raw_log_ch.isdigit():
                channel = interaction.client.get_channel(int(raw_log_ch))
                if channel is None:
                    channel = await interaction.client.fetch_channel(int(raw_log_ch))
                embed = discord.Embed(title="New Feedback", color=COLOR, timestamp=discord.utils.utcnow())
                embed.add_field(name="Member", value=f"{user} (ID: {user.id})", inline=False)
                embed.add_field(name="Server", value=f"{guild_name if 'guild_name' in locals() else (interaction.guild.name if interaction.guild else gid)}", inline=False)
                embed.add_field(name="Contact", value=contact, inline=False)
                embed.add_field(name="Feedback", value=text[:4000], inline=False)
                embed.set_footer(text=f"Feedback record #{fid or 'not saved'} · $yndicate Logcat")
                await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            log.exception("could not post feedback to configured Logcat channel")
        subject = f"[Feedback] Discord from {user}"
        guild_name = interaction.guild.name if interaction.guild else str(gid)
        body = (f"New feedback from Discord\n\n"
                f"Discord name: {user} (ID {user.id})\n"
                f"Server: {guild_name}\n"
                f"Reply-to: {contact or '(none given)'}\n\n"
                f"{text}")
        ok, err = await mailer.send_feedback_email(subject, body)
        if ok and fid:
            await run(db.mark_feedback_emailed, fid, True)
        elif not ok:
            log.warning("feedback email not sent: %s", err)
        # Delivery is email only - no Discord DM copy. The dashboard keeps a silent backup.
        note = "Thanks! Your feedback was sent to the team."
        await interaction.followup.send(note, ephemeral=True)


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
