"""Discord partnership request panel and email notification flow."""
import logging
import discord
from discord import app_commands
from discord_bot import bot, OWNER_IDS
import mailer

log = logging.getLogger("partnership")

def _staff(user):
    if user.id in OWNER_IDS:
        return True
    perms = getattr(user, "guild_permissions", None)
    return bool(perms and (perms.administrator or perms.manage_guild))

def panel():
    embed = discord.Embed(title="Partnership with David_5522",
        description=("Interested in partnering with **David_5522**?\n\n"
        "Press the button below and submit your partnership proposal. Your request will be sent privately by email for review. "
        "Please wait for a response; submitting a request does not guarantee approval."), color=0x2747C7)
    view = PartnershipPersistentView()
    return embed, view

class PartnershipPersistentView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(discord.ui.Button(label="Apply for Partnership", style=discord.ButtonStyle.primary, emoji="🤝", custom_id="partnership:open"))

    @discord.ui.button(label="Apply for Partnership", style=discord.ButtonStyle.primary, emoji="🤝", custom_id="partnership:open")
    async def apply_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(PartnershipModal())


class PartnershipModal(discord.ui.Modal):
    def __init__(self):
        super().__init__(title="Partnership Request", timeout=300)
        self.organization = discord.ui.TextInput(label="Name / Organization", max_length=120, required=True)
        self.contact = discord.ui.TextInput(label="Contact email", placeholder="you@example.com", max_length=254, required=True)
        self.proposal = discord.ui.TextInput(label="Partnership proposal", style=discord.TextStyle.paragraph,
            placeholder="Tell us what partnership you have in mind.", min_length=20, max_length=1800, required=True)
        self.add_item(self.organization); self.add_item(self.contact); self.add_item(self.proposal)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        org, contact, proposal = (str(x.value).strip() for x in (self.organization, self.contact, self.proposal))
        if "@" not in contact or "." not in contact.rsplit("@", 1)[-1] or len(contact) > 254:
            await interaction.followup.send("Please provide a valid contact email address.", ephemeral=True); return
        body = (f"New partnership application for David_5522\n\nDiscord user: {interaction.user} (ID: {interaction.user.id})\n"
                f"Server: {interaction.guild.name if interaction.guild else 'Direct Message'}\nOrganization: {org}\n"
                f"Contact email: {contact}\n\nProposal:\n{proposal}")
        ok, err = await mailer.send_feedback_email(f"[Partnership Request] {org}", body)
        if not ok:
            log.error("Partnership email failed: %s", err)
            await interaction.followup.send("We couldn't deliver your request right now. Please try again later.", ephemeral=True); return
        confirmation = "Your partnership request has been received and sent for review. Please wait for a response from David_5522. Thank you."
        try: await interaction.user.send(confirmation)
        except (discord.Forbidden, discord.HTTPException): pass
        await interaction.followup.send("Request submitted successfully. Please wait for a response.", ephemeral=True)

def register_persistent_view():
    bot.add_view(PartnershipPersistentView())

@bot.tree.command(name="partnershippanel", description="Post the David_5522 partnership application panel")
@app_commands.guild_only()
@app_commands.describe(channel="Text channel where the panel should be posted")
async def partnershippanel_cmd(interaction: discord.Interaction, channel: discord.TextChannel):
    if not _staff(interaction.user):
        await interaction.response.send_message("Only the owner or server administrators can post this panel.", ephemeral=True); return
    embed, view = panel()
    try: await channel.send(embed=embed, view=view)
    except (discord.Forbidden, discord.HTTPException):
        await interaction.response.send_message("I couldn't post there. Check View Channel, Send Messages, and Embed Links permissions.", ephemeral=True); return
    await interaction.response.send_message(f"Partnership panel posted in {channel.mention}.", ephemeral=True)
