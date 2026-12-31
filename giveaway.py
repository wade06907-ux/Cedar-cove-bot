import re
import discord
from discord import app_commands

THANK_YOU_CHANNEL_ID = 1566446172753633380
SPONSOR_CHANNEL_ID = 1535041792188096522


def parse_duration(value: str) -> int:
    match = re.fullmatch(r"\\s*(\\d+)\\s*([mhd])\\s*", value.lower())
    if not match:
        raise ValueError("Use a duration such as 30m, 2h, or 1d.")
    amount = int(match.group(1))
    unit = match.group(2)
    if amount < 1:
        raise ValueError("Duration must be at least 1.")
    seconds = amount * {"m": 60, "h": 3600, "d": 86400}[unit]
    if seconds > 60 * 86400:
        raise ValueError("Giveaways can run for up to 60 days.")
    return seconds


class GiveawayModal(discord.ui.Modal, title="Create a Giveaway"):
    giveaway_title = discord.ui.TextInput(
        label="Giveaway title",
        placeholder="What is this giveaway called?",
        max_length=256,
    )
    prize = discord.ui.TextInput(
        label="Prize",
        placeholder="Example: 1x Discord Nitro Basic",
        max_length=200,
    )
    duration = discord.ui.TextInput(
        label="How long? (m = minutes, h = hours, d = days)",
        placeholder="Example: 2h",
        max_length=8,
    )
    winners = discord.ui.TextInput(
        label="Number of winners",
        placeholder="Example: 1",
        default="1",
        max_length=3,
    )
    join_emoji = discord.ui.TextInput(
        label="Reaction emoji to enter",
        placeholder="Choose/type an emoji, e.g. 🎉",
        default="🎉",
        max_length=100,
    )
    sponsor = discord.ui.TextInput(
        label="Sponsor username",
        placeholder="Who is sponsoring this giveaway?",
        max_length=100,
    )

    def __init__(self):
        super().__init__(timeout=300)

    async def on_submit(self, interaction: discord.Interaction):
        title = str(self.giveaway_title).strip()
        prize = str(self.prize).strip()
        sponsor = str(self.sponsor).strip()
        emoji_text = str(self.join_emoji).strip()
        try:
            seconds = parse_duration(str(self.duration))
            winner_count = int(str(self.winners).strip())
            if winner_count < 1 or winner_count > 100:
                raise ValueError("Winner count must be between 1 and 100.")
            emoji = discord.PartialEmoji.from_str(emoji_text)
            if not emoji.is_custom_emoji() and len(emoji_text) > 8:
                raise ValueError("Enter one valid emoji.")
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        duration_text = str(self.duration).strip().lower()
        embed = discord.Embed(
            title=title,
            description=(
                f"React with {emoji_text} below to enter!\n\n"
                f"**Prize:** {prize}\n"
                f"**Duration:** {duration_text}\n"
                f"**Winners:** {winner_count}\n\n"
                f"*Big thanks to {sponsor} for sponsoring this one!*"
            ),
            color=discord.Color.from_rgb(190, 190, 190),
        )
        embed.set_footer(text="Cedar Cove Giveaways")
        await interaction.response.defer(ephemeral=True)
        try:
            message = await interaction.channel.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await message.add_reaction(emoji)
        except (discord.Forbidden, discord.HTTPException):
            await interaction.followup.send(
                "I couldn't post the giveaway or add its entry reaction. Check my permissions and emoji access.",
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

        await interaction.followup.send(
            f"Giveaway posted with {emoji_text} as the entry reaction. Duration: {duration_text}; winners: {winner_count}.",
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
