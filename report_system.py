import re
import time
import datetime as dt
import discord
from discord import app_commands
from discord.ext import commands


DEFAULT_REPORT_MESSAGE = "A new report has been submitted. Please review the details and choose an action."


def _normal(value):
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()


def _is_staff(member, config):
    ladder = (((config.get("modules") or {}).get("staff_ladder") or {}).get("items") or [])
    ids = {str(item.get("roleId")) for item in ladder if isinstance(item, dict) and item.get("roleId")}
    recognized = {"owner", "co owner", "coowner", "admin", "administrator", "mod", "moderator", "trial staff", "helper", "socials manager", "staff"}
    return any(_normal(role.name) in recognized or str(role.id) in ids for role in member.roles)


class ReportForm(discord.ui.Modal, title="Submit a report"):
    username = discord.ui.TextInput(label="Username being reported", placeholder="Enter their Discord username", max_length=100)
    reason = discord.ui.TextInput(label="Reason", placeholder="Explain what happened", style=discord.TextStyle.paragraph, min_length=5, max_length=1500)

    def __init__(self, cog, attachment, subject_type):
        super().__init__(timeout=300)
        self.cog = cog
        self.attachment = attachment
        self.subject_type = subject_type

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.submit_report(interaction, str(self.username.value).strip(), str(self.reason.value).strip(), self.subject_type, self.attachment)


class ReportTypeView(discord.ui.View):
    def __init__(self, cog, attachment):
        super().__init__(timeout=180)
        self.cog = cog
        self.attachment = attachment

    @discord.ui.button(label="Member", style=discord.ButtonStyle.primary)
    async def member(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ReportForm(self.cog, self.attachment, "member"))

    @discord.ui.button(label="Staff", style=discord.ButtonStyle.secondary)
    async def staff(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ReportForm(self.cog, self.attachment, "staff"))


class ReportPunishView(discord.ui.View):
    def __init__(self, cog, report):
        super().__init__(timeout=180)
        self.cog = cog
        self.report = report
        if report.get("subject_type") == "staff":
            actions = [("Suspend", "suspend"), ("Warn", "warn"), ("Fire", "fire")]
        else:
            actions = [("Mute", "mute"), ("Warn", "warn"), ("Ban", "ban")]
        for label, action in actions:
            button = discord.ui.Button(label=label, style=discord.ButtonStyle.danger if action in {"ban", "fire", "suspend"} else discord.ButtonStyle.secondary)
            button.callback = self._make_callback(action)
            self.add_item(button)

    def _make_callback(self, action):
        async def callback(interaction):
            await interaction.response.send_modal(ReportActionModal(self.cog, self.report, action))
        return callback


class ReportReviewView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    async def _get_report(self, interaction):
        return await self.cog.reports.find_one({"guild_id": str(interaction.guild_id), "message_id": str(interaction.message.id), "status": "open"})

    @discord.ui.button(label="Punish", style=discord.ButtonStyle.danger, custom_id="cedarcove:report:punish")
    async def punish(self, interaction: discord.Interaction, button: discord.ui.Button):
        report = await self._get_report(interaction)
        if not report:
            await interaction.response.send_message("This report has already been handled.", ephemeral=True)
            return
        if not await self.cog.can_review(interaction):
            await interaction.response.send_message("You need staff permissions to review reports.", ephemeral=True)
            return
        await interaction.response.send_message("Choose an action for this report:", view=ReportPunishView(self.cog, report), ephemeral=True)

    @discord.ui.button(label="Escalate", style=discord.ButtonStyle.primary, custom_id="cedarcove:report:escalate")
    async def escalate(self, interaction: discord.Interaction, button: discord.ui.Button):
        report = await self._get_report(interaction)
        if not report:
            await interaction.response.send_message("This report has already been handled.", ephemeral=True)
            return
        if not await self.cog.can_review(interaction):
            await interaction.response.send_message("You need staff permissions to review reports.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        channel = await self.cog.create_escalation_ticket(interaction, report)
        if channel:
            await self.cog.finish_report(interaction, report, f"Escalated to {channel.mention}")
            await interaction.followup.send(f"Escalation ticket created: {channel.mention}", ephemeral=True)
        else:
            await interaction.followup.send("I couldn't create the ticket. Check my Manage Channels permission and configure staff roles in the dashboard.", ephemeral=True)

    @discord.ui.button(label="Ignore", style=discord.ButtonStyle.secondary, custom_id="cedarcove:report:ignore")
    async def ignore(self, interaction: discord.Interaction, button: discord.ui.Button):
        report = await self._get_report(interaction)
        if not report:
            await interaction.response.send_message("This report has already been handled.", ephemeral=True)
            return
        if not await self.cog.can_review(interaction):
            await interaction.response.send_message("You need staff permissions to review reports.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await self.cog.finish_report(interaction, report, "Ignored")
        await interaction.followup.send("Report ignored and removed.", ephemeral=True)


class ReportActionModal(discord.ui.Modal):
    reason = discord.ui.TextInput(label="Action reason", placeholder="Enter the reason for this action", style=discord.TextStyle.paragraph, min_length=3, max_length=1000)

    def __init__(self, cog, report, action):
        super().__init__(title=f"{action.title()} report", timeout=300)
        self.cog = cog
        self.report = report
        self.action = action

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.apply_action(interaction, self.report, self.action, str(self.reason.value).strip())


class ReportMessageModal(discord.ui.Modal, title="Customize report message"):
    message = discord.ui.TextInput(label="Message shown above reports", style=discord.TextStyle.paragraph, max_length=1500)

    def __init__(self, cog):
        super().__init__(timeout=300)
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.configs.update_one({"_id": str(interaction.guild_id)}, {"$set": {"message": str(self.message.value)}}, upsert=True)
        await interaction.response.send_message("Report message saved.", ephemeral=True)


class ReportChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(placeholder="Choose the reports channel", channel_types=[discord.ChannelType.text], min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        channel = self.values[0]
        await self.view.cog.configs.update_one({"_id": str(interaction.guild_id)}, {"$set": {"channel_id": str(channel.id)}}, upsert=True)
        await interaction.response.send_message(f"Reports will now be sent to {channel.mention}.", ephemeral=True)


class ReportSetupView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=240)
        self.cog = cog
        self.add_item(ReportChannelSelect())

    @discord.ui.button(label="Customize report message", style=discord.ButtonStyle.primary)
    async def customize(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ReportMessageModal(self.cog))

    @discord.ui.button(label="Reset message", style=discord.ButtonStyle.secondary)
    async def reset(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.configs.update_one({"_id": str(interaction.guild_id)}, {"$set": {"message": DEFAULT_REPORT_MESSAGE}}, upsert=True)
        await interaction.response.send_message("Report message reset to default.", ephemeral=True)


class ReportCog(commands.Cog):
    def __init__(self, bot, database):
        self.bot = bot
        self.configs = database["report_configs"]
        self.reports = database["reports"]
        self.warnings = database["report_warnings"]

    async def can_review(self, interaction):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return False
        config = await self._dashboard_config(interaction.guild.id)
        return interaction.user.guild_permissions.administrator or _is_staff(interaction.user, config)

    async def _dashboard_config(self, guild_id):
        store = getattr(self.bot, "staff_dashboard_store", None)
        if store:
            return await store.get(str(guild_id), {})
        return {}

    @app_commands.command(name="report", description="Submit a report about a member or staff member")
    @app_commands.describe(proof="Optional screenshot or image showing proof")
    async def report(self, interaction: discord.Interaction, proof: discord.Attachment = None):
        if not interaction.guild:
            await interaction.response.send_message("Run this command inside the server you want to report in.", ephemeral=True)
            return
        if proof and not (proof.content_type or "").startswith("image/"):
            await interaction.response.send_message("Proof must be an image attachment.", ephemeral=True)
            return
        await interaction.response.send_message("Who are you reporting?", view=ReportTypeView(self, proof), ephemeral=True)

    async def open_setup(self, interaction: discord.Interaction):
        current = await self.configs.find_one({"_id": str(interaction.guild_id)}) or {}
        channel = interaction.guild.get_channel(int(current.get("channel_id") or 0)) if str(current.get("channel_id") or "").isdigit() else None
        embed = discord.Embed(title="Report Setup", description=current.get("message") or DEFAULT_REPORT_MESSAGE, color=discord.Color.blurple())
        embed.add_field(name="Reports channel", value=channel.mention if channel else "Not configured", inline=False)
        await interaction.response.send_message(embed=embed, view=ReportSetupView(self), ephemeral=True)

    async def submit_report(self, interaction, username, reason, subject_type, proof):
        config = await self.configs.find_one({"_id": str(interaction.guild_id)}) or {}
        channel = interaction.guild.get_channel(int(config.get("channel_id") or 0)) if str(config.get("channel_id") or "").isdigit() else None
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message("Reports aren't configured yet. Ask an administrator to run /config and select a report channel.", ephemeral=True)
            return
        embed = discord.Embed(title="New report", color=discord.Color.orange(), timestamp=discord.utils.utcnow())
        embed.add_field(name="Username", value=username[:256], inline=True)
        embed.add_field(name="Reported as", value=subject_type.title(), inline=True)
        embed.add_field(name="Reason", value=reason[:1024], inline=False)
        embed.add_field(name="Submitted by", value=f"{interaction.user.mention} ({interaction.user})", inline=False)
        if proof:
            embed.add_field(name="Proof", value=f"[{proof.filename}]({proof.url})", inline=False)
            if (proof.content_type or "").startswith("image/"):
                embed.set_image(url=proof.url)
        custom = config.get("message") or DEFAULT_REPORT_MESSAGE
        embed.description = custom[:4000]
        record = {"guild_id": str(interaction.guild_id), "username": username, "reason": reason, "subject_type": subject_type, "submitter_id": str(interaction.user.id), "proof_url": proof.url if proof else None, "proof_name": proof.filename if proof else None, "status": "open", "created_at": int(time.time())}
        result = await self.reports.insert_one(record)
        try:
            message = await channel.send(embed=embed, view=ReportReviewView(self))
        except discord.HTTPException:
            await self.reports.delete_one({"_id": result.inserted_id})
            await interaction.response.send_message("I couldn't send the report. Check my channel permissions.", ephemeral=True)
            return
        await self.reports.update_one({"_id": result.inserted_id}, {"$set": {"message_id": str(message.id), "channel_id": str(channel.id)}})
        await interaction.response.send_message("Your report has been submitted to the staff team.", ephemeral=True)

    async def finish_report(self, interaction, report, outcome):
        await self.reports.update_one({"_id": report["_id"]}, {"$set": {"status": "closed", "outcome": outcome, "handled_by": str(interaction.user.id), "handled_at": int(time.time())}})
        channel = interaction.guild.get_channel(int(report.get("channel_id") or 0))
        if channel:
            try:
                message = await channel.fetch_message(int(report.get("message_id") or 0))
                await message.delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

    async def create_escalation_ticket(self, interaction, report):
        guild = interaction.guild
        config = await self._dashboard_config(guild.id)
        ladder = (((config.get("modules") or {}).get("staff_ladder") or {}).get("items") or [])
        role_ids = {str(item.get("roleId")) for item in ladder if isinstance(item, dict) and item.get("roleId")}
        staff_roles = [role for role in guild.roles if _normal(role.name) in {"owner", "co owner", "admin", "administrator", "mod", "moderator", "trial staff", "helper", "staff"} or str(role.id) in role_ids]
        overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False), guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)}
        for role in staff_roles:
            overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        submitter = guild.get_member(int(report.get("submitter_id") or 0)) if str(report.get("submitter_id") or "").isdigit() else None
        if submitter:
            overwrites[submitter] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        try:
            channel = await guild.create_text_channel(f"report-{str(report['_id'])[-6:]}", overwrites=overwrites, reason="Report escalated to staff ticket")
            embed = discord.Embed(title="Escalated report", description=f"**Username:** {report['username']}\n**Type:** {report['subject_type'].title()}\n**Reason:** {report['reason']}", color=discord.Color.blurple())
            if report.get("proof_url"):
                embed.add_field(name="Proof", value=f"[{report.get('proof_name') or 'View image'}]({report['proof_url']})", inline=False)
            await channel.send(embed=embed)
            return channel
        except discord.HTTPException:
            return None

    async def apply_action(self, interaction, report, action, reason):
        if not await self.can_review(interaction):
            await interaction.response.send_message("You need staff permissions to review reports.", ephemeral=True)
            return
        guild = interaction.guild
        config = await self._dashboard_config(guild.id)
        target = None
        for member in list(guild.members):
            if member.name.casefold() == report["username"].casefold() or member.display_name.casefold() == report["username"].casefold():
                target = member
                break
        if target is None:
            try:
                async for member in guild.fetch_members(limit=None):
                    if member.name.casefold() == report["username"].casefold() or member.display_name.casefold() == report["username"].casefold():
                        target = member
                        break
            except discord.HTTPException:
                pass
        if target is None:
            await interaction.response.send_message("I couldn't find that user in this server. Check the username and try again.", ephemeral=True)
            return
        if target.id == interaction.user.id:
            await interaction.response.send_message("You cannot apply this action to yourself.", ephemeral=True)
            return
        try:
            if action == "mute":
                if not guild.me.guild_permissions.moderate_members:
                    raise PermissionError("I need the Moderate Members permission.")
                await target.timeout(discord.utils.utcnow() + dt.timedelta(hours=1), reason=reason)
            elif action == "ban":
                if not guild.me.guild_permissions.ban_members:
                    raise PermissionError("I need the Ban Members permission.")
                await guild.ban(target, reason=reason)
            elif action == "warn":
                await self.warnings.insert_one({"guild_id": str(guild.id), "target_id": str(target.id), "target_name": target.name, "by": str(interaction.user.id), "reason": reason, "at": int(time.time()), "report_id": str(report["_id"])})
            elif action in {"suspend", "fire"}:
                ladder = (((config.get("modules") or {}).get("staff_ladder") or {}).get("items") or [])
                staff_roles = [role for role in target.roles if _normal(role.name) in {"owner", "co owner", "admin", "administrator", "mod", "moderator", "trial staff", "helper", "socials manager", "staff"} or str(role.id) in {str(item.get("roleId")) for item in ladder if isinstance(item, dict)}]
                settings = ((config.get("modules") or {}).get("staff_actions") or {})
                member_role = guild.get_role(int(settings.get("memberRoleId") or 0)) if str(settings.get("memberRoleId") or "").isdigit() else None
                if not staff_roles or not guild.me.guild_permissions.manage_roles:
                    raise PermissionError("I couldn't find manageable staff roles, or I need Manage Roles.")
                if action == "suspend":
                    if not member_role:
                        raise PermissionError("Configure the Member role in Staff Management first.")
                    await target.remove_roles(*staff_roles, reason=reason)
                    await target.add_roles(member_role, reason=reason)
                else:
                    retired_role = guild.get_role(int(settings.get("retiredRoleId") or 0)) if str(settings.get("retiredRoleId") or "").isdigit() else None
                    if not member_role or not retired_role:
                        raise PermissionError("Configure the Member and Retired from Staff roles in Staff Management first.")
                    await target.remove_roles(*staff_roles, reason=reason)
                    await target.add_roles(member_role, retired_role, reason=reason)
                    auth_db = getattr(self.bot, "auth_db", None)
                    if auth_db is not None:
                        linked = await auth_db["users"].find_one({"discordId": str(target.id)}, {"_id": 1})
                        if linked:
                            await auth_db["users"].update_one({"_id": linked["_id"]}, {"$set": {"whitelisted": False, "dashboardAccessSuspended": True, "dashboardAccessUpdatedAt": discord.utils.utcnow()}})
                            await auth_db["sessions"].delete_many({"userId": linked["_id"]})
            else:
                raise PermissionError("Unknown report action.")
        except PermissionError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        except discord.Forbidden:
            await interaction.response.send_message("Discord denied that action. Check the bot's permissions and role hierarchy.", ephemeral=True)
            return
        except discord.HTTPException:
            await interaction.response.send_message("Discord couldn't complete that action. Try again.", ephemeral=True)
            return
        await self.finish_report(interaction, report, f"{action.title()}: {reason}")
        await interaction.response.send_message(f"{action.title()} applied to {target.mention}. Report removed.", ephemeral=True)


async def setup_report_system(bot, database):
    cog = ReportCog(bot, database)
    await bot.add_cog(cog)
    bot.add_view(ReportReviewView(cog))
