import hashlib
import hmac
import json
import logging
import time
from datetime import datetime, timezone

import discord
from discord import app_commands
from aiohttp import web

logger = logging.getLogger("cedarcove.voting")


def _verify_discordium(raw: bytes, signature: str, secret: str) -> bool:
    if not signature or not secret:
        return False
    supplied = signature.strip()
    if supplied.startswith("sha256="):
        supplied = supplied[7:]
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, supplied)


def _verify_discolisting(raw: bytes, signature: str, secret: str) -> bool:
    if not signature or not secret:
        return False
    parts = {}
    for item in signature.split(","):
        if "=" in item:
            key, value = item.strip().split("=", 1)
            parts[key] = value
    try:
        timestamp = int(parts["t"])
        supplied = parts["v1"]
    except (KeyError, TypeError, ValueError):
        return False
    if abs(time.time() - timestamp) > 300:
        return False
    signed = str(timestamp).encode() + b"." + raw
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, supplied)



def _verify_topgg(raw: bytes, signature: str, secret: str) -> bool:
    if not signature or not secret:
        return False
    parts = {}
    for item in signature.split(","):
        if "=" in item:
            key, value = item.strip().split("=", 1)
            parts[key] = value
    try:
        timestamp = int(parts["t"])
        supplied = parts["v1"]
    except (KeyError, TypeError, ValueError):
        return False
    if abs(time.time() - timestamp) > 300:
        return False
    signed = str(timestamp).encode() + b"." + raw
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, supplied)


def _parse_vote_time(value) -> datetime:
    try:
        result = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except (TypeError, ValueError):
        result = datetime.now(timezone.utc)
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result


async def topgg_webhook(request: web.Request) -> web.Response:
    raw = await request.read()
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return web.json_response({"error": "Invalid JSON"}, status=400)
    data = payload.get("data") or {}
    project = data.get("project") or {}
    project_platform_id = str(project.get("platform_id") or "")
    config = await request.app["voter_db"]["voter_configs"].find_one(
        {"topgg_project_platform_id": project_platform_id}
    ) if project_platform_id else None
    if not config or not config.get("topgg_secret"):
        return web.json_response({"error": "Top.gg project is not configured"}, status=404)
    if not _verify_topgg(raw, request.headers.get("x-topgg-signature", ""), config["topgg_secret"]):
        return web.json_response({"error": "Invalid signature"}, status=401)
    if payload.get("type") != "vote.create":
        return web.json_response({"ok": True, "ignored": True})
    user = data.get("user") or {}
    user_id = str(user.get("platform_id") or "")
    event_id = str(data.get("id") or "")
    if not user_id.isdigit() or not event_id:
        return web.json_response({"error": "Missing voter or vote ID"}, status=400)
    voted_at = _parse_vote_time(data.get("created_at"))
    try:
        weight = max(1, min(2, int(data.get("weight", 1))))
    except (TypeError, ValueError):
        weight = 1
    created = await _record_vote(
        request.app["voter_bot"], request.app["voter_db"], "Top.gg",
        event_id, int(config["_id"]), int(user_id), voted_at, weight=weight
    )
    return web.json_response({"ok": True, "recorded": created})


def _month_key(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m")


async def _refresh_wall(bot, db, guild_id: int):
    config = await db["voter_configs"].find_one({"_id": guild_id})
    if not config or not config.get("channel_id"):
        return
    channel = bot.get_channel(int(config["channel_id"]))
    if channel is None:
        try:
            channel = await bot.fetch_channel(int(config["channel_id"]))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return

    month = datetime.now(timezone.utc).strftime("%Y-%m")
    pipeline = [
        {"$match": {"guild_id": guild_id, "month": month}},
        {"$group": {"_id": "$user_id", "votes": {"$sum": {"$ifNull": ["$weight", 1]}}}},
        {"$sort": {"votes": -1, "_id": 1}},
        {"$limit": 20},
    ]
    rows = await bot.voter_db["voter_events"].aggregate(pipeline).to_list(length=20)
    embed = discord.Embed(
        title="🏆 Cedar Cove — Voters of the Month",
        description=f"Thank you to everyone voting for Cedar Cove!\n\n**{month}** · Verified votes across supported listing sites",
        color=discord.Color.blurple(),
        timestamp=datetime.now(timezone.utc),
    )
    if not rows:
        embed.add_field(name="No votes recorded yet", value="Be the first to vote for Cedar Cove this month!", inline=False)
    else:
        lines = []
        for index, row in enumerate(rows, 1):
            user_id = int(row["_id"])
            lines.append(f"**{index}.** <@{user_id}> — **{row['votes']}** vote{'s' if row['votes'] != 1 else ''}")
        embed.add_field(name="Monthly leaderboard", value="\n".join(lines), inline=False)
    embed.set_footer(text="Only verified votes are counted · Updates automatically")

    message = None
    if config.get("message_id"):
        try:
            message = await channel.fetch_message(int(config["message_id"]))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            message = None
    try:
        if message:
            await message.edit(embed=embed)
        else:
            message = await channel.send(embed=embed)
            await db["voter_configs"].update_one(
                {"_id": guild_id},
                {"$set": {"message_id": message.id}},
            )
    except (discord.Forbidden, discord.HTTPException):
        logger.exception("Could not update voter wall for guild %s", guild_id)


async def _record_vote(bot, db, source: str, event_id: str, guild_id: int, user_id: int, voted_at: datetime, weight: int = 1):
    month = _month_key(voted_at)
    try:
        await db["voter_events"].insert_one({
            "source": source,
            "event_id": str(event_id),
            "guild_id": guild_id,
            "user_id": user_id,
            "voted_at": voted_at,
            "weight": weight,
            "month": month,
            "received_at": datetime.now(timezone.utc),
        })
    except Exception as exc:
        if exc.__class__.__name__ == "DuplicateKeyError":
            return False
        raise

    config = await db["voter_configs"].find_one({"_id": guild_id})
    role_id = int(config.get("role_id", 0)) if config else 0
    if role_id:
        guild = bot.get_guild(guild_id)
        if guild:
            member = guild.get_member(user_id)
            if member is None:
                try:
                    member = await guild.fetch_member(user_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    member = None
            role = guild.get_role(role_id)
            if member and role and role.is_assignable() and role not in member.roles:
                try:
                    await member.add_roles(role, reason=f"Verified {source} vote")
                except (discord.Forbidden, discord.HTTPException):
                    logger.exception("Could not assign voter role to %s in guild %s", user_id, guild_id)

    await _refresh_wall(bot, db, guild_id)
    return True


async def discolisting_webhook(request: web.Request) -> web.Response:
    raw = await request.read()
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return web.json_response({"error": "Invalid JSON"}, status=400)
    data = payload.get("data") or {}
    listing_id = str(data.get("listingId") or "")
    configs = request.app["voter_db"]["voter_configs"]
    config = await configs.find_one({"discolisting_listing_id": listing_id}) if listing_id else None
    if not config or not config.get("discolisting_secret"):
        return web.json_response({"error": "Listing is not configured"}, status=404)
    if not _verify_discolisting(raw, request.headers.get("X-Listing-Signature", ""), config["discolisting_secret"]):
        return web.json_response({"error": "Invalid signature"}, status=401)
    if payload.get("event") != "vote" or payload.get("test") is True:
        return web.json_response({"ok": True, "ignored": True})
    user = str(data.get("userId") or "")
    event_id = str(payload.get("id") or "")
    if not user.isdigit() or not event_id:
        return web.json_response({"error": "Missing voter or event ID"}, status=400)
    try:
        voted_at = datetime.fromisoformat(str(data.get("votedAt") or "").replace("Z", "+00:00"))
    except ValueError:
        voted_at = datetime.now(timezone.utc)
    if voted_at.tzinfo is None:
        voted_at = voted_at.replace(tzinfo=timezone.utc)
    created = await _record_vote(request.app["voter_bot"], request.app["voter_db"], "DiscoListing", event_id, int(config["_id"]), int(user), voted_at)
    return web.json_response({"ok": True, "recorded": created})


async def discordium_webhook(request: web.Request) -> web.Response:
    raw = await request.read()
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return web.json_response({"error": "Invalid JSON"}, status=400)
    event_id = request.headers.get("X-Discordium-Event-Id") or str(payload.get("eventId") or "")
    data = payload.get("data") or {}
    listing_id = str(data.get("listingId") or "")
    configs = request.app["voter_db"]["voter_configs"]
    config = await configs.find_one({"$or": [{"discordium_listing_id": listing_id}, {"_id": int(listing_id) if listing_id.isdigit() else -1}]}) if listing_id else None
    if not config or not config.get("discordium_secret"):
        return web.json_response({"error": "Listing is not configured"}, status=404)
    if not _verify_discordium(raw, request.headers.get("X-Webhook-Signature", ""), config["discordium_secret"]):
        return web.json_response({"error": "Invalid signature"}, status=401)
    if request.headers.get("X-Discordium-Event", payload.get("event")) != "vote.created" or payload.get("test") is True:
        return web.json_response({"ok": True, "ignored": True})
    user = str(data.get("userId") or "")
    if not user.isdigit() or not event_id:
        return web.json_response({"error": "Missing voter or event ID"}, status=400)
    try:
        voted_at = datetime.fromisoformat(str(data.get("votedAt") or payload.get("timestamp") or "").replace("Z", "+00:00"))
    except ValueError:
        voted_at = datetime.now(timezone.utc)
    if voted_at.tzinfo is None:
        voted_at = voted_at.replace(tzinfo=timezone.utc)
    created = await _record_vote(request.app["voter_bot"], request.app["voter_db"], "Discordium", event_id, int(config["_id"]), int(user), voted_at)
    return web.json_response({"ok": True, "recorded": created})


class VoterSetupModal(discord.ui.Modal, title="Configure vote integrations"):
    discolisting_secret = discord.ui.TextInput(
        label="DiscoListing signing secret",
        placeholder="Paste the signing secret from DiscoListing",
        required=False,
        max_length=256,
    )
    discordium_secret = discord.ui.TextInput(
        label="Discordium signing secret",
        placeholder="Paste the signing secret from Discordium",
        required=False,
        max_length=256,
    )
    topgg_secret = discord.ui.TextInput(
        label="Top.gg webhook signing secret",
        placeholder="Paste the whs_ secret from Top.gg",
        required=False,
        max_length=256,
    )

    def __init__(self, guild_id: int, channel_id: int, role_id: int):
        super().__init__()
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.role_id = role_id

    async def on_submit(self, interaction: discord.Interaction):
        db = interaction.client.voter_db
        update = {
            "channel_id": self.channel_id,
            "role_id": self.role_id,
        }
        update["discolisting_listing_id"] = "6b13302d27c312029e8df595"
        update["discordium_listing_id"] = str(self.guild_id)
        update["topgg_project_platform_id"] = str(self.guild_id)
        if self.discolisting_secret.value.strip():
            update["discolisting_secret"] = self.discolisting_secret.value.strip()
        if self.discordium_secret.value.strip():
            update["discordium_secret"] = self.discordium_secret.value.strip()
        if self.topgg_secret.value.strip():
            update["topgg_secret"] = self.topgg_secret.value.strip()
        await db["voter_configs"].update_one(
            {"_id": self.guild_id},
            {"$set": update},
            upsert=True,
        )
        await interaction.response.send_message(
            "Vote tracking is configured. Use the webhook URLs shown below in the listing dashboards:\n"
            f"DiscoListing: `{interaction.client.public_base_url}/api/votes/discolisting`\n"
            f"Discordium: `{interaction.client.public_base_url}/api/votes/discordium`\n"
            f"Top.gg: `{interaction.client.public_base_url}/api/votes/topgg`\n\n"
            "If you have not created the webhooks yet, leave the secret fields blank, add these URLs in the listing dashboards, then run /votersecret to save the signing secrets. The voter wall appears after the first verified vote. Top.gg uses its v1 webhook and the whs_ signing secret.",
            ephemeral=True,
        )


class VoterSecretsModal(discord.ui.Modal, title="Save vote signing secrets"):
    discolisting_secret = discord.ui.TextInput(
        label="DiscoListing signing secret",
        placeholder="Paste the signing secret from DiscoListing",
        required=False,
        max_length=256,
    )
    discordium_secret = discord.ui.TextInput(
        label="Discordium signing secret",
        placeholder="Paste the signing secret from Discordium",
        required=False,
        max_length=256,
    )
    topgg_secret = discord.ui.TextInput(
        label="Top.gg webhook signing secret",
        placeholder="Paste the whs_ secret from Top.gg",
        required=False,
        max_length=256,
    )

    async def on_submit(self, interaction: discord.Interaction):
        db = interaction.client.voter_db
        update = {}
        if self.discolisting_secret.value.strip():
            update["discolisting_secret"] = self.discolisting_secret.value.strip()
        if self.discordium_secret.value.strip():
            update["discordium_secret"] = self.discordium_secret.value.strip()
        if self.topgg_secret.value.strip():
            update["topgg_secret"] = self.topgg_secret.value.strip()
        if not update:
            await interaction.response.send_message("Enter at least one signing secret.", ephemeral=True)
            return
        result = await db["voter_configs"].update_one(
            {"_id": interaction.guild_id},
            {"$set": update},
        )
        if not result.matched_count:
            await interaction.response.send_message("Run /votersetup first so the server's voter tracking is created.", ephemeral=True)
            return
        await interaction.response.send_message("Signing secrets saved securely. The bot can now verify incoming votes.", ephemeral=True)


def setup_voting_system(bot, db):
    bot.voter_db = db
    bot.public_base_url = "https://cedar-cove-bot.ethiodeploy.app"
    bot.tree.add_command(_make_votersetup_command(bot))
    bot.tree.add_command(_make_votersecret_command(bot))
    bot.tree.add_command(_make_voters_command(bot))


def _make_votersecret_command(bot):
    @app_commands.command(name="votersecret", description="Save the signing secrets from your vote listing integrations")
    async def votersecret(interaction: discord.Interaction):
        if not interaction.guild or not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Administrator permission is required.", ephemeral=True)
            return
        await interaction.response.send_modal(VoterSecretsModal())
    return votersecret


def _make_votersetup_command(bot):
    @app_commands.command(name="votersetup", description="Configure verified voter rewards and the monthly voter wall")
    @app_commands.describe(channel="Channel for the monthly voter leaderboard", role="Role given to verified voters")
    async def votersetup(interaction: discord.Interaction, channel: discord.TextChannel, role: discord.Role):
        if not interaction.guild or not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("You need Administrator permission to configure voter rewards.", ephemeral=True)
            return
        if role.is_default() or role.managed or not role.is_assignable():
            await interaction.response.send_message("I can't assign that role. Move my bot role above the voter role and choose a normal role.", ephemeral=True)
            return
        await interaction.response.send_modal(VoterSetupModal(interaction.guild.id, channel.id, role.id))
    return votersetup


def _make_voters_command(bot):
    @app_commands.command(name="voters", description="Show this month's verified Cedar Cove voters")
    async def voters(interaction: discord.Interaction):
        if not interaction.guild:
            await interaction.response.send_message("Use this command in Cedar Cove.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        pipeline = [
            {"$match": {"guild_id": interaction.guild.id, "month": month}},
            {"$group": {"_id": "$user_id", "votes": {"$sum": {"$ifNull": ["$weight", 1]}}}},
            {"$sort": {"votes": -1, "_id": 1}},
            {"$limit": 20},
        ]
        rows = await bot.voter_db["voter_events"].aggregate(pipeline).to_list(length=20)
        lines = [f"**{i}.** <@{int(row['_id'])}> — **{row['votes']}**" for i, row in enumerate(rows, 1)]
        embed = discord.Embed(title=f"🏆 Voters of the Month · {month}", description="\n".join(lines) if lines else "No verified votes yet this month.", color=discord.Color.blurple())
        await interaction.followup.send(embed=embed, ephemeral=True)
    return voters


def register_voting_routes(app: web.Application, bot, db):
    app["voter_bot"] = bot
    app["voter_db"] = db
    app.router.add_post("/api/votes/discolisting", discolisting_webhook)
    app.router.add_post("/api/votes/discordium", discordium_webhook)
    app.router.add_post("/api/votes/topgg", topgg_webhook)
