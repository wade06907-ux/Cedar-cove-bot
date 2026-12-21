import discord
from discord.ext import commands
from bson import ObjectId
import logging

log = logging.getLogger(__name__)


def panel_text():
    return "## Self role\nPlease select your roles that you will need."


class SelfRolePanelView(discord.ui.View):
    def __init__(self, collection, panel_id, roles):
        super().__init__(timeout=None)
        self.collection = collection
        self.panel_id = str(panel_id)
        self.roles = roles
        for item in roles[:25]:
            emoji = item.get("emoji") or None
            button = discord.ui.Button(
                label=item.get("name", "Role")[:80],
                emoji=emoji,
                style=discord.ButtonStyle.secondary,
                custom_id=f"cedarcove:selfrole:{self.panel_id}:{item['role_id']}",
                row=min(len(self.children) // 5, 4),
            )
            button.callback = self._make_callback(item)
            self.add_item(button)

    def _make_callback(self, item):
        async def callback(interaction: discord.Interaction):
            role = interaction.guild.get_role(int(item["role_id"])) if interaction.guild else None
            if role is None:
                return await interaction.response.send_message("That role no longer exists.", ephemeral=True)
            member = interaction.user
            if role in member.roles:
                try:
                    await member.remove_roles(role, reason="Self role panel")
                    message = f"Removed {role.mention}."
                except discord.Forbidden:
                    message = "I can't remove that role. Check my role permissions and hierarchy."
            else:
                try:
                    await member.add_roles(role, reason="Self role panel")
                    message = f"Added {role.mention}."
                except discord.Forbidden:
                    message = "I can't add that role. Check my role permissions and hierarchy."
            await interaction.response.send_message(message, ephemeral=True)
        return callback


class RoleEmojiModal(discord.ui.Modal, title="Set role emoji"):
    emoji_value = discord.ui.TextInput(label="Emoji", placeholder="🌲 or a custom server emoji", max_length=100, required=True)

    def __init__(self, builder, role):
        super().__init__()
        self.builder = builder
        self.role = role

    async def on_submit(self, interaction: discord.Interaction):
        emoji = str(self.emoji_value.value).strip()
        if not emoji:
            return await interaction.response.send_message("Enter an emoji first.", ephemeral=True)
        existing = next((x for x in self.builder.roles if x["role_id"] == str(self.role.id)), None)
        if existing:
            existing["emoji"] = emoji
            existing["name"] = self.role.name
        else:
            if len(self.builder.roles) >= 25:
                return await interaction.response.send_message("Discord panels support up to 25 role buttons.", ephemeral=True)
            self.builder.roles.append({"role_id": str(self.role.id), "name": self.role.name, "emoji": emoji})
        await interaction.response.send_message(
            f"Added {emoji} **{self.role.name}**. Your panel now has {len(self.builder.roles)} role(s).",
            view=self.builder,
            ephemeral=True,
        )


class BuilderRoleSelect(discord.ui.RoleSelect):
    def __init__(self, builder):
        super().__init__(placeholder="Choose a role to add", min_values=1, max_values=1)
        self.builder = builder

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(RoleEmojiModal(self.builder, self.values[0]))


class SendChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, builder):
        super().__init__(placeholder="Choose where to send this self-role panel", channel_types=[discord.ChannelType.text], min_values=1, max_values=1)
        self.builder = builder

    async def callback(self, interaction: discord.Interaction):
        channel = self.values[0]
        if not self.builder.roles:
            return await interaction.response.send_message("Add at least one role before sending.", ephemeral=True)
        panel_id = self.builder.draft_id or str(ObjectId())
        document = {
            "_id": panel_id,
            "guild_id": str(interaction.guild.id),
            "channel_id": str(channel.id),
            "roles": self.builder.roles.copy(),
            "created_by": str(interaction.user.id),
            "status": "published",
        }
        await self.builder.collection.update_one({"_id": panel_id}, {"$set": document}, upsert=True)
        view = SelfRolePanelView(self.builder.collection, panel_id, document["roles"])
        try:
            message = await channel.send(panel_text(), view=view)
            await self.builder.collection.update_one({"_id": panel_id}, {"$set": {"message_id": str(message.id)}})
        except Exception:
            await self.builder.collection.delete_one({"_id": panel_id})
            raise
        self.builder.bot.add_view(view, message_id=message.id)
        await interaction.response.send_message(f"Self-role panel sent to {channel.mention}.", ephemeral=True)


class SelfRoleBuilderView(discord.ui.View):
    def __init__(self, bot, collection, author_id, roles=None):
        super().__init__(timeout=600)
        self.bot = bot
        self.collection = collection
        self.author_id = author_id
        self.roles = list(roles or [])
        self.draft_id = None

    async def interaction_check(self, interaction):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This setup belongs to another administrator.", ephemeral=True)
            return False
        if not interaction.user.guild_permissions.manage_roles:
            await interaction.response.send_message("Manage Roles permission is required.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Add Role", emoji="➕", style=discord.ButtonStyle.primary, row=0)
    async def add_role(self, interaction, button):
        await interaction.response.send_message("Choose the role, then enter its emoji:", view=discord.ui.View(timeout=180), ephemeral=True)
        msg = await interaction.original_response()
        select_view = discord.ui.View(timeout=180)
        select_view.add_item(BuilderRoleSelect(self))
        await msg.edit(view=select_view)

    @discord.ui.button(label="Send Panel", emoji="📨", style=discord.ButtonStyle.success, row=0)
    async def send_panel(self, interaction, button):
        if not self.roles:
            return await interaction.response.send_message("Add at least one role first.", ephemeral=True)
        view = discord.ui.View(timeout=180)
        view.add_item(SendChannelSelect(self))
        await interaction.response.send_message("Choose the channel for this panel:", view=view, ephemeral=True)

    @discord.ui.button(label="Save Panel", emoji="💾", style=discord.ButtonStyle.success, row=1)
    async def save_panel(self, interaction, button):
        if not self.roles:
            return await interaction.response.send_message("Add at least one role before saving.", ephemeral=True)
        if not self.draft_id:
            self.draft_id = str(ObjectId())
        await self.collection.update_one(
            {"_id": self.draft_id},
            {"$set": {
                "_id": self.draft_id,
                "guild_id": str(interaction.guild.id),
                "roles": self.roles.copy(),
                "created_by": str(interaction.user.id),
                "status": "draft",
            }},
            upsert=True,
        )
        await interaction.response.send_message("Panel saved. You can send it now or create another panel.", ephemeral=True)

    @discord.ui.button(label="Add New Panel", emoji="🆕", style=discord.ButtonStyle.secondary, row=2)
    async def new_panel(self, interaction, button):
        if self.roles and not self.draft_id:
            self.draft_id = str(ObjectId())
            await self.collection.update_one(
                {"_id": self.draft_id},
                {"$set": {
                    "_id": self.draft_id,
                    "guild_id": str(interaction.guild.id),
                    "roles": self.roles.copy(),
                    "created_by": str(interaction.user.id),
                    "status": "draft",
                }},
                upsert=True,
            )
        await interaction.response.send_message(
            "A separate new panel is ready. Your previous panel has been saved and will not be overwritten.",
            view=SelfRoleBuilderView(self.bot, self.collection, self.author_id),
            ephemeral=True,
        )

    @discord.ui.button(label="View Roles", emoji="📋", style=discord.ButtonStyle.secondary, row=1)
    async def view_roles(self, interaction, button):
        if not self.roles:
            return await interaction.response.send_message("No roles added yet.", ephemeral=True)
        lines = [f"{x['emoji']} {x['name']}" for x in self.roles]
        await interaction.response.send_message("**Roles in this panel**\n" + "\n".join(lines), ephemeral=True)


async def open_self_role_setup(interaction, bot, collection):
    view = SelfRoleBuilderView(bot, collection, interaction.user.id)
    await interaction.response.send_message(
        "**Self Role Setup**\nAdd roles and choose an emoji for each one. Then send the panel to a channel. Use **Add New Panel** to build another separate panel.",
        view=view,
        ephemeral=True,
    )


async def setup_self_roles(bot, db):
    collection = db["self_role_panels"]
    bot.self_role_panels_collection = collection
    cursor = collection.find({"message_id": {"$exists": True}})
    async for document in cursor:
        try:
            view = SelfRolePanelView(collection, document["_id"], document.get("roles", []))
            bot.add_view(view, message_id=int(document["message_id"]))
        except Exception:
            log.exception("Could not restore self-role panel %s", document.get("_id"))
