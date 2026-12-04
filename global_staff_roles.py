import re
import logging
import discord

log = logging.getLogger("global_staff_roles")


class GlobalRankModal(discord.ui.Modal, title="Add a global staff rank"):
    rank_name = discord.ui.TextInput(
        label="Global rank name",
        placeholder="Owner, Co Owner, Admin, Moderator...",
        max_length=40,
    )

    def __init__(self, db, guild_id, role_id):
        super().__init__()
        self.db = db
        self.guild_id = guild_id
        self.role_id = role_id

    async def on_submit(self, interaction: discord.Interaction):
        name = str(self.rank_name.value).strip()
        key = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
        if not key:
            await interaction.response.send_message("Enter a valid rank name.", ephemeral=True)
            return
        role = interaction.guild.get_role(self.role_id)
        if role is None or role.is_default() or role.managed:
            await interaction.response.send_message("Choose a normal server role that the bot can assign.", ephemeral=True)
            return
        col = self.db["global_staff_role_configs"]
        config = await col.find_one({"guild_id": self.guild_id}) or {
            "guild_id": self.guild_id, "enabled": False, "mappings": []
        }
        mappings = [m for m in config.get("mappings", []) if m.get("rank_key") != key]
        mappings.append({"rank_key": key, "rank_name": name, "role_id": self.role_id})
        await col.update_one(
            {"guild_id": self.guild_id},
            {"$set": {"guild_id": self.guild_id, "mappings": mappings}},
            upsert=True,
        )
        await interaction.response.send_message(
            f"Mapped {role.mention} to the global **{name}** rank. "
            "Enable Global Staff Roles in this server when you're ready.",
            ephemeral=True,
        )


class GlobalRankRoleSelect(discord.ui.RoleSelect):
    def __init__(self, db, guild_id):
        super().__init__(placeholder="Choose the local role for a global rank", min_values=1, max_values=1)
        self.db = db
        self.guild_id = guild_id

    async def callback(self, interaction: discord.Interaction):
        role = self.values[0]
        await interaction.response.send_modal(GlobalRankModal(self.db, self.guild_id, role.id))


class GlobalStaffSetupView(discord.ui.View):
    def __init__(self, db, guild_id):
        super().__init__(timeout=300)
        self.db = db
        self.guild_id = guild_id
        self.add_item(GlobalRankRoleSelect(db, guild_id))

    async def interaction_check(self, interaction: discord.Interaction):
        if not interaction.guild or interaction.guild.id != self.guild_id:
            await interaction.response.send_message("Use this setup in the server where it was opened.", ephemeral=True)
            return False
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Administrator permission is required.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Enable Global Staff Roles", emoji="🌐", style=discord.ButtonStyle.success, row=1)
    async def enable(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.db["global_staff_role_configs"].update_one(
            {"guild_id": self.guild_id},
            {"$set": {"guild_id": self.guild_id, "enabled": True}},
            upsert=True,
        )
        await interaction.response.send_message(
            "Global Staff Roles are enabled here. Add matching rank mappings in every server you want included.",
            ephemeral=True,
        )

    @discord.ui.button(label="Disable", emoji="⏸️", style=discord.ButtonStyle.secondary, row=1)
    async def disable(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.db["global_staff_role_configs"].update_one(
            {"guild_id": self.guild_id},
            {"$set": {"guild_id": self.guild_id, "enabled": False}},
            upsert=True,
        )
        await interaction.response.send_message(
            "Global Staff Roles are disabled in this server. Existing roles were left unchanged.",
            ephemeral=True,
        )


def global_staff_setup_embed(config):
    embed = discord.Embed(
        title="Global Staff Roles",
        description=(
            "Map this server's local Discord roles to shared staff ranks. "
            "Only servers that enable this feature and map the same rank will participate."
        ),
        color=discord.Color.from_rgb(49, 116, 220),
    )
    embed.add_field(name="Status", value="Enabled" if config.get("enabled") else "Disabled", inline=True)
    mappings = config.get("mappings", [])
    if mappings:
        lines = [f"**{m.get('rank_name', m.get('rank_key'))}** — <@&{m['role_id']}>" for m in mappings]
        embed.add_field(name="Rank mappings", value="\n".join(lines)[:1024], inline=False)
    else:
        embed.add_field(name="Rank mappings", value="No ranks configured yet.", inline=False)
    embed.set_footer(text="Configure the same rank names in each participating server.")
    return embed


async def open_global_staff_setup(interaction, db):
    config = await db["global_staff_role_configs"].find_one({"guild_id": interaction.guild_id}) or {
        "guild_id": interaction.guild_id, "enabled": False, "mappings": []
    }
    await interaction.response.send_message(
        embed=global_staff_setup_embed(config),
        view=GlobalStaffSetupView(db, interaction.guild_id),
        ephemeral=True,
    )


def setup_global_staff_roles(bot, db):
    if getattr(bot, "_global_staff_roles_listener_ready", False):
        return
    bot._global_staff_roles_listener_ready = True
    bot.global_staff_role_configs = db["global_staff_role_configs"]

    async def sync_member_roles(before: discord.Member, after: discord.Member):
        before_ids = {r.id for r in before.roles}
        after_ids = {r.id for r in after.roles}
        added = after_ids - before_ids
        removed = before_ids - after_ids
        if not added and not removed:
            return

        configs = await db["global_staff_role_configs"].find({"enabled": True}).to_list(length=500)
        by_guild = {int(c["guild_id"]): c for c in configs}
        source_config = by_guild.get(after.guild.id)
        if not source_config:
            return
        source_roles = {int(m["role_id"]): m for m in source_config.get("mappings", [])}
        changed_ranks = set()
        for role_id in added | removed:
            mapping = source_roles.get(role_id)
            if mapping:
                changed_ranks.add(mapping["rank_key"])
        if not changed_ranks:
            return

        for rank_key in changed_ranks:
            source_has_rank = any(
                int(m["role_id"]) in after_ids and m["rank_key"] == rank_key
                for m in source_config.get("mappings", [])
            )
            for target_guild_id, target_config in by_guild.items():
                if target_guild_id == after.guild.id:
                    continue
                target_guild = bot.get_guild(target_guild_id)
                if target_guild is None:
                    continue
                target_member = target_guild.get_member(after.id)
                if target_member is None:
                    continue
                target_role_ids = [
                    int(m["role_id"]) for m in target_config.get("mappings", [])
                    if m.get("rank_key") == rank_key
                ]
                if not target_role_ids:
                    continue
                target_roles = [target_guild.get_role(rid) for rid in target_role_ids]
                bot_member = target_guild.me
                if bot_member is None:
                    continue
                target_roles = [r for r in target_roles if r is not None and not r.managed and r < bot_member.top_role]
                if source_has_rank:
                    to_add = [r for r in target_roles if r not in target_member.roles]
                    if to_add:
                        try:
                            await target_member.add_roles(*to_add, reason=f"Global staff rank sync: {rank_key}")
                        except discord.HTTPException:
                            log.exception("Could not sync global rank %s to guild %s", rank_key, target_guild_id)
                else:
                    other_has_rank = False
                    for other_guild_id, other_config in by_guild.items():
                        if other_guild_id == after.guild.id:
                            continue
                        other_guild = bot.get_guild(other_guild_id)
                        other_member = other_guild.get_member(after.id) if other_guild else None
                        if other_member and any(
                            int(m["role_id"]) in {r.id for r in other_member.roles}
                            and m.get("rank_key") == rank_key
                            for m in other_config.get("mappings", [])
                        ):
                            other_has_rank = True
                            break
                    if not other_has_rank:
                        to_remove = [r for r in target_roles if r in target_member.roles]
                        if to_remove:
                            try:
                                await target_member.remove_roles(*to_remove, reason=f"Global staff rank removed: {rank_key}")
                            except discord.HTTPException:
                                log.exception("Could not remove global rank %s from guild %s", rank_key, target_guild_id)

    bot.add_listener(sync_member_roles, "on_member_update")
