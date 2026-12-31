import discord
from discord import app_commands


THANK_YOU_CHANNEL_ID = 1566446172753633380
SPONSOR_CHANNEL_ID = 1535041792188096522


class GiveawayModal(discord.ui.Modal, title="Create a Giveaway"):
    giveaway_title = discord.ui.TextInput(
        label="Title of the giveaway",
        placeholder="Enter the giveaway title",
        max_length=256,
    )
    giveaway_message = discord.ui.TextInput(
        label="Giveaway message",
        placeholder="Write the giveaway details",
        style=discord.TextStyle.paragraph,
        max_length=3500,
    )
    sponsor = discord.ui.TextInput(
        label="Who is sponsoring this giveaway?",
        placeholder="Sponsor username",
        max_length=100,
    )

    def __init__(self):
        super().__init__(timeout=300)

    async def on_submit(self, interaction: discord.Interaction):
        sponsor = str(self.sponsor).strip()
        if not sponsor:
            await interaction.response.send_message("Please enter the sponsor's username.", ephemeral=True)
            return

        embed = discord.Embed(
            title=str(self.giveaway_title).strip(),
            description=(
                f"{str(self.giveaway_message).strip()}\n\n"
                f"Big thanks to **{sponsor}** for sponsoring this one!\n\n"
                "* **Prize:** 1x Discord Nitro Basic\n"
                "* **Duration:** 1 Day\n"
                "* **Winners:** 1"
            ),
            color=discord.Color.from_rgb(190, 190, 190),
        )
        embed.set_footer(text="Cedar Cove Giveaways")

        try:
            await interaction.channel.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.HTTPException):
            await interaction.response.send_message(
                "I couldn't post the giveaway here. Please check my permissions and try again.",
                ephemeral=True,
            )
            return

        thank_you_channel = interaction.guild.get_channel(THANK_YOU_CHANNEL_ID)
        if thank_you_channel is None:
            try:
                thank_you_channel = await interaction.guild.fetch_channel(THANK_YOU_CHANNEL_ID)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                thank_you_channel = None

        if thank_you_channel is not None:
            try:
                await thank_you_channel.send(
                    f"Big thanks to **{sponsor}** for sponsoring this giveaway!",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.Forbidden, discord.HTTPException):
                pass

        await interaction.response.send_message(
            f"Giveaway posted successfully! Sponsor thank-you was sent to <#{THANK_YOU_CHANNEL_ID}> when the channel was accessible.",
            ephemeral=True,
        )


def setup_giveaway(bot):
    @bot.tree.command(name="giveaway", description="Create and post a Cedar Cove giveaway")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def giveaway(interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                "You need Manage Server permission to create a giveaway.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(GiveawayModal())
