import asyncio
import re
import secrets
import datetime as dt

import discord
from discord import app_commands

THANK_YOU_CHANNEL_ID = 1566446172753633380
GIVEAWAY_LOCKS = {}
GIVEAWAY_TASKS = {}
GIVEAWAYS_COLLECTION = None


async def delete_existing_giveaways(guild):
    lock = GIVEAWAY_LOCKS.setdefault(guild.id, asyncio.Lock())
    async with lock:
        deleted = 0
        for channel in guild.text_channels:
            try:
                async for message in channel.history(limit=500):
                    if message.author.id != guild.me.id or not message.embeds:
                        continue
                    embed = message.embeds[0]
                    if (embed.footer.text or "") != "Cedar Cove Giveaways":
                        continue
                    description = embed.description or ""
                    if "Giveaway ended!" in description or "Giveaway cancelled." in description:
                        continue
                    try:
                        await message.delete()
                        deleted += 1
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        pass
            except (discord.Forbidden, discord.HTTPException):
                continue
        return deleted


def parse_duration(value: str) -> int:
    match = re.fullmatch(r"\s*(\d+)\s*([mhd])\s*", value.lower())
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


class GiveawayControlView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Cancel Giveaway",
        style=discord.ButtonStyle.danger,
        emoji="🛑",
        custom_id="cedarcove:giveaway:cancel",
    )
    async def cancel_giveaway(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                "You need Manage Server permission to cancel this giveaway.",
                ephemeral=True,
            )
            return
        collection = getattr(interaction.client, "giveaways_collection", None)
        if collection is None:
            await interaction.response.send_message("Giveaway storage is unavailable.", ephemeral=True)
            return
        result = await collection.update_one(
            {"message_id": interaction.message.id, "status": "active"},
            {"$set": {"status": "cancelled", "cancelled_by": interaction.user.id}},
        )
        if not result.matched_count:
            await interaction.response.send_message("This giveaway is no longer active.", ephemeral=True)
            return
        task_info = GIVEAWAY_TASKS.get(interaction.message.id)
        if task_info:
            task_info["cancel_event"].set()
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)
        await interaction.followup.send("Giveaway cancellation requested.", ephemeral=True)


async def finish_giveaway(bot, channel_id: int, message_id: int, duration: int,
                          winner_count: int, emoji_text: str, claim_instructions: str,
                          cancel_event: asyncio.Event):
    try:
        try:
            await asyncio.wait_for(cancel_event.wait(), timeout=duration)
            cancelled = True
        except asyncio.TimeoutError:
            cancelled = False

        channel = bot.get_channel(channel_id)
        if channel is None:
            channel = await bot.fetch_channel(channel_id)
        message = await channel.fetch_message(message_id)
        if not message.embeds:
            return

        embed = discord.Embed.from_dict(message.embeds[0].to_dict())
        if cancelled:
            embed.color = discord.Color.red()
            embed.description = (embed.description or "") + "\n\n🛑 Giveaway cancelled."
        else:
            reaction = next(
                (r for r in message.reactions if str(r.emoji) == emoji_text),
                None,
            )
            entrants = []
            if reaction is not None:
                async for user in reaction.users(limit=None):
                    if not user.bot:
                        entrants.append(user)

            if entrants:
                winners = secrets.SystemRandom().sample(entrants, min(winner_count, len(entrants)))
                mentions = ", ".join(user.mention for user in winners)
                winner_text = f"🏆 Winner{'s' if len(winners) != 1 else ''}: {mentions}"
                claim_text = claim_instructions or "Please contact the giveaway host to claim your prize."
                winner_text += f"\n🎁 How to claim: {claim_text}"
            else:
                winner_text = "Nobody entered this giveaway, so there is no winner."

            embed.color = discord.Color.gold()
            embed.description = (embed.description or "") + (
                f"\n\n🎉 Giveaway ended!\n{winner_text}"
            )

        await message.edit(embed=embed, view=None)
        if GIVEAWAYS_COLLECTION is not None:
            await GIVEAWAYS_COLLECTION.update_one(
                {"message_id": message_id},
                {"$set": {"status": "cancelled" if cancelled else "ended",
                          "ended_at": dt.datetime.now(dt.timezone.utc)}},
            )
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        if GIVEAWAYS_COLLECTION is not None:
            await GIVEAWAYS_COLLECTION.update_one(
                {"message_id": message_id},
                {"$set": {"status": "unavailable"}},
            )
    finally:
        GIVEAWAY_TASKS.pop(message_id, None)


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

    def __init__(self):
        super().__init__(timeout=300)

    async def on_submit(self, interaction: discord.Interaction):
        title = str(self.giveaway_title).strip()
        prize = str(self.prize).strip()
        sponsor = interaction.user.display_name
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
        claim_instructions = "<#1535041792188096522>"
        embed = discord.Embed(
            title=title,
            description=(
                f"React with {emoji_text} below to enter!\n\n"
                f"Prize: {prize}\n"
                f"Duration: {duration_text}\n"
                f"Winners: {winner_count}\n\n"
                f"Big thanks to {sponsor} for sponsoring this one!"
            ),
            color=discord.Color.from_rgb(190, 190, 190),
        )
        embed.set_footer(text="Cedar Cove Giveaways")
        await interaction.response.defer(ephemeral=True)
        await delete_existing_giveaways(interaction.guild)
        cancel_event = asyncio.Event()
        view = GiveawayControlView()
        try:
            message = await interaction.channel.send(
                embed=embed,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await message.add_reaction(emoji)
        except (discord.Forbidden, discord.HTTPException):
            await interaction.followup.send(
                "I couldn't post the giveaway or add its entry reaction. Check my permissions and emoji access.",
                ephemeral=True,
            )
            return

        end_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=seconds)
        if GIVEAWAYS_COLLECTION is not None:
            await GIVEAWAYS_COLLECTION.insert_one({
                "guild_id": interaction.guild_id,
                "channel_id": interaction.channel_id,
                "message_id": message.id,
                "host_id": interaction.user.id,
                "sponsor": sponsor,
                "title": title,
                "prize": prize,
                "duration": duration_text,
                "winner_count": winner_count,
                "emoji": emoji_text,
                "claim_instructions": claim_instructions,
                "created_at": dt.datetime.now(dt.timezone.utc),
                "end_at": end_at,
                "status": "active",
            })
        task = interaction.client.loop.create_task(
            finish_giveaway(
                interaction.client, interaction.channel_id, message.id, seconds,
                winner_count, emoji_text, claim_instructions, cancel_event,
            )
        )
        GIVEAWAY_TASKS[message.id] = {"task": task, "cancel_event": cancel_event}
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
            f"Giveaway posted! It will automatically end in {duration_text}, randomly select up to {winner_count} winner(s), and update the original giveaway message. Winners claim their prize in <#1535041792188096522>.",
            ephemeral=True,
        )


async def restore_active_giveaways(bot):
    await bot.wait_until_ready()
    collection = bot.giveaways_collection
    cursor = collection.find({"status": {"$in": ["active", "cancelled"]}})
    async for giveaway in cursor:
        message_id = int(giveaway["message_id"])
        if message_id in GIVEAWAY_TASKS:
            continue
        end_at = giveaway.get("end_at")
        if end_at and end_at.tzinfo is None:
            end_at = end_at.replace(tzinfo=dt.timezone.utc)
        remaining = max(0, (end_at - dt.datetime.now(dt.timezone.utc)).total_seconds()) if end_at else 0
        cancel_event = asyncio.Event()
        if giveaway.get("status") == "cancelled":
            cancel_event.set()
        task = bot.loop.create_task(
            finish_giveaway(
                bot,
                int(giveaway["channel_id"]),
                message_id,
                int(remaining),
                int(giveaway.get("winner_count", 1)),
                str(giveaway.get("emoji", "🎉")),
                str(giveaway.get("claim_instructions", "Please contact the giveaway host to claim your prize.")),
                cancel_event,
            )
        )
        GIVEAWAY_TASKS[message_id] = {"task": task, "cancel_event": cancel_event}


def setup_giveaway(bot, giveaways_collection):
    global GIVEAWAYS_COLLECTION
    GIVEAWAYS_COLLECTION = giveaways_collection
    bot.giveaways_collection = giveaways_collection
    bot.add_view(GiveawayControlView())
    if not getattr(bot, "_giveaway_restore_task", None):
        bot._giveaway_restore_task = bot.loop.create_task(restore_active_giveaways(bot))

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
