"""Session-authenticated management dashboard API for Noxen.

Required environment variable:
  AUTH_API_URL=https://verification-server-gjqt.onrender.com

Browser dashboard requests use the secure Noxen session cookie. The cookie is
forwarded to the verification service for server-side validation.
"""
import os
import asyncio
import base64
import html
import io
import json
import re
import time
from datetime import datetime, timezone, timedelta
import secrets
from typing import Any
from urllib.parse import urlparse

import aiohttp
import discord
from aiohttp import web

AUTH_API_URL = (os.getenv("AUTH_API_URL") or "https://verification-server-gjqt.onrender.com").rstrip("/")
DASHBOARD_API_BUILD = "cedar-cove-dashboard-role-access-2026-11-30-a6ba50d"
STAFF_ROLE_NAMES = {"owner": "Owner", "co owner": "Co Owner", "admin": "Admin", "administrator": "Admin"}


def setup_staff(bot, get_store, logger):
    bot.staff_dashboard_store = get_store("staff_dashboard_configs")
    if not getattr(bot, "_staff_rank_commands_registered", False):
        staff_group = discord.app_commands.Group(name="staff", description="Staff management, discipline, and leave commands")
        moderation_group = discord.app_commands.Group(name="moderation", description="Server member moderation commands")
        async def _staff_rank_command(interaction, member, action, reason):
            if not interaction.guild or not interaction.user.guild_permissions.manage_roles:
                return await interaction.response.send_message("You need to run this in a server and have Manage Roles permission.", ephemeral=True)
            guild = interaction.guild
            if member.bot or member.id == interaction.user.id:
                return await interaction.response.send_message("Choose another human staff member.", ephemeral=True)
            config = await bot.staff_dashboard_store.get(str(guild.id), {})
            ladder = (((config.get("modules") or {}).get("staff_ladder") or {}).get("items") or [])
            ladder_roles = []
            for item in ladder:
                if isinstance(item, dict) and str(item.get("roleId") or "").isdigit():
                    role = guild.get_role(int(item["roleId"]))
                    if role:
                        ladder_roles.append((item, role))
            if not ladder_roles:
                return await interaction.response.send_message("Set up the staff ladder in the dashboard first.", ephemeral=True)
            me = guild.me
            if not me or not me.guild_permissions.manage_roles or any(role >= me.top_role for _, role in ladder_roles):
                return await interaction.response.send_message("I need Manage Roles and my highest role must be above all staff ladder roles.", ephemeral=True)
            if member.top_role >= me.top_role:
                return await interaction.response.send_message("I cannot manage this member because their highest role is above or equal to mine.", ephemeral=True)
            indexes = [i for i, (_, role) in enumerate(ladder_roles) if role in member.roles]
            current = max(indexes) if indexes else -1
            target_index = current - 1 if action == "promote" else current + 1
            if action == "demote" and current < 0:
                return await interaction.response.send_message("That member does not currently hold a staff ladder role.", ephemeral=True)
            if target_index < 0 or target_index >= len(ladder_roles):
                edge = "highest" if action == "promote" else "lowest"
                return await interaction.response.send_message(f"That member is already at the {edge} rank.", ephemeral=True)
            old_rank = ladder_roles[current][0].get("name", ladder_roles[current][1].name) if current >= 0 else "Not on ladder"
            target_item, target_role = ladder_roles[target_index]
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                remove = [role for _, role in ladder_roles if role in member.roles and role != target_role]
                if remove:
                    await member.remove_roles(*remove, reason=f"Staff {action} by {interaction.user}: {reason}")
                if target_role not in member.roles:
                    await member.add_roles(target_role, reason=f"Staff {action} by {interaction.user}: {reason}")
            except (discord.Forbidden, discord.HTTPException):
                return await interaction.followup.send("Discord could not update the member roles. Check my permissions and role hierarchy.", ephemeral=True)
            word = "promoted" if action == "promote" else "demoted"
            new_rank = target_item.get("name", target_role.name)
            await _update_staff_ladder_post(guild, f"{member.display_name} was {word}: {old_rank} -> {new_rank}")
            await interaction.followup.send(f"{member.mention} was {word} from {old_rank} to {new_rank}.", ephemeral=True)

        @staff_group.command(name="promote", description="Promote a staff member to the next staff rank.")
        @discord.app_commands.describe(member="Staff member", reason="Reason for the promotion")
        async def promote_staff(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
            await _staff_rank_command(interaction, member, "promote", reason[:500])

        @staff_group.command(name="demote", description="Demote a staff member to the next lower staff rank.")
        @discord.app_commands.describe(member="Staff member", reason="Reason for the demotion")
        async def demote_staff(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
            await _staff_rank_command(interaction, member, "demote", reason[:500])


        async def _command_staff_config(guild):
            config = await bot.staff_dashboard_store.get(str(guild.id), {})
            ladder = (((config.get("modules") or {}).get("staff_ladder") or {}).get("items") or [])
            role_ids = [item.get("roleId") for item in ladder if isinstance(item, dict) and item.get("roleId")]
            return config, ladder, role_ids

        def _command_is_staff(member, role_ids):
            return bool(_member_staff_roles(member, role_ids))

        def _command_can_manage(interaction):
            if not interaction.guild or not isinstance(interaction.user, discord.Member):
                return False
            if interaction.guild.owner_id == interaction.user.id:
                return True
            if interaction.user.guild_permissions.administrator or interaction.user.guild_permissions.manage_roles:
                return True
            allowed = {"owner", "co owner", "coowner", "admin", "administrator"}
            return any(re.sub(r"[^a-z0-9]+", " ", role.name.casefold()).strip() in allowed for role in interaction.user.roles)

        def _parse_moderation_duration(value, maximum_seconds):
            match = re.fullmatch(r"\s*(\d+)\s*([smhd])\s*", str(value or "").lower())
            if not match:
                raise ValueError("Use a duration such as 30m, 2h, or 3d.")
            amount = int(match.group(1))
            seconds = amount * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]
            if seconds < 1 or seconds > maximum_seconds:
                raise ValueError("That duration is outside the allowed range.")
            return seconds

        async def _command_suspend_staff(guild, member, record, actor_name, reason):
            normalize = lambda value: re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()
            config, ladder, role_ids = await _command_staff_config(guild)
            staff_roles = [role for role in member.roles if normalize(role.name) in {"owner", "co owner", "coowner", "admin", "administrator", "mod", "moderator", "trial staff", "helper", "socials manager", "staff"} or str(role.id) in {str(x) for x in role_ids}]
            member_role = next((role for role in guild.roles if normalize(role.name) in {"member", "members", "server member", "server members"}), None)
            if not staff_roles or member_role is None:
                return False, "Could not find the staff roles or the server's Member role."
            if not guild.me or not guild.me.guild_permissions.manage_roles:
                return False, "The bot needs Manage Roles permission."
            if member_role >= guild.me.top_role or any(role >= guild.me.top_role for role in staff_roles):
                return False, "Move the bot's highest role above the Member and staff roles."
            removed_ids = [str(role.id) for role in staff_roles]
            try:
                await member.remove_roles(*staff_roles, reason=f"Staff suspended by {actor_name}: {reason or 'Three strikes'}")
                added_member = member_role not in member.roles
                if added_member:
                    await member.add_roles(member_role, reason=f"Staff suspended by {actor_name}")
            except (discord.Forbidden, discord.HTTPException):
                return False, "Discord could not apply the suspension. Check role permissions and hierarchy."
            record["suspended"] = True
            record["suspensionAddedMemberRole"] = added_member
            record["suspension"] = {"reason": reason or "Automatically suspended after three strikes", "by": {"username": actor_name}, "at": int(time.time()), "removedRoleIds": removed_ids, "memberRoleId": str(member_role.id), "pendingInvestigation": True}
            auth_users = bot.auth_db["users"]
            linked_account = await auth_users.find_one({"discordId": str(member.id)}, {"_id": 1})
            if linked_account:
                await auth_users.update_one({"_id": linked_account["_id"]}, {"$set": {"whitelisted": False, "dashboardAccessSuspended": True, "dashboardAccessUpdatedAt": datetime.now(timezone.utc)}})
                await bot.auth_db["sessions"].delete_many({"userId": linked_account["_id"]})
            return True, "Suspended pending investigation."

        async def _sync_staff_punishment(source_guild, source_member, action, actor_name, at, source_record, auto_strike=False):
            configs_collection = getattr(bot, "global_staff_role_configs", None)
            if configs_collection is None:
                return []
            configs = await configs_collection.find({"connected_guild_ids": {"$exists": True}}).to_list(length=500)
            connections = {
                int(item["guild_id"]): {int(value) for value in item.get("connected_guild_ids", [])}
                for item in configs if str(item.get("guild_id", "")).isdigit()
            }
            targets = {
                guild_id for guild_id, connected in connections.items()
                if guild_id in connections.get(source_guild.id, set()) or source_guild.id in connected
            }
            results = []
            for target_id in targets:
                target_guild = bot.get_guild(target_id)
                if target_guild is None:
                    results.append((target_id, False, "Bot is not in the connected server."))
                    continue
                target_member = target_guild.get_member(source_member.id)
                if target_member is None:
                    try:
                        target_member = await target_guild.fetch_member(source_member.id)
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        results.append((target_id, False, "Staff member is not present in the connected server."))
                        continue

                target_records = await bot.staff_management_store.get(str(target_id), {})
                if not isinstance(target_records, dict):
                    target_records = {}
                target_record = target_records.setdefault(str(source_member.id), {
                    "warnings": [], "strikes": [], "loa": None, "suspended": False
                })
                event_id = f"{source_guild.id}:{source_member.id}:{at}:{action}"
                copied = 0

                entries = []
                if action == "warn":
                    warnings = source_record.get("warnings", [])
                    if warnings:
                        entries.append(("warnings", warnings[-1], event_id + ":warning"))
                    if auto_strike and source_record.get("strikes"):
                        entries.append(("strikes", source_record["strikes"][-1], event_id + ":automatic-strike"))
                elif action == "strike" and source_record.get("strikes"):
                    entries.append(("strikes", source_record["strikes"][-1], event_id + ":strike"))

                for key, entry, unique_id in entries:
                    target_record.setdefault(key, [])
                    if not any(item.get("crossServerId") == unique_id for item in target_record[key] if isinstance(item, dict)):
                        target_record[key].append({
                            **entry,
                            "crossServerId": unique_id,
                            "sourceGuildId": str(source_guild.id),
                        })
                        copied += 1

                target_record.setdefault("history", [])
                if not any(item.get("crossServerId") == event_id for item in target_record["history"] if isinstance(item, dict)):
                    target_record["history"].append({
                        "action": action,
                        "by": {"username": actor_name},
                        "at": at,
                        "sourceGuildId": str(source_guild.id),
                        "crossServerId": event_id,
                    })

                must_suspend = bool(source_record.get("suspended")) or len(target_record.get("strikes", [])) >= 3
                if must_suspend and not target_record.get("suspended"):
                    suspension = source_record.get("suspension") if isinstance(source_record.get("suspension"), dict) else {}
                    suspension_reason = suspension.get("reason") or "Automatically suspended after reaching three connected-server strikes"
                    ok, message = await _command_suspend_staff(
                        target_guild, target_member, target_record, actor_name, suspension_reason
                    )
                    if not ok:
                        await bot.staff_management_store.set(str(target_id), target_records)
                        logger.warning(
                            "Cross-server staff suspension could not be applied: source=%s target=%s user=%s reason=%s",
                            source_guild.id, target_id, source_member.id, message,
                        )
                        results.append((target_id, False, message))
                        continue

                await bot.staff_management_store.set(str(target_id), target_records)
                results.append((target_id, True, f"{copied} punishment record(s) copied."))
            return results

        async def _retire_staff_member(guild, member, actor_name, at, source_record):
            configs_collection = getattr(bot, "global_staff_role_configs", None)
            connected = set()
            if configs_collection is not None:
                configs = await configs_collection.find({"connected_guild_ids": {"$exists": True}}).to_list(length=500)
                connections = {
                    int(item["guild_id"]): {int(value) for value in item.get("connected_guild_ids", [])}
                    for item in configs if str(item.get("guild_id", "")).isdigit()
                }
                connected = {
                    guild_id for guild_id, linked in connections.items()
                    if guild_id in connections.get(guild.id, set()) or guild.id in linked
                }
            targets = [guild.id, *sorted(connected - {guild.id})]
            results = []
            for target_id in targets:
                target_guild = bot.get_guild(target_id)
                if target_guild is None:
                    results.append((target_id, False, "Bot is not in the connected server."))
                    continue
                target_member = target_guild.get_member(member.id)
                if target_member is None:
                    try:
                        target_member = await target_guild.fetch_member(member.id)
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        results.append((target_id, False, "Staff member is not present in the connected server."))
                        continue
                _, ladder, role_ids = await _command_staff_config(target_guild)
                staff_roles = [
                    role for role in target_member.roles
                    if str(role.id) in {str(value) for value in role_ids}
                    or re.sub(r"[^a-z0-9]+", " ", role.name.casefold()).strip() in {
                        "owner", "co owner", "coowner", "admin", "administrator",
                        "mod", "moderator", "trial staff", "helper", "socials manager", "staff",
                    }
                ]
                retired_role = discord.utils.get(target_guild.roles, name="Retired Staff")
                me = target_guild.me
                if not me or not me.guild_permissions.manage_roles:
                    results.append((target_id, False, "Bot needs Manage Roles permission."))
                    continue
                if any(role >= me.top_role for role in staff_roles) or (retired_role and retired_role >= me.top_role):
                    results.append((target_id, False, "Move the bot's highest role above the staff and Retired Staff roles."))
                    continue
                try:
                    if staff_roles:
                        await target_member.remove_roles(*staff_roles, reason=f"Staff retirement by {actor_name}")
                    if retired_role and retired_role not in target_member.roles:
                        await target_member.add_roles(retired_role, reason=f"Staff retirement by {actor_name}")
                except (discord.Forbidden, discord.HTTPException):
                    results.append((target_id, False, "Discord could not update the staff roles."))
                    continue
                records = await bot.staff_management_store.get(str(target_id), {})
                if not isinstance(records, dict):
                    records = {}
                target_record = records.setdefault(str(member.id), {
                    "warnings": [], "strikes": [], "loa": None, "suspended": False
                })
                target_record["retired"] = True
                target_record["retirement"] = {
                    "by": {"username": actor_name},
                    "at": at,
                    "sourceGuildId": str(guild.id),
                }
                target_record.setdefault("history", []).append({
                    "action": "retire",
                    "by": {"username": actor_name},
                    "at": at,
                    "sourceGuildId": str(guild.id),
                })
                await bot.staff_management_store.set(str(target_id), records)
                results.append((target_id, True, "Retired."))
            return results

        @staff_group.command(name="action", description="Promote, demote, warn, strike, suspend, or retire a staff member.")
        @discord.app_commands.choices(action=[
            discord.app_commands.Choice(name="Promote", value="promote"),
            discord.app_commands.Choice(name="Demote", value="demote"),
            discord.app_commands.Choice(name="Warn", value="warn"),
            discord.app_commands.Choice(name="Strike", value="strike"),
            discord.app_commands.Choice(name="Suspend", value="suspend"),
            discord.app_commands.Choice(name="Retire", value="retire"),
        ])
        async def staff_action_command(interaction: discord.Interaction, action: discord.app_commands.Choice[str], user: discord.Member):
            if not _command_can_manage(interaction):
                return await interaction.response.send_message("Only the server Owner, Co-Owner, Admin, or a member with Manage Roles can use this command.", ephemeral=True)
            if user.bot or user.id == interaction.user.id:
                return await interaction.response.send_message("Choose another human staff member.", ephemeral=True)
            config, ladder, role_ids = await _command_staff_config(interaction.guild)
            if not _command_is_staff(user, role_ids):
                return await interaction.response.send_message("That member is not on the configured staff team.", ephemeral=True)
            store = getattr(bot, "staff_management_store", None)
            if store is None:
                return await interaction.response.send_message("Staff records are unavailable right now.", ephemeral=True)
            records = await store.get(str(interaction.guild.id), {})
            if not isinstance(records, dict):
                records = {}
            record = records.setdefault(str(user.id), {"warnings": [], "strikes": [], "loa": None, "suspended": False})
            actor_name = interaction.user.display_name
            now = int(time.time())
            selected = action.value
            if selected in {"promote", "demote"}:
                ladder_roles = []
                for item in ladder:
                    role = interaction.guild.get_role(int(item.get("roleId", 0))) if isinstance(item, dict) and str(item.get("roleId", "")).isdigit() else None
                    if role:
                        ladder_roles.append((item, role))
                current = [i for i, (_, role) in enumerate(ladder_roles) if role in user.roles]
                if not ladder_roles:
                    return await interaction.response.send_message("Set up the staff ladder in the dashboard first.", ephemeral=True)
                current_index = max(current) if current else -1
                target_index = current_index - 1 if selected == "promote" else current_index + 1
                if selected == "demote" and current_index < 0:
                    return await interaction.response.send_message("That staff member has no staff ladder rank.", ephemeral=True)
                if target_index < 0 or target_index >= len(ladder_roles):
                    return await interaction.response.send_message("That staff member is already at the end of the staff ladder.", ephemeral=True)
                target_item, target_role = ladder_roles[target_index]
                if not interaction.guild.me.guild_permissions.manage_roles or target_role >= interaction.guild.me.top_role:
                    return await interaction.response.send_message("The bot needs Manage Roles and a higher role than the staff ladder roles.", ephemeral=True)
                old_rank = ladder_roles[current_index][0].get("name", ladder_roles[current_index][1].name) if current_index >= 0 else "Not ranked"
                try:
                    remove = [role for _, role in ladder_roles if role in user.roles and role != target_role]
                    if remove:
                        await user.remove_roles(*remove, reason=f"Staff {selected} by {actor_name}")
                    if target_role not in user.roles:
                        await user.add_roles(target_role, reason=f"Staff {selected} by {actor_name}")
                except (discord.Forbidden, discord.HTTPException):
                    return await interaction.response.send_message("Discord could not update the staff roles. Check the bot's role hierarchy.", ephemeral=True)
                new_rank = target_item.get("name", target_role.name)
                record.setdefault("history", []).append({"action": selected, "by": {"username": actor_name}, "at": now, "rank": new_rank})
                await _update_staff_ladder_post(interaction.guild, f"{user.display_name} was {selected}: {old_rank} -> {new_rank}")
            elif selected in {"warn", "strike"}:
                key = "warnings" if selected == "warn" else "strikes"
                record.setdefault(key, []).append({"by": {"username": actor_name}, "at": now, "reason": "Staff action"})
                auto_strike = False
                if selected == "warn" and len(record["warnings"]) % 3 == 0:
                    record.setdefault("strikes", []).append({"by": {"username": actor_name}, "at": now, "reason": "Automatic strike after three warnings"})
                    auto_strike = True
                auto_suspended = False
                if len(record.get("strikes", [])) >= 3 and not record.get("suspended"):
                    ok, result_message = await _command_suspend_staff(interaction.guild, user, record, actor_name, "Automatically suspended after three strikes; pending investigation")
                    auto_suspended = ok
                    if not ok:
                        await store.set(str(interaction.guild.id), records)
                        return await interaction.response.send_message(f"Strike recorded, but automatic suspension could not be applied: {result_message}", ephemeral=True)
                record.setdefault("history", []).append({"action": selected, "by": {"username": actor_name}, "at": now})
                await store.set(str(interaction.guild.id), records)
                sync_results = await _sync_staff_punishment(
                    interaction.guild, user, selected, actor_name, now, record, auto_strike=auto_strike
                )
                summary = f"{user.display_name} received a {selected}. Warnings: {len(record.get('warnings', []))}; strikes: {len(record.get('strikes', []))}."
                if auto_strike:
                    summary += " Three warnings reached: one automatic strike was added."
                if auto_suspended:
                    summary += " Three strikes reached: the staff member is suspended pending investigation."
                synced = sum(1 for _, ok, _ in sync_results if ok)
                if sync_results:
                    summary += f" Cross-server punishment synced to {synced}/{len(sync_results)} connected server(s)."
                return await interaction.response.send_message(summary, ephemeral=True)
            elif selected == "suspend":
                if record.get("suspended"):
                    return await interaction.response.send_message("That staff member is already suspended.", ephemeral=True)
                ok, result_message = await _command_suspend_staff(interaction.guild, user, record, actor_name, "Manual staff suspension pending investigation")
                if not ok:
                    return await interaction.response.send_message(result_message, ephemeral=True)
                record.setdefault("history", []).append({"action": "suspend", "by": {"username": actor_name}, "at": now})
            elif selected == "retire":
                if record.get("retired"):
                    return await interaction.response.send_message("That staff member is already marked as retired.", ephemeral=True)
                sync_results = await _retire_staff_member(interaction.guild, user, actor_name, now, record)
                source_result = next((result for result in sync_results if result[0] == interaction.guild.id), None)
                if source_result is None or not source_result[1]:
                    reason = source_result[2] if source_result else "The source server could not be updated."
                    return await interaction.response.send_message(f"Retirement could not be completed: {reason}", ephemeral=True)
                message = f"{user.display_name} has been retired. Staff roles were removed in {sum(1 for _, ok, _ in sync_results if ok)}/{len(sync_results)} connected server(s)."
                failed = [f"{target}: {reason}" for target, ok, reason in sync_results if not ok]
                if failed:
                    message += " Some servers could not be updated: " + "; ".join(failed)
                return await interaction.response.send_message(message, ephemeral=True)
            await store.set(str(interaction.guild.id), records)
            sync_results = []
            if selected == "suspend":
                sync_results = await _sync_staff_punishment(
                    interaction.guild, user, selected, actor_name, now, record
                )
            message = f"{user.display_name}: {selected} completed."
            if sync_results:
                synced = sum(1 for _, ok, _ in sync_results if ok)
                message += f" Suspension synced to {synced}/{len(sync_results)} connected server(s)."
            await interaction.response.send_message(message, ephemeral=True)

        @staff_group.command(name="loa", description="Place a staff member on leave of absence.")
        @discord.app_commands.describe(user="Staff member", days="Length of leave in days")
        async def staff_loa_command(interaction: discord.Interaction, user: discord.Member, days: discord.app_commands.Range[int, 1, 90] = 7):
            if not _command_can_manage(interaction):
                return await interaction.response.send_message("You do not have permission to manage staff leave.", ephemeral=True)
            _, _, role_ids = await _command_staff_config(interaction.guild)
            if user.bot or not _command_is_staff(user, role_ids):
                return await interaction.response.send_message("Choose a current staff member.", ephemeral=True)
            store = getattr(bot, "staff_management_store", None)
            records = await store.get(str(interaction.guild.id), {}) if store else {}
            if not isinstance(records, dict):
                records = {}
            record = records.setdefault(str(user.id), {"warnings": [], "strikes": [], "loa": None, "suspended": False})
            now = int(time.time())
            end_at = now + int(days) * 86400
            old = record.get("loa") if isinstance(record.get("loa"), dict) else {}
            record["loa"] = {"active": True, "startAt": now, "endAt": end_at, "by": {"username": interaction.user.display_name}, "history": old.get("history", [])}
            record["loa"]["history"].append({"action": "started", "by": {"username": interaction.user.display_name}, "at": now, "endAt": end_at})
            await store.set(str(interaction.guild.id), records)
            await interaction.response.send_message(f"{user.display_name} is now on LOA for {days} day(s).", ephemeral=True)

        @staff_group.command(name="loa-status", description="Check a staff member's leave of absence status.")
        async def loa_status_command(interaction: discord.Interaction, user: discord.Member):
            if not _command_can_manage(interaction):
                return await interaction.response.send_message("You do not have permission to view staff leave status.", ephemeral=True)
            _, _, role_ids = await _command_staff_config(interaction.guild)
            if not _command_is_staff(user, role_ids):
                return await interaction.response.send_message("Choose a current staff member.", ephemeral=True)
            store = getattr(bot, "staff_management_store", None)
            records = await store.get(str(interaction.guild.id), {}) if store else {}
            record = records.get(str(user.id), {}) if isinstance(records, dict) else {}
            loa = record.get("loa") if isinstance(record.get("loa"), dict) else {}
            state = _loa_state(record)
            if state == "none":
                message = f"{user.display_name} is not currently on LOA."
            elif state == "expired":
                message = f"{user.display_name}'s LOA has expired."
            else:
                remaining = max(0, int(loa.get("endAt", 0)) - int(time.time()))
                message = f"{user.display_name} is on LOA. Time remaining: {remaining // 86400} day(s), {(remaining % 86400) // 3600} hour(s)."
            await interaction.response.send_message(message, ephemeral=True)

        @moderation_group.command(name="ban", description="Ban a member permanently or for a chosen duration.")
        @discord.app_commands.describe(user="Member to ban", duration="Use permanent or a duration such as 1d or 7d", reason="Reason for the ban")
        async def ban_member_command(interaction: discord.Interaction, user: discord.Member, duration: str = "permanent", reason: str = "No reason provided"):
            if not interaction.guild or not interaction.user.guild_permissions.ban_members:
                return await interaction.response.send_message("You need Ban Members permission.", ephemeral=True)
            if user.id == interaction.user.id or user.id == interaction.guild.owner_id:
                return await interaction.response.send_message("You cannot ban yourself or the server owner.", ephemeral=True)
            if not interaction.guild.me or interaction.guild.me.top_role <= user.top_role:
                return await interaction.response.send_message("The bot's highest role must be above the target member.", ephemeral=True)
            temporary_seconds = None
            if duration.strip().lower() != "permanent":
                try:
                    temporary_seconds = _parse_moderation_duration(duration, 365 * 86400)
                except ValueError as exc:
                    return await interaction.response.send_message("Use permanent or a duration such as 1d or 7d. " + str(exc), ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                await user.ban(reason=f"CedarCoveModerator:{interaction.user.id} | {reason[:450]}", delete_message_seconds=0)
                collection = getattr(bot, "temp_bans_collection", None)
                if collection is not None:
                    if temporary_seconds:
                        await collection.update_one(
                            {"guildId": str(interaction.guild.id), "memberId": str(user.id)},
                            {"$set": {"guildId": str(interaction.guild.id), "memberId": str(user.id),
                                      "expiresAt": int(time.time()) + temporary_seconds, "active": True,
                                      "issuedBy": str(interaction.user.id)}},
                            upsert=True,
                        )
                    else:
                        await collection.update_one(
                            {"guildId": str(interaction.guild.id), "memberId": str(user.id), "active": True},
                            {"$set": {"active": False, "cancelledAt": int(time.time())}},
                        )
                elif temporary_seconds:
                    logger.warning("Temporary ban storage is unavailable for guild %s.", interaction.guild.id)
            except (discord.Forbidden, discord.HTTPException):
                return await interaction.followup.send("Discord could not ban that member. Check permissions and role hierarchy.", ephemeral=True)
            label = f"for {duration}" if temporary_seconds else "permanently"
            await _safe_issue_appeal_link(bot, interaction.guild, user, "ban", interaction.user, reason)
            await interaction.followup.send(f"{user.display_name} was banned {label}. Reason: {reason[:500]}", ephemeral=True)

        @moderation_group.command(name="kick", description="Kick a member from this server.")
        @discord.app_commands.describe(user="Member to kick", reason="Reason for the kick")
        async def kick_member_command(interaction: discord.Interaction, user: discord.Member, reason: str = "No reason provided"):
            if not interaction.guild or not interaction.user.guild_permissions.kick_members:
                return await interaction.response.send_message("You need Kick Members permission.", ephemeral=True)
            if user.id == interaction.user.id or user.id == interaction.guild.owner_id:
                return await interaction.response.send_message("You cannot kick yourself or the server owner.", ephemeral=True)
            if not interaction.guild.me or interaction.guild.me.top_role <= user.top_role:
                return await interaction.response.send_message("The bot's highest role must be above the target member.", ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                await user.kick(reason=f"CedarCoveModerator:{interaction.user.id} | {reason[:450]}")
            except (discord.Forbidden, discord.HTTPException):
                return await interaction.followup.send("Discord could not kick that member. Check permissions and role hierarchy.", ephemeral=True)
            await _safe_issue_appeal_link(bot, interaction.guild, user, "kick", interaction.user, reason)
            await interaction.followup.send(f"{user.display_name} was kicked. Reason: {reason[:500]}", ephemeral=True)

        @moderation_group.command(name="warn", description="Warn a non-staff server member.")
        @discord.app_commands.describe(user="Non-staff member to warn", reason="Reason for the warning")
        async def warn_member_command(interaction: discord.Interaction, user: discord.Member, reason: str = "No reason provided"):
            if not interaction.guild or not interaction.user.guild_permissions.moderate_members:
                return await interaction.response.send_message("You need Moderate Members permission.", ephemeral=True)
            _, _, role_ids = await _command_staff_config(interaction.guild)
            if user.bot or _command_is_staff(user, role_ids):
                return await interaction.response.send_message("This command is for non-staff members only. Use /staff-action for staff.", ephemeral=True)
            store = getattr(bot, "member_moderation_store", None)
            records = await store.get(str(interaction.guild.id), {}) if store else {}
            if not isinstance(records, dict):
                records = {}
            record = records.setdefault(str(user.id), {"warnings": []})
            record.setdefault("warnings", []).append({"reason": reason[:500], "by": interaction.user.display_name, "at": int(time.time())})
            await store.set(str(interaction.guild.id), records)
            await interaction.response.send_message(f"{user.display_name} was warned. Reason: {reason[:500]}", ephemeral=True)

        @moderation_group.command(name="mute", description="Timeout a member for a chosen duration.")
        @discord.app_commands.describe(user="Member to timeout", duration="Use a duration such as 30m, 2h, or 7d (maximum 28d)", reason="Reason for the mute")
        async def mute_staff_command(interaction: discord.Interaction, user: discord.Member, duration: str = "1h", reason: str = "No reason provided"):
            if not interaction.guild or not interaction.user.guild_permissions.moderate_members:
                return await interaction.response.send_message("You need Moderate Members permission.", ephemeral=True)
            if user.bot or user.id == interaction.user.id:
                return await interaction.response.send_message("Choose another human member.", ephemeral=True)
            if not interaction.guild.me or interaction.guild.me.top_role <= user.top_role:
                return await interaction.response.send_message("The bot's highest role must be above the target member.", ephemeral=True)
            try:
                duration_seconds = _parse_moderation_duration(duration, 28 * 86400)
            except ValueError as exc:
                return await interaction.response.send_message("Use a duration such as 30m, 2h, or 7d. " + str(exc), ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                await user.timeout(datetime.now(timezone.utc) + timedelta(seconds=duration_seconds), reason=f"CedarCoveModerator:{interaction.user.id} | {reason[:450]}")
            except (discord.Forbidden, discord.HTTPException):
                return await interaction.followup.send("Discord could not timeout that member. Check permissions and role hierarchy.", ephemeral=True)
            await _safe_issue_appeal_link(bot, interaction.guild, user, "mute", interaction.user, reason)
            await interaction.followup.send(f"{user.display_name} was muted for {duration}. Reason: {reason[:500]}", ephemeral=True)

        @moderation_group.command(name="unmute", description="Remove a timeout from a member.")
        @discord.app_commands.describe(user="Member to unmute", reason="Reason for removing the mute")
        async def unmute_staff_command(interaction: discord.Interaction, user: discord.Member, reason: str = "No reason provided"):
            if not interaction.guild or not interaction.user.guild_permissions.moderate_members:
                return await interaction.response.send_message("You need Moderate Members permission.", ephemeral=True)
            if user.bot:
                return await interaction.response.send_message("Choose a human member.", ephemeral=True)
            try:
                await user.timeout(None, reason=f"CedarCoveModerator:{interaction.user.id} | {reason[:450]}")
            except (discord.Forbidden, discord.HTTPException):
                return await interaction.response.send_message("Discord could not remove that timeout.", ephemeral=True)
            await interaction.response.send_message(f"{user.display_name} was unmuted. Reason: {reason[:500]}", ephemeral=True)

        bot.tree.add_command(staff_group)
        bot.tree.add_command(moderation_group)
        bot._staff_rank_commands_registered = True

    bot.staff_dashboard_audit_store = get_store("staff_dashboard_audit")
    bot.role_nicknames_store = get_store("role_nicknames")
    bot.audit_log_cursor_store = get_store("audit_log_cursors")
    bot.verification_pending_store = get_store("verification_pending")
    class VerificationView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="Verify", style=discord.ButtonStyle.success, emoji="✅", custom_id="cedar_cove:verify")
        async def verify_button(self, interaction: discord.Interaction, button: discord.ui.Button):
            if not interaction.guild or not isinstance(interaction.user, discord.Member):
                return await interaction.response.send_message("Use this button inside the server.", ephemeral=True)
            config = await bot.staff_dashboard_store.get(str(interaction.guild.id), {})
            module = ((config.get("modules") or {}).get("verification") or {})
            if not module.get("enabled"):
                return await interaction.response.send_message("Verification is currently unavailable. Please contact staff.", ephemeral=True)
            verified_id = str(module.get("verifiedRoleId") or "")
            unverified_id = str(module.get("unverifiedRoleId") or "")
            verified_role = interaction.guild.get_role(int(verified_id)) if verified_id.isdigit() else None
            unverified_role = interaction.guild.get_role(int(unverified_id)) if unverified_id.isdigit() else None
            if verified_role is None:
                return await interaction.response.send_message("The verified role is not configured. Please contact staff.", ephemeral=True)
            member = interaction.user
            if verified_role in member.roles:
                return await interaction.response.send_message("You are already verified. Welcome to Cedar Cove!", ephemeral=True)
            try:
                await member.add_roles(verified_role, reason="Completed Cedar Cove verification")
                if unverified_role and unverified_role in member.roles:
                    await member.remove_roles(unverified_role, reason="Completed Cedar Cove verification")
                pending = getattr(bot, "verification_pending_store", None)
                if pending:
                    await pending.delete(f"{interaction.guild.id}:{member.id}")
            except discord.Forbidden:
                return await interaction.response.send_message("I cannot assign the verification roles. Please contact staff.", ephemeral=True)
            except discord.HTTPException:
                return await interaction.response.send_message("Discord could not complete verification. Please try again.", ephemeral=True)
            await interaction.response.send_message("✅ You are verified! Welcome to Cedar Cove.", ephemeral=True)

    bot.verification_view_cls = VerificationView
    if not getattr(bot, "_verification_view_registered", False):
        async def _register_verification_view():
            if not getattr(bot, "_verification_view_added", False):
                bot.add_view(VerificationView())
                bot._verification_view_added = True
        bot.add_listener(_register_verification_view, "on_ready")
        bot._verification_view_registered = True

    if not getattr(bot, "_role_nickname_listener_added", False):
        bot.add_listener(_role_nickname_member_update, "on_member_update")
        bot._role_nickname_listener_added = True
    if not getattr(bot, "_verification_member_join_listener_added", False):
        bot.add_listener(_verification_member_join, "on_member_join")
        bot._verification_member_join_listener_added = True
    if not getattr(bot, "_verification_text_listener_added", False):
        bot.add_listener(_verification_text_message, "on_message")
        bot._verification_text_listener_added = True
    if not getattr(bot, "_welcome_leave_listeners_added", False):
        bot.add_listener(_welcome_leave_member_join, "on_member_join")
        bot.add_listener(_welcome_leave_member_remove, "on_member_remove")
        bot._welcome_leave_listeners_added = True
    bot.staff_dashboard_logger = logger
    listeners = [
        (_dashboard_log_raw_message_delete, 'on_raw_message_delete'), (_dashboard_log_message_edit, 'on_message_edit'),
        (_dashboard_log_channel_create, 'on_guild_channel_create'), (_dashboard_log_channel_delete, 'on_guild_channel_delete'),
        (_dashboard_log_channel_update, 'on_guild_channel_update'), (_dashboard_log_role_create, 'on_guild_role_create'),
        (_dashboard_log_role_delete, 'on_guild_role_delete'), (_dashboard_log_role_update, 'on_guild_role_update'),
        (_dashboard_log_member_join, 'on_member_join'), (_dashboard_log_member_leave, 'on_member_remove'),
        (_dashboard_log_member_ban, 'on_member_ban'), (_dashboard_log_member_unban, 'on_member_unban'),
        (_dashboard_log_member_update, 'on_member_update'), (_dashboard_log_voice_state_update, 'on_voice_state_update'),
        (_dashboard_honeypot_message, 'on_message'),
    ]
    for listener, event_name in listeners:
        marker = '_dashboard_listener_' + event_name
        if not getattr(bot, marker, False):
            bot.add_listener(listener, event_name)
            setattr(bot, marker, True)
    for listener, event_name, marker in (
        (_appeal_member_ban, "on_member_ban", "_appeal_ban_listener_added"),
        (_appeal_member_remove, "on_member_remove", "_appeal_kick_listener_added"),
        (_appeal_member_update, "on_member_update", "_appeal_timeout_listener_added"),
        (_appeal_escalation_join, "on_member_join", "_appeal_escalation_join_listener_added"),
    ):
        if not getattr(bot, marker, False):
            bot.add_listener(listener, event_name)
            setattr(bot, marker, True)
    if not getattr(bot, '_audit_log_reader_listener_added', False):
        async def _start_audit_log_reader():
            if not getattr(bot, '_audit_log_reader_task_started', False):
                bot._audit_log_reader_task = asyncio.create_task(_audit_log_reader_loop(bot))
                bot._audit_log_reader_task_started = True
        bot.add_listener(_start_audit_log_reader, 'on_ready')
        bot._audit_log_reader_listener_added = True
    if not getattr(bot, "_verification_enforcement_listener_added", False):
        async def _start_verification_enforcement():
            if not getattr(bot, "_verification_enforcement_task_started", False):
                bot._verification_enforcement_task = asyncio.create_task(_verification_enforcement_loop(bot))
                bot._verification_enforcement_task_started = True
        bot.add_listener(_start_verification_enforcement, "on_ready")
        bot._verification_enforcement_listener_added = True
    if not getattr(bot, '_verification_refresh_listener_added', False):
        async def _start_verification_refresh():
            if not getattr(bot, '_verification_refresh_task_started', False):
                bot._verification_refresh_task = asyncio.create_task(_verification_refresh_loop(bot))
                bot._verification_refresh_task_started = True
        bot.add_listener(_start_verification_refresh, 'on_ready')
        bot._verification_refresh_listener_added = True



async def _audit_log_reader_loop(bot):
    """Stream fresh Discord audit entries quickly with SCNX-inspired embeds."""
    await bot.wait_until_ready()
    cursors = getattr(bot, "audit_log_cursor_store", None)
    logger = getattr(bot, "staff_dashboard_logger", None) or __import__("logging").getLogger("mega_bot.audit")
    action_styles = {
        "ban": ("🔨", discord.Color.red()),
        "kick": ("👢", discord.Color.red()),
        "unban": ("🔓", discord.Color.green()),
        "member_update": ("👤", discord.Color.orange()),
        "member_role_update": ("🎭", discord.Color.blurple()),
        "role_create": ("🆕", discord.Color.green()),
        "role_delete": ("🗑️", discord.Color.red()),
        "role_update": ("📝", discord.Color.orange()),
        "channel_create": ("📁", discord.Color.green()),
        "channel_delete": ("🗑️", discord.Color.red()),
        "channel_update": ("📝", discord.Color.orange()),
        "message_delete": ("🗑️", discord.Color.red()),
        "message_bulk_delete": ("🧹", discord.Color.red()),
        "overwrite_create": ("🔐", discord.Color.green()),
        "overwrite_update": ("🔐", discord.Color.orange()),
        "overwrite_delete": ("🔐", discord.Color.red()),
        "webhook_create": ("🔗", discord.Color.green()),
        "webhook_delete": ("🔗", discord.Color.red()),
        "webhook_update": ("🔗", discord.Color.orange()),
        "invite_create": ("✉️", discord.Color.green()),
        "invite_delete": ("✉️", discord.Color.red()),
    }
    change_labels = {
        "name": "Name", "nick": "Nickname", "topic": "Topic", "bitrate": "Bitrate",
        "slowmode_delay": "Slowmode", "rtc_region": "Region", "nsfw": "Age restricted",
        "hoist": "Displayed separately", "mentionable": "Mentionable", "permissions": "Permissions",
        "color": "Color", "position": "Position", "communication_disabled_until": "Timeout",
        "deaf": "Server deafened", "mute": "Server muted",
    }
    while not bot.is_closed():
        for guild in list(bot.guilds):
            try:
                settings = await _dashboard_module(bot, guild.id, "logging")
                me = guild.me
                if not me or not me.guild_permissions.view_audit_log:
                    continue

                cursor_key = str(guild.id)
                cursor = await cursors.get(cursor_key, None) if cursors else None
                cursor_text = str(cursor).strip() if cursor is not None else ""
                if not cursor_text.isdigit():
                    newest = None
                    async for entry in guild.audit_logs(limit=1):
                        newest = entry
                        break
                    if newest is not None and cursors:
                        await cursors.set(cursor_key, str(newest.id))
                        logger.info("Audit cursor initialized (no history replay): guild=%s cursor=%s", guild.id, newest.id)
                    elif cursor is not None:
                        logger.warning("Invalid audit cursor reset: guild=%s value=%r", guild.id, cursor)
                        if cursors:
                            await cursors.set(cursor_key, "")
                    continue

                cursor_id = int(cursor_text)
                entries = []
                async for entry in guild.audit_logs(limit=100):
                    if entry.id <= cursor_id:
                        break
                    entries.append(entry)
                entries.reverse()

                for entry in entries:
                    action_key = getattr(entry.action, "name", str(entry.action)).lower().replace(" ", "_")
                    event_key = {
                        "ban": "memberBan", "unban": "memberUnban",
                        "kick": "moderationActions", "member_update": "moderationActions",
                        "member_role_update": "memberRoleUpdate",
                        "role_create": "roleCreate", "role_delete": "roleDelete", "role_update": "roleUpdate",
                        "channel_create": "channelCreate", "channel_delete": "channelDelete", "channel_update": "channelUpdate",
                        "message_delete": "messageDelete",
                    }.get(action_key)
                    events = settings.get("events") if isinstance(settings.get("events"), dict) else {}
                    event_settings = events.get(event_key) if event_key and isinstance(events.get(event_key), dict) else {}
                    if event_key and not event_settings.get("enabled", settings.get(event_key + "Enabled", True)):
                        continue
                    channel_id = str(
                        event_settings.get("channelId")
                        or (settings.get(event_key + "ChannelId") if event_key else "")
                        or settings.get("channelId")
                        or settings.get("logChannelId")
                        or ""
                    )
                    channel = guild.get_channel(int(channel_id)) if channel_id.isdigit() else None
                    if not isinstance(channel, discord.TextChannel):
                        continue
                    perms = channel.permissions_for(me)
                    if not perms or not perms.view_channel or not perms.send_messages or not perms.embed_links:
                        continue
                    emoji, color = action_styles.get(action_key, ("📋", discord.Color.blurple()))
                    action = action_key.replace("_", " ").title()
                    actor = entry.user
                    try:
                        # Some Discord audit entries (notably malformed role entries)
                        # can have no target ID. discord.py's lazy target converter
                        # calls int(None) for those records, so keep the log reader alive.
                        target = entry.target
                    except (TypeError, ValueError, AttributeError):
                        target = None
                        logger.debug(
                            "Skipping invalid audit target: guild=%s entry=%s action=%s target_id=%r",
                            guild.id, entry.id, action_key, getattr(entry, "target_id", None),
                        )
                    embed = discord.Embed(
                        title=f"{emoji} {action}",
                        color=color,
                        timestamp=entry.created_at,
                    )
                    embed.set_author(
                        name=str(actor) if actor else "Unknown moderator",
                        icon_url=actor.display_avatar.url if actor else (guild.icon.url if guild.icon else None),
                    )

                    # Resolve Discord targets to readable names instead of showing
                    # discord.Object's raw Python representation in the log.
                    changes = getattr(entry, "changes", None)
                    change_before = getattr(changes, "before", None)
                    change_after = getattr(changes, "after", None)
                    target_id = getattr(target, "id", None) or getattr(entry, "target_id", None)
                    target_name = None
                    target_mention = getattr(target, "mention", None) if target is not None else None
                    if target is not None:
                        target_name = (
                            getattr(target, "display_name", None)
                            or getattr(target, "name", None)
                        )
                    if not target_name:
                        target_name = (
                            getattr(change_after, "name", None)
                            or getattr(change_before, "name", None)
                        )
                    if not target_name and target_id:
                        resolved = (
                            guild.get_member(int(target_id))
                            or guild.get_role(int(target_id))
                            or guild.get_channel(int(target_id))
                        )
                        if resolved is not None:
                            target_name = getattr(resolved, "display_name", None) or getattr(resolved, "name", None)
                            target_mention = getattr(resolved, "mention", None)
                    if target_name or target_id:
                        target_value = target_mention or target_name or "Unknown target"
                        if not target_mention and not target_name and target_id:
                            target_value += f" (ID: {target_id})"
                        embed.add_field(name="Target", value=target_value[:1024], inline=False)

                    if actor:
                        moderator_value = actor.mention
                    elif entry.user_id:
                        moderator_value = f"Unknown moderator (ID: {entry.user_id})"
                    else:
                        moderator_value = "Unknown moderator"
                    embed.add_field(name="By", value=moderator_value[:1024], inline=False)

                    if entry.reason:
                        embed.add_field(name="Reason", value=str(entry.reason)[:1024], inline=False)

                    details = []
                    # discord.py exposes AuditLogChanges as an object, not an iterable.
                    # Read its known before/after attributes safely.
                    change_keys = (
                        "name", "nick", "topic", "bitrate", "slowmode_delay", "rtc_region",
                        "nsfw", "hoist", "mentionable", "permissions", "color", "position",
                        "communication_disabled_until", "deaf", "mute", "roles", "channel",
                        "overwrites", "type", "icon", "owner_id", "afk_timeout",
                        "verification_level", "default_notifications", "content_filter",
                    )
                    if changes is not None:
                        for key in change_keys:
                            before = getattr(getattr(changes, "before", None), key, None)
                            after = getattr(getattr(changes, "after", None), key, None)
                            if before is None and after is None:
                                continue
                            label = change_labels.get(key, key.replace("_", " ").title() or "Updated")
                            before_text = str(before)[:250] if before is not None else "—"
                            after_text = str(after)[:250] if after is not None else "—"
                            details.append(f"**{label}:** {before_text} → {after_text}")
                        role_changes = getattr(changes, "roles", None)
                        if role_changes:
                            details.append("**Roles:** " + str(role_changes)[:500])
                    if details:
                        embed.add_field(name="What changed", value="\\n".join(details)[:1024], inline=False)
                    embed.set_footer(text=f"{guild.name} • Noxen Logs", icon_url=None)
                    try:
                        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                    except (discord.Forbidden, discord.HTTPException) as exc:
                        logger.warning("Audit delivery failed: guild=%s channel=%s entry=%s error=%s", guild.id, channel.id, entry.id, exc)
                        break

                    # Forward the log embed through the actual /connect channel link.
                    # /connect stores one-way channel routes in cross_server_channel_links;
                    # guild role links are unrelated to channel message forwarding.
                    channel_links = getattr(bot, "cross_server_channel_links", None)
                    if channel_links is not None:
                        try:
                            links = await channel_links.find({
                                "source_channel_id": channel.id,
                                "source_guild_id": guild.id,
                                "enabled": True,
                            }).to_list(length=100)
                            for link in links:
                                destination_id = int(link.get("target_channel_id") or 0)
                                destination = bot.get_channel(destination_id)
                                if destination is None and destination_id:
                                    try:
                                        destination = await bot.fetch_channel(destination_id)
                                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                                        logger.warning(
                                            "Connected log destination unavailable: source_guild=%s source_channel=%s destination_channel=%s",
                                            guild.id, channel.id, destination_id,
                                        )
                                        continue
                                if not isinstance(destination, discord.TextChannel):
                                    continue
                                destination_guild = destination.guild
                                destination_me = destination_guild.me
                                if destination_me is None:
                                    continue
                                destination_perms = destination.permissions_for(destination_me)
                                if not (destination_perms.view_channel and destination_perms.send_messages and destination_perms.embed_links):
                                    logger.warning(
                                        "Connected log destination lacks permissions: guild=%s channel=%s",
                                        destination_guild.id, destination.id,
                                    )
                                    continue
                                forwarded = embed.copy()
                                forwarded.set_footer(text=f"Forwarded from {guild.name} • Noxen Logs")
                                await destination.send(
                                    embed=forwarded,
                                    allowed_mentions=discord.AllowedMentions.none(),
                                )
                                logger.info(
                                    "Forwarded audit log: source_guild=%s source_channel=%s destination_guild=%s destination_channel=%s entry=%s",
                                    guild.id, channel.id, destination_guild.id, destination.id, entry.id,
                                )
                        except Exception:
                            logger.exception(
                                "Connected-channel audit forwarding failed: guild=%s channel=%s entry=%s",
                                guild.id, channel.id, entry.id,
                            )

                    if cursors:
                        await cursors.set(cursor_key, str(entry.id))
            except discord.Forbidden:
                logger.warning("Cannot read Discord audit log: guild=%s; grant View Audit Log", guild.id)
            except (discord.HTTPException, ValueError, TypeError) as exc:
                logger.exception("Audit reader failed for guild=%s; full traceback follows", guild.id)
            except Exception:
                logger.exception("Unexpected audit reader error for guild=%s", guild.id)
        await asyncio.sleep(2)


async def _dashboard_module(bot, guild_id, name):
    store = getattr(bot, 'staff_dashboard_store', None)
    if store is None:
        return {}
    config = await store.get(str(guild_id), {})
    module = ((config.get('modules') or {}).get(name) or {})
    if name == 'logging':
        module = dict(module)
        events = module.get('events') or {}
        if isinstance(events, dict):
            for event_key, event_settings in events.items():
                if not isinstance(event_settings, dict):
                    continue
                if 'enabled' in event_settings:
                    module[event_key + 'Enabled'] = bool(event_settings.get('enabled'))
                if event_settings.get('channelId') is not None:
                    module[event_key + 'ChannelId'] = str(event_settings.get('channelId') or '')
    return module

async def _log_event(guild, event_key, title, description):
    """Send a single polished SCNX-style event embed to the configured log channel."""
    bot = guild._state._get_client()
    settings = await _dashboard_module(bot, guild.id, 'logging')
    logger = getattr(bot, 'staff_dashboard_logger', None) or __import__('logging').getLogger('mega_bot.audit')
    events = settings.get('events') if isinstance(settings.get('events'), dict) else {}
    event_settings = events.get(event_key) if isinstance(events.get(event_key), dict) else {}
    enabled = event_settings.get('enabled', settings.get(event_key + 'Enabled', True))
    if not enabled:
        return
    channel_id = str(
        event_settings.get('channelId')
        or settings.get(event_key + 'ChannelId')
        or settings.get('channelId')
        or settings.get('logChannelId')
        or ''
    )
    channel = guild.get_channel(int(channel_id)) if channel_id.isdigit() else None
    if not isinstance(channel, discord.TextChannel):
        logger.info('Audit event skipped: guild=%s event=%s; no valid log channel configured', guild.id, event_key)
        return
    me = guild.me
    perms = channel.permissions_for(me) if me else None
    if not perms or not perms.send_messages or not perms.embed_links:
        logger.warning('Audit destination permission issue: guild=%s event=%s channel=%s send_messages=%s embed_links=%s', guild.id, event_key, channel.id, bool(perms and perms.send_messages), bool(perms and perms.embed_links))
        return

    event_styles = {
        'messageDelete': ('🗑️', discord.Color.red()),
        'messageEdit': ('✏️', discord.Color.orange()),
        'channelCreate': ('📁', discord.Color.green()),
        'channelDelete': ('🗑️', discord.Color.red()),
        'channelUpdate': ('📝', discord.Color.orange()),
        'roleCreate': ('🆕', discord.Color.green()),
        'roleDelete': ('🗑️', discord.Color.red()),
        'roleUpdate': ('📝', discord.Color.orange()),
        'memberJoin': ('📥', discord.Color.green()),
        'memberLeave': ('📤', discord.Color.orange()),
        'memberBan': ('🔨', discord.Color.red()),
        'memberUnban': ('🔓', discord.Color.green()),
        'memberUpdate': ('👤', discord.Color.blurple()),
        'nicknameUpdate': ('🏷️', discord.Color.orange()),
        'memberRoleUpdate': ('🎭', discord.Color.blurple()),
        'voiceUpdate': ('🔊', discord.Color.blurple()),
        'moderationActions': ('⚖️', discord.Color.orange()),
    }
    emoji, color = event_styles.get(event_key, ('📋', discord.Color.blurple()))

    # Give every event-based log the same compact, mobile-friendly layout.
    # Some older listeners pass literal "\\n" sequences, so normalize both forms.
    clean_description = str(description or "").replace("\\\\n", "\\n").replace("\\r", "")
    embed = discord.Embed(
        title=f"{emoji} {str(title).strip()}",
        color=color,
        timestamp=discord.utils.utcnow(),
    )
    if guild.icon:
        embed.set_author(name=guild.name, icon_url=guild.icon.url)
    else:
        embed.set_author(name=guild.name)

    hidden_id_labels = {"message id", "channel id", "role id", "member id", "user id"}
    for raw_line in clean_description.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if ":" in line:
            label, value = line.split(":", 1)
            label = label.strip().strip("*")
            value = value.strip()
        else:
            label, value = "Details", line
        if label.casefold() in hidden_id_labels:
            continue
        # Remove noisy numeric IDs appended to names, while keeping useful names.
        value = re.sub(r"\s*\(\d{15,22}\)", "", value)
        value = value.strip() or "—"
        if len(value) > 1000:
            value = value[:997] + "..."
        embed.add_field(name=label[:256] or "Details", value=value, inline=False)

    if not embed.fields:
        embed.description = "No additional details."
    embed.set_footer(text=f"{guild.name} • Noxen Logs")
    try:
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        logger.info('Audit event delivered: guild=%s event=%s channel=%s', guild.id, event_key, channel.id)
    except discord.Forbidden as exc:
        logger.error('Audit event forbidden: guild=%s event=%s channel=%s error=%s', guild.id, event_key, channel.id, exc)
    except discord.HTTPException as exc:
        logger.error('Audit event failed: guild=%s event=%s channel=%s status=%s error=%s', guild.id, event_key, channel.id, exc.status, exc)

async def _dashboard_honeypot_message(message):
    if message.guild is None or message.author.bot or not isinstance(message.author, discord.Member): return
    bot = message.guild._state._get_client()
    module = await _dashboard_module(bot, message.guild.id, 'honeypot')
    if not module.get('enabled') or str(message.channel.id) != str(module.get('channelId') or ''): return
    if message.author.id == message.guild.owner_id:
        try:
            await message.delete()
        except (discord.Forbidden, discord.HTTPException):
            pass
        try:
            await message.channel.send(
                f"❌ {message.author.mention}, the server owner cannot be banned by the honeypot.",
                delete_after=10,
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
        except (discord.Forbidden, discord.HTTPException):
            pass
        return
    if message.author.guild_permissions.administrator: return
    reason = 'Cedar Cove honeypot: message sent in the configured trap channel'
    punishment = str(module.get('punishment') or 'ban').lower()
    try:
        try:
            await message.delete()
        except (discord.Forbidden, discord.HTTPException) as exc:
            log = getattr(bot, 'staff_dashboard_logger', None)
            if log:
                log.warning('Honeypot could not delete trap message %s: %s', message.id, exc)
        if punishment == 'kick':
            await message.author.kick(reason=reason); action = 'kick'
        elif punishment == 'softban':
            await message.guild.ban(message.author, reason=reason, delete_message_seconds=0)
            await message.guild.unban(discord.Object(id=message.author.id), reason='Honeypot softban complete'); action = 'softban'
        elif punishment == 'mute':
            from datetime import timedelta
            duration = max(1, min(40320, int(module.get('durationMinutes') or 60)))
            await message.author.timeout(discord.utils.utcnow() + timedelta(minutes=duration), reason=reason); action = 'timeout'
        else:
            await message.author.ban(reason=reason, delete_message_seconds=0); action = 'ban'
        store = getattr(bot, 'staff_dashboard_store', None)
        if store is not None:
            config = await store.get(str(message.guild.id), {})
            hp = config.setdefault('modules', {}).setdefault('honeypot', {})
            hp['banCount'] = int(hp.get('banCount') or 0) + (1 if action in {'ban', 'softban'} else 0)
            hp['actionCount'] = int(hp.get('actionCount') or 0) + 1
            await store.set(str(message.guild.id), config)
    except (discord.Forbidden, discord.HTTPException, ValueError) as exc:
        log = getattr(bot, 'staff_dashboard_logger', None)
        if log: log.warning('Honeypot punishment failed: %s', exc)

async def _dashboard_log_raw_message_delete(payload):
    cached = getattr(payload, 'cached_message', None)
    state = getattr(cached, '_state', None) or getattr(payload, '_state', None)
    bot = state._get_client() if state and hasattr(state, '_get_client') else None
    guild_id = getattr(payload, 'guild_id', None)
    guild = bot.get_guild(guild_id) if bot and guild_id else None
    logger = getattr(bot, 'staff_dashboard_logger', None) if bot else None
    logger = logger or __import__('logging').getLogger('mega_bot.audit')

    if guild is None:
        logger.warning(
            'Message delete received but guild/client could not be resolved: guild=%s channel=%s message=%s',
            guild_id, getattr(payload, 'channel_id', None), getattr(payload, 'message_id', None)
        )
        return

    if cached is not None and getattr(getattr(cached, 'author', None), 'bot', False):
        return

    channel = guild.get_channel(getattr(payload, 'channel_id', 0))
    channel_name = channel.mention if channel else f"channel {getattr(payload, 'channel_id', 'unknown')}"
    message_id = getattr(payload, 'message_id', 'unknown')
    if cached is not None:
        author = getattr(cached, 'author', None)
        author_text = f"{author} ({getattr(author, 'id', 'unknown')})" if author else "Unknown author"
        content = getattr(cached, 'content', '') or '[no text]'
        description = (
            f"Author: {author_text}\\nChannel: {channel_name}\\n"
            f"Message ID: {message_id}\\nContent: {content[:2500]}"
        )
    else:
        description = (
            f"Message deleted\\nChannel: {channel_name}\\nMessage ID: {message_id}\\n"
            "Content was not cached; Discord does not provide the deleted message body."
        )

    logger.info(
        'MESSAGE DELETE EVENT RECEIVED | guild=%s | channel=%s | message=%s | cached=%s',
        guild.id, getattr(payload, 'channel_id', None), message_id, cached is not None
    )
    try:
        await _log_event(guild, 'messageDelete', 'Message deleted', description)
    except Exception:
        logger.exception('Message-delete audit delivery crashed: guild=%s message=%s', guild.id, message_id)

async def _dashboard_log_message_edit(before, after):
    if after.guild and not after.author.bot and before.content != after.content: await _log_event(after.guild, 'messageEdit', 'Message edited', 'Author: {} ({})\nChannel: {}\nBefore: {}\nAfter: {}'.format(after.author, after.author.id, after.channel.mention, (before.content or '[empty]')[:1200], (after.content or '[empty]')[:1200]))
async def _dashboard_log_channel_create(channel):
    if channel.guild: await _log_event(channel.guild, 'channelCreate', 'Channel created', '{} ({})'.format(channel.name, channel.id))
async def _dashboard_log_channel_delete(channel):
    if channel.guild: await _log_event(channel.guild, 'channelDelete', 'Channel deleted', '{} ({})'.format(channel.name, channel.id))
async def _dashboard_log_channel_update(before, after):
    if after.guild and (before.name != after.name or before.category_id != after.category_id or getattr(before, 'topic', None) != getattr(after, 'topic', None) or getattr(before, 'slowmode_delay', None) != getattr(after, 'slowmode_delay', None) or getattr(before, 'nsfw', None) != getattr(after, 'nsfw', None)): await _log_event(after.guild, 'channelUpdate', 'Channel updated', 'Name: {} -> {}\\nCategory: {} -> {}\\nTopic: {} -> {}\\nSlowmode: {} -> {}\\nAge restricted: {} -> {}\\nChannel ID: {}'.format(before.name, after.name, getattr(before.category, 'name', 'None'), getattr(after.category, 'name', 'None'), getattr(before.topic, None) or '[none]', getattr(after.topic, None) or '[none]', getattr(before.slowmode_delay, 0), getattr(after.slowmode_delay, 0), getattr(before.nsfw, False), getattr(after.nsfw, False), after.id))
async def _dashboard_log_role_create(role):
    await _log_event(role.guild, 'roleCreate', 'Role created', '{} ({})'.format(role.name, role.id))
async def _dashboard_log_role_delete(role):
    await _log_event(role.guild, 'roleDelete', 'Role deleted', '{} ({})'.format(role.name, role.id))
async def _dashboard_log_role_update(before, after):
    if before.name != after.name or before.permissions != after.permissions or before.color != after.color or before.hoist != after.hoist or before.mentionable != after.mentionable or before.position != after.position: await _log_event(after.guild, 'roleUpdate', 'Role updated', 'Name: {} -> {}\\nPermissions changed: {}\\nColor: {} -> {}\\nDisplayed separately: {} -> {}\\nMentionable: {} -> {}\\nPosition: {} -> {}\\nRole ID: {}'.format(before.name, after.name, before.permissions != after.permissions, before.color, after.color, before.hoist, after.hoist, before.mentionable, after.mentionable, before.position, after.position, after.id))
async def _dashboard_log_voice_state_update(member, before, after):
    if member.bot:
        return
    before_channel = getattr(before, "channel", None)
    after_channel = getattr(after, "channel", None)
    if before_channel == after_channel and before.self_mute == after.self_mute and before.self_deaf == after.self_deaf:
        return
    before_name = before_channel.mention if before_channel else "Not connected"
    after_name = after_channel.mention if after_channel else "Not connected"
    description = (
        f"Member: {member} ({member.id})\\n"
        f"Channel: {before_name} → {after_name}\\n"
        f"Self mute: {before.self_mute} → {after.self_mute}\\n"
        f"Self deaf: {before.self_deaf} → {after.self_deaf}"
    )
    await _log_event(member.guild, "voiceUpdate", "Voice state updated", description)

async def _dashboard_log_member_join(member):
    if not member.bot: await _log_event(member.guild, 'memberJoin', 'Member joined', '{} ({})'.format(member, member.id))
async def _dashboard_log_member_leave(member):
    if not member.bot: await _log_event(member.guild, 'memberLeave', 'Member left', '{} ({})'.format(member, member.id))
async def _dashboard_log_member_ban(guild, user):
    await _log_event(guild, 'memberBan', 'Member banned', '{} ({})'.format(user, user.id))
async def _dashboard_log_member_unban(guild, user):
    await _log_event(guild, 'memberUnban', 'Member unbanned', '{} ({})'.format(user, user.id))
async def _update_staff_ladder_post(guild, event_text="Staff roster updated"):
    bot = guild._state._get_client()
    store = getattr(bot, "staff_dashboard_store", None)
    if store is None:
        return
    config = await store.get(str(guild.id), {})
    modules = config.get("modules") or {}
    ladder = ((modules.get("staff_ladder") or {}).get("items") or [])
    settings = modules.get("staff_actions") or {}
    channel_id = str(settings.get("staffLadderAnnouncementChannelId") or "")
    channel = guild.get_channel(int(channel_id)) if channel_id.isdigit() else None
    if not isinstance(channel, discord.TextChannel):
        return

    ranks = []
    role_tokens = {}
    for item in ladder:
        if not isinstance(item, dict):
            continue
        rid = str(item.get("roleId") or "")
        role = guild.get_role(int(rid)) if rid.isdigit() else None
        if role:
            rank_name = str(item.get("name") or role.name)
            ranks.append((rank_name, role, item))
            slug = re.sub(r"[^a-z0-9]+", "_", rank_name.casefold()).strip("_")
            role_tokens["role_" + slug] = rank_name

    lines = ["# 🌲 Cedar Cove Staff Roster", ""]
    if event_text and event_text not in {"Staff roster updated", "Staff ladder updated"}:
        lines.extend([f"> {event_text}", ""])

    name_style = str(settings.get("staffRosterNameStyle") or "prefix").lower()
    prefix_template = str(settings.get("staffRosterPrefix") or "[role_{role_name}]")
    for rank_name, role, item in ranks:
        normalized = re.sub(r"[^a-z0-9]+", " ", rank_name.casefold()).strip()
        if normalized == "owner":
            heading = "👑 Owner"
        elif normalized in {"co owner", "coowner"}:
            heading = "⭐ Co-Owner"
        elif normalized in {"admin", "administrator", "administrators"}:
            heading = "🛡️ Administrators"
        elif normalized in {"mod", "moderator", "moderators"}:
            heading = "🔨 Moderators"
        elif normalized in {"trial staff", "trial", "trainee"}:
            heading = "🌱 Trial Staff"
        else:
            heading = "⭐ " + rank_name

        members = [member for member in guild.members if not member.bot and role in member.roles]
        members.sort(key=lambda member: member.display_name.casefold())
        lines.extend(["", f"## {heading}", ""])
        if not members:
            vacancy_open = item.get("vacancyOpen") is not False
            vacancy_message = str(item.get("vacancyMessage") or "").strip()[:100]
            if not vacancy_message:
                vacancy_message = "Open" if vacancy_open else "Closed"
            lines.append(f"* *{vacancy_message}*")
            continue

        slug = re.sub(r"[^a-z0-9]+", "_", rank_name.casefold()).strip("_")
        token_map = dict(role_tokens)
        token_map["role_name"] = rank_name
        token_map["role_" + slug] = rank_name
        for member in members:
            if name_style == "display_name":
                rendered = member.display_name
            else:
                base_name = member.display_name
                for configured_rank, _, _ in ranks:
                    base_name = re.sub(r"^\s*\[" + re.escape(configured_rank) + r"\]\s*", "", base_name, count=1, flags=re.IGNORECASE)
                prefix = prefix_template.replace("{role_name}", rank_name).replace("{display_name}", base_name)
                for token, value in token_map.items():
                    prefix = re.sub(r"(?<![a-zA-Z0-9_])" + re.escape(token) + r"(?![a-zA-Z0-9_])", value, prefix, flags=re.IGNORECASE)
                rendered = prefix + " " + base_name
            lines.append(f"* **{rendered}**")

    content = "\n".join(lines)
    if len(content) > 1990:
        content = content[:1987] + "..."

    old_mid = str(settings.get("staffLadderAnnouncementMessageId") or "")
    old_cid = str(settings.get("staffLadderAnnouncementPreviousChannelId") or channel.id)
    if old_mid.isdigit() and old_cid.isdigit():
        old_channel = guild.get_channel(int(old_cid))
        if isinstance(old_channel, discord.TextChannel):
            try:
                old_msg = await old_channel.fetch_message(int(old_mid))
                if old_channel.id == channel.id:
                    await old_msg.edit(content=content, embeds=[], allowed_mentions=discord.AllowedMentions.none())
                    settings["staffLadderAnnouncementPreviousChannelId"] = str(channel.id)
                    modules["staff_actions"] = settings
                    config["modules"] = modules
                    await store.set(str(guild.id), config)
                    return
                await old_msg.delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass
    try:
        sent = await channel.send(content, allowed_mentions=discord.AllowedMentions.none())
        settings["staffLadderAnnouncementMessageId"] = str(sent.id)
        settings["staffLadderAnnouncementPreviousChannelId"] = str(channel.id)
        modules["staff_actions"] = settings
        config["modules"] = modules
        await store.set(str(guild.id), config)
    except (discord.Forbidden, discord.HTTPException):
        pass

async def _dashboard_log_member_update(before, after):
    if before.guild and before.nick != after.nick: await _log_event(after.guild, 'nicknameUpdate', 'Nickname changed', '{}: {} -> {}'.format(after, before.nick or before.name, after.nick or after.name))
    if before.guild and {r.id for r in before.roles} != {r.id for r in after.roles}:
        await _log_event(after.guild, 'memberRoleUpdate', 'Member roles changed', '{} ({})'.format(after, after.id))
        cfg = await after.guild._state._get_client().staff_dashboard_store.get(str(after.guild.id), {})
        ladder = (((cfg.get('modules') or {}).get('staff_ladder') or {}).get('items') or [])
        role_ids = {int(x.get("roleId")) for x in ladder if isinstance(x, dict) and str(x.get("roleId") or "").isdigit()}
        if any(r.id in role_ids for r in set(after.roles) - set(before.roles)) or any(r.id in role_ids for r in set(before.roles) - set(after.roles)):
            await _update_staff_ladder_post(after.guild, "Staff ladder updated")

async def _verification_text_message(message):
    if message.guild is None or message.author.bot or not isinstance(message.author, discord.Member):
        return
    bot = message.guild._state._get_client()
    store = getattr(bot, "staff_dashboard_store", None)
    pending = getattr(bot, "verification_pending_store", None)
    if store is None or pending is None:
        return
    config = await store.get(str(message.guild.id), {})
    module = ((config.get("modules") or {}).get("verification") or {})
    if not module.get("enabled") or str(message.channel.id) != str(module.get("channelId") or ""):
        return
    expected = str(module.get("requiredText") or "").strip()
    if not expected:
        return
    member = message.author
    verified_id = str(module.get("verifiedRoleId") or "")
    unverified_id = str(module.get("unverifiedRoleId") or "")
    verified_role = message.guild.get_role(int(verified_id)) if verified_id.isdigit() else None
    unverified_role = message.guild.get_role(int(unverified_id)) if unverified_id.isdigit() else None
    if verified_role is not None and verified_role in member.roles:
        return
    # The verification channel is authoritative. Existing members and testers
    # may not have a pending record or the Unverified role yet.
    key = f"{message.guild.id}:{member.id}"

    async def _delete_after(msg, seconds=10):
        await asyncio.sleep(seconds)
        try:
            await msg.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass

    async def _reply_then_delete(text):
        try:
            response = await message.channel.send(text, allowed_mentions=discord.AllowedMentions.none())
            asyncio.create_task(_delete_after(response, 10))
        except (discord.Forbidden, discord.HTTPException):
            pass

    bot_member = message.guild.me
    can_manage = bool(
        verified_role is not None
        and unverified_role is not None
        and verified_role != unverified_role
        and bot_member is not None
        and bot_member.guild_permissions.manage_roles
        and bot_member.top_role > verified_role
        and bot_member.top_role > unverified_role
    )
    if not can_manage:
        await _reply_then_delete("❌ Verification is temporarily unavailable. Please contact a staff member.")
        asyncio.create_task(_delete_after(message, 10))
        return

    if message.content.strip().casefold() != expected.casefold():
        try:
            await message.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass
        await _reply_then_delete("❌ Incorrect verification text. Please try again.")
        return

    try:
        await member.add_roles(verified_role, reason="Completed Cedar Cove text verification")
        if unverified_role in member.roles:
            await member.remove_roles(unverified_role, reason="Completed Cedar Cove text verification")
        await pending.delete(key)
        try:
            await message.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass
        await _reply_then_delete(f"✅ You are verified into {message.guild.name}!")
    except (discord.Forbidden, discord.HTTPException) as exc:
        getattr(bot, "staff_dashboard_logger", __import__("logging").getLogger("mega_bot.verification")).warning(
            "Text verification could not finish guild=%s member=%s: %s",
            message.guild.id, member.id, exc
        )
        await _reply_then_delete("❌ I couldn't assign your verification roles. Please contact a staff member.")
        asyncio.create_task(_delete_after(message, 10))


async def _verification_member_join(member):
    if member.bot:
        return
    bot = member.guild._state._get_client()
    store = getattr(bot, "staff_dashboard_store", None)
    pending = getattr(bot, "verification_pending_store", None)
    if store is None or pending is None:
        return
    config = await store.get(str(member.guild.id), {})
    module = ((config.get("modules") or {}).get("verification") or {})
    if not module.get("enabled"):
        return
    verified_id = str(module.get("verifiedRoleId") or "")
    unverified_id = str(module.get("unverifiedRoleId") or "")
    verified_role = member.guild.get_role(int(verified_id)) if verified_id.isdigit() else None
    unverified_role = member.guild.get_role(int(unverified_id)) if unverified_id.isdigit() else None
    if verified_role is None or unverified_role is None or verified_role == unverified_role:
        return
    if verified_role in member.roles:
        return
    if unverified_role and unverified_role not in member.roles:
        try:
            await member.add_roles(unverified_role, reason="Awaiting Cedar Cove verification")
        except (discord.Forbidden, discord.HTTPException):
            return
    timeout_minutes = max(1, min(43200, int(module.get("verificationTimeoutMinutes") or 1440)))
    action = str(module.get("failureAction") or "kick").lower()
    if action not in {"ban", "kick", "mute", "none"}:
        action = "kick"
    await pending.set(f"{member.guild.id}:{member.id}", {
        "guildId": str(member.guild.id), "memberId": str(member.id),
        "deadlineAt": int(time.time()) + timeout_minutes * 60,
        "failureAction": action,
        "durationMinutes": max(1, min(40320, int(module.get("failureDurationMinutes") or 60))),
        "reason": "Failed to complete Cedar Cove verification before the deadline."
    })


async def _verification_enforcement_loop(bot):
    await bot.wait_until_ready()
    pending = getattr(bot, "verification_pending_store", None)
    while not bot.is_closed():
        try:
            records = await pending.get_all() if pending else {}
            for key, record in records.items():
                if not isinstance(record, dict):
                    continue
                try:
                    guild_id = int(record.get("guildId") or str(key).split(":")[0])
                    member_id = int(record.get("memberId") or str(key).split(":")[1])
                except (ValueError, IndexError, TypeError):
                    continue
                guild = bot.get_guild(guild_id)
                if guild is None:
                    continue
                module = await _dashboard_module(bot, guild_id, "verification")
                verified_id = str(module.get("verifiedRoleId") or "")
                verified_role = guild.get_role(int(verified_id)) if verified_id.isdigit() else None
                member = guild.get_member(member_id)
                if member is None or (verified_role and verified_role in member.roles):
                    await pending.delete(key)
                    continue
                if int(record.get("deadlineAt") or 0) > int(time.time()):
                    continue
                action = str(record.get("failureAction") or "kick").lower()
                reason = str(record.get("reason") or "Failed verification")[:500]
                try:
                    if action == "ban":
                        await guild.ban(member, reason=reason, delete_message_seconds=0)
                    elif action == "kick":
                        await member.kick(reason=reason)
                    elif action == "mute":
                        minutes = max(1, min(40320, int(record.get("durationMinutes") or 60)))
                        await member.timeout(datetime.now(timezone.utc) + timedelta(minutes=minutes), reason=reason)
                except (discord.Forbidden, discord.HTTPException) as exc:
                    getattr(bot, "staff_dashboard_logger", __import__("logging").getLogger("mega_bot.verification")).warning("Verification failure action failed guild=%s member=%s action=%s: %s", guild_id, member_id, action, exc)
                await pending.delete(key)
        except Exception:
            getattr(bot, "staff_dashboard_logger", __import__("logging").getLogger("mega_bot.verification")).exception("Verification enforcement loop failed")
        await asyncio.sleep(60)


async def _verification_refresh_loop(bot):
    await bot.wait_until_ready()
    while not bot.is_closed():
        for guild in list(bot.guilds):
            try:
                module = await _dashboard_module(bot, guild.id, "verification")
                if not module.get("enabled") or not module.get("refresh"):
                    continue
                channel_id = str(module.get("channelId") or "")
                channel = guild.get_channel(int(channel_id)) if channel_id.isdigit() else None
                if not isinstance(channel, discord.TextChannel):
                    continue
                content = str(module.get("message") or "Welcome to Cedar Cove! Please complete verification to access the server.")[:2000]
                view = None
                message_id = str(module.get("messageId") or "")
                try:
                    old = None
                    if message_id.isdigit():
                        try:
                            old = await channel.fetch_message(int(message_id))
                        except discord.NotFound:
                            old = None
                    if old and old.author.id == bot.user.id:
                        await old.edit(content=content, embeds=[], view=view, allowed_mentions=discord.AllowedMentions.none())
                    else:
                        sent = await channel.send(content=content, view=view, allowed_mentions=discord.AllowedMentions.none())
                        module["messageId"] = str(sent.id)
                        config = await bot.staff_dashboard_store.get(str(guild.id), {})
                        config.setdefault("modules", {})["verification"] = module
                        await bot.staff_dashboard_store.set(str(guild.id), config)
                except (discord.Forbidden, discord.HTTPException):
                    pass
            except Exception as exc:
                log = getattr(bot, "staff_dashboard_logger", None)
                if log:
                    log.warning("Verification refresh failed for guild %s: %s", guild.id, exc)
        await asyncio.sleep(300)


async def send_verification_message(request):
    user, error = await _authorized(request)
    if error:
        return error
    try:
        body = await request.json()
    except Exception:
        return _json(request, {"error": "Invalid JSON body."}, 400)
    gid = str(body.get("guildId") or "")
    guild = request.app["staff_bot"].get_guild(int(gid)) if gid.isdigit() else None
    if guild is None:
        return _json(request, {"error": "Choose a server the bot is in."}, 404)
    access_error = await _guild_access_error(request, guild, user)
    if access_error:
        return access_error
    config = await request.app["staff_store"].get(gid, {})
    module = ((config.get("modules") or {}).get("verification") or {})
    channel_id = str(body.get("channelId") or module.get("channelId") or "")
    channel = guild.get_channel(int(channel_id)) if channel_id.isdigit() else None
    if not isinstance(channel, discord.TextChannel):
        return _json(request, {"error": "Choose a valid verification text channel."}, 400)
    verified_id = str(module.get("verifiedRoleId") or "")
    unverified_id = str(module.get("unverifiedRoleId") or "")
    verified_role = guild.get_role(int(verified_id)) if verified_id.isdigit() else None
    unverified_role = guild.get_role(int(unverified_id)) if unverified_id.isdigit() else None
    if verified_role is None:
        return _json(request, {"error": "Choose a valid Verified Role and save settings first."}, 400)
    if unverified_role is None:
        return _json(request, {"error": "Choose a valid Unverified Role and save settings first."}, 400)
    if verified_role == unverified_role:
        return _json(request, {"error": "Verified and Unverified roles must be different."}, 400)
    if not module.get("enabled"):
        return _json(request, {"error": "Enable and keep verification settings before publishing."}, 400)
    content = str(module.get("message") or "Welcome to Cedar Cove! Please complete verification to access the server.")[:2000]
    view = None
    merge = bool(body.get("merge"))
    message_id = str(module.get("messageId") or "")
    try:
        old = None
        if merge and message_id.isdigit():
            try:
                old = await channel.fetch_message(int(message_id))
            except discord.NotFound:
                old = None
        if old and old.author.id == request.app["staff_bot"].user.id:
            await old.edit(content=content, embeds=[], view=view, allowed_mentions=discord.AllowedMentions.none())
            sent = old
            result_action = "updated"
        else:
            sent = await channel.send(content=content, view=view, allowed_mentions=discord.AllowedMentions.none())
            result_action = "sent"
        module["channelId"] = str(channel.id)
        module["messageId"] = str(sent.id)
        config.setdefault("modules", {})["verification"] = module
        await request.app["staff_store"].set(gid, config)
        await _audit(request, gid, user, "verification_message", f"Verification message {result_action} in #{channel.name}")
        return _json(request, {"ok": True, "action": result_action, "channelName": channel.name, "messageId": str(sent.id)})
    except discord.Forbidden:
        return _json(request, {"error": "The bot needs Send Messages permission in the verification channel."}, 403)
    except discord.HTTPException as exc:
        return _json(request, {"error": f"Discord could not publish the verification message (HTTP {exc.status})."}, 502)


async def get_honeypot_stats(request):
    user, error = await _authorized(request)
    if error: return error
    gid = request.match_info['guild_id']
    if not gid.isdigit() or request.app['staff_bot'].get_guild(int(gid)) is None: return _json(request, {'error': 'The bot is not in that server.'}, 404)
    config = await request.app['staff_store'].get(gid, {})
    module = ((config.get('modules') or {}).get('honeypot') or {})
    return _json(request, {'enabled': bool(module.get('enabled')), 'banCount': int(module.get('banCount') or 0), 'actionCount': int(module.get('actionCount') or 0), 'channelId': str(module.get('channelId') or '')})


def _origin(request: web.Request) -> str:
    return (request.headers.get("Origin") or "").rstrip("/")


def _headers(request: web.Request) -> dict:
    origin = (request.headers.get("Origin") or "").rstrip("/")
    headers = {
        "Access-Control-Allow-Headers": "Authorization, Content-Type, X-Requested-With",
        "Access-Control-Allow-Methods": "GET, POST, PUT, OPTIONS",
        "Vary": "Origin",
        "Cache-Control": "no-store",
    }
    allowed_origins = {v.strip().rstrip("/") for v in os.getenv("DASHBOARD_ALLOWED_ORIGINS", "").split(",") if v.strip()}
    allowed_origins.update({"https://joincedarcove.com", "https://www.joincedarcove.com", "https://cedarcovestaff.com", "https://www.cedarcovestaff.com"})
    if origin and origin in allowed_origins:
        headers["Access-Control-Allow-Origin"] = origin
        headers["Access-Control-Allow-Credentials"] = "true"
    return headers


def _json(request, data, status=200):
    return web.json_response(data, status=status, headers=_headers(request))


async def _authorized(request: web.Request):
    auth = request.headers.get("Authorization", "")
    cookie = request.headers.get("Cookie", "")
    if not cookie and (not auth.startswith("Bearer ") or not auth[7:].strip()):
        return None, _json(request, {"error": "Sign in again to continue."}, 401)
    timeout = aiohttp.ClientTimeout(total=8)
    try:
        forward_headers = {"Cookie": cookie} if cookie else {"Authorization": auth}
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(AUTH_API_URL + "/api/auth/me", headers=forward_headers) as resp:
                if resp.status != 200:
                    return None, _json(request, {"error": "Your website session is invalid or expired."}, 401)
                user = await resp.json(content_type=None)
    except Exception as exc:
        request.app["staff_logger"].warning("Dashboard auth service unavailable: %s", exc)
        return None, _json(request, {"error": "Could not verify your login session."}, 502)
    gid = str(request.match_info.get("guild_id") or "").strip()
    if gid.isdigit():
        guild = request.app["staff_bot"].get_guild(int(gid))
        if guild is None:
            return None, _json(request, {"error": "The bot is not in that Discord server."}, 404)
        state = await _dashboard_access_state(request, guild, user)
        access_route = request.path.endswith("/access")
        if access_route and not state["canManageAccess"]:
            return None, _json(request, {"error": "Only this server's owner or the person who invited Cedar Cove can change dashboard access."}, 403)
        if not access_route and not state["canAccess"]:
            return None, _json(request, {"error": "You do not have the role required to access this server's dashboard."}, 403)
    return user, None


async def _dashboard_access_state(request, guild, user):
    store = request.app.get("dashboard_guild_access_store")
    config = await store.get(str(guild.id), {}) if store else {}
    if not isinstance(config, dict):
        config = {}
    discord_id = str(user.get("discordId") or user.get("discord_id") or "")
    is_owner = discord_id.isdigit() and int(discord_id) == guild.owner_id
    inviter_id = str(config.get("inviter_id") or "")
    is_inviter = bool(discord_id and inviter_id and discord_id == inviter_id)
    raw_role_ids = config.get("access_role_ids")
    if not isinstance(raw_role_ids, list):
        raw_role_ids = [config.get("access_role_id")] if config.get("access_role_id") else []
    role_ids = list(dict.fromkeys(str(value) for value in raw_role_ids if str(value).isdigit()))
    has_role = False
    if discord_id.isdigit() and role_ids:
        member = guild.get_member(int(discord_id))
        if member is None:
            try:
                member = await guild.fetch_member(int(discord_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                member = None
        member_role_ids = {str(role.id) for role in member.roles} if member else set()
        has_role = bool(member_role_ids.intersection(role_ids))
    roles = [guild.get_role(int(role_id)) for role_id in role_ids]
    roles = [role for role in roles if role is not None]
    privileged = bool(is_owner or is_inviter)
    return {
        "canAccess": bool(privileged or has_role),
        "canManageAccess": privileged,
        "isOwner": bool(is_owner),
        "isInviter": bool(is_inviter),
        "inviterCaptured": bool(inviter_id),
        "accessRoleIds": [str(role.id) for role in roles],
        "accessRoleNames": [role.name for role in roles],
        "accessRoleId": str(roles[0].id) if roles else None,
        "accessRoleName": roles[0].name if roles else None,
    }


async def _guild_access_error(request, guild, user):
    state = await _dashboard_access_state(request, guild, user)
    if not state["canAccess"]:
        return _json(request, {"error": "You do not have the role required to access this server's dashboard."}, 403)
    return None


async def _guild(request, user):
    gid = request.match_info.get("guild_id") or str((await request.json()).get("guildId", ""))
    if not gid.isdigit() or request.app["staff_bot"].get_guild(int(gid)) is None:
        return None, _json(request, {"error": "This server is not allowed for dashboard management."}, 403)
    guild = request.app["staff_bot"].get_guild(int(gid))
    if guild is None:
        return None, _json(request, {"error": "The bot is not in that Discord server."}, 404)
    access_error = await _guild_access_error(request, guild, user)
    if access_error:
        return None, access_error
    return guild, None


async def options_handler(request):
    return web.Response(status=204, headers=_headers(request))


async def api_build(request):
    # Public diagnostic endpoint: confirms which dashboard API code Render is serving.
    return _json(request, {"service": "cedar-cove-bot-dashboard-api", "build": DASHBOARD_API_BUILD, "cors": "wildcard", "originAllowlistRequired": False})


async def api_status(request):
    user, error = await _authorized(request)
    if error:
        return error
    return _json(request, {"status": "ok", "user": user.get("username"), "guilds": len(request.app["staff_bot"].guilds)})


async def list_guilds(request):
    user, error = await _authorized(request)
    if error:
        return error
    bot = request.app["staff_bot"]
    items = []
    for guild in sorted(bot.guilds, key=lambda item: item.name.casefold()):
        access = await _dashboard_access_state(request, guild, user)
        items.append({"id": str(guild.id), "name": guild.name, "icon": guild.icon.url if guild.icon else None, **access})
    return _json(request, {"guilds": items})




async def get_dashboard_guild_access(request):
    user, error = await _authorized(request)
    if error:
        return error
    guild = request.app["staff_bot"].get_guild(int(request.match_info["guild_id"]))
    state = await _dashboard_access_state(request, guild, user)
    roles = [
        {"id": str(role.id), "name": role.name}
        for role in sorted(guild.roles, key=lambda item: item.position, reverse=True)
        if not role.is_default() and not role.managed
    ]
    return _json(request, {"guildId": str(guild.id), **state, "roles": roles})


async def save_dashboard_guild_access(request):
    user, error = await _authorized(request)
    if error:
        return error
    guild = request.app["staff_bot"].get_guild(int(request.match_info["guild_id"]))
    try:
        body = await request.json()
    except Exception:
        return _json(request, {"error": "Invalid JSON body."}, 400)
    raw_role_ids = body.get("roleIds")
    if raw_role_ids is None:
        legacy_role_id = body.get("roleId")
        raw_role_ids = [legacy_role_id] if legacy_role_id else []
    if not isinstance(raw_role_ids, list) or len(raw_role_ids) > 100:
        return _json(request, {"error": "Choose up to 100 dashboard access roles."}, 400)
    role_ids = list(dict.fromkeys(str(value).strip() for value in raw_role_ids if str(value).strip()))
    roles = []
    for role_id in role_ids:
        if not role_id.isdigit():
            return _json(request, {"error": "Choose valid Discord roles."}, 400)
        role = guild.get_role(int(role_id))
        if role is None or role.is_default() or role.managed:
            return _json(request, {"error": "One of those roles is not available for dashboard access."}, 400)
        roles.append(role)
    store = request.app["dashboard_guild_access_store"]
    config = await store.get(str(guild.id), {})
    if not isinstance(config, dict):
        config = {}
    config["access_role_ids"] = [str(role.id) for role in roles]
    config["access_role_id"] = str(roles[0].id) if roles else None
    config["updated_by"] = str(user.get("discordId") or "")
    config["updated_at"] = int(time.time())
    await store.set(str(guild.id), config)
    return _json(request, {"ok": True, "roleIds": config["access_role_ids"], "roleNames": [role.name for role in roles]})


async def list_channels(request):
    user, error = await _authorized(request)
    if error:
        return error
    guild, error = await _guild(request, user)
    if error:
        return error
    channels = []
    for channel in sorted(guild.channels, key=lambda c: (getattr(c, "position", 0), c.name.casefold())):
        if isinstance(channel, discord.CategoryChannel):
            kind = "category"
        elif isinstance(channel, discord.ForumChannel):
            kind = "forum"
        elif isinstance(channel, discord.TextChannel):
            kind = "text"
        elif isinstance(channel, discord.VoiceChannel):
            kind = "voice"
        else:
            continue
        channels.append({"id": str(channel.id), "name": channel.name, "type": kind, "categoryId": str(channel.category_id) if getattr(channel, "category_id", None) else None})
    roles = [{"id": str(r.id), "name": r.name} for r in sorted(guild.roles, key=lambda r: r.position, reverse=True) if not r.is_default()]
    return _json(request, {"channels": channels, "roles": roles})


async def list_roles(request: web.Request):
    user, error = await _authorized(request)
    if error:
        return error
    guild, error = await _guild(request, user)
    if error:
        return error
    roles = [
        {"id": str(role.id), "name": role.name}
        for role in sorted(guild.roles, key=lambda role: role.position, reverse=True)
        if not role.is_default()
    ]
    return _json(request, {"roles": roles})


async def get_staff_ladder(request):
    user, error = await _authorized(request)
    if error:
        return error
    guild, error = await _guild(request, user)
    if error:
        return error
    config = await request.app["staff_store"].get(str(guild.id), {})
    ladder = ((config.get("modules") or {}).get("staff_ladder") or {}).get("items", [])
    return _json(request, {"guildId": str(guild.id), "items": ladder if isinstance(ladder, list) else []})


async def save_staff_ladder(request):
    user, error = await _authorized(request)
    if error:
        return error
    guild, error = await _guild(request, user)
    if error:
        return error
    try:
        body = await request.json()
    except Exception:
        return _json(request, {"error": "Invalid JSON body."}, 400)
    items = body.get("items")
    if not isinstance(items, list) or len(items) > 30:
        return _json(request, {"error": "Provide up to 30 ladder ranks."}, 400)
    cleaned = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:60]
        description = str(item.get("description") or "").strip()[:240]
        role_id = str(item.get("roleId") or "").strip()
        if not name or not role_id.isdigit() or role_id in seen:
            return _json(request, {"error": "Each rank needs a name and a unique Discord role."}, 400)
        role = guild.get_role(int(role_id))
        if role is None or role.is_default():
            return _json(request, {"error": "A selected Discord role no longer exists."}, 400)
        seen.add(role_id)
        cleaned.append({"id": str(item.get("id") or secrets.token_hex(6)), "name": name, "description": description, "roleId": role_id, "vacancyOpen": item.get("vacancyOpen") is not False, "vacancyMessage": str(item.get("vacancyMessage") or "").strip()[:100]})
    config = await request.app["staff_store"].get(str(guild.id), {})
    modules = config.setdefault("modules", {})
    modules["staff_ladder"] = {"items": cleaned, "updatedAt": int(time.time()), "updatedBy": str(user.get("username") or "")}
    await request.app["staff_store"].set(str(guild.id), config)
    await _update_staff_ladder_post(guild)
    return _json(request, {"ok": True, "items": cleaned})


async def get_bot_identity(request):
    user, error = await _authorized(request)
    if error:
        return error
    gid = request.match_info["guild_id"]
    guild = request.app["staff_bot"].get_guild(int(gid)) if gid.isdigit() else None
    if guild is None:
        return _json(request, {"error": "The bot is not in that server."}, 404)
    config = await request.app["staff_store"].get(gid, {})
    identity = config.get("botIdentity") if isinstance(config, dict) else {}
    identity = identity if isinstance(identity, dict) else {}
    member = guild.me
    guild_avatar = getattr(member, "guild_avatar", None) if member else None
    avatar = guild_avatar.url if guild_avatar else (member.display_avatar.url if member else None)
    return _json(request, {
        "guildId": gid,
        "guildName": guild.name,
        "displayName": str(identity.get("displayName") or (member.nick if member else "") or ""),
        "avatarUrl": avatar,
        "hasGuildAvatar": bool(guild_avatar),
    })


async def save_bot_identity(request):
    user, error = await _authorized(request)
    if error:
        return error
    gid = request.match_info["guild_id"]
    bot = request.app["staff_bot"]
    guild = bot.get_guild(int(gid)) if gid.isdigit() else None
    if guild is None:
        return _json(request, {"error": "The bot is not in that server."}, 404)
    member = guild.me
    if member is None:
        return _json(request, {"error": "The bot's server membership is unavailable."}, 503)
    try:
        body = await request.json()
    except Exception:
        return _json(request, {"error": "Invalid JSON body."}, 400)
    if not isinstance(body, dict):
        return _json(request, {"error": "Invalid JSON body."}, 400)

    display_name = body.get("displayName")
    if not isinstance(display_name, str) or len(display_name.strip()) > 32:
        return _json(request, {"error": "Display name must be 32 characters or fewer."}, 400)
    display_name = display_name.strip()
    avatar_data = body.get("avatarData")
    remove_avatar = body.get("removeAvatar") is True
    if avatar_data is not None:
        if not isinstance(avatar_data, str) or len(avatar_data) > 11_200_000:
            return _json(request, {"error": "Choose an image smaller than 8 MB."}, 413)
        match = re.fullmatch(r"data:image/(png|jpeg|webp|gif);base64,([A-Za-z0-9+/=]+)", avatar_data)
        if not match:
            return _json(request, {"error": "Use a PNG, JPG, WEBP, or GIF image."}, 400)
        try:
            image_bytes = base64.b64decode(match.group(2), validate=True)
        except Exception:
            return _json(request, {"error": "The uploaded image could not be read."}, 400)
        if not image_bytes or len(image_bytes) > 8 * 1024 * 1024:
            return _json(request, {"error": "Choose an image smaller than 8 MB."}, 413)
        mime = match.group(1)
        signatures = {
            "png": image_bytes[:8] == bytes.fromhex("89504e470d0a1a0a"),
            "jpeg": image_bytes[:3] == bytes.fromhex("ffd8ff"),
            "webp": len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP",
            "gif": image_bytes.startswith((b"GIF87a", b"GIF89a")),
        }
        if not signatures[mime]:
            return _json(request, {"error": "The file contents do not match the selected image type."}, 400)
    elif remove_avatar:
        avatar_data = None

    try:
        await member.edit(nick=display_name or None, reason="Updated from the Noxen dashboard")
        if isinstance(body.get("avatarData"), str) or remove_avatar:
            route = discord.http.Route("PATCH", "/guilds/{guild_id}/members/@me", guild_id=guild.id)
            await bot.http.request(route, json={"avatar": avatar_data}, reason="Updated server-specific bot avatar from KIWI dashboard")
    except discord.Forbidden:
        return _json(request, {"error": "Discord denied the change. Check the bot's permissions and server settings."}, 403)
    except discord.HTTPException as exc:
        return _json(request, {"error": f"Discord could not apply the identity change (HTTP {exc.status})."}, 502)
    except Exception as exc:
        request.app["staff_logger"].exception("Bot identity update failed for guild %s", gid)
        return _json(request, {"error": "The identity could not be updated. Check the bot logs."}, 502)

    config = await request.app["staff_store"].get(gid, {})
    if not isinstance(config, dict):
        config = {}
    identity = config.get("botIdentity") if isinstance(config.get("botIdentity"), dict) else {}
    identity["displayName"] = display_name
    if isinstance(body.get("avatarData"), str):
        identity["avatarData"] = body["avatarData"]
    elif remove_avatar:
        identity.pop("avatarData", None)
    identity["updatedAt"] = int(time.time())
    identity["updatedBy"] = str(user.get("username") or "")
    config["botIdentity"] = identity
    await request.app["staff_store"].set(gid, config)
    guild_avatar = getattr(member, "guild_avatar", None)
    avatar = guild_avatar.url if guild_avatar else member.display_avatar.url
    await _audit(request, gid, user, "bot_identity", "Updated the server-specific Noxen bot identity")
    return _json(request, {"ok": True, "guildId": gid, "displayName": display_name, "avatarUrl": avatar, "hasGuildAvatar": bool(guild_avatar)})



async def get_config(request):
    user, error = await _authorized(request)
    if error:
        return error
    gid = request.match_info["guild_id"]
    if not gid.isdigit() or request.app["staff_bot"].get_guild(int(gid)) is None:
        return _json(request, {"error": "This server is not allowed."}, 403)
    config = await request.app["staff_store"].get(gid, {})
    if not isinstance(config, dict):
        config = {}
    if not isinstance(config.get("modules"), dict):
        config["modules"] = {}
    return _json(request, {"guildId": gid, "config": config})


async def save_config(request):
    user, error = await _authorized(request)
    if error:
        return error
    gid = request.match_info["guild_id"]
    if not gid.isdigit() or request.app["staff_bot"].get_guild(int(gid)) is None:
        return _json(request, {"error": "This server is not allowed."}, 403)
    if request.app["staff_bot"].get_guild(int(gid)) is None:
        return _json(request, {"error": "The bot is not in that server."}, 404)
    try:
        body = await request.json()
        config = body.get("config")
        if not isinstance(config, dict) or not isinstance(config.get("modules"), dict):
            return _json(request, {"error": "Invalid configuration format."}, 400)
        raw = str(config.get("guildId", gid))
        if raw != gid:
            return _json(request, {"error": "Configuration server ID does not match the request."}, 400)
        if len(str(config)) > 100_000:
            return _json(request, {"error": "Configuration is too large."}, 413)
        # Merge submitted settings into the existing guild config. Some dashboard
        # panels submit only their own module; replacing the whole document here
        # silently erased every other saved module (including logging/welcome).
        existing = await request.app["staff_store"].get(gid, {})
        existing_modules = existing.get("modules") if isinstance(existing, dict) else {}
        if not isinstance(existing_modules, dict):
            existing_modules = {}
        clean = {
            "guildId": gid,
            "timezone": str(config.get("timezone", existing.get("timezone", "")))[:100],
            "modules": {str(k): dict(v) for k, v in existing_modules.items()
                        if re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", str(k)) and isinstance(v, dict)},
        }
        for name, settings in config["modules"].items():
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", str(name)) or not isinstance(settings, dict):
                continue
            entry = dict(clean["modules"].get(str(name), {}))
            for key, value in settings.items():
                if isinstance(value, (str, int, float, bool)) or value is None:
                    entry[str(key)[:60]] = value if not isinstance(value, str) else value[:4000]
                elif name == "logging" and key == "events" and isinstance(value, dict):
                    events = entry.setdefault("events", {})
                    if not isinstance(events, dict):
                        events = {}
                    for event_key, event_settings in value.items():
                        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", str(event_key)) or not isinstance(event_settings, dict):
                            continue
                        saved_event = dict(events.get(str(event_key), {}))
                        if "enabled" in event_settings:
                            saved_event["enabled"] = bool(event_settings["enabled"])
                        if event_settings.get("channelId") is not None:
                            saved_event["channelId"] = str(event_settings.get("channelId") or "")[:30]
                        events[str(event_key)] = saved_event
                    entry["events"] = events
            clean["modules"][str(name)] = entry

        appeals_config = clean["modules"].get("appeals", {})
        if isinstance(appeals_config, dict):
            review_guild_id = str(appeals_config.get("reviewGuildId") or gid)
            if not review_guild_id.isdigit():
                return _json(request, {"error": "Choose a valid staff server for appeals."}, 400)
            review_guild = request.app["staff_bot"].get_guild(int(review_guild_id))
            if review_guild is None:
                return _json(request, {"error": "The bot must be in the selected staff server."}, 400)
            review_channel_id = str(appeals_config.get("reviewChannelId") or "")
            if review_channel_id:
                review_channel = review_guild.get_channel(int(review_channel_id)) if review_channel_id.isdigit() else None
                if not isinstance(review_channel, discord.TextChannel):
                    return _json(request, {"error": "Choose a text channel from the selected staff server for appeal reviews."}, 400)
                if review_guild.me and not review_channel.permissions_for(review_guild.me).send_messages:
                    return _json(request, {"error": "The bot needs Send Messages permission in the selected appeal review channel."}, 403)
            appeals_config["reviewGuildId"] = review_guild_id

        # Respect per-event switches from the dashboard instead of forcing them on.
        # Normalize nested event settings to legacy flat keys used by listeners.
        logging_settings = clean["modules"].setdefault("logging", {})
        events = logging_settings.get("events")
        if isinstance(events, dict):
            for event_key, event_settings in events.items():
                if not isinstance(event_settings, dict):
                    continue
                if "enabled" in event_settings:
                    logging_settings[event_key + "Enabled"] = bool(event_settings["enabled"])
                if "channelId" in event_settings:
                    logging_settings[event_key + "ChannelId"] = str(event_settings.get("channelId") or "")

        await request.app["staff_store"].set(gid, clean)
        await _audit(request, gid, user, "save_config", "Dashboard configuration saved")
        return _json(request, {"ok": True, "config": clean})
    except (ValueError, TypeError):
        return _json(request, {"error": "Invalid JSON body."}, 400)


async def publish_panel(request):
    user, error = await _authorized(request)
    if error:
        return error
    try:
        body = await request.json()
    except Exception:
        return _json(request, {"error": "Invalid JSON body."}, 400)
    gid = str(body.get("guildId", ""))
    if not gid.isdigit() or request.app["staff_bot"].get_guild(int(gid)) is None:
        return _json(request, {"error": "This server is not allowed."}, 403)
    guild = request.app["staff_bot"].get_guild(int(gid))
    if guild is None:
        return _json(request, {"error": "The bot is not in that server."}, 404)
    access_error = await _guild_access_error(request, guild, user)
    if access_error:
        return access_error
    modules = body.get("config", {}).get("modules", {})
    panel = modules.get("tickets", {}) if isinstance(modules, dict) else {}
    channel_id = panel.get("panelChannelId")
    if not str(channel_id or "").isdigit():
        return _json(request, {"error": "Choose a panel destination channel first."}, 400)
    channel = guild.get_channel(int(channel_id))
    if not isinstance(channel, discord.TextChannel):
        return _json(request, {"error": "The selected panel destination is not a text channel in this server."}, 400)
    me = guild.me
    perms = channel.permissions_for(me) if me else None
    if not perms or not perms.send_messages:
        return _json(request, {"error": "The bot needs Send Messages in the selected channel."}, 403)
    category_id = panel.get("categoryId")
    role_ids = panel.get("supportRoleIds") or ([panel.get("supportRoleId")] if panel.get("supportRoleId") else [])
    role_ids = [int(value) for value in role_ids if str(value or "").isdigit()]
    category = guild.get_channel(int(category_id)) if str(category_id or "").isdigit() else None
    roles = [guild.get_role(role_id) for role_id in role_ids]
    roles = [role for role in roles if role is not None]
    if category_id and not isinstance(category, discord.CategoryChannel):
        return _json(request, {"error": "Choose a valid ticket category from this server."}, 400)
    if len(roles) != len(role_ids):
        return _json(request, {"error": "One or more selected help roles are invalid for this server."}, 400)
    title = str(panel.get("title") or "How can we help?")[:256]
    description = str(panel.get("message") or "Choose an option below and our staff team will help you.")[:4000]
    panel_content = str(panel.get("panelMessage") or "")[:2000]
    ticket_welcome = str(panel.get("welcomeMessage") or "Thank you for contacting support.\\nPlease describe your issue and wait for a response.")[:2000]
    channel_name_format = str(panel.get("channelNameFormat") or "{username}-{number}")[:100]
    definition = body.get("panelDefinition") if isinstance(body.get("panelDefinition"), dict) else {}
    children = body.get("childPanels") if isinstance(body.get("childPanels"), list) else []
    if definition.get("isMulti") and not children:
        ticket_module = (body.get("config") or {}).get("modules", {}).get("tickets", {})
        raw_definitions = ticket_module.get("panelDefinitionsJson", [])
        try:
            saved_definitions = json.loads(raw_definitions) if isinstance(raw_definitions, str) else raw_definitions
        except (TypeError, ValueError):
            saved_definitions = []
        if isinstance(saved_definitions, list):
            selected_ids = {str(value) for value in (definition.get("singlePanelIds") or [])}
            children = [item for item in saved_definitions if isinstance(item, dict) and not item.get("isMulti") and (str(item.get("id")) in selected_ids or str(item.get("parentId") or "") == str(definition.get("id")))]
    if definition.get("isMulti"):
        options = []
        for child in children[:25]:
            child_label = str(child.get("buttonLabel") or (child.get("types") or ["Ticket"])[0])[:80]
            child_welcome = str(child.get("welcomeMessage") or ticket_welcome)[:2000]
            child_format = str(child.get("channelNameFormat") or "{username}-{number}")[:100]
            child_types = child.get("types") if isinstance(child.get("types"), list) else []
            child_type = str(child_types[0] if child_types else child_label)[:80]
            if child.get("buttonEnabled", True) is False:
                continue
            child_role_ids = child.get("supportRoleIds") if isinstance(child.get("supportRoleIds"), list) and child.get("supportRoleIds") else role_ids
            child_roles = [guild.get_role(int(value)) for value in child_role_ids if str(value or "").isdigit()]
            child_roles = [role for role in child_roles if role is not None]
            options.append({"label": child_label, "description": None, "emoji": None, "ticket_message": child_welcome, "channel_name_format": child_format, "category_id": int(category.id) if category else None, "role_id": child_roles[0].id if child_roles else None, "role_ids": [int(role.id) for role in child_roles], "ticket_type": child_type})
        if not options:
            return _json(request, {"error": "Add at least one single panel to this multi-panel."}, 400)
    else:
        types = [x.strip()[:80] for x in str(panel.get("types") or "General Support").splitlines() if x.strip()][:25]
        if not types:
            types = ["General Support"]
        panel_role_ids = definition.get("supportRoleIds") if isinstance(definition.get("supportRoleIds"), list) and definition.get("supportRoleIds") else role_ids
        panel_roles = [guild.get_role(int(value)) for value in panel_role_ids if str(value or "").isdigit()]
        panel_roles = [role for role in panel_roles if role is not None]
        options = [{"label": x, "description": None, "emoji": None, "ticket_message": ticket_welcome, "channel_name_format": channel_name_format, "category_id": int(category.id) if category else None, "role_id": panel_roles[0].id if panel_roles else None, "role_ids": [int(role.id) for role in panel_roles]} for x in types]
    try:
        staff_bot = request.app["staff_bot"]
        if len(options) == 1:
            button_label = str(panel.get("buttonLabel") or "Open Ticket")[:80]
            view = staff_bot.ticket_open_view_cls(label=button_label)
        else:
            view = staff_bot.ticket_select_view_cls(options)
        plain_text = "\\n".join(part for part in [title, description] if part).strip()
        content = "\\n\\n".join(part for part in [panel_content, plain_text] if part).strip()
        msg = await channel.send(content=content[:2000] or "🎫 Open a ticket below.", view=view)
        panel_record = {"title": title, "description": description, "channel_id": int(channel.id), "category_id": int(category.id) if category else None, "role_id": int(roles[0].id) if roles else None, "options": options, "message_id": msg.id, "guild_id": guild.id, "channel_name_format": channel_name_format, "ticket_message": ticket_welcome, "created_by_dashboard": True}
        await request.app["panels_store"].set(msg.id, panel_record)
        await _audit(request, gid, user, "publish_panel", f"Ticket panel posted in #{channel.name}")
        return _json(request, {"ok": True, "channelId": str(channel.id), "channelName": channel.name, "messageId": str(msg.id)})
    except discord.Forbidden:
        return _json(request, {"error": "Discord denied the request. Check the bot's channel permissions."}, 403)
    except discord.HTTPException as exc:
        return _json(request, {"error": f"Discord could not post the panel (HTTP {exc.status})."}, 502)

async def send_module_message(request):
    user, error = await _authorized(request)
    if error:
        return error
    try:
        body = await request.json()
    except Exception:
        return _json(request, {"error": "Invalid JSON body."}, 400)
    gid, module_name = str(body.get("guildId", "")), str(body.get("module", ""))
    if not gid.isdigit() or request.app["staff_bot"].get_guild(int(gid)) is None:
        return _json(request, {"error": "This server is not allowed."}, 403)
    guild = request.app["staff_bot"].get_guild(int(gid))
    if guild is None:
        return _json(request, {"error": "The bot is not in that server."}, 404)
    access_error = await _guild_access_error(request, guild, user)
    if access_error:
        return access_error
    config = await request.app["staff_store"].get(gid, {})
    module = config.get("modules", {}).get(module_name, {})
    if module_name in {"custom_message", "honeypot"}:
        channel_id = str(body.get("channelId") or (module.get("channelId") if module_name == "honeypot" else "") or "")
        module = {"enabled": True}
    else:
        if not module or not module.get("enabled"):
            return _json(request, {"error": "Enable and save this module before sending a message."}, 400)
        channel_id = module.get("channelId") or module.get("logChannelId")
    if not str(channel_id or "").isdigit():
        return _json(request, {"error": "Choose and save a destination channel first."}, 400)
    channel = guild.get_channel(int(channel_id))
    if not isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
        return _json(request, {"error": "Choose a text or forum channel in this server."}, 400)
    template = str(module.get("template") or f"{module_name.title()} notification")[:1800]
    content = str(body.get("message") or (template if module_name != "custom_message" else ""))[:2000]
    post_name = str(body.get("postName") or "").strip()[:100]
    raw_embed = body.get("embed") if isinstance(body.get("embed"), dict) else {}
    embed = None
    embed_title = str(raw_embed.get("title") or "").strip()[:256]
    embed_description = str(raw_embed.get("description") or "").strip()[:4000]
    embed_image = str(raw_embed.get("imageUrl") or "").strip()
    embed_color = str(raw_embed.get("color") or "#315b9b").strip()
    if embed_title or embed_description or embed_image:
        try:
            color_value = int(embed_color.lstrip("#"), 16) if re.fullmatch(r"#?[0-9a-fA-F]{6}", embed_color) else 0x315B9B
            embed = discord.Embed(title=embed_title or None, description=embed_description or None, color=color_value)
            if embed_image:
                parsed_image = urlparse(embed_image)
                if parsed_image.scheme not in {"http", "https"} or not parsed_image.netloc:
                    return _json(request, {"error": "Embed image must be a valid HTTP or HTTPS URL."}, 400)
                embed.set_image(url=embed_image)
        except (TypeError, ValueError):
            return _json(request, {"error": "The embed settings are invalid."}, 400)
    raw_files = body.get("files") if isinstance(body.get("files"), list) else []
    if len(raw_files) > 5:
        return _json(request, {"error": "Attach no more than five images."}, 400)
    discord_files = []
    total_bytes = 0
    allowed_types = {"image/png", "image/jpeg", "image/gif", "image/webp"}
    try:
        for item in raw_files:
            if not isinstance(item, dict):
                continue
            filename = os.path.basename(str(item.get("filename") or "image"))[:100]
            content_type = str(item.get("contentType") or "").lower()
            if content_type not in allowed_types:
                return _json(request, {"error": "Only PNG, JPG, GIF, and WEBP image attachments are supported."}, 400)
            encoded = str(item.get("data") or "")
            if not encoded:
                continue
            raw = base64.b64decode(encoded, validate=True)
            if len(raw) > 8 * 1024 * 1024:
                return _json(request, {"error": f"{filename} is larger than 8 MB."}, 400)
            total_bytes += len(raw)
            if total_bytes > 20 * 1024 * 1024:
                return _json(request, {"error": "The combined image attachments cannot exceed 20 MB."}, 400)
            discord_files.append(discord.File(io.BytesIO(raw), filename=filename))
    except (ValueError, TypeError):
        return _json(request, {"error": "An image attachment could not be read."}, 400)
    if not content.strip() and embed is None and not discord_files:
        return _json(request, {"error": "Add message text, an embed, or an image."}, 400)
    if isinstance(channel, discord.ForumChannel) and not post_name:
        return _json(request, {"error": "Forum posts need a post name."}, 400)
    try:
        if isinstance(channel, discord.ForumChannel):
            created = await channel.create_thread(
                name=post_name,
                content=content or None,
                embed=embed,
                files=discord_files,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            thread = getattr(created, "thread", None)
            starter = getattr(created, "message", None)
            await _audit(request, gid, user, "send_message", f"Forum post created in #{channel.name}: {post_name}")
            return _json(request, {"ok": True, "channelId": str(channel.id), "channelName": channel.name, "threadId": str(thread.id) if thread else None, "messageId": str(starter.id) if starter else None, "kind": "forum"})
        sent = await channel.send(content=content or None, embed=embed, files=discord_files or None, allowed_mentions=discord.AllowedMentions.none())
        await _audit(request, gid, user, "send_message", f"{module_name} message sent to #{channel.name}")
        return _json(request, {"ok": True, "channelId": str(channel.id), "channelName": channel.name, "messageId": str(sent.id), "kind": "text"})
    except discord.Forbidden:
        return _json(request, {"error": "The bot cannot send messages in that channel. Check its permissions."}, 403)
    except discord.HTTPException as exc:
        return _json(request, {"error": f"Discord could not send the message (HTTP {exc.status})."}, 502)


def _format_message_placeholders(template, member=None, actor=None, guild=None, reason="", action="", old_rank="", new_rank="", member_count=None):
    member_name = getattr(member, "display_name", None) or getattr(member, "name", None) or ""
    member_username = getattr(member, "name", None) or member_name
    member_mention = getattr(member, "mention", None) or member_name
    actor_name = actor.get("username", "Staff") if isinstance(actor, dict) else (getattr(actor, "display_name", None) or getattr(actor, "name", None) or "Staff")
    actor_mention = getattr(actor, "mention", None) or actor_name
    server_name = getattr(guild or getattr(member, "guild", None), "name", "")
    values = {
        "{user}": str(member_name),
        "{username}": str(member_name),
        "{display_name}": str(member_name),
        "{member}": str(member_name),
        "{mention}": str(member_mention),
        "{user_mention}": str(member_mention),
        "{member_mention}": str(member_mention),
        "{actor}": str(actor_name),
        "{actor_username}": str(actor_name),
        "{actor_mention}": str(actor_mention),
        "{server}": str(server_name),
        "{reason}": str(reason or "No reason provided"),
        "{action}": str(action or ""),
        "{old_rank}": str(old_rank or ""),
        "{new_rank}": str(new_rank or ""),
    }
    if member_count is not None:
        values["{member_count}"] = str(member_count)
    for token, value in values.items():
        template = template.replace(token, value)
    return template


def _profile_display_name(member):
    return (getattr(member, "global_name", None) or member.name).strip()


def _role_nickname_value(member, rule):
    base = _profile_display_name(member)
    prefix = str(rule.get("prefix") or "")
    suffix = str(rule.get("suffix") or "")
    if prefix and base.casefold().startswith(prefix.casefold()):
        prefix = ""
    if suffix and base.casefold().endswith(suffix.casefold()):
        suffix = ""
    available = max(0, 32 - len(prefix) - len(suffix))
    return (prefix + base[:available] + suffix)[:32]


async def _apply_role_nickname(member, rules):
    if member.bot:
        return False
    match = next((rule for rule in rules if str(rule.get("roleId", "")).isdigit() and any(str(role.id) == str(rule["roleId"]) for role in member.roles)), None)
    desired = _role_nickname_value(member, match) if match else _profile_display_name(member)[:32]
    if desired == member.nick:
        return False
    try:
        await member.edit(nick=desired, reason="Cedar Cove role nickname rule")
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


async def _welcome_leave_member_join(member):
    bot = member.guild._state._get_client()
    store = getattr(bot, "staff_dashboard_store", None)
    if store is None:
        return
    config = await store.get(str(member.guild.id), {})
    module = (config.get("modules") or {}).get("welcome") or {}
    bot_mode = str(module.get("botMode") or "ignore").lower()
    if member.bot and bot_mode not in {"welcome", "welcome_and_role"}:
        return

    role_id = str(module.get("roleId") or "")
    should_assign_role = bool(role_id.isdigit() and (not member.bot or bot_mode == "welcome_and_role"))
    if should_assign_role:
        role = member.guild.get_role(int(role_id))
        if role and role < member.guild.me.top_role and role not in member.roles:
            try:
                await member.add_roles(role, reason="Automatic role on join")
            except (discord.Forbidden, discord.HTTPException):
                pass

    channel_id = str(module.get("channelId") or "")
    if not module.get("enabled") or not channel_id.isdigit():
        return
    channel = member.guild.get_channel(int(channel_id))
    if not isinstance(channel, discord.TextChannel):
        return
    template = str(module.get("message") or "Welcome {user} to {server}!").strip()[:1800]
    message = _format_message_placeholders(template, member=member, guild=member.guild, member_count=member.guild.member_count or len(member.guild.members))
    try:
        await channel.send(message, allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
    except (discord.Forbidden, discord.HTTPException):
        pass


async def _welcome_leave_member_remove(member):
    if member.bot:
        return
    bot = member.guild._state._get_client()
    store = getattr(bot, "staff_dashboard_store", None)
    if store is None:
        return
    config = await store.get(str(member.guild.id), {})
    module = (config.get("modules") or {}).get("goodbye") or {}
    channel_id = str(module.get("channelId") or "")
    if not module.get("enabled") or not channel_id.isdigit():
        return
    channel = member.guild.get_channel(int(channel_id))
    if not isinstance(channel, discord.TextChannel):
        return
    template = str(module.get("message") or "{username} has left {server}.").strip()[:1800]
    message = _format_message_placeholders(template, member=member, guild=member.guild, member_count=max(0, (member.guild.member_count or len(member.guild.members)) - 1))
    try:
        await channel.send(message, allowed_mentions=discord.AllowedMentions.none())
    except (discord.Forbidden, discord.HTTPException):
        pass


async def _role_nickname_member_update(before, after):
    if before.guild is None:
        return
    if before.roles == after.roles:
        return
    store = getattr(_configured_bot, "role_nicknames_store", None)
    if store is None:
        return
    rules = await store.get(str(after.guild.id), [])
    if isinstance(rules, list):
        await _apply_role_nickname(after, rules)


async def _role_nickname_sync_loop(bot):
    await bot.wait_until_ready()
    while not bot.is_closed():
        store = getattr(bot, "role_nicknames_store", None)
        if store is not None:
            for guild in list(bot.guilds):
                try:
                    rules = await store.get(str(guild.id), [])
                    if not isinstance(rules, list) or not rules:
                        continue
                    for member in list(guild.members):
                        await _apply_role_nickname(member, rules)
                except Exception as exc:
                    logger = getattr(bot, "staff_dashboard_logger", None)
                    if logger:
                        logger.warning("Role nickname sync failed for guild %s: %s", guild.id, exc)
        await asyncio.sleep(300)


async def get_role_nicknames(request):
    user, error = await _authorized(request)
    if error:
        return error
    gid = request.match_info["guild_id"]
    if not gid.isdigit() or request.app["staff_bot"].get_guild(int(gid)) is None:
        return _json(request, {"error": "The bot is not in that Discord server."}, 404)
    rules = await request.app["role_nicknames_store"].get(gid, [])
    return _json(request, {"guildId": gid, "rules": rules if isinstance(rules, list) else []})


async def save_role_nicknames(request):
    user, error = await _authorized(request)
    if error:
        return error
    gid = request.match_info["guild_id"]
    guild = request.app["staff_bot"].get_guild(int(gid)) if gid.isdigit() else None
    if guild is None:
        return _json(request, {"error": "The bot is not in that Discord server."}, 404)
    try:
        body = await request.json()
    except Exception:
        return _json(request, {"error": "Invalid JSON body."}, 400)
    incoming = body.get("rules")
    if not isinstance(incoming, list) or len(incoming) > 100:
        return _json(request, {"error": "Rules must be a list of up to 100 items."}, 400)
    rules, seen = [], set()
    for item in incoming:
        if not isinstance(item, dict):
            continue
        role_id = str(item.get("roleId") or "")
        role = guild.get_role(int(role_id)) if role_id.isdigit() else None
        if role is None or role.is_default():
            return _json(request, {"error": "Choose a valid role from this server."}, 400)
        if role_id in seen:
            return _json(request, {"error": "Each role can have only one nickname rule."}, 400)
        seen.add(role_id)
        prefix, suffix = str(item.get("prefix") or "")[:20], str(item.get("suffix") or "")[:20]
        if not prefix and not suffix:
            return _json(request, {"error": "Each rule needs a prefix, suffix, or both."}, 400)
        rules.append({"roleId": role_id, "roleName": role.name, "prefix": prefix, "suffix": suffix})
    if not guild.me.guild_permissions.manage_nicknames:
        return _json(request, {"error": "The bot needs Manage Nicknames permission to apply role nickname rules."}, 403)
    store = request.app["role_nicknames_store"]
    previous_rules = await store.get(gid, [])
    if not isinstance(previous_rules, list):
        previous_rules = []
    await store.set(gid, rules)
    updated = 0
    try:
        members = [member async for member in guild.fetch_members(limit=None)]
    except discord.HTTPException:
        members = list(guild.members)
    for member in members:
        if member.bot:
            continue
        match = next((rule for rule in rules if any(str(role.id) == str(rule["roleId"]) for role in member.roles)), None)
        desired = _role_nickname_value(member, match) if match else _profile_display_name(member)[:32]
        if desired != member.nick:
            try:
                await member.edit(nick=desired, reason="Cedar Cove role nickname rule sync")
                updated += 1
            except (discord.Forbidden, discord.HTTPException):
                pass
    await _audit(request, gid, user, "save_role_nicknames", f"Saved {len(rules)} rules; updated {updated} members")
    return _json(request, {"ok": True, "rules": rules, "updatedMembers": updated})


async def get_role_connections(request):
    user, error = await _authorized(request)
    if error:
        return error
    guild, error = await _guild(request, user)
    if error:
        return error
    storage = getattr(request.app["staff_bot"], "role_connections_storage", None)
    if storage is None:
        return _json(request, {"error": "Role Connections storage is unavailable."}, 503)
    items = await storage.get_connections(guild.id)
    settings = await storage.get_settings(guild.id)
    return _json(request, {"guildId": str(guild.id), "items": items, "enabled": settings.get("enabled", True)})


async def save_role_connections(request):
    user, error = await _authorized(request)
    if error:
        return error
    guild, error = await _guild(request, user)
    if error:
        return error
    storage = getattr(request.app["staff_bot"], "role_connections_storage", None)
    if storage is None:
        return _json(request, {"error": "Role Connections storage is unavailable."}, 503)
    try:
        body = await request.json()
    except Exception:
        return _json(request, {"error": "Invalid JSON body."}, 400)
    items = body.get("items")
    if not isinstance(items, list) or len(items) > 100:
        return _json(request, {"error": "Provide up to 100 role connections."}, 400)
    try:
        live_roles = await guild.fetch_roles()
    except discord.Forbidden:
        return _json(request, {"error": "The bot cannot read this server's roles. Check its View Channels and role access."}, 403)
    except discord.HTTPException as exc:
        request.app["staff_logger"].exception("Could not refresh roles for role connections in guild %s", guild.id)
        return _json(request, {"error": "Discord could not refresh this server's roles. Try again shortly."}, 502)
    # Discord's REST role refresh can briefly disagree with the gateway cache.
    # The dashboard role dropdown is populated from guild.roles, so validate
    # against both sources to avoid rejecting a role the user just selected.
    roles_by_id = {str(role.id): role for role in guild.roles}
    roles_by_id.update({str(role.id): role for role in live_roles})
    cleaned = []
    for item in items:
        if not isinstance(item, dict):
            return _json(request, {"error": "Invalid role connection."}, 400)
        main_id = str(item.get("main_role_id") or "").strip()
        main_role = roles_by_id.get(main_id)
        if main_role is None or main_role.is_default():
            return _json(request, {"error": f"The selected main role (ID {main_id or 'missing'}) was not found in {guild.name}. Refresh the role list and select it again."}, 400)
        conditions = item.get("connection_roles", [])
        if not isinstance(conditions, list) or not 1 <= len(conditions) <= 10:
            return _json(request, {"error": "Each connection needs between 1 and 10 conditions."}, 400)
        seen = set()
        clean_conditions = []
        for condition in conditions:
            if not isinstance(condition, dict):
                return _json(request, {"error": "Invalid condition."}, 400)
            role_id = str(condition.get("role_id") or "").strip()
            role = roles_by_id.get(role_id)
            kind = str(condition.get("condition") or "has").lower()
            if role is None or role.is_default() or kind not in ("has", "not_has"):
                return _json(request, {"error": f"The selected condition role (ID {role_id or 'missing'}) was not found in {guild.name}, or its rule is invalid. Refresh the role list and select it again."}, 400)
            if role.id == main_role.id or role_id in seen:
                return _json(request, {"error": "Condition roles must be unique and cannot match the main role."}, 400)
            seen.add(role_id)
            clean_conditions.append({"role_id": role.id, "condition": kind})
        mode = str(item.get("combine_mode") or "and").lower()
        if mode not in ("and", "or"):
            return _json(request, {"error": "Choose AND or OR for condition logic."}, 400)
        name = str(item.get("name") or main_role.name).strip()[:80] or main_role.name
        connection_id = str(item.get("id") or "")
        if connection_id:
            existing = await storage.get_connection(guild.id, connection_id)
            if not existing:
                return _json(request, {"error": "A role connection no longer exists. Refresh and try again."}, 404)
            await storage.update_connection(guild.id, connection_id, {
                "name": name, "main_role_id": main_role.id,
                "connection_roles": clean_conditions, "combine_mode": mode,
                "enabled": bool(item.get("enabled", True))
            })
            cleaned.append(await storage.get_connection(guild.id, connection_id))
        else:
            new_id = await storage.create_connection(guild.id, name, main_role.id, clean_conditions, mode)
            await storage.update_connection(guild.id, new_id, {"enabled": bool(item.get("enabled", True))})
            cleaned.append(await storage.get_connection(guild.id, new_id))
    existing_items = await storage.get_connections(guild.id)
    keep_ids = {item["id"] for item in cleaned}
    for old in existing_items:
        if old["id"] not in keep_ids:
            await storage.delete_connection(guild.id, old["id"])
    await storage.update_settings(guild.id, {"enabled": bool(body.get("enabled", True))})
    await _audit(request, str(guild.id), user, "save_role_connections", f"Saved {len(cleaned)} role connections")
    return _json(request, {"ok": True, "items": cleaned, "enabled": bool(body.get("enabled", True))})


async def list_audit(request):
    user, error = await _authorized(request)
    if error:
        return error
    gid = request.match_info["guild_id"]
    if not gid.isdigit() or request.app["staff_bot"].get_guild(int(gid)) is None:
        return _json(request, {"error": "This server is not allowed."}, 403)
    records = await request.app["audit_store"].get(gid, [])
    return _json(request, {"items": list(reversed(records[-100:]))})


async def _set_dashboard_access(request, *, allowed, discord_id=None, username=None):
    auth_db = request.app["staff_bot"].auth_db
    users = auth_db["users"]
    sessions = auth_db["sessions"]

    if discord_id:
        if not str(discord_id).isdigit():
            return {"found": False, "error": "Invalid Discord account ID."}
        query = {"discordId": str(discord_id)}
    elif username:
        username = str(username).strip()
        if not username or len(username) > 100:
            return {"found": False, "error": "Provide a valid website username."}
        query = {"usernameLower": username.casefold()}
    else:
        return {"found": False, "error": "Provide a website username or Discord account ID."}

    user = await users.find_one(query, {"_id": 1, "username": 1, "discordId": 1})
    if user is None and username:
        user = await users.find_one(
            {"username": {"$regex": "^" + re.escape(username) + "$", "$options": "i"}},
            {"_id": 1, "username": 1, "discordId": 1},
        )
    if user is None:
        return {"found": False}

    await users.update_one(
        {"_id": user["_id"]},
        {"$set": {
            "whitelisted": bool(allowed),
            "dashboardAccessUpdatedAt": datetime.now(timezone.utc),
        }},
    )
    if not allowed:
        await sessions.delete_many({"userId": user["_id"]})

    return {
        "found": True,
        "username": user.get("username", ""),
        "discordId": user.get("discordId", str(discord_id or "")),
        "whitelisted": bool(allowed),
    }


async def _delete_linked_dashboard_account(request, discord_id):
    if not str(discord_id).isdigit():
        return {"deleted": False, "error": "Invalid Discord account ID."}

    auth_db = request.app["staff_bot"].auth_db
    users = auth_db["users"]
    sessions = auth_db["sessions"]
    user = await users.find_one({"discordId": str(discord_id)}, {"_id": 1})
    if user is None:
        return {"deleted": False, "found": False}

    await sessions.delete_many({"userId": user["_id"]})
    await users.delete_one({"_id": user["_id"]})
    return {"deleted": True, "found": True}


async def staff_dashboard_accounts(request):
    user, guild, error = await _staff_manager(request)
    if error:
        return error
    users = request.app["staff_bot"].auth_db["users"]
    cursor = users.find(
        {"$or": [{"whitelisted": True}, {"dashboardAccessSuspended": True}]},
        {"username": 1, "whitelisted": 1, "dashboardAccessSuspended": 1},
    ).sort("usernameLower", 1)
    items = []
    async for account in cursor:
        username = str(account.get("username") or "").strip()
        if username:
            items.append({"username": username, "suspended": bool(account.get("dashboardAccessSuspended"))})
    return _json(request, {"items": items})


async def staff_dashboard_account_action(request):
    actor, guild, error = await _staff_manager(request)
    if error:
        return error
    try:
        body = await request.json()
    except Exception:
        return _json(request, {"error": "Invalid JSON body."}, 400)
    username = str(body.get("username") or "").strip()
    action = str(body.get("action") or "").strip().lower()
    if not username or len(username) > 100:
        return _json(request, {"error": "Enter a valid website username."}, 400)
    if username.casefold() == str(actor.get("username") or "").casefold() and action == "revoke":
        return _json(request, {"error": "You cannot revoke or delete your own account."}, 400)
    auth_db = request.app["staff_bot"].auth_db
    users, sessions = auth_db["users"], auth_db["sessions"]
    account = await users.find_one(
        {"usernameLower": username.casefold()},
        {"_id": 1, "username": 1, "whitelisted": 1, "dashboardAccessSuspended": 1},
    )
    if account is None:
        account = await users.find_one(
            {"username": {"$regex": "^" + re.escape(username) + "$", "$options": "i"}},
            {"_id": 1, "username": 1, "whitelisted": 1, "dashboardAccessSuspended": 1},
        )
    if account is None:
        return _json(request, {"error": "No website account exists with that username."}, 404)

    now = datetime.now(timezone.utc)
    if action == "add":
        await users.update_one(
            {"_id": account["_id"]},
            {"$set": {"whitelisted": True, "dashboardAccessUpdatedAt": now},
             "$unset": {"dashboardAccessSuspended": ""}},
        )
        message = "Dashboard access granted."
    elif action == "renew":
        if not account.get("dashboardAccessSuspended"):
            return _json(request, {"error": "This account is not awaiting access renewal."}, 409)
        await users.update_one(
            {"_id": account["_id"]},
            {"$set": {"whitelisted": True, "dashboardAccessUpdatedAt": now},
             "$unset": {"dashboardAccessSuspended": ""}},
        )
        message = "Dashboard access renewed."
    elif action == "revoke":
        await sessions.delete_many({"userId": account["_id"]})
        await users.delete_one({"_id": account["_id"]})
        message = "Website account deleted and all active sessions revoked."
    else:
        return _json(request, {"error": "Unknown account action."}, 400)
    await _audit(request, str(guild.id), actor, "dashboard_account_" + action, username)
    return _json(request, {"ok": True, "username": account.get("username", username), "message": message})




async def _audit(request, gid, user, action, detail):
    store = request.app["audit_store"]
    records = await store.get(gid, [])
    if not isinstance(records, list):
        records = []
    records.append({"time": int(time.time()), "actor": str(user.get("username", "staff"))[:80], "action": action, "detail": detail[:500]})
    await store.set(gid, records[-500:])




async def _staff_guild(request, user=None):
    bot = request.app["staff_bot"]
    cedar_guilds = [guild for guild in bot.guilds if guild.name.casefold().strip() == "cedar cove"]
    if not cedar_guilds:
        cedar_guilds = [guild for guild in bot.guilds if "cedar cove" in guild.name.casefold()]
    if not cedar_guilds:
        return None
    return sorted(cedar_guilds, key=lambda guild: guild.name.casefold())[0]


async def _can_manage_staff(user, guild, request):
    # Match the dashboard login username to the Discord username in Cedar Cove.
    # No linked Discord ID or OAuth account is required.
    username = str((user or {}).get("username") or (user or {}).get("userName") or "").strip().lstrip("@").casefold()
    if not username:
        return False

    staff_config = await request.app["staff_store"].get(str(guild.id), {})
    ladder_items = (((staff_config.get("modules") or {}).get("staff_ladder") or {}).get("items") or [])
    ladder_role_ids = [item.get("roleId") for item in ladder_items if isinstance(item, dict)]

    for member in guild.members:
        if not member.bot and str(member.name or "").strip().casefold() == username:
            return bool(_member_staff_roles(member, ladder_role_ids))

    # If the member cache is incomplete, make one server-side lookup by username.
    try:
        async for member in guild.fetch_members(limit=None):
            if not member.bot and str(member.name or "").strip().casefold() == username:
                return bool(_member_staff_roles(member, ladder_role_ids))
    except (discord.Forbidden, discord.HTTPException):
        pass
    return False



async def _staff_manager(request):
    user, error = await _authorized(request)
    if error:
        return None, None, error

    guild = await _staff_guild(request, user)
    if guild is None:
        return None, None, _json(request, {"error": "Cedar Cove server could not be identified."}, 503)

    if not await _can_manage_staff(user, guild, request):
        return None, None, _json(request, {"error": "Your website username does not match an active Cedar Cove staff member."}, 403)

    return user, guild, None


async def dashboard_access(request):
    user, error = await _authorized(request)
    if error:
        return error
    guild = await _staff_guild(request, user)
    if guild is None:
        return _json(request, {"staffManagement": False, "error": "Cedar Cove server could not be identified."}, 200)
    allowed = await _can_manage_staff(user, guild, request)
    return _json(request, {
        "staffManagement": bool(allowed),
        "guildId": str(guild.id),
        "guildName": guild.name,
    })


def _member_staff_roles(member, configured_role_ids=None):
    configured_role_ids = {str(value) for value in (configured_role_ids or [])}
    recognized = {"owner", "co owner", "coowner", "admin", "administrator", "mod", "moderator", "trial staff", "helper", "socials manager", "staff"}
    return [role.name for role in sorted(member.roles, key=lambda role: role.position, reverse=True)
            if re.sub(r"[^a-z0-9]+", " ", role.name.casefold()).strip() in recognized or str(role.id) in configured_role_ids]


def _loa_state(record, now=None):
    now = int(now or time.time())
    loa = record.get("loa")
    if not isinstance(loa, dict) or not loa.get("active"):
        return "none"
    end = int(loa.get("endAt") or 0)
    if end and end <= now:
        return "expired"
    if end and end - now <= 3 * 86400:
        return "near_expiry"
    return "on_leave"



async def public_staff_list(request):
    bot = request.app["staff_bot"]
    named_guilds = [guild for guild in bot.guilds if "cedar cove" in guild.name.casefold()]
    if named_guilds:
        guild = sorted(named_guilds, key=lambda item: (item.name.casefold() != "cedar cove", item.name.casefold()))[0]
    elif len(bot.guilds) == 1:
        guild = bot.guilds[0]
    else:
        return _json(request, {"error": "Cedar Cove server could not be identified.", "items": []}, 503)

    staff_config = await request.app["staff_store"].get(str(guild.id), {})
    ladder_items = (((staff_config.get("modules") or {}).get("staff_ladder") or {}).get("items") or [])
    ladder_role_ids = [item.get("roleId") for item in ladder_items if isinstance(item, dict)]

    items = []
    for member in guild.members:
        if member.bot:
            continue
        roles = _member_staff_roles(member, ladder_role_ids)
        if not roles:
            continue
        items.append({
            "id": str(member.id),
            "displayName": member.display_name,
            "role": roles[0],
            "avatar": member.display_avatar.with_size(256).url,
        })

    items.sort(key=lambda item: item["displayName"].casefold())
    return _json(request, {"items": items})


async def staff_list(request):
    user, guild, error = await _staff_manager(request)
    if error:
        return error
    records = await request.app["staff_management_store"].get(str(guild.id), {})
    if not isinstance(records, dict):
        records = {}
    staff_config = await request.app["staff_store"].get(str(guild.id), {})
    ladder_items = (((staff_config.get("modules") or {}).get("staff_ladder") or {}).get("items") or [])
    ladder_role_ids = [item.get("roleId") for item in ladder_items if isinstance(item, dict)]
    items = []
    for member in sorted(guild.members, key=lambda m: m.display_name.casefold()):
        roles = _member_staff_roles(member, ladder_role_ids)
        record = records.get(str(member.id), {})
        suspended = bool(record.get("suspended"))
        if (not roles and not suspended) or member.bot:
            continue
        loa_status = _loa_state(record)
        items.append({"id": str(member.id), "username": member.name, "displayName": member.display_name, "avatar": member.display_avatar.url, "roles": roles or ["Member (suspended)"], "warnings": len(record.get("warnings", [])), "strikes": len(record.get("strikes", [])), "suspended": suspended, "loaStatus": loa_status})
    return _json(request, {"guild": guild.name, "items": items, "viewerRoles": ["Dashboard Authorized"]})


async def staff_detail(request):
    user, guild, error = await _staff_manager(request)
    if error:
        return error
    member_id = request.match_info["member_id"]
    if not member_id.isdigit():
        return _json(request, {"error": "Invalid Discord member ID."}, 400)
    try:
        member = guild.get_member(int(member_id)) or await guild.fetch_member(int(member_id))
    except discord.NotFound:
        return _json(request, {"error": "Staff member is no longer in the server."}, 404)
    except discord.HTTPException:
        return _json(request, {"error": "Discord could not load this member. Try again."}, 502)
    staff_config = await request.app["staff_store"].get(str(guild.id), {})
    ladder_items = (((staff_config.get("modules") or {}).get("staff_ladder") or {}).get("items") or [])
    ladder_role_ids = [entry.get("roleId") for entry in ladder_items if isinstance(entry, dict)]
    roles = _member_staff_roles(member, ladder_role_ids)
    record = await request.app["staff_management_store"].get(str(guild.id), {})
    item = record.get(str(member.id), {}) if isinstance(record, dict) else {}
    if member.bot or (not roles and not item.get("suspended")):
        return _json(request, {"error": "Only current or suspended human staff members can be managed here."}, 403)
    return _json(request, {"member": {"id": str(member.id), "username": member.name, "displayName": member.display_name, "roles": _member_staff_roles(member, ladder_role_ids)}, "record": item, "loaStatus": _loa_state(item)})


async def staff_action_settings(request):
    user, guild, error = await _staff_manager(request)
    if error:
        return error
    config = await request.app["staff_store"].get(str(guild.id), {})
    settings = ((config.get("modules") or {}).get("staff_actions") or {})
    if request.method == "GET":
        return _json(request, {"settings": settings})
    try:
        body = await request.json()
    except Exception:
        return _json(request, {"error": "Invalid JSON body."}, 400)
    channels = {str(c.id) for c in guild.text_channels}
    roles = {str(r.id) for r in guild.roles}
    for key in ("promotionChannelId", "retirementChannelId", "firedChannelId", "staffLadderAnnouncementChannelId"):
        value = str(body.get(key) or "")
        if value and value not in channels:
            return _json(request, {"error": "Choose a valid text channel for " + key + "."}, 400)
    for key in ("memberRoleId", "retiredRoleId"):
        value = str(body.get(key) or "")
        if not value or value not in roles:
            return _json(request, {"error": "Choose a valid Discord role for " + key + "."}, 400)
    roster_style = str(body.get("staffRosterNameStyle") or "prefix").lower()
    if roster_style not in {"prefix", "display_name"}:
        return _json(request, {"error": "Choose a valid staff roster name style."}, 400)
    roster_prefix = str(body.get("staffRosterPrefix") or "[role_{role_name}]").strip()[:80]
    settings = {
        "promotionChannelId": str(body.get("promotionChannelId") or ""),
        "promotionMessage": str(body.get("promotionMessage") or "")[:1800],
        "retirementChannelId": str(body.get("retirementChannelId") or ""),
        "retirementMessage": str(body.get("retirementMessage") or "")[:1800],
        "firedChannelId": str(body.get("firedChannelId") or ""),
        "firedMessage": str(body.get("firedMessage") or "")[:1800],
        "staffLadderAnnouncementChannelId": str(body.get("staffLadderAnnouncementChannelId") or ""),
        "staffRosterNameStyle": roster_style,
        "staffRosterPrefix": roster_prefix,
        "memberRoleId": str(body.get("memberRoleId")),
        "retiredRoleId": str(body.get("retiredRoleId")),
    }
    config.setdefault("modules", {})["staff_actions"] = settings
    await request.app["staff_store"].set(str(guild.id), config)
    await _update_staff_ladder_post(guild)
    return _json(request, {"ok": True, "settings": settings})


async def _send_staff_announcement(guild, channel_id, template, member, actor, reason, action, old_rank="", new_rank=""):
    channel = guild.get_channel(int(channel_id)) if str(channel_id).isdigit() else None
    if not isinstance(channel, discord.TextChannel) or not template:
        return
    message = _format_message_placeholders(template, member=member, actor=actor, guild=guild, reason=reason, action=action, old_rank=old_rank, new_rank=new_rank)
    try:
        await channel.send(message[:2000], allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
    except (discord.Forbidden, discord.HTTPException):
        # Role changes remain successful even if the announcement channel is unavailable.
        return


async def staff_action(request):
    user, guild, error = await _staff_manager(request)
    if error:
        return error
    member_id = request.match_info["member_id"]
    if not member_id.isdigit():
        return _json(request, {"error": "Invalid Discord member ID."}, 400)
    try:
        member = guild.get_member(int(member_id)) or await guild.fetch_member(int(member_id))
    except discord.NotFound:
        return _json(request, {"error": "Staff member is no longer in the server."}, 404)
    except discord.HTTPException:
        return _json(request, {"error": "Discord could not load this member. Try again."}, 502)
    staff_config_for_check = await request.app["staff_store"].get(str(guild.id), {})
    ladder_for_check = (((staff_config_for_check.get("modules") or {}).get("staff_ladder") or {}).get("items") or [])
    ladder_role_ids_for_check = [entry.get("roleId") for entry in ladder_for_check if isinstance(entry, dict)]
    existing_records = await request.app["staff_management_store"].get(str(guild.id), {})
    existing_record = existing_records.get(member_id, {}) if isinstance(existing_records, dict) else {}
    if member.bot or (not _member_staff_roles(member, ladder_role_ids_for_check) and not existing_record.get("suspended")):
        return _json(request, {"error": "Only current or suspended human staff members can be managed here."}, 403)
    try:
        body = await request.json()
    except Exception:
        return _json(request, {"error": "Invalid JSON body."}, 400)
    action = str(body.get("action") or "").strip().lower()
    reason = str(body.get("reason") or "").strip()[:1000]
    now = int(time.time())
    store = request.app["staff_management_store"]
    records = await store.get(str(guild.id), {})
    if not isinstance(records, dict):
        records = {}
    record = records.setdefault(member_id, {"warnings": [], "strikes": [], "loa": None, "suspended": False})
    actor = {"id": str(user.get("discordId")), "username": str(user.get("discordUsername") or user.get("username") or "Staff manager")[:100]}
    if action in {"retire", "fire", "fired"}:
        is_fired = action in {"fire", "fired"}
        if is_fired and not reason:
            return _json(request, {"error": "A reason is required to fire a staff member."}, 400)
        if str(member.id) == str(user.get("discordId")) and is_fired:
            return _json(request, {"error": "You cannot fire yourself through staff management."}, 400)
        config = await request.app["staff_store"].get(str(guild.id), {})
        settings = ((config.get("modules") or {}).get("staff_actions") or {})
        member_role = guild.get_role(int(settings.get("memberRoleId") or 0)) if str(settings.get("memberRoleId") or "").isdigit() else None
        retired_role = guild.get_role(int(settings.get("retiredRoleId") or 0)) if str(settings.get("retiredRoleId") or "").isdigit() else None
        if not member_role or not retired_role:
            return _json(request, {"error": "Configure the Member and Retired from Staff roles in Staff Management settings first."}, 400)
        ladder = (((config.get("modules") or {}).get("staff_ladder") or {}).get("items") or [])
        staff_roles = {role for role in member.roles if re.sub(r"[^a-z0-9]+", " ", role.name.casefold()).strip() in {"owner", "co owner", "coowner", "admin", "administrator", "mod", "moderator", "trial staff", "helper", "socials manager", "staff"}}
        for item in ladder:
            rid = str(item.get("roleId") or "")
            role = guild.get_role(int(rid)) if rid.isdigit() else None
            if role and role in member.roles:
                staff_roles.add(role)
        if not staff_roles:
            return _json(request, {"error": "This member has no recognized staff role to retire."}, 400)
        if not guild.me.guild_permissions.manage_roles:
            return _json(request, {"error": "The bot needs Manage Roles permission."}, 403)
        if any(role >= guild.me.top_role for role in [member_role, retired_role, *staff_roles]):
            return _json(request, {"error": "Move the bot's highest role above the Member, Retired from Staff, and staff roles."}, 403)

        # Revoke dashboard access and invalidate active website sessions,
        # but preserve the person's website account and its existing data.
        try:
            access_result = await _set_dashboard_access(
                request, discord_id=str(member.id), allowed=False
            )
            access_revoked = bool(access_result.get("found") and access_result.get("whitelisted") is False)
        except Exception:
            request.app["staff_logger"].exception("Staff dashboard access revocation failed")
            return _json(request, {"error": "Could not update the linked website account. No Discord roles were changed."}, 502)

        try:
            await member.remove_roles(*staff_roles, reason=f"Staff {'fired' if is_fired else 'retired'} by {actor['username']}: {reason or 'No reason provided'}")
            add_roles = [role for role in (member_role, retired_role) if role not in member.roles]
            if add_roles:
                await member.add_roles(*add_roles, reason=f"Staff {'fired' if is_fired else 'retired'} by {actor['username']}")
        except discord.Forbidden:
            return _json(request, {"error": "Dashboard access was revoked, but Discord denied the role change. Check Manage Roles and role hierarchy."}, 403)
        except discord.HTTPException:
            return _json(request, {"error": "Dashboard access was revoked, but Discord could not update this member's roles."}, 502)

        final_action = "fire" if is_fired else "retire"
        record.setdefault("history", []).append({"action": final_action, "by": actor, "at": now, "reason": reason})
        records.pop(member_id, None)
        await store.set(str(guild.id), records)
        if is_fired:
            await _update_staff_ladder_post(guild, f"{member.display_name} was fired")
            await _send_staff_announcement(guild, settings.get("firedChannelId"), settings.get("firedMessage"), member, actor, reason, "fired")
            await _audit(request, str(guild.id), user, "staff_fired", f"Fired {member_id}: {reason}")
            return _json(request, {"ok": True, "message": ("Staff member fired; dashboard access revoked and website account preserved." if access_revoked else "Staff member fired; no linked website account was found to revoke."), "dashboardAccessRevoked": access_revoked})
        await _update_staff_ladder_post(guild, f"{member.display_name} retired from staff")
        await _send_staff_announcement(guild, settings.get("retirementChannelId"), settings.get("retirementMessage"), member, actor, reason, "retired")
        await _audit(request, str(guild.id), user, "staff_retired", f"Retired {member_id}: {reason or 'No reason provided'}")
        return _json(request, {"ok": True, "message": ("Staff member retired; dashboard access revoked and website account preserved." if access_revoked else "Staff member retired; no linked website account was found to revoke."), "dashboardAccessRevoked": access_revoked})
    elif action in {"promote", "demote"}:
        config = await request.app["staff_store"].get(str(guild.id), {})
        ladder = (((config.get("modules") or {}).get("staff_ladder") or {}).get("items") or [])
        if not ladder:
            return _json(request, {"error": "Set up and save the staff ladder first."}, 400)
        ladder_roles = []
        for item in ladder:
            role = guild.get_role(int(item.get("roleId", 0))) if str(item.get("roleId", "")).isdigit() else None
            if role:
                ladder_roles.append((item, role))
        if not ladder_roles:
            return _json(request, {"error": "None of the saved staff ladder roles still exist in Discord. Re-select the roles and save the ladder."}, 400)
        current_indexes = [i for i, (_, role) in enumerate(ladder_roles) if role in member.roles]
        # First saved rank is highest; last saved rank is lowest.
        current_index = max(current_indexes) if current_indexes else -1
        next_index = current_index - 1 if action == "promote" else current_index + 1
        if action == "demote" and current_index < 0:
            return _json(request, {"error": "This member does not currently hold a staff ladder role."}, 400)
        if next_index < 0 or next_index >= len(ladder_roles):
            edge = "highest" if action == "promote" else "lowest"
            return _json(request, {"error": f"This staff member is already at the {edge} rank."}, 400)
        old_rank = ladder_roles[current_index][0].get("name", ladder_roles[current_index][1].name) if current_index >= 0 else "Not on ladder"
        target_item, target_role = ladder_roles[next_index]
        if not guild.me.guild_permissions.manage_roles:
            return _json(request, {"error": "The bot needs Manage Roles permission to change staff ranks."}, 403)
        if target_role >= guild.me.top_role or any(role >= guild.me.top_role for _, role in ladder_roles if role in member.roles):
            return _json(request, {"error": "Move the bot's highest role above all staff ladder roles."}, 403)
        try:
            remove_roles = [role for _, role in ladder_roles if role in member.roles and role != target_role]
            if remove_roles:
                await member.remove_roles(*remove_roles, reason=f"Staff {action} by {actor['username']}: {reason or 'Staff ladder change'}")
            if target_role not in member.roles:
                await member.add_roles(target_role, reason=f"Staff {action} by {actor['username']}: {reason or 'Staff ladder change'}")
        except discord.Forbidden:
            return _json(request, {"error": "Discord denied the role change. Check Manage Roles and role hierarchy."}, 403)
        except discord.HTTPException:
            return _json(request, {"error": "Discord could not update this staff member's role."}, 502)
        record.setdefault("history", []).append({"action": action, "rank": target_item.get("name", target_role.name), "by": actor, "at": now, "reason": reason})
        settings = (((config.get("modules") or {}).get("staff_actions") or {}))
        await _send_staff_announcement(guild, settings.get("promotionChannelId"), settings.get("promotionMessage"), member, actor, reason, action, old_rank=old_rank, new_rank=target_item.get("name", target_role.name))
        action_word = "promoted" if action == "promote" else "demoted"
        await _update_staff_ladder_post(guild, f"{member.display_name} was {action_word}: {old_rank} -> {target_item.get('name', target_role.name)}")
    elif action in {"warn", "strike"}:
        if not reason:
            return _json(request, {"error": "Enter a reason for this action."}, 400)
        key = "warnings" if action == "warn" else "strikes"
        record.setdefault(key, []).append({"reason": reason, "by": actor, "at": now})
    elif action == "loa_start":
        days = body.get("days", 7)
        try:
            days = max(1, min(90, int(days)))
        except (TypeError, ValueError):
            days = 7
        if not reason:
            return _json(request, {"error": "Enter a reason for the leave of absence."}, 400)
        record["loa"] = {"active": True, "reason": reason, "startAt": now, "endAt": now + days * 86400, "by": actor, "history": (record.get("loa") or {}).get("history", [])}
        record["loa"].setdefault("history", []).append({"action": "started", "by": actor, "at": now, "endAt": now + days * 86400})
    elif action == "loa_extend":
        loa = record.get("loa")
        if not isinstance(loa, dict) or not loa.get("active"):
            return _json(request, {"error": "This staff member has no active leave of absence."}, 400)
        try:
            days = max(1, min(90, int(body.get("days", 7))))
        except (TypeError, ValueError):
            days = 7
        loa["endAt"] = max(now, int(loa.get("endAt") or now)) + days * 86400
        loa.setdefault("history", []).append({"action": "extended", "by": actor, "at": now, "endAt": loa["endAt"], "reason": reason})
    elif action == "loa_end":
        loa = record.get("loa")
        if not isinstance(loa, dict) or not loa.get("active"):
            return _json(request, {"error": "This staff member has no active leave of absence."}, 400)
        loa["active"] = False
        loa["endedAt"] = now
        loa.setdefault("history", []).append({"action": "ended", "by": actor, "at": now, "reason": reason})
    elif action == "suspend":
        if record.get("suspended"):
            return _json(request, {"error": "This staff member is already suspended."}, 400)
        normalize_role = lambda value: re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()
        staff_role_ids = [str(role.id) for role in member.roles if normalize_role(role.name) in {"owner", "co owner", "coowner", "admin", "administrator", "mod", "moderator", "trial staff", "helper", "socials manager", "staff"}]
        normalized_roles = [(role, normalize_role(role.name)) for role in guild.roles]
        member_role = next((role for role, name in normalized_roles if name == "member"), None)
        if member_role is None:
            member_role = next((role for role, name in normalized_roles if name in {"members", "server member", "server members"} or name.startswith("member ")), None)
        if not staff_role_ids:
            return _json(request, {"error": "No recognized staff roles were found to remove."}, 400)
        if member_role is None:
            visible_roles = [role.name for role in guild.roles if "member" in normalize_role(role.name)]
            return _json(request, {"error": f"The bot cannot find a Member role in the selected server '{guild.name}'. Roles containing 'member' visible to the bot: {', '.join(visible_roles) if visible_roles else 'none'}. Make sure the bot is in the correct server and can see its roles."}, 400)
        if not guild.me.guild_permissions.manage_roles:
            return _json(request, {"error": "The bot needs the Manage Roles permission."}, 403)
        if member_role >= guild.me.top_role or any((guild.get_role(int(role_id)) and guild.get_role(int(role_id)) >= guild.me.top_role) for role_id in staff_role_ids):
            return _json(request, {"error": "The bot's highest role must be above the Member role and every staff role it needs to change."}, 403)
        try:
            await member.remove_roles(*(guild.get_role(int(role_id)) for role_id in staff_role_ids if guild.get_role(int(role_id))), reason=f"Staff suspended by {actor['username']}: {reason or 'No reason provided'}")
            added_member_role = member_role not in member.roles
            if added_member_role:
                await member.add_roles(member_role, reason=f"Staff suspended by {actor['username']}")
        except discord.Forbidden:
            return _json(request, {"error": "The bot cannot change one or more roles. Check Manage Roles and role hierarchy."}, 403)
        except discord.HTTPException:
            return _json(request, {"error": "Discord could not update this member's roles. Try again."}, 502)
        record["suspended"] = True
        record["suspensionAddedMemberRole"] = added_member_role
        auth_users = request.app["staff_bot"].auth_db["users"]
        linked_account = await auth_users.find_one({"discordId": str(member.id)}, {"_id": 1})
        if linked_account:
            await auth_users.update_one({"_id": linked_account["_id"]}, {"$set": {"whitelisted": False, "dashboardAccessSuspended": True, "dashboardAccessUpdatedAt": datetime.now(timezone.utc)}})
            await request.app["staff_bot"].auth_db["sessions"].delete_many({"userId": linked_account["_id"]})
        record["suspension"] = {"reason": reason, "by": actor, "at": now, "removedRoleIds": staff_role_ids, "memberRoleId": str(member_role.id)}
    elif action == "unsuspend":
        if not record.get("suspended"):
            return _json(request, {"error": "This staff member is not suspended."}, 400)
        suspension = record.get("suspension") or {}
        restore_roles = [guild.get_role(int(role_id)) for role_id in suspension.get("removedRoleIds", []) if str(role_id).isdigit() and guild.get_role(int(role_id))]
        member_role_id = str(suspension.get("memberRoleId") or "")
        member_role = guild.get_role(int(member_role_id)) if member_role_id.isdigit() else None
        if not guild.me.guild_permissions.manage_roles:
            return _json(request, {"error": "The bot needs the Manage Roles permission."}, 403)
        try:
            if record.get("suspensionAddedMemberRole") and member_role and member_role in member.roles:
                await member.remove_roles(member_role, reason=f"Staff suspension ended by {actor['username']}")
            roles_to_restore = [role for role in restore_roles if role not in member.roles]
            if roles_to_restore:
                await member.add_roles(*roles_to_restore, reason=f"Staff suspension ended by {actor['username']}")
        except discord.Forbidden:
            return _json(request, {"error": "The bot cannot restore one or more roles. Check Manage Roles and role hierarchy."}, 403)
        except discord.HTTPException:
            return _json(request, {"error": "Discord could not restore this member's roles. Try again."}, 502)
        record["suspended"] = False
        record["suspensionEndedAt"] = now
    elif action in {"grant_dashboard_access", "revoke_dashboard_access"}:
        target_username = str(body.get("username") or "").strip()
        if not target_username:
            return _json(request, {"error": "Enter the website username to update."}, 400)
        allowed = action == "grant_dashboard_access"
        try:
            payload = await _set_dashboard_access(
                request, username=target_username, allowed=allowed
            )
            if not payload.get("found"):
                return _json(request, {"error": payload.get("error", "No linked website account was found.")}, 404)
        except Exception:
            request.app["staff_logger"].exception("Dashboard access update failed")
            return _json(request, {"error": "Could not update the linked website account in MongoDB."}, 502)
        record.setdefault("accountActions", []).append({"action": action, "username": payload.get("username", target_username), "by": actor, "at": now})
    elif action == "delete_account":
        if str(member_id) == str(user.get("discordId")):
            return _json(request, {"error": "You cannot delete your own dashboard account here."}, 400)
        try:
            payload = await _delete_linked_dashboard_account(request, str(member.id))
            if not payload.get("deleted"):
                return _json(request, {"error": payload.get("error", "No linked website account was found.")}, 404)
        except Exception:
            request.app["staff_logger"].exception("Staff dashboard account deletion failed")
            return _json(request, {"error": "Could not delete the linked website account from MongoDB."}, 502)
        record.setdefault("accountActions", []).append({"action": "dashboard_account_deleted", "by": actor, "at": now})
    else:
        return _json(request, {"error": "Unknown staff action."}, 400)
    record.setdefault("history", []).append({"action": action, "by": actor, "at": now, "reason": reason})
    records[member_id] = record
    await store.set(str(guild.id), records)
    await _audit(request, str(guild.id), user, "staff_" + action, f"Staff member {member_id}: {reason or action}")
    return _json(request, {"ok": True, "message": "Staff record updated.", "record": record})





async def _appeal_audit_entry(guild, action, member_id, timeout_only=False):
    me = guild.me
    if not me or not me.guild_permissions.view_audit_log:
        return None
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=25)
    for attempt in range(5):
        try:
            async for entry in guild.audit_logs(limit=15, action=action):
                target = getattr(entry, "target", None)
                if not target or int(getattr(target, "id", 0)) != int(member_id):
                    continue
                if entry.created_at and entry.created_at < cutoff:
                    continue
                if timeout_only:
                    after_changes = getattr(getattr(entry, "changes", None), "after", None)
                    changed_until = getattr(after_changes, "communication_disabled_until", None)
                    if changed_until is None:
                        continue
                return entry
        except (discord.Forbidden, discord.HTTPException):
            return None
        if attempt < 4:
            await asyncio.sleep(0.8)
    return None


async def _issue_appeal_link(bot, guild, member, punishment, audit_entry=None, moderator=None, reason_override=None):
    collection = getattr(bot, "appeal_tokens_collection", None)
    if collection is None or getattr(member, "bot", False):
        return
    config = await bot.staff_dashboard_store.get(str(guild.id), {})
    appeal_settings = ((config.get("modules") or {}).get("appeals") or {})
    if appeal_settings.get("enabled") is False:
        return
    reason = str(reason_override if reason_override is not None else (getattr(audit_entry, "reason", None) or "No reason provided"))
    moderator = moderator or getattr(audit_entry, "user", None)
    match = re.search(r"CedarCoveModerator:(\d+)", reason)
    if match:
        moderator = guild.get_member(int(match.group(1))) or moderator
        reason = re.sub(r"CedarCoveModerator:\d+\s*\|\s*", "", reason, count=1)
    if moderator is None:
        return
    recent = await collection.find_one({
        "guildId": str(guild.id), "memberId": str(member.id), "punishment": punishment,
        "createdAt": {"$gt": int(time.time()) - 90},
    }, {"_id": 0, "token": 1})
    if recent:
        return
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    record = {
        "token": token,
        "guildId": str(guild.id),
        "guildName": guild.name,
        "memberId": str(member.id),
        "memberName": str(member),
        "punishment": punishment,
        "moderatorId": str(moderator.id),
        "moderatorName": str(moderator),
        "reason": reason[:500],
        "evidence": "No evidence was attached to this moderation action.",
        "createdAt": now,
        "expiresAt": now + 30 * 24 * 60 * 60,
        "usedAt": None,
    }
    try:
        await collection.insert_one(record)
        base_url = (os.getenv("APPEALS_BASE_URL") or "https://cedar-cove-appeals.onrender.com").rstrip("/")
        link = f"{base_url}/{punishment}.html#token={token}"
        evidence = str(record.get("evidence") or "No evidence was attached to this moderation action.")
        punishment_word = {"mute": "muted", "ban": "banned", "kick": "kicked"}.get(punishment, punishment)
        await member.send(
            f"You have been **{punishment_word}** in **{guild.name}**.\n\n"
            f"**Reason:** {reason[:900]}\n"
            f"**By:** {moderator.mention} ({moderator})\n\n"
            f"To appeal, please visit: {link}\n"
            f"Our staff will see your appeal and follow accordingly."
        )
    except discord.Forbidden:
        await collection.delete_one({"token": token})
        logger = getattr(bot, "staff_dashboard_logger", None)
        if logger:
            logger.info("Could not DM %s their %s appeal link in guild %s.", member.id, punishment, guild.id)
    except Exception:
        await collection.delete_one({"token": token})
        logger = getattr(bot, "staff_dashboard_logger", None)
        if logger:
            logger.exception("Failed to issue %s appeal link for member %s.", punishment, member.id)




async def _safe_issue_appeal_link(bot, guild, member, punishment, moderator, reason):
    try:
        await _issue_appeal_link(bot, guild, member, punishment, moderator=moderator, reason_override=reason)
    except Exception:
        logger = getattr(bot, "staff_dashboard_logger", None)
        if logger:
            logger.exception("Could not complete %s appeal setup for member %s in guild %s.", punishment, member.id, guild.id)


async def _appeal_ticket_for_member(bot, guild, member, appeal_record):
    config = await bot.staff_dashboard_store.get(str(guild.id), {})
    settings = ((config.get("modules") or {}).get("appeals") or {})
    role_ids_raw = settings.get("ticketSupportRoleIdsJson") or "[]"
    try:
        role_ids = json.loads(role_ids_raw) if isinstance(role_ids_raw, str) else role_ids_raw
    except (TypeError, ValueError):
        role_ids = []
    roles = [guild.get_role(int(value)) for value in role_ids if str(value).isdigit()]
    roles = [role for role in roles if role]
    existing_key, existing = await bot.appeal_ticket_store.find_one(
        lambda key, value: value.get("guild_id") == guild.id
        and value.get("opener_id") == member.id and value.get("status") == "open"
        and value.get("appeal_token") == appeal_record.get("token")
    )
    if existing:
        return guild.get_channel(int(existing_key))
    if not guild.me or not guild.me.guild_permissions.manage_channels:
        raise RuntimeError("The bot needs Manage Channels to create appeal tickets.")
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        member: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
    }
    for role in roles:
        overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
    number = int(time.time()) % 100000
    name_format = str(settings.get("ticketChannelNameFormat") or "appeal-{username}")[:80]
    channel_name = name_format.replace("{username}", re.sub(r"[^a-z0-9-]", "-", member.name.lower())[:35]).replace("{number}", f"{number:05d}")
    channel_name = re.sub(r"[^a-zA-Z0-9_-]", "-", channel_name).strip("-_")[:90] or f"appeal-{number:05d}"
    channel = await guild.create_text_channel(
        channel_name, overwrites=overwrites,
        reason=f"Appeal escalation for {member} ({appeal_record.get('punishment')})"
    )
    welcome = str(settings.get("ticketWelcomeMessage") or "Welcome {user}. Staff will review your appeal here.")
    welcome = welcome.replace("{user}", member.display_name).replace("{mention}", member.mention).replace("{server}", guild.name).replace("{type}", "Appeal")
    content = f"🎫 **Appeal escalation — {guild.name}**\n\n{welcome}\n\n**Original punishment:** {appeal_record.get('punishment', 'Unknown').title()}\n**Original reason:** {appeal_record.get('reason') or 'Not provided'}"
    support_mentions = " ".join(role.mention for role in roles)
    view_class = getattr(bot, "ticket_control_view_cls", None)
    message = await channel.send(
        content=((support_mentions + "\n") if support_mentions else "") + content,
        view=view_class() if view_class else None,
        allowed_mentions=discord.AllowedMentions(roles=True, users=False, everyone=False)
    )
    await bot.appeal_ticket_store.set(channel.id, {
        "guild_id": guild.id, "opener_id": member.id, "claimed_by": None, "status": "open",
        "panel_message_id": None, "option_label": "Appeal", "role_id": roles[0].id if roles else None,
        "role_ids": [role.id for role in roles], "message_id": message.id, "number": number,
        "appeal_token": appeal_record.get("token")
    })
    return channel


async def _appeal_server_invite(guild, settings=None):
    me = guild.me
    if not me:
        return guild.vanity_url or "No server invite could be created. Please contact Cedar Cove staff."
    channels = ([guild.system_channel] if isinstance(guild.system_channel, discord.TextChannel) else []) + [
        channel for channel in guild.text_channels if channel != guild.system_channel
    ]
    for channel in channels:
        if not channel.permissions_for(me).create_instant_invite:
            continue
        try:
            invite = await channel.create_invite(max_age=86400, max_uses=1, unique=True, reason="Appeal escalation invite")
            return invite.url
        except discord.HTTPException:
            continue
    return guild.vanity_url or "No server invite could be created. Please contact Cedar Cove staff."


async def _appeal_escalation_join(member):
    bot = member.guild._state._get_client()
    collection = getattr(bot, "appeal_tokens_collection", None)
    if collection is None:
        return
    record = await collection.find_one({
        "guildId": str(member.guild.id), "memberId": str(member.id),
        "pendingEscalation": True, "status": "escalated"
    }, {"_id": 0})
    if not record:
        return
    try:
        ticket = await _appeal_ticket_for_member(bot, member.guild, member, record)
        await collection.update_one({"token": record["token"]}, {"$set": {
            "pendingEscalation": False, "escalatedAt": int(time.time()),
            "appealTicketChannelId": str(ticket.id) if ticket else None
        }})
        if ticket:
            await member.send(f"Your appeal has been escalated. Your appeal ticket is ready: {ticket.mention}")
    except Exception:
        logger = getattr(bot, "staff_dashboard_logger", None)
        if logger:
            logger.exception("Could not complete appeal escalation for member %s.", member.id)


async def _finish_appeal_review(interaction, action, reason="", review_message_id=None):
    bot = interaction.client
    collection = bot.appeal_tokens_collection
    message_id = review_message_id or (interaction.message.id if interaction.message else None)
    record = await collection.find_one({"reviewMessageId": str(message_id)}, {"_id": 0})
    if not record:
        await interaction.followup.send("This appeal record could not be found.", ephemeral=True)
        return
    if record.get("status") not in {"pending", None, ""}:
        await interaction.followup.send(f"This appeal has already been {record.get('status')}.", ephemeral=True)
        return
    guild = bot.get_guild(int(record["guildId"])) if str(record.get("guildId", "")).isdigit() else None
    if action == "escalated":
        if interaction.guild is not None and not (
            interaction.user.guild_permissions.administrator
            or interaction.user.guild_permissions.manage_messages
            or interaction.user.guild_permissions.manage_guild
        ):
            await interaction.followup.send("You need staff moderation permissions to escalate an appeal.", ephemeral=True)
            return
        if not guild:
            await interaction.followup.send("The original server is unavailable.", ephemeral=True)
            return
        member = guild.get_member(int(record["memberId"]))
        if record.get("punishment") == "ban":
            if not guild.me or not guild.me.guild_permissions.ban_members:
                await interaction.followup.send("I need Ban Members permission to let the member rejoin after escalation.", ephemeral=True)
                return
            try:
                await guild.unban(discord.Object(id=int(record["memberId"])), reason=f"Appeal escalated by {interaction.user}")
            except discord.NotFound:
                pass
            except discord.HTTPException:
                await interaction.followup.send("I could not lift the ban. Check my Ban Members permission and try again.", ephemeral=True)
                return
        escalation_update = await collection.update_one(
            {"token": record["token"], "status": {"$in": ["pending", None, ""]}},
            {"$set": {
                "status": "escalated",
                "pendingEscalation": member is None,
                "reviewedBy": str(interaction.user.id),
                "reviewedByName": str(interaction.user),
                "reviewedAt": int(time.time())
            }}
        )
        if not escalation_update.matched_count:
            await interaction.followup.send("This appeal has already been reviewed.", ephemeral=True)
            return
        invite = await _appeal_server_invite(guild)
        ticket = None
        if member:
            try:
                ticket = await _appeal_ticket_for_member(bot, guild, member, record)
                await collection.update_one({"token": record["token"]}, {"$set": {
                    "pendingEscalation": False,
                    "escalatedAt": int(time.time()),
                    "appealTicketChannelId": str(ticket.id) if ticket else None
                }})
            except Exception:
                logger = getattr(bot, "staff_dashboard_logger", None)
                if logger:
                    logger.exception("Appeal escalation could not finish for %s.", record.get("memberId"))
        try:
            user = bot.get_user(int(record["memberId"])) or await bot.fetch_user(int(record["memberId"]))
            if member:
                ticket_note = f"\nYour appeal ticket is ready: {ticket.mention}" if ticket else "\nStaff could not create the ticket automatically. Please contact the Cedar Cove staff team."
            else:
                ticket_note = "\nYour appeal ticket will be created automatically when you rejoin."
            await user.send(
                f"Your Cedar Cove appeal has been **escalated** by staff.\n"
                f"Join Cedar Cove here: {invite}{ticket_note}"
            )
        except discord.HTTPException:
            pass
        await interaction.followup.send("Appeal escalated. The member was sent the server invite and ticket information.", ephemeral=True)
        return
    if action == "accepted":
        if not guild:
            await interaction.followup.send("The original server is unavailable, so the punishment could not be reversed.", ephemeral=True)
            return
        punishment = record.get("punishment")
        member = guild.get_member(int(record["memberId"]))
        if punishment == "ban":
            if not guild.me or not guild.me.guild_permissions.ban_members:
                await interaction.followup.send("I need Ban Members permission to accept a ban appeal.", ephemeral=True)
                return
            try:
                await guild.unban(discord.Object(id=int(record["memberId"])), reason=f"Appeal accepted by {interaction.user}")
            except discord.NotFound:
                pass
            except discord.HTTPException:
                await interaction.followup.send("I could not lift the ban. Check my Ban Members permission and try again.", ephemeral=True)
                return
        elif punishment == "mute" and member:
            if not guild.me or not guild.me.guild_permissions.moderate_members:
                await interaction.followup.send("I need Moderate Members permission to remove the timeout.", ephemeral=True)
                return
            try:
                await member.timeout(None, reason=f"Appeal accepted by {interaction.user}")
            except discord.HTTPException:
                await interaction.followup.send("I could not remove the timeout. Check my Moderate Members permission.", ephemeral=True)
                return
        invite = await _appeal_server_invite(guild, ((await bot.staff_dashboard_store.get(str(guild.id), {})).get("modules") or {}).get("appeals") or {}) if punishment in {"ban", "kick"} else ""
    else:
        invite = ""
    new_status = "accepted" if action == "accepted" else "denied"
    result = await collection.update_one(
        {"token": record["token"], "status": {"$in": ["pending", None, ""]}},
        {"$set": {"status": new_status, "decisionReason": reason[:1000],
                  "reviewedBy": str(interaction.user.id), "reviewedByName": str(interaction.user),
                  "reviewedAt": int(time.time())}}
    )
    if not result.matched_count:
        await interaction.followup.send("This appeal has already been reviewed.", ephemeral=True)
        return
    try:
        user = bot.get_user(int(record["memberId"])) or await bot.fetch_user(int(record["memberId"]))
        if action == "accepted":
            message = "Your Cedar Cove appeal has been **accepted**."
            if record.get("punishment") == "ban":
                message += "\nYour ban has been lifted."
            elif record.get("punishment") == "mute":
                message += "\nYour timeout has been removed if it was still active."
            if invite:
                message += f"\n\nJoin Cedar Cove here: {invite}"
        else:
            message = "Your Cedar Cove appeal has been **denied**."
        if reason:
            message += f"\n\n**Staff response:** {reason}"
        await user.send(message)
    except discord.HTTPException:
        pass
    await interaction.followup.send(f"Appeal {new_status}. The member was notified if their DMs allow it.", ephemeral=True)


class AppealDecisionReasonModal(discord.ui.Modal):
    def __init__(self, action, message_id):
        super().__init__(title="Appeal decision reason")
        self.action = action
        self.message_id = str(message_id)
        self.reason = discord.ui.TextInput(label="Reason for this decision", style=discord.TextStyle.paragraph, min_length=1, max_length=1000)
        self.add_item(self.reason)

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await _finish_appeal_review(interaction, self.action, str(self.reason.value).strip(), self.message_id)


class AppealReviewView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def interaction_check(self, interaction):
        if interaction.guild is None:
            record = await interaction.client.appeal_tokens_collection.find_one(
                {"reviewMessageId": str(interaction.message.id)}, {"_id": 0, "guildId": 1, "reviewGuildId": 1}
            )
            owner_guild_id = str((record or {}).get("reviewGuildId") or (record or {}).get("guildId") or "")
            guild = interaction.client.get_guild(int(owner_guild_id)) if owner_guild_id.isdigit() else None
            if guild and guild.owner_id == interaction.user.id:
                return True
            await interaction.response.send_message("Only the server owner can review appeals from this direct message.", ephemeral=True)
            return False
        record = await interaction.client.appeal_tokens_collection.find_one(
            {"reviewMessageId": str(interaction.message.id)}, {"_id": 0, "reviewGuildId": 1, "guildId": 1}
        )
        expected_guild_id = str((record or {}).get("reviewGuildId") or (record or {}).get("guildId") or "")
        if expected_guild_id and str(interaction.guild.id) != expected_guild_id:
            await interaction.response.send_message("This appeal must be reviewed in its configured staff server.", ephemeral=True)
            return False
        member = interaction.user
        if not (member.guild_permissions.administrator or member.guild_permissions.manage_messages or member.guild_permissions.manage_guild):
            await interaction.response.send_message("You need staff moderation permissions to review appeals.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Accept", style=discord.ButtonStyle.success, custom_id="cedarcove:appeal:accept", row=0)
    async def accept(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await _finish_appeal_review(interaction, "accepted")

    @discord.ui.button(label="Accept with reason", style=discord.ButtonStyle.success, custom_id="cedarcove:appeal:accept_reason", row=0)
    async def accept_reason(self, interaction, button):
        await interaction.response.send_modal(AppealDecisionReasonModal("accepted", interaction.message.id))

    @discord.ui.button(label="Deny", style=discord.ButtonStyle.danger, custom_id="cedarcove:appeal:deny", row=1)
    async def deny(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await _finish_appeal_review(interaction, "denied")

    @discord.ui.button(label="Deny with reason", style=discord.ButtonStyle.danger, custom_id="cedarcove:appeal:deny_reason", row=1)
    async def deny_reason(self, interaction, button):
        await interaction.response.send_modal(AppealDecisionReasonModal("denied", interaction.message.id))

    @discord.ui.button(label="Escalate", style=discord.ButtonStyle.primary, custom_id="cedarcove:appeal:escalate", row=2)
    async def escalate(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await _finish_appeal_review(interaction, "escalated")

async def _appeal_member_ban(guild, user):
    entry = await _appeal_audit_entry(guild, discord.AuditLogAction.ban, user.id)
    if entry:
        await _issue_appeal_link(guild._state._get_client(), guild, user, "ban", entry)


async def _appeal_member_remove(member):
    entry = await _appeal_audit_entry(member.guild, discord.AuditLogAction.kick, member.id)
    if entry:
        await _issue_appeal_link(member.guild._state._get_client(), member.guild, member, "kick", entry)


async def _appeal_member_update(before, after):
    if getattr(before, "timed_out_until", None) == getattr(after, "timed_out_until", None):
        return
    if getattr(after, "timed_out_until", None) is None:
        return
    entry = await _appeal_audit_entry(after.guild, discord.AuditLogAction.member_update, after.id, timeout_only=True)
    if entry:
        await _issue_appeal_link(after.guild._state._get_client(), after.guild, after, "mute", entry)


async def public_appeal_validate(request):
    try:
        body = await request.json()
    except Exception:
        return _json(request, {"error": "Invalid appeal link."}, 400)
    if not isinstance(body, dict):
        return _json(request, {"error": "Invalid appeal link."}, 400)
    kind = str(body.get("kind") or "").lower()
    token = str(body.get("token") or "")
    if kind not in {"mute", "kick", "ban"} or not token or len(token) > 128:
        return _json(request, {"error": "This appeal link is invalid."}, 400)
    collection = request.app["staff_bot"].appeal_tokens_collection
    now = int(time.time())
    record = await collection.find_one({
        "token": token, "punishment": kind, "usedAt": None, "expiresAt": {"$gt": now}
    }, {"_id": 0, "memberId": 1, "punishment": 1})
    if not record:
        return _json(request, {"error": "This appeal link is invalid, expired, or has already been used."}, 410)
    return _json(request, {"ok": True, "memberId": record["memberId"], "punishment": record["punishment"]})


async def public_appeal_submit(request):
    try:
        body = await request.json()
    except Exception:
        return _json(request, {"error": "Invalid appeal submission."}, 400)
    if not isinstance(body, dict):
        return _json(request, {"error": "Invalid appeal submission."}, 400)
    kind = str(body.get("kind") or "").lower()
    token = str(body.get("token") or "")
    answers = body.get("answers")
    if kind not in {"mute", "kick", "ban"} or not token or len(token) > 128:
        return _json(request, {"error": "This appeal link is invalid."}, 400)
    if not isinstance(answers, dict):
        return _json(request, {"error": "Your answers could not be read."}, 400)
    allowed = {"username": 80, "userId": 20, "reason": 2000, "appeal": 3000, "change": 2000}
    clean = {}
    for key, limit in allowed.items():
        value = answers.get(key, "")
        if not isinstance(value, str):
            return _json(request, {"error": "Invalid answer format."}, 400)
        clean[key] = value.strip()[:limit]
    if not clean["username"] or not clean["userId"].isdigit() or not clean["reason"] or not clean["appeal"]:
        return _json(request, {"error": "Please complete every required field."}, 400)
    if kind == "ban" and not clean["change"]:
        return _json(request, {"error": "Please explain what you would do differently."}, 400)

    bot = request.app["staff_bot"]
    collection = bot.appeal_tokens_collection
    now = int(time.time())
    claim = await collection.update_one(
        {"token": token, "punishment": kind, "memberId": clean["userId"],
         "usedAt": None, "submissionProcessing": {"$ne": True}, "expiresAt": {"$gt": now}},
        {"$set": {"submissionProcessing": True, "submissionStartedAt": now}}
    )
    if not claim.matched_count:
        return _json(request, {"error": "This appeal link is invalid, expired, or is already being submitted."}, 410)

    record = await collection.find_one({"token": token}, {"_id": 0})
    original_guild = bot.get_guild(int(record["guildId"])) if record and str(record.get("guildId", "")).isdigit() else None
    delivered = False
    delivery_error = "The original server is unavailable to the appeal bot."
    review_guild = None
    channel = None
    if original_guild:
        config = await bot.staff_dashboard_store.get(str(original_guild.id), {})
        modules = config.get("modules") or {}
        appeals = modules.get("appeals") if isinstance(modules.get("appeals"), dict) else {}
        logging_config = modules.get("logging") if isinstance(modules.get("logging"), dict) else {}
        events = logging_config.get("events") if isinstance(logging_config.get("events"), dict) else {}
        event_config = events.get("moderationActions") if isinstance(events.get("moderationActions"), dict) else {}

        # Prefer the destination configured on the punished server. If it has no
        # review channel, allow a dedicated staff server's own Appeals settings
        # to define its review channel.
        review_guild_id = str(appeals.get("reviewGuildId") or "")
        channel_id = str(appeals.get("reviewChannelId") or "")
        if not channel_id:
            candidates = []
            for candidate_guild in bot.guilds:
                candidate_config = await bot.staff_dashboard_store.get(str(candidate_guild.id), {})
                candidate_modules = candidate_config.get("modules") or {}
                candidate_appeals = candidate_modules.get("appeals") if isinstance(candidate_modules.get("appeals"), dict) else {}
                candidate_review_guild_id = str(candidate_appeals.get("reviewGuildId") or "")
                candidate_channel_id = str(candidate_appeals.get("reviewChannelId") or "")
                if candidate_review_guild_id == str(candidate_guild.id) and candidate_channel_id:
                    candidates.append((candidate_guild, candidate_channel_id))
            if len(candidates) == 1:
                review_guild, channel_id = candidates[0]
                review_guild_id = str(review_guild.id)
            else:
                review_guild = None
        if not review_guild:
            review_guild = bot.get_guild(int(review_guild_id)) if review_guild_id.isdigit() else None
        if not channel_id and review_guild_id == str(original_guild.id):
            channel_id = str(
                event_config.get("channelId")
                or logging_config.get("moderationActionsChannelId")
                or logging_config.get("channelId")
                or logging_config.get("logChannelId")
                or ""
            )
        channel = review_guild.get_channel(int(channel_id)) if review_guild and channel_id.isdigit() else None
        embed = discord.Embed(
            title=f"New {kind.title()} Appeal",
            description=(
                f"**Member:** {record.get('memberName', clean['username'])} ({record['memberId']})\n"
                f"**Moderator:** {record.get('moderatorName', 'Unknown')} ({record.get('moderatorId', 'Unknown')})\n"
                f"**Original reason:** {record.get('reason', 'Not provided')}"
            ),
            color=discord.Color.blurple(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="Evidence", value=str(record.get("evidence") or "Not provided")[:1024], inline=False)
        for key, title in (("username", "Discord username"), ("reason", "What happened"),
                           ("appeal", "Why should this be reconsidered?"), ("change", "What will change?")):
            if clean.get(key):
                embed.add_field(name=title, value=clean[key][:1024], inline=False)
        embed.set_footer(text=f"Punishment: {kind.title()} • Token: {token[:10]}…")
        try:
            if isinstance(channel, (discord.TextChannel, discord.Thread)):
                review_message = await channel.send(embed=embed, view=AppealReviewView())
                await collection.update_one({"token": token}, {"$set": {
                    "reviewMessageId": str(review_message.id),
                    "reviewChannelId": str(channel.id),
                    "reviewGuildId": str(review_guild.id)
                }})
                delivered = True
            else:
                delivery_error = (
                    "The appeal review channel could not be found. Select a text channel in Appeals settings "
                    "and save the settings. The appeal link has not been consumed."
                )
        except discord.HTTPException as exc:
            delivery_error = f"Discord could not deliver the appeal to the configured staff destination: {exc}"
            logger = getattr(bot, "staff_dashboard_logger", None)
            if logger:
                logger.exception("Appeal delivery failed for token %s.", token[:10])
    else:
        delivery_error = (
            "The original server for this punishment is not available to the bot, "
            "so its appeal destination settings could not be loaded."
        )

    if not delivered:
        await collection.update_one(
            {"token": token, "submissionProcessing": True},
            {"$unset": {"submissionProcessing": "", "submissionStartedAt": ""}}
        )
        return _json(request, {"error": delivery_error, "submitted": False}, 503)

    finalized = await collection.update_one(
        {"token": token, "usedAt": None, "submissionProcessing": True},
        {"$set": {
            "usedAt": int(time.time()),
            "submittedAt": int(time.time()),
            "answers": clean,
            "status": "pending"
        }, "$unset": {"submissionProcessing": "", "submissionStartedAt": ""}}
    )
    if not finalized.matched_count:
        return _json(request, {"error": "The appeal was delivered, but its submission record needs staff attention."}, 500)
    return _json(request, {"ok": True, "delivered": True}, 201)


def register_staff_routes(app: web.Application):
    app["staff_logger"] = __import__("logging").getLogger("mega_bot.staff_dashboard")
    app["staff_logger"].info("Staff dashboard API build=%s; wildcard CORS enabled; DASHBOARD_ALLOWED_ORIGINS is not required.", DASHBOARD_API_BUILD)
    # Routes are attached by start_health_server after setup_staff has been called.
    async def bind_app_context(request):
        return None

    # The bot and stores are passed in through module globals by setup_staff.
    # Capture the configured values from setup_staff's bot reference.
    # They are resolved lazily so the health server can be constructed safely.
    import sys
    module = sys.modules[__name__]
    bot = getattr(module, "_bot", None)
    if bot is None:
        # setup_staff stores the bot in a module global below via wrapper patch.
        bot = getattr(app, "_staff_bot", None)
    if bot is None:
        # register_staff_routes is invoked after setup_staff in mega_bot.py.
        bot = _configured_bot
    app["staff_bot"] = bot
    if not getattr(bot, "_appeal_review_view_added", False):
        bot.add_view(AppealReviewView())
        bot._appeal_review_view_added = True
    app["staff_store"] = bot.staff_dashboard_store
    app["dashboard_guild_access_store"] = bot.dashboard_guild_access_store
    app["audit_store"] = bot.staff_dashboard_audit_store
    app["panels_store"] = bot.staff_dashboard_store_for_panels
    app["staff_management_store"] = bot.staff_management_store
    app["role_nicknames_store"] = bot.role_nicknames_store
    app["partner_posts_store"] = bot.partner_posts_store
    app.router.add_route("OPTIONS", "/api/dashboard/{tail:.*}", options_handler)
    app.router.add_route("OPTIONS", "/api/appeals/{tail:.*}", options_handler)
    app.router.add_post("/api/appeals/validate", public_appeal_validate)
    app.router.add_post("/api/appeals/submit", public_appeal_submit)
    app.router.add_get("/api/dashboard/build", api_build)
    app.router.add_get("/api/dashboard/access", dashboard_access)
    app.router.add_get("/api/public/staff", public_staff_list)
    app.router.add_get("/api/public/partners", public_partners)
    app.router.add_get("/api/dashboard/staff", staff_list)
    app.router.add_get("/api/dashboard/staff-accounts", staff_dashboard_accounts)
    app.router.add_post("/api/dashboard/staff-accounts/action", staff_dashboard_account_action)
    app.router.add_get("/api/dashboard/staff-actions-settings", staff_action_settings)
    app.router.add_put("/api/dashboard/staff-actions-settings", staff_action_settings)
    app.router.add_get("/api/dashboard/staff/{member_id}", staff_detail)
    app.router.add_post("/api/dashboard/staff/{member_id}/action", staff_action)
    app.router.add_get("/api/dashboard/status", api_status)
    app.router.add_get("/api/dashboard/guilds", list_guilds)
    app.router.add_get("/api/dashboard/guilds/{guild_id}/access", get_dashboard_guild_access)
    app.router.add_put("/api/dashboard/guilds/{guild_id}/access", save_dashboard_guild_access)
    app.router.add_get("/api/dashboard/guilds/{guild_id}/channels", list_channels)
    app.router.add_get("/api/dashboard/guilds/{guild_id}/roles", list_roles)
    app.router.add_get("/api/dashboard/guilds/{guild_id}/staff-ladder", get_staff_ladder)
    app.router.add_put("/api/dashboard/guilds/{guild_id}/staff-ladder", save_staff_ladder)
    app.router.add_get("/api/dashboard/guilds/{guild_id}/bot-identity", get_bot_identity)
    app.router.add_put("/api/dashboard/guilds/{guild_id}/bot-identity", save_bot_identity)
    app.router.add_get("/api/dashboard/guilds/{guild_id}/config", get_config)
    app.router.add_put("/api/dashboard/guilds/{guild_id}/config", save_config)
    # Compatibility aliases for dashboard versions that use /settings.
    app.router.add_get("/api/dashboard/guilds/{guild_id}/settings", get_config)
    app.router.add_put("/api/dashboard/guilds/{guild_id}/settings", save_config)
    app.router.add_post("/api/dashboard/publish-panel", publish_panel)
    app.router.add_post("/api/dashboard/send-message", send_module_message)
    app.router.add_post("/api/dashboard/verification/send", send_verification_message)
    app.router.add_get("/api/dashboard/guilds/{guild_id}/audit", list_audit)
    app.router.add_get("/api/dashboard/guilds/{guild_id}/honeypot-stats", get_honeypot_stats)
    app.router.add_get("/api/dashboard/guilds/{guild_id}/role-nicknames", get_role_nicknames)
    app.router.add_put("/api/dashboard/guilds/{guild_id}/role-nicknames", save_role_nicknames)
    app.router.add_get("/api/dashboard/guilds/{guild_id}/role-connections", get_role_connections)
    app.router.add_put("/api/dashboard/guilds/{guild_id}/role-connections", save_role_connections)


class PartnerPostModal(discord.ui.Modal):
    def __init__(self, bot, guild_id: int, style: str):
        super().__init__(title="Create partner post")
        self.bot = bot
        self.guild_id = guild_id
        self.post_style = style
        self.post_title = discord.ui.TextInput(
            label="Partner server name",
            placeholder="Enter the server name",
            max_length=100,
            required=True,
        )
        self.description = discord.ui.TextInput(
            label="Description",
            placeholder="Tell people about this partner server",
            style=discord.TextStyle.paragraph,
            max_length=1500,
            required=True,
        )
        self.invite_link = discord.ui.TextInput(
            label="Invite link (optional)",
            placeholder="https://discord.gg/...",
            max_length=500,
            required=False,
        )
        self.partner_rep = discord.ui.TextInput(
            label="Partner rep username (optional)",
            placeholder="Enter the partner representative's username",
            max_length=100,
            required=False,
        )
        self.add_item(self.post_title)
        self.add_item(self.description)
        self.add_item(self.invite_link)
        self.add_item(self.partner_rep)

    async def on_submit(self, interaction: discord.Interaction):
        title = str(self.post_title.value).strip()
        description = str(self.description.value).strip()
        link = str(self.invite_link.value or "").strip()
        parsed_link = urlparse(link) if link else None
        if link and (parsed_link.scheme != "https" or not parsed_link.netloc):
            return await interaction.response.send_message(
                "Enter a valid invite link beginning with https://.", ephemeral=True
            )
        post = {
            "id": secrets.token_hex(8),
            "title": title[:100],
            "description": description[:1500],
            "link": link[:500],
            "partnerRep": str(self.partner_rep.value or "").strip()[:100],
            "style": self.post_style,
            "createdAt": int(time.time()),
            "createdBy": str(interaction.user.id),
        }
        embed = None
        content = None
        if self.post_style == "embed":
            embed = discord.Embed(
                title=post["title"],
                description=post["description"],
                color=discord.Color.from_rgb(30, 75, 48),
            )
            if post["partnerRep"]:
                embed.add_field(name="Rep", value=post["partnerRep"], inline=True)
            if post["link"]:
                embed.add_field(name="Invite link", value=post["link"], inline=False)
            embed.set_footer(text="Cedar Cove • Community Partners")
        else:
            content = f'**{post["title"]}**\n\n**Message**\n{post["description"]}\n\n**Rep**\n{post["partnerRep"] or "Not provided"}'
            if post["link"]:
                content += f'\n\n**Invite link**\n{post["link"]}'
        await interaction.response.send_message(
            content=content if self.post_style == "plain" else "Preview your partner post. Choose Save or Send.",
            embed=embed,
            view=PartnerPostPreviewView(self.bot, self.guild_id, post, interaction.user.id, content),
            ephemeral=True,
        )


class PartnerPostPreviewView(discord.ui.View):
    def __init__(self, bot, guild_id: int, post: dict, owner_id: int, plain_content):
        super().__init__(timeout=300)
        self.bot, self.guild_id, self.post = bot, guild_id, post
        self.owner_id, self.plain_content = owner_id, plain_content

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the person who created this post can use these buttons.", ephemeral=True)
            return False
        return True

    async def _state(self):
        state = await self.bot.partner_posts_store.get(str(self.guild_id), {})
        if not isinstance(state, dict):
            state = {}
        state.setdefault("drafts", [])
        state.setdefault("published", [])
        return state

    @discord.ui.button(label="Save", style=discord.ButtonStyle.secondary)
    async def save_listing(self, interaction, button):
        state = await self._state()
        saved = dict(self.post)
        saved["publishedAt"] = int(time.time())
        saved["savedOnly"] = True
        state["drafts"] = [x for x in state["drafts"] if x.get("id") != saved["id"]]
        state["published"] = [x for x in state["published"] if x.get("id") != saved["id"]]
        state["published"].append(saved)
        await self.bot.partner_posts_store.set(str(self.guild_id), state)
        button.label = "Saved"
        button.disabled = True
        await interaction.response.edit_message(
            content="Partner listing saved to the website. You can still press Send to publish it in Discord.",
            view=self,
        )

    @discord.ui.button(label="Send", style=discord.ButtonStyle.success)
    async def send_post(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        channel, channel_id, error = await _resolve_partner_channel(self.bot, self.guild_id)
        if error:
            return await interaction.followup.send(error, ephemeral=True)
        try:
            message, thread = await _send_partner_post(channel, self.post, self.plain_content)
        except discord.Forbidden:
            return await interaction.followup.send("I don't have permission to post in the configured partner channel.", ephemeral=True)
        except discord.HTTPException as exc:
            return await interaction.followup.send(f"Discord couldn't send that partner post: {exc}", ephemeral=True)
        state = await self._state()
        state["drafts"] = [x for x in state["drafts"] if x.get("id") != self.post["id"]]
        published = dict(self.post)
        published.update({"publishedAt": int(time.time()), "channelId": channel_id, "savedOnly": False})
        if message is not None:
            published["messageId"] = str(message.id)
        if thread is not None:
            published["threadId"] = str(thread.id)
        state["published"] = [x for x in state["published"] if x.get("id") != published["id"]]
        state["published"].append(published)
        await self.bot.partner_posts_store.set(str(self.guild_id), state)
        for item in self.children:
            item.disabled = True
        await interaction.edit_original_response(
            content=f"Partner post published in {channel.mention}. The website listing will update automatically.",
            view=self,
        )
        self.stop()


async def _resolve_partner_channel(bot, guild_id):
    config = await bot.staff_dashboard_store.get(str(guild_id), {})
    settings = ((config.get("modules") or {}).get("partners") or {})
    channel_id = str(settings.get("channelId") or "").strip()
    if not channel_id.isdigit():
        return None, "", "No partner announcement channel is configured. Set it in Dashboard → Partners first."
    guild = bot.get_guild(int(guild_id))
    if guild is None:
        return None, channel_id, "I couldn't find the server this partner post belongs to."
    channel = guild.get_channel(int(channel_id))
    if channel is None:
        try:
            channel = await bot.fetch_channel(int(channel_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            channel = None
    if channel is None or getattr(channel, "guild", None) is None or channel.guild.id != guild.id:
        return None, channel_id, "I couldn't find the configured partner channel. Re-select it in Dashboard → Partners and save again."
    if not isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
        return None, channel_id, "The configured destination must be a text or forum channel."
    return channel, channel_id, None


def _partner_post_payload(post):
    rep = str(post.get("partnerRep") or "").strip() or "Not provided"
    link = str(post.get("link") or "").strip()
    content = f'**{post.get("title", "Partner server")}**\n\n**Message**\n{post.get("description", "")}\n\n**Rep**\n{rep}'
    if link:
        content += f'\n\n**Invite link**\n{link}'
    embed = None
    if post.get("style") == "embed":
        embed = discord.Embed(
            title=post.get("title") or "Partner server",
            description=post.get("description") or "",
            color=discord.Color.from_rgb(30, 75, 48),
        )
        embed.add_field(name="Rep", value=rep, inline=True)
        if link:
            embed.add_field(name="Invite link", value=link, inline=False)
        embed.set_footer(text="Cedar Cove • Community Partners")
    return content, embed


async def _send_partner_post(channel, post, plain_content=None):
    content, embed = _partner_post_payload(post)
    if isinstance(channel, discord.ForumChannel):
        if embed:
            created = await channel.create_thread(name=(post.get("title") or "Partner server")[:100], embeds=[embed])
        else:
            created = await channel.create_thread(name=(post.get("title") or "Partner server")[:100], content=content[:2000])
        thread = getattr(created, "thread", created)
        message = getattr(created, "message", None)
        if message is None and thread:
            try:
                message = await thread.fetch_message(thread.id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                message = None
        return message, thread
    message = await channel.send(embed=embed) if embed else await channel.send(content[:2000])
    return message, None


async def _update_partner_discord_post(bot, guild_id, post):
    channel_id = str(post.get("channelId") or "").strip()
    if channel_id.isdigit():
        guild = bot.get_guild(int(guild_id))
        channel = guild.get_channel(int(channel_id)) if guild else None
        if channel is None:
            try:
                channel = await bot.fetch_channel(int(channel_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                channel = None
    else:
        channel, channel_id, error = await _resolve_partner_channel(bot, guild_id)
        if error:
            return False, error
    if channel is None:
        return False, "The original partner channel could not be found. Check Dashboard → Partners."
    content, embed = _partner_post_payload(post)
    message = None
    thread = None
    thread_id = str(post.get("threadId") or "").strip()
    message_id = str(post.get("messageId") or "").strip()
    if thread_id.isdigit():
        try:
            thread = await bot.fetch_channel(int(thread_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            thread = None
    if thread is not None and message_id.isdigit():
        try:
            message = await thread.fetch_message(int(message_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            message = None
    elif message_id.isdigit() and hasattr(channel, "fetch_message"):
        try:
            message = await channel.fetch_message(int(message_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            message = None
    if message is None and isinstance(channel, discord.TextChannel):
        try:
            async for candidate in channel.history(limit=1000):
                matches = any(e.title == post.get("title") for e in candidate.embeds) or candidate.content.startswith(f'**{post.get("title", "")}**')
                if matches:
                    message = candidate
                    break
        except (discord.Forbidden, discord.HTTPException):
            pass
    if message is not None:
        await message.edit(content=None if embed else content[:2000], embed=embed)
        post["messageId"] = str(message.id)
        if thread is not None:
            post["threadId"] = str(thread.id)
        return True, "updated"
    message, thread = await _send_partner_post(channel, post)
    if message is not None:
        post["messageId"] = str(message.id)
    if thread is not None:
        post["threadId"] = str(thread.id)
    post["channelId"] = str(channel.id)
    return True, "reposted"


class PartnerManageSelect(discord.ui.Select):
    def __init__(self, posts):
        options = []
        for post in posts[:25]:
            state = "Saved — not sent" if post.get("savedOnly") else "Sent"
            options.append(discord.SelectOption(
                label=str(post.get("title") or "Untitled partner")[:100],
                value=str(post.get("id")),
                description=(state + " • " + str(post.get("description") or ""))[:100],
            ))
        super().__init__(placeholder="Choose a partner listing…", min_values=1, max_values=1, options=options)

    async def callback(self, interaction):
        view = self.view
        view.selected_id = self.values[0]
        post = next((x for x in view.posts if str(x.get("id")) == view.selected_id), None)
        if not post:
            return await interaction.response.send_message("That partner listing could not be found. Run /partners list again.", ephemeral=True)
        state = "Saved — not sent to Discord" if post.get("savedOnly") else "Already sent to Discord"
        await interaction.response.edit_message(
            content=f'**{post.get("title", "Partner server")}**\n{post.get("description", "")}\n\nStatus: {state}',
            view=view,
        )


class PartnerUpdateModal(discord.ui.Modal):
    def __init__(self, bot, guild_id: int, post: dict):
        super().__init__(title="Update partner information")
        self.bot, self.guild_id, self.post_id = bot, guild_id, str(post.get("id"))
        self.post_title = discord.ui.TextInput(label="Partner server name", default=str(post.get("title") or "")[:100], max_length=100)
        self.description = discord.ui.TextInput(label="Description", default=str(post.get("description") or "")[:1500], style=discord.TextStyle.paragraph, max_length=1500)
        self.invite_link = discord.ui.TextInput(label="Invite link (optional)", default=str(post.get("link") or "")[:500], max_length=500, required=False)
        self.partner_rep = discord.ui.TextInput(label="Partner rep username (optional)", default=str(post.get("partnerRep") or "")[:100], max_length=100, required=False)
        for field in (self.post_title, self.description, self.invite_link, self.partner_rep):
            self.add_item(field)

    async def on_submit(self, interaction: discord.Interaction):
        title = str(self.post_title.value).strip()
        description = str(self.description.value).strip()
        link = str(self.invite_link.value or "").strip()
        parsed = urlparse(link) if link else None
        if link and (parsed.scheme != "https" or not parsed.netloc):
            return await interaction.response.send_message("Enter a valid invite link beginning with https://.", ephemeral=True)
        state = await self.bot.partner_posts_store.get(str(self.guild_id), {})
        if not isinstance(state, dict):
            return await interaction.response.send_message("Partner listings could not be loaded.", ephemeral=True)
        target = None
        collection_name = None
        for name in ("published", "drafts"):
            for item in state.get(name, []):
                if isinstance(item, dict) and str(item.get("id")) == self.post_id:
                    target = item
                    collection_name = name
                    break
            if target:
                break
        if target is None:
            return await interaction.response.send_message("That partner listing no longer exists. Run /partners list again.", ephemeral=True)
        target.update({"title": title[:100], "description": description[:1500], "link": link[:500], "partnerRep": str(self.partner_rep.value or "").strip()[:100], "updatedAt": int(time.time())})
        if collection_name == "published" and not target.get("savedOnly"):
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                updated, result = await _update_partner_discord_post(self.bot, self.guild_id, target)
            except discord.Forbidden:
                return await interaction.followup.send("I don't have permission to edit the original partner post. Check View Channel, Read Message History, and Manage Messages permissions.", ephemeral=True)
            except discord.HTTPException as exc:
                return await interaction.followup.send(f"Discord couldn't update the partner post: {exc}", ephemeral=True)
            if not updated:
                return await interaction.followup.send(result, ephemeral=True)
            await self.bot.partner_posts_store.set(str(self.guild_id), state)
            word = "updated" if result == "updated" else "reposted because the original Discord post could not be located"
            return await interaction.followup.send(f"**{title}** was {word}. The website listing will update automatically.", ephemeral=True)
        await self.bot.partner_posts_store.set(str(self.guild_id), state)
        await interaction.response.send_message(f"Updated **{title}**. The website listing will update automatically.", ephemeral=True)


class PartnerManageView(discord.ui.View):
    def __init__(self, bot, guild_id, owner_id, posts):
        super().__init__(timeout=300)
        self.bot, self.guild_id, self.owner_id = bot, guild_id, owner_id
        self.posts, self.selected_id = posts, None
        self.add_item(PartnerManageSelect(posts))

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the person who opened this partner list can manage it.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Send", style=discord.ButtonStyle.success, row=1)
    async def send_saved(self, interaction, button):
        if not self.selected_id:
            return await interaction.response.send_message("Choose a partner from the dropdown first.", ephemeral=True)
        state = await self.bot.partner_posts_store.get(str(self.guild_id), {})
        published = state.get("published", []) if isinstance(state, dict) else []
        post = next((x for x in published if str(x.get("id")) == self.selected_id), None)
        if not post:
            return await interaction.response.send_message("That saved partner listing no longer exists.", ephemeral=True)
        if not post.get("savedOnly"):
            return await interaction.response.send_message("That partner has already been sent to Discord.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        channel, channel_id, error = await _resolve_partner_channel(self.bot, self.guild_id)
        if error:
            return await interaction.followup.send(error, ephemeral=True)
        try:
            message, thread = await _send_partner_post(channel, post)
        except discord.Forbidden:
            return await interaction.followup.send("I don't have permission to post in the configured partner channel.", ephemeral=True)
        except discord.HTTPException as exc:
            return await interaction.followup.send(f"Discord couldn't send that partner post: {exc}", ephemeral=True)
        post.update({"savedOnly": False, "channelId": channel_id, "publishedAt": int(time.time())})
        if message is not None:
            post["messageId"] = str(message.id)
        if thread is not None:
            post["threadId"] = str(thread.id)
        await self.bot.partner_posts_store.set(str(self.guild_id), state)
        await interaction.followup.send(f'**{post.get("title", "Partner server")}** was sent to {channel.mention}.', ephemeral=True)

    @discord.ui.button(label="Update", style=discord.ButtonStyle.primary, row=1)
    async def update_saved(self, interaction, button):
        if not self.selected_id:
            return await interaction.response.send_message("Choose a partner from the dropdown first.", ephemeral=True)
        state = await self.bot.partner_posts_store.get(str(self.guild_id), {})
        posts = (state.get("published", []) + state.get("drafts", [])) if isinstance(state, dict) else []
        post = next((x for x in posts if isinstance(x, dict) and str(x.get("id")) == self.selected_id), None)
        if not post:
            return await interaction.response.send_message("That partner listing no longer exists.", ephemeral=True)
        await interaction.response.send_modal(PartnerUpdateModal(self.bot, self.guild_id, post))

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger, row=1)
    async def delete_saved(self, interaction, button):
        if not self.selected_id:
            return await interaction.response.send_message("Choose a partner from the dropdown first.", ephemeral=True)
        state = await self.bot.partner_posts_store.get(str(self.guild_id), {})
        if not isinstance(state, dict):
            state = {}
        before = len(state.get("published", [])) + len(state.get("drafts", []))
        state["published"] = [x for x in state.get("published", []) if str(x.get("id")) != self.selected_id]
        state["drafts"] = [x for x in state.get("drafts", []) if str(x.get("id")) != self.selected_id]
        if before == len(state["published"]) + len(state["drafts"]):
            return await interaction.response.send_message("That partner listing was already deleted.", ephemeral=True)
        await self.bot.partner_posts_store.set(str(self.guild_id), state)
        self.posts = [x for x in self.posts if str(x.get("id")) != self.selected_id]
        self.selected_id = None
        if self.posts:
            old_select = next((item for item in self.children if isinstance(item, PartnerManageSelect)), None)
            if old_select:
                self.remove_item(old_select)
            self.add_item(PartnerManageSelect(self.posts))
            await interaction.response.edit_message(content="Partner listing deleted. Choose another listing:", view=self)
        else:
            await interaction.response.edit_message(content="Partner listing deleted. There are no saved partner listings left.", view=None)
            self.stop()


async def public_partners(request):
    bot = request.app["staff_bot"]
    named_guilds = [guild for guild in bot.guilds if "cedar cove" in guild.name.casefold()]
    if named_guilds:
        guild = sorted(named_guilds, key=lambda item: (item.name.casefold() != "cedar cove", item.name.casefold()))[0]
    elif len(bot.guilds) == 1:
        guild = bot.guilds[0]
    else:
        return _json(request, {"items": []})
    store = request.app["partner_posts_store"]
    state = await store.get(str(guild.id), {})
    published = state.get("published", []) if isinstance(state, dict) else []
    items = []
    for post in published:
        if not isinstance(post, dict):
            continue
        title = str(post.get("title") or "").strip()
        description = str(post.get("description") or "").strip()
        if not title or not description:
            continue
        items.append({
            "id": str(post.get("id") or ""),
            "name": title,
            "title": title,
            "description": description,
            "link": str(post.get("link") or ""),
            "publishedAt": post.get("publishedAt"),
        })
    items.sort(key=lambda item: int(item.get("publishedAt") or 0), reverse=True)
    return _json(request, {"items": items})




_configured_bot = None

# Wrap setup_staff above to keep route registration dependency-free for mega_bot.py.
_original_setup_staff = setup_staff
def setup_staff(bot, get_store, logger):
    global _configured_bot
    _configured_bot = bot
    _original_setup_staff(bot, get_store, logger)
    bot.dashboard_guild_access_store = get_store("dashboard_guild_access")
    bot.staff_dashboard_store_for_panels = get_store("panels")
    bot.staff_management_store = get_store("staff_management_records")
    bot.member_moderation_store = get_store("member_moderation_records")
    bot.partner_posts_store = get_store("partner_posts")

    if not bot.tree.get_command("new-partners"):
        @bot.tree.command(name="new-partners", description="Create and publish a Cedar Cove partner post.")
        @discord.app_commands.choices(style=[
            discord.app_commands.Choice(name="Rich embed", value="embed"),
            discord.app_commands.Choice(name="Plain text", value="plain"),
        ])
        async def new_partners(interaction: discord.Interaction, style: discord.app_commands.Choice[str]):
            guild = interaction.guild
            if guild is None:
                return await interaction.response.send_message("Use this command inside a server.", ephemeral=True)
            config = await bot.staff_dashboard_store.get(str(guild.id), {})
            ladder = (((config.get("modules") or {}).get("staff_ladder") or {}).get("items") or [])
            ladder_role_ids = {
                str(item.get("roleId")) for item in ladder
                if isinstance(item, dict) and str(item.get("roleId") or "").isdigit()
            }
            is_manager = (
                guild.owner_id == interaction.user.id
                or interaction.user.guild_permissions.administrator
                or interaction.user.guild_permissions.manage_guild
                or any(
                    str(role.id) in ladder_role_ids
                    or re.sub(r"[^a-z0-9]+", " ", role.name.casefold()).strip() in {"owner", "co owner", "admin", "administrator"}
                    for role in getattr(interaction.user, "roles", [])
                )
            )
            if not is_manager:
                return await interaction.response.send_message(
                    "Only server management or configured staff can create partner posts.",
                    ephemeral=True,
                )
            await interaction.response.send_modal(PartnerPostModal(bot, guild.id, style.value))

        partners_group = discord.app_commands.Group(name="partners", description="Manage Cedar Cove partner listings")

        @partners_group.command(name="list", description="Choose a saved partner listing to send or delete.")
        async def partners_list(interaction: discord.Interaction):
            guild = interaction.guild
            if guild is None:
                return await interaction.response.send_message("Use this command inside a server.", ephemeral=True)
            config = await bot.staff_dashboard_store.get(str(guild.id), {})
            ladder = (((config.get("modules") or {}).get("staff_ladder") or {}).get("items") or [])
            ladder_role_ids = {str(x.get("roleId")) for x in ladder if isinstance(x, dict) and str(x.get("roleId") or "").isdigit()}
            is_manager = (
                guild.owner_id == interaction.user.id
                or interaction.user.guild_permissions.administrator
                or interaction.user.guild_permissions.manage_guild
                or any(str(role.id) in ladder_role_ids or re.sub(r"[^a-z0-9]+", " ", role.name.casefold()).strip() in {"owner", "co owner", "admin", "administrator"} for role in getattr(interaction.user, "roles", []))
            )
            if not is_manager:
                return await interaction.response.send_message("Only server management or configured staff can manage partner posts.", ephemeral=True)
            state = await bot.partner_posts_store.get(str(guild.id), {})
            posts = []
            if isinstance(state, dict):
                posts = [x for x in (state.get("published", []) + state.get("drafts", [])) if isinstance(x, dict) and x.get("id")]
            if not posts:
                return await interaction.response.send_message("There are no saved partner listings yet. Use /new-partners to create one.", ephemeral=True)
            view = PartnerManageView(bot, guild.id, interaction.user.id, posts)
            await interaction.response.send_message(
                "Choose a partner listing below. **Send** publishes a saved-but-unsent listing; **Delete** removes all saved records for that listing.",
                view=view,
                ephemeral=True,
            )

        @partners_group.command(name="update", description="Update an existing partner listing.")
        async def update_partner(interaction: discord.Interaction):
            guild = interaction.guild
            if guild is None:
                return await interaction.response.send_message("Use this command inside a server.", ephemeral=True)
            config = await bot.staff_dashboard_store.get(str(guild.id), {})
            ladder = (((config.get("modules") or {}).get("staff_ladder") or {}).get("items") or [])
            ladder_role_ids = {str(x.get("roleId")) for x in ladder if isinstance(x, dict) and str(x.get("roleId") or "").isdigit()}
            is_manager = (
                guild.owner_id == interaction.user.id
                or interaction.user.guild_permissions.administrator
                or interaction.user.guild_permissions.manage_guild
                or any(str(role.id) in ladder_role_ids or re.sub(r"[^a-z0-9]+", " ", role.name.casefold()).strip() in {"owner", "co owner", "admin", "administrator"} for role in getattr(interaction.user, "roles", []))
            )
            if not is_manager:
                return await interaction.response.send_message("Only server management or configured staff can update partner posts.", ephemeral=True)
            state = await bot.partner_posts_store.get(str(guild.id), {})
            posts = [x for x in (state.get("published", []) + state.get("drafts", [])) if isinstance(x, dict) and x.get("id")] if isinstance(state, dict) else []
            if not posts:
                return await interaction.response.send_message("There are no partner listings to update. Use /new-partners first.", ephemeral=True)
            view = PartnerManageView(bot, guild.id, interaction.user.id, posts)
            for item in view.children:
                if isinstance(item, discord.ui.Button) and item.label != "Update":
                    item.disabled = True
            await interaction.response.send_message("Choose a partner listing, then press **Update**.", view=view, ephemeral=True)

        update_group = discord.app_commands.Group(name="update", description="Update Cedar Cove information")

        @update_group.command(name="partner", description="Update an existing partner listing.")
        async def update_partner_command(interaction: discord.Interaction):
            guild = interaction.guild
            if guild is None:
                return await interaction.response.send_message("Use this command inside a server.", ephemeral=True)
            config = await bot.staff_dashboard_store.get(str(guild.id), {})
            ladder = (((config.get("modules") or {}).get("staff_ladder") or {}).get("items") or [])
            ladder_role_ids = {str(x.get("roleId")) for x in ladder if isinstance(x, dict) and str(x.get("roleId") or "").isdigit()}
            is_manager = (
                guild.owner_id == interaction.user.id
                or interaction.user.guild_permissions.administrator
                or interaction.user.guild_permissions.manage_guild
                or any(str(role.id) in ladder_role_ids or re.sub(r"[^a-z0-9]+", " ", role.name.casefold()).strip() in {"owner", "co owner", "admin", "administrator"} for role in getattr(interaction.user, "roles", []))
            )
            if not is_manager:
                return await interaction.response.send_message("Only server management or configured staff can update partner posts.", ephemeral=True)
            state = await bot.partner_posts_store.get(str(guild.id), {})
            posts = [x for x in (state.get("published", []) + state.get("drafts", [])) if isinstance(x, dict) and x.get("id")] if isinstance(state, dict) else []
            if not posts:
                return await interaction.response.send_message("There are no partner listings to update. Use /new-partners first.", ephemeral=True)
            view = PartnerManageView(bot, guild.id, interaction.user.id, posts)
            for item in view.children:
                if isinstance(item, discord.ui.Button) and item.label != "Update":
                    item.disabled = True
            await interaction.response.send_message("Choose a partner listing, then press **Update**.", view=view, ephemeral=True)

        bot.tree.add_command(update_group)
        bot.tree.add_command(partners_group)