import asyncio
import logging
import discord

log = logging.getLogger("global_staff_roles")
COLLECTION = "global_staff_role_configs"


class ConnectedServerSelect(discord.ui.Select):
    def __init__(self, db, guild, bot):
        self.db = db
        self.guild_id = guild.id
        self.bot = bot
        options = []
        for target in sorted(bot.guilds, key=lambda item: item.name.casefold()):
            if target.id == guild.id:
                continue
            options.append(discord.SelectOption(
                label=target.name[:100],
                value=str(target.id),
                description=f"Connect role syncing with {target.name}"[:100],
            ))
            if len(options) == 25:
                break
        if not options:
            options = [discord.SelectOption(label="No other servers available", value="none")]
        super().__init__(
            placeholder="Choose servers to connect",
            min_values=0,
            max_values=len(options),
            options=options,
            row=0,
        )
        self.options_list = options

    async def callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Administrator permission is required.", ephemeral=True)
            return
        selected = [int(value) for value in self.values if value != "none"]
        await self.db[COLLECTION].update_one(
            {"guild_id": self.guild_id},
            {"$set": {
                "guild_id": self.guild_id,
                "connected_guild_ids": selected,
                "updated_at": discord.utils.utcnow(),
                "updated_by": interaction.user.id,
            }},
            upsert=True,
        )
        names = [self.bot.get_guild(guild_id).name for guild_id in selected if self.bot.get_guild(guild_id)]
        if names:
            message = "Saved to the database. Role syncing is connected with: " + ", ".join(names)
        else:
            message = "Saved to the database. No servers are connected, so role syncing is off."
        await interaction.response.send_message(message + "\nI'm checking existing members and matching roles now.", ephemeral=True)
        if selected:
            asyncio.create_task(sync_existing_members(self.bot, self.db, self.guild_id, selected))


class GlobalStaffSetupView(discord.ui.View):
    def __init__(self, db, guild, bot, selected_ids):
        super().__init__(timeout=300)
        self.db = db
        self.guild_id = guild.id
        self.add_item(ConnectedServerSelect(db, guild, bot))
        select = self.children[0]
        if selected_ids:
            for option in select.options:
                if int(option.value) in selected_ids:
                    option.default = True

    async def interaction_check(self, interaction: discord.Interaction):
        if not interaction.guild or interaction.guild.id != self.guild_id:
            await interaction.response.send_message("Use this setup in the server where it was opened.", ephemeral=True)
            return False
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Administrator permission is required.", ephemeral=True)
            return False
        return True


def global_staff_setup_embed(guild, selected_ids, bot):
    embed = discord.Embed(
        title="Connect Servers",
        description=(
            "Choose which servers should share roles with this server. "
            "The bot automatically syncs roles that exist in both connected servers. "
            "You do not need to map role names or configure individual roles."
        ),
        color=discord.Color.from_rgb(49, 116, 220),
    )
    names = [bot.get_guild(guild_id).name for guild_id in selected_ids if bot.get_guild(guild_id)]
    embed.add_field(
        name="Connected servers",
        value="\n".join(f"• {name}" for name in names) if names else "None selected yet.",
        inline=False,
    )
    embed.add_field(
        name="How role matching works",
        value="Only roles with the same name in both servers are synchronized. Roles unique to one server are ignored.",
        inline=False,
    )
    embed.set_footer(text="Both servers must have Cedar Cove bot installed.")
    return embed


async def open_global_staff_setup(interaction, db, bot):
    config = await db[COLLECTION].find_one({"guild_id": interaction.guild_id}) or {}
    selected_ids = [int(value) for value in config.get("connected_guild_ids", [])]
    await interaction.response.send_message(
        embed=global_staff_setup_embed(interaction.guild, selected_ids, bot),
        view=GlobalStaffSetupView(db, interaction.guild, bot, selected_ids),
        ephemeral=True,
    )


def _role_key(role):
    return role.name.strip().casefold()


def _syncable_roles(member):
    return {
        _role_key(role): role
        for role in member.roles
        if not role.is_default() and not role.managed
    }


def _syncable_guild_roles(guild):
    return {
        _role_key(role): role
        for role in guild.roles
        if not role.is_default() and not role.managed
    }


async def sync_existing_members(bot, db, source_guild_id, target_guild_ids):
    records = db["global_staff_role_sync_records"]

    for target_guild_id in target_guild_ids:
        first = bot.get_guild(source_guild_id)
        second = bot.get_guild(target_guild_id)
        if first is None or second is None:
            log.warning(
                "Initial role sync skipped: bot is not in both servers (%s, %s)",
                source_guild_id, target_guild_id,
            )
            continue

        if not first.me or not second.me:
            continue
        if not first.me.guild_permissions.manage_roles or not second.me.guild_permissions.manage_roles:
            log.warning(
                "Initial role sync skipped: Manage Roles permission missing in %s or %s",
                first.id, second.id,
            )
            continue

        try:
            first_members = {
                member.id: member
                async for member in first.fetch_members(limit=None)
            }
            second_members = {
                member.id: member
                async for member in second.fetch_members(limit=None)
            }
        except (discord.Forbidden, discord.HTTPException):
            log.exception(
                "Could not load the member lists for connected servers %s and %s. "
                "Check that Server Members Intent is enabled in the Discord Developer Portal.",
                first.id, second.id,
            )
            continue

        shared_member_ids = first_members.keys() & second_members.keys()
        first_roles = _syncable_guild_roles(first)
        second_roles = _syncable_guild_roles(second)
        shared_role_names = first_roles.keys() & second_roles.keys()
        added_count = 0
        skipped_hierarchy = 0

        for member_id in shared_member_ids:
            first_member = first_members[member_id]
            second_member = second_members[member_id]
            first_member_roles = _syncable_roles(first_member)
            second_member_roles = _syncable_roles(second_member)

            add_to_first = []
            add_to_second = []

            for role_name in shared_role_names:
                first_role = first_roles[role_name]
                second_role = second_roles[role_name]
                has_first = role_name in first_member_roles
                has_second = role_name in second_member_roles

                if has_first and not has_second:
                    if second_role < second.me.top_role:
                        add_to_second.append(second_role)
                    else:
                        skipped_hierarchy += 1
                elif has_second and not has_first:
                    if first_role < first.me.top_role:
                        add_to_first.append(first_role)
                    else:
                        skipped_hierarchy += 1

            for member, destination, roles, source in (
                (first_member, first, add_to_first, second),
                (second_member, second, add_to_second, first),
            ):
                if not roles:
                    continue
                try:
                    await member.add_roles(
                        *roles,
                        reason="Initial connected-server shared role reconciliation",
                    )
                    added_count += len(roles)
                    for role in roles:
                        await records.update_one(
                            {
                                "guild_id": destination.id,
                                "user_id": member_id,
                                "role_name": _role_key(role),
                            },
                            {"$set": {
                                "guild_id": destination.id,
                                "source_guild_id": source.id,
                                "user_id": member_id,
                                "username": member.name,
                                "role_name": _role_key(role),
                                "action": "added",
                                "updated_at": discord.utils.utcnow(),
                            }},
                            upsert=True,
                        )
                except discord.Forbidden:
                    log.exception(
                        "Missing permission or role hierarchy prevented role sync for member %s in guild %s",
                        member_id, destination.id,
                    )
                except discord.HTTPException:
                    log.exception(
                        "Role sync failed for member %s in guild %s",
                        member_id, destination.id,
                    )

        log.info(
            "Initial shared-role reconciliation completed for guilds %s and %s: "
            "%s shared members checked, %s shared role assignments added, %s hierarchy skips. "
            "Members not present in both servers were ignored.",
            first.id, second.id, len(shared_member_ids), added_count, skipped_hierarchy,
        )


def setup_global_staff_roles(bot, db):
    if getattr(bot, "_global_staff_roles_listener_ready", False):
        return
    bot._global_staff_roles_listener_ready = True
    bot.global_staff_role_configs = db[COLLECTION]
    sync_records = db["global_staff_role_sync_records"]

    async def sync_member_roles(before: discord.Member, after: discord.Member):
        before_ids = {role.id for role in before.roles}
        after_ids = {role.id for role in after.roles}
        added_ids = after_ids - before_ids
        removed_ids = before_ids - after_ids
        if not added_ids and not removed_ids:
            return

        configs = await db[COLLECTION].find({"connected_guild_ids": {"$exists": True}}).to_list(length=500)
        connections = {}
        for config in configs:
            guild_id = int(config["guild_id"])
            connections[guild_id] = {int(value) for value in config.get("connected_guild_ids", [])}

        source_id = after.guild.id
        targets = {
            guild_id for guild_id, connected in connections.items()
            if (guild_id in connections.get(source_id, set()) or source_id in connected)
        }
        targets.discard(source_id)
        if not targets:
            return

        before_roles = {role.id: role for role in before.roles}
        after_roles = {role.id: role for role in after.roles}
        changed = []
        for role_id in added_ids:
            role = after_roles.get(role_id)
            if role and not role.is_default() and not role.managed:
                changed.append((_role_key(role), True))
        for role_id in removed_ids:
            role = before_roles.get(role_id)
            if role and not role.is_default() and not role.managed:
                changed.append((_role_key(role), False))
        if not changed:
            return

        for target_id in targets:
            target_guild = bot.get_guild(target_id)
            if target_guild is None:
                continue
            try:
                target_member = target_guild.get_member(after.id)
                if target_member is None:
                    target_member = await target_guild.fetch_member(after.id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                continue

            if target_member.id != after.id:
                continue

            target_roles = _syncable_guild_roles(target_guild)
            bot_member = target_guild.me
            if bot_member is None or not bot_member.guild_permissions.manage_roles:
                log.warning("Role sync skipped in guild %s: bot lacks Manage Roles", target_id)
                continue
            to_add = []
            to_remove = []
            for role_name, should_have in changed:
                matching_role = target_roles.get(role_name)
                if matching_role is None or matching_role >= bot_member.top_role:
                    continue
                if should_have and matching_role not in target_member.roles:
                    to_add.append(matching_role)
                elif not should_have and matching_role in target_member.roles:
                    to_remove.append(matching_role)

            try:
                if to_add:
                    await target_member.add_roles(*to_add, reason="Connected-server shared role sync")
                if to_remove:
                    await target_member.remove_roles(*to_remove, reason="Connected-server shared role sync")

                for synced_role in to_add + to_remove:
                    await sync_records.update_one(
                        {
                            "guild_id": target_id,
                            "user_id": after.id,
                            "role_name": _role_key(synced_role),
                        },
                        {"$set": {
                            "guild_id": target_id,
                            "source_guild_id": source_id,
                            "user_id": after.id,
                            "username": after.name,
                            "role_name": _role_key(synced_role),
                            "action": "added" if synced_role in to_add else "removed",
                            "updated_at": discord.utils.utcnow(),
                        }},
                        upsert=True,
                    )
                if to_add or to_remove:
                    log.info(
                        "Shared roles synchronized for user %s (%s) from guild %s to guild %s; added=%s removed=%s",
                        after.id, after.name, source_id, target_id,
                        [role.name for role in to_add], [role.name for role in to_remove],
                    )
            except discord.HTTPException:
                log.exception("Could not synchronize shared roles for user %s in guild %s", after.id, target_id)

    bot.add_listener(sync_member_roles, "on_member_update")
