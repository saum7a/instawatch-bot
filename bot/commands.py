import re
import logging
from datetime import datetime, timezone, timedelta

import discord
from discord import app_commands

log = logging.getLogger("instawatch.commands")


# =========================================================
# HELPERS
# =========================================================

def clean_username(value: str) -> str:
    return value.strip().lstrip("@").lower()


def parse_user_id(value: str):
    value = str(value).strip()
    value = re.sub(r"[<@!>]", "", value)

    if not value.isdigit():
        return None

    return int(value)


def subscription_is_valid(sub) -> bool:

    if not sub:
        return False

    if not sub["active"]:
        return False

    try:
        expires = datetime.fromisoformat(
            sub["expires_at"]
        )
    except Exception:
        return False

    return expires > datetime.now(timezone.utc)


def owner_check(interaction, owner_id: int) -> bool:
    return interaction.user.id == owner_id


# =========================================================
# SAFE INTERACTION HANDLING
# =========================================================

async def safe_defer(
    interaction: discord.Interaction
) -> bool:

    try:

        if interaction.is_expired():
            return False

        if interaction.response.is_done():
            return True

        await interaction.response.defer(
            ephemeral=True
        )

        return True

    except (
        discord.NotFound,
        discord.HTTPException,
        Exception,
    ):

        return False


async def safe_followup(
    interaction: discord.Interaction,
    content=None,
    *,
    embed=None
):

    try:

        if interaction.is_expired():
            return False

        await interaction.followup.send(
            content=content,
            embed=embed,
            ephemeral=True
        )

        return True

    except (
        discord.NotFound,
        discord.HTTPException,
        Exception,
    ):

        return False


# =========================================================
# DIAGNOSTIC: FRESH PERMISSION FETCH
# =========================================================

async def fetch_fresh_permission_report(
    bot,
    interaction: discord.Interaction,
    channel: discord.TextChannel,
):
    """
    Bypasses ALL local caching and asks Discord's REST API directly:
      - is this channel real / does the bot's token have any relationship to it
      - what is the bot's CURRENT member/role state in this guild
      - what does permissions_for() compute using ONLY freshly-fetched data

    This exists because the first fix (enabling the `guilds` intent) did
    NOT resolve the 403 Missing Access error, which means the bug isn't
    (only) a stale-cache issue. Rather than guess again, this gets hard
    evidence from Discord directly, so we can see the real permission
    state instead of theorizing about it.
    """

    lines = []

    # 1. Fresh channel fetch (raw REST, bypasses discord.py's cache)
    try:
        fresh_channel = await bot.fetch_channel(channel.id)
        lines.append(f"✅ fetch_channel succeeded: {fresh_channel} (id={fresh_channel.id})")
        lines.append(f"   type={type(fresh_channel).__name__}")
        lines.append(f"   channel.guild={getattr(fresh_channel, 'guild', None)}")
    except discord.Forbidden as e:
        lines.append(f"❌ fetch_channel FORBIDDEN: {e} — the bot cannot access this "
                      f"channel at all via a direct REST call. This is the strongest "
                      f"possible signal that the bot's role genuinely lacks View Channel "
                      f"on this specific channel (or its category), independent of any "
                      f"caching issue.")
        return "\n".join(lines)
    except discord.NotFound:
        lines.append("❌ fetch_channel NOT FOUND — this channel ID doesn't exist "
                      "(deleted channel, or wrong ID saved somewhere).")
        return "\n".join(lines)
    except Exception as e:
        lines.append(f"❌ fetch_channel unexpected error: {e!r}")
        return "\n".join(lines)

    # 2. Fresh member fetch (raw REST, bypasses discord.py's cache)
    try:
        fresh_member = await interaction.guild.fetch_member(bot.user.id)
        lines.append(f"✅ fetch_member succeeded: {fresh_member}")
        role_names = [r.name for r in fresh_member.roles]
        lines.append(f"   bot's roles in this guild: {role_names}")
    except discord.NotFound:
        lines.append("❌ fetch_member NOT FOUND — the bot is not actually a member "
                      "of this guild according to Discord's live API. This would mean "
                      "the bot was removed/kicked, or this OWNER_GUILD_ID doesn't match "
                      "a server the bot is currently in.")
        return "\n".join(lines)
    except Exception as e:
        lines.append(f"❌ fetch_member unexpected error: {e!r}")
        return "\n".join(lines)

    # 3. Compute permissions using ONLY the freshly-fetched objects
    try:
        fresh_perms = fresh_channel.permissions_for(fresh_member)
        lines.append("Computed permissions using FRESH data (no cache involved):")
        lines.append(f"   view_channel      = {fresh_perms.view_channel}")
        lines.append(f"   send_messages     = {fresh_perms.send_messages}")
        lines.append(f"   embed_links       = {fresh_perms.embed_links}")
        lines.append(f"   attach_files      = {fresh_perms.attach_files}")
        lines.append(f"   read_message_history = {fresh_perms.read_message_history}")
    except Exception as e:
        lines.append(f"❌ permissions_for() failed on fresh objects: {e!r}")

    # 4. Dump the raw overwrites Discord actually has stored
    try:
        overwrites = fresh_channel.overwrites
        if not overwrites:
            lines.append("⚠️ This channel has ZERO permission overwrites at all — "
                          "meaning access is determined purely by @everyone's base "
                          "server-wide role permissions, with nothing channel-specific.")
        else:
            lines.append("Raw permission overwrites on this channel:")
            for target, overwrite in overwrites.items():
                allow, deny = overwrite.pair()
                allowed = [p for p, v in allow if v]
                denied = [p for p, v in deny if v]
                lines.append(f"   Target: {target} (type={type(target).__name__})")
                lines.append(f"      Allowed: {allowed}")
                lines.append(f"      Denied:  {denied}")
    except Exception as e:
        lines.append(f"❌ Could not read overwrites: {e!r}")

    return "\n".join(lines)


# =========================================================
# REGISTER COMMANDS
# =========================================================

def register_commands(
    bot,
    owner_id: int,
    owner_guild_id: int
):

    owner_guild = discord.Object(
        id=owner_guild_id
    )

    # =====================================================
    # CUSTOMER: MONITOR
    # =====================================================

    @bot.tree.command(
        name="monitor",
        description="Start monitoring an Instagram account."
    )
    @app_commands.describe(
        username="Instagram username",
        price="Service value in USD"
    )
    async def monitor(
        interaction: discord.Interaction,
        username: str,
        price: float
    ):

        if not await safe_defer(interaction):
            return

        username = clean_username(username)

        if not username:

            await safe_followup(
                interaction,
                "❌ Invalid Instagram username."
            )
            return

        if price < 0:

            await safe_followup(
                interaction,
                "❌ Price cannot be negative."
            )
            return

        sub = await bot.db.subscription(
            interaction.user.id
        )

        if not subscription_is_valid(sub):

            await safe_followup(
                interaction,
                "🔒 **No active subscription.**\n\n"
                "Please contact the InstaMonitor owner "
                "to activate your access."
            )
            return

        try:

            account = await bot.db.add_account(
                interaction.user.id,
                username,
                price
            )

        except Exception as exc:

            if "UNIQUE" in str(exc).upper():

                await safe_followup(
                    interaction,
                    f"⚠️ **@{username}** is already "
                    "being monitored."
                )

            else:

                await safe_followup(
                    interaction,
                    "❌ Could not add the account."
                )

            return

        embed = discord.Embed(
            title="📋 Monitoring Started",
            color=0x5865F2
        )

        embed.description = (
            "🟢 **ACCOUNT ADDED SUCCESSFULLY**"
        )

        embed.add_field(
            name="📸 Instagram",
            value=f"**@{username}**",
            inline=True
        )

        embed.add_field(
            name="💵 Value",
            value=f"**${price:.2f}**",
            inline=True
        )

        embed.add_field(
            name="⏱ Monitoring",
            value=f"Every **{bot.monitor.interval}s**",
            inline=True
        )

        embed.set_footer(
            text="InstaMonitor • Account monitoring"
        )

        await safe_followup(
            interaction,
            embed=embed
        )

    # =====================================================
    # CUSTOMER: UNMONITOR
    # =====================================================

    @bot.tree.command(
        name="unmonitor",
        description="Stop monitoring an Instagram account."
    )
    @app_commands.describe(
        username="Instagram username"
    )
    async def unmonitor(
        interaction: discord.Interaction,
        username: str
    ):

        if not await safe_defer(interaction):
            return

        username = clean_username(username)

        try:

            removed = await bot.db.remove_account(
                interaction.user.id,
                username
            )

        except Exception:

            await safe_followup(
                interaction,
                "❌ Could not remove the account."
            )
            return

        if removed:

            await safe_followup(
                interaction,
                f"🛑 Monitoring stopped for **@{username}**."
            )

        else:

            await safe_followup(
                interaction,
                f"❌ **@{username}** is not in "
                "your monitoring list."
            )

    # =====================================================
    # CUSTOMER: STATUS
    # =====================================================

    @bot.tree.command(
        name="status",
        description="Check the current Instagram status."
    )
    @app_commands.describe(
        username="Instagram username"
    )
    async def status(
        interaction: discord.Interaction,
        username: str
    ):

        if not await safe_defer(interaction):
            return

        username = clean_username(username)

        account = await bot.db.get_account(
            interaction.user.id,
            username
        )

        if not account:

            await safe_followup(
                interaction,
                f"❌ **@{username}** is not being monitored."
            )
            return

        status_value = account["status"]

        if status_value == "ACTIVE":

            icon = "🟢"
            color = 0x2ECC71

        elif status_value == "UNAVAILABLE":

            icon = "🔴"
            color = 0xE74C3C

        else:

            icon = "🟡"
            color = 0xF1C40F

        embed = discord.Embed(
            title=f"{icon} @{username}",
            color=color
        )

        embed.add_field(
            name="Status",
            value=f"**{status_value}**",
            inline=True
        )

        embed.add_field(
            name="Value",
            value=f"${account['price_usd']:.2f}",
            inline=True
        )

        embed.add_field(
            name="Last Checked",
            value=(
                account["last_checked_at"]
                or "Never"
            ),
            inline=False
        )

        await safe_followup(
            interaction,
            embed=embed
        )

    # =====================================================
    # CUSTOMER: LIST
    # =====================================================

    @bot.tree.command(
        name="list",
        description="Show your monitored Instagram accounts."
    )
    async def list_accounts(
        interaction: discord.Interaction
    ):

        if not await safe_defer(interaction):
            return

        try:

            accounts = await bot.db.list_accounts(
                interaction.user.id
            )

        except Exception:

            await safe_followup(
                interaction,
                "❌ Could not load your monitoring list."
            )
            return

        if not accounts:

            await safe_followup(
                interaction,
                "📋 **No accounts are currently being monitored.**"
            )
            return

        lines = []

        for account in accounts:

            status_value = account["status"]

            if status_value == "ACTIVE":
                icon = "🟢"

            elif status_value == "UNAVAILABLE":
                icon = "🔴"

            else:
                icon = "🟡"

            lines.append(
                f"{icon} **@{account['username']}** "
                f"• `{status_value}` "
                f"• `${account['price_usd']:.2f}`"
            )

        embed = discord.Embed(
            title="📋 Monitoring List",
            description="\n".join(lines),
            color=0x5865F2
        )

        embed.set_footer(
            text=f"{len(accounts)} account(s)"
        )

        await safe_followup(
            interaction,
            embed=embed
        )

    # =====================================================
    # CUSTOMER: HISTORY
    # =====================================================

    @bot.tree.command(
        name="history",
        description="Show recent account events."
    )
    @app_commands.describe(
        username="Instagram username"
    )
    async def history(
        interaction: discord.Interaction,
        username: str
    ):

        if not await safe_defer(interaction):
            return

        username = clean_username(username)

        try:

            rows = await bot.db.history(
                interaction.user.id,
                username
            )

        except Exception:

            await safe_followup(
                interaction,
                "❌ Could not load account history."
            )
            return

        if not rows:

            await safe_followup(
                interaction,
                "📋 No history found."
            )
            return

        lines = []

        for row in rows:

            event_type = row["event_type"]

            if event_type == "BAN_LIKE":
                event_name = "🔴 BANNED"

            elif event_type == "UNBAN_LIKE":
                event_name = "🟢 RESTORED"

            else:
                event_name = event_type

            lines.append(
                f"`{row['detected_at'][:19]}` "
                f"**{event_name}**\n"
                f"{row['old_status']} → "
                f"{row['new_status']}"
            )

        embed = discord.Embed(
            title=f"📜 @{username} History",
            description="\n\n".join(lines),
            color=0x9B59B6
        )

        await safe_followup(
            interaction,
            embed=embed
        )

    # =====================================================
    # CUSTOMER: REPORT
    # =====================================================

    @bot.tree.command(
        name="report",
        description="Show your monitoring report."
    )
    @app_commands.choices(
        period=[
            app_commands.Choice(
                name="Today",
                value="today"
            ),
            app_commands.Choice(
                name="Month",
                value="month"
            )
        ]
    )
    async def report(
        interaction: discord.Interaction,
        period: app_commands.Choice[str]
    ):

        if not await safe_defer(interaction):
            return

        now = datetime.now(timezone.utc)

        if period.value == "today":

            start = now.replace(
                hour=0,
                minute=0,
                second=0,
                microsecond=0
            )

        else:

            start = now.replace(
                day=1,
                hour=0,
                minute=0,
                second=0,
                microsecond=0
            )

        try:

            row = await bot.db.report(
                interaction.user.id,
                start.isoformat()
            )

        except Exception:

            await safe_followup(
                interaction,
                "❌ Could not generate the report."
            )
            return

        bans = row["bans"] or 0
        unbans = row["unbans"] or 0
        revenue = row["revenue"] or 0

        embed = discord.Embed(
            title=f"📊 {period.name} Report",
            color=0x5865F2
        )

        embed.add_field(
            name="🔴 Banned",
            value=f"**{bans}**",
            inline=True
        )

        embed.add_field(
            name="🟢 Restored",
            value=f"**{unbans}**",
            inline=True
        )

        embed.add_field(
            name="💰 Revenue",
            value=f"**${revenue:.2f}**",
            inline=True
        )

        await safe_followup(
            interaction,
            embed=embed
        )

    # =====================================================
    # CUSTOMER: NOTIFICATION CHANNEL
    # =====================================================

    @bot.tree.command(
        name="set_notifications",
        description="Set this channel as your monitoring alert channel."
    )
    async def set_notifications(
        interaction: discord.Interaction
    ):

        if not await safe_defer(interaction):
            return

        if interaction.guild is None:
            await safe_followup(
                interaction,
                "❌ Run `/set_notifications` inside the Discord server "
                "channel where you want alerts."
            )
            return

        channel = interaction.channel

        if not isinstance(channel, discord.TextChannel):
            await safe_followup(
                interaction,
                "❌ Please run `/set_notifications` inside a normal "
                "Discord text channel."
            )
            return

        # -------------------------------------------------
        # SAVE CHANNEL
        # -------------------------------------------------

        try:
            # Use the database layer so the schema and timestamp handling
            # stay consistent across fresh and existing installations.
            await bot.db.set_notification_channel(
                interaction.user.id,
                interaction.guild.id,
                channel.id,
            )

            saved = await bot.db.get_notification_channel(
                interaction.user.id
            )

            if not saved:
                raise RuntimeError(
                    "Notification channel was not found after INSERT."
                )

            if (
                int(saved["guild_id"]) != int(interaction.guild.id)
                or int(saved["channel_id"]) != int(channel.id)
            ):
                raise RuntimeError(
                    "Notification channel verification failed."
                )

        except Exception:
            log.exception(
                "Failed saving notification channel "
                "owner=%s guild=%s channel=%s",
                interaction.user.id,
                interaction.guild.id,
                channel.id,
            )

            try:
                await bot.db.conn.rollback()
            except Exception:
                pass

            await safe_followup(
                interaction,
                "❌ I found the channel, but could not save "
                "the notification settings. Check the terminal log "
                "for the database error."
            )
            return

        # -------------------------------------------------
        # SEND TEST MESSAGE — WITH FRESH-FETCH DIAGNOSTICS
        # -------------------------------------------------
        #
        # We no longer rely on cached permissions_for() checks before
        # sending, since that approach silently passed while the real
        # Discord API still rejected the send with 403 Missing Access.
        # Instead: try the send directly, and if Discord rejects it,
        # immediately gather hard evidence via fresh REST fetches
        # (bot.fetch_channel / guild.fetch_member) and show it to you,
        # so we know EXACTLY what Discord's live permission state is,
        # instead of guessing again.
        # -------------------------------------------------

        try:
            test_embed = discord.Embed(
                title="🔔 Notification Test",
                description=(
                    "Your InstaMonitor notification channel is "
                    "configured correctly."
                ),
                color=0x2ECC71,
            )

            test_embed.set_footer(
                text="InstaMonitor • Notification System"
            )

            await channel.send(
                content=interaction.user.mention,
                embed=test_embed,
                allowed_mentions=discord.AllowedMentions(
                    users=True,
                    roles=False,
                    everyone=False,
                ),
            )

        except discord.Forbidden as exc:
            log.error(
                "Discord FORBIDDEN sending notification test: "
                "guild=%s channel=%s bot=%s user=%s error=%r",
                interaction.guild.id,
                channel.id,
                getattr(bot.user, "id", None),
                interaction.user.id,
                exc,
                exc_info=True,
            )

            diagnostic_report = await fetch_fresh_permission_report(
                bot, interaction, channel
            )

            log.error(
                "FRESH PERMISSION DIAGNOSTIC REPORT:\n%s",
                diagnostic_report,
            )

            truncated = diagnostic_report[:1500]

            await safe_followup(
                interaction,
                f"❌ Discord refused the test message in "
                f"{channel.mention}.\n\n"
                "Here's the live diagnostic (also printed in full "
                "to your terminal log):\n"
                f"```\n{truncated}\n```"
            )
            return

        except discord.HTTPException as exc:
            log.error(
                "Discord HTTP error sending notification test: "
                "guild=%s channel=%s status=%s error=%r",
                interaction.guild.id,
                channel.id,
                exc.status,
                exc,
                exc_info=True,
            )

            await safe_followup(
                interaction,
                f"⚠️ The channel {channel.mention} was saved, "
                "but Discord rejected the test message.\n\n"
                f"HTTP status: `{exc.status}`\n"
                f"Discord response: `{exc}`"
            )
            return

        except Exception as exc:
            log.exception(
                "Unexpected error sending notification test: "
                "guild=%s channel=%s error=%r",
                interaction.guild.id,
                channel.id,
                exc,
            )

            await safe_followup(
                interaction,
                f"❌ Unexpected error while sending the test message.\n\n"
                f"`{exc}`"
            )
            return

        await safe_followup(
            interaction,
            "✅ **Notifications configured successfully!**\n\n"
            f"📢 Alerts will be sent to {channel.mention}\n"
            "🔴 Banned alerts: **ON**\n"
            "🟢 Restored alerts: **ON**\n\n"
            "📱 Discord mobile notifications depend on your "
            "Discord notification settings."
        )

    # =====================================================
    # OWNER: GRANT ACCESS
    # =====================================================

    @bot.tree.command(
        name="grant_access",
        description="OWNER ONLY: grant customer access.",
        guild=owner_guild
    )
    @app_commands.describe(
        user_id="Customer Discord User ID",
        days="Subscription duration in days",
        plan="Subscription plan"
    )
    async def grant_access(
        interaction: discord.Interaction,
        user_id: str,
        days: int,
        plan: str
    ):

        if not await safe_defer(interaction):
            return

        if not owner_check(interaction, owner_id):

            await safe_followup(
                interaction,
                "⛔ **Owner only.**"
            )
            return

        parsed_id = parse_user_id(user_id)

        if parsed_id is None:

            await safe_followup(
                interaction,
                "❌ Invalid Discord User ID."
            )
            return

        if days <= 0:

            await safe_followup(
                interaction,
                "❌ Days must be greater than 0."
            )
            return

        try:

            user = await bot.fetch_user(parsed_id)

        except discord.NotFound:

            await safe_followup(
                interaction,
                "❌ Discord user could not be found."
            )
            return

        now = datetime.now(timezone.utc)

        expires = now + timedelta(days=days)

        await bot.db.set_subscription(
            parsed_id,
            plan.strip(),
            now.isoformat(),
            expires.isoformat()
        )

        embed = discord.Embed(
            title="👤 Access Granted",
            color=0x2ECC71
        )

        embed.description = (
            "✅ **CUSTOMER ACCESS ACTIVATED**"
        )

        embed.add_field(
            name="👤 Customer",
            value=(
                f"{user.mention}\n"
                f"`{parsed_id}`"
            ),
            inline=False
        )

        embed.add_field(
            name="📦 Plan",
            value=f"**{plan.strip()}**",
            inline=True
        )

        embed.add_field(
            name="📅 Duration",
            value=f"**{days} days**",
            inline=True
        )

        embed.add_field(
            name="⏱ Expires",
            value=(
                f"`{expires.strftime('%Y-%m-%d %H:%M UTC')}`"
            ),
            inline=False
        )

        await safe_followup(
            interaction,
            embed=embed
        )

        try:

            await user.send(
                embed=discord.Embed(
                    title="🎉 InstaMonitor Access Activated",
                    description=(
                        "Your monitoring subscription is now active.\n\n"
                        f"📦 Plan: **{plan.strip()}**\n"
                        f"📅 Duration: **{days} days**\n"
                        f"⏱ Expires: "
                        f"**{expires.strftime('%Y-%m-%d %H:%M UTC')}**\n\n"
                        "You can now use InstaMonitor."
                    ),
                    color=0x2ECC71
                )
            )

        except (
            discord.Forbidden,
            discord.HTTPException
        ):
            pass

    # =====================================================
    # OWNER: EXTEND ACCESS
    # =====================================================

    @bot.tree.command(
        name="extend_access",
        description="OWNER ONLY: extend customer access.",
        guild=owner_guild
    )
    @app_commands.describe(
        user_id="Customer Discord User ID",
        days="Additional days"
    )
    async def extend_access(
        interaction: discord.Interaction,
        user_id: str,
        days: int
    ):

        if not await safe_defer(interaction):
            return

        if not owner_check(interaction, owner_id):

            await safe_followup(
                interaction,
                "⛔ **Owner only.**"
            )
            return

        parsed_id = parse_user_id(user_id)

        if parsed_id is None:

            await safe_followup(
                interaction,
                "❌ Invalid Discord User ID."
            )
            return

        if days <= 0:

            await safe_followup(
                interaction,
                "❌ Days must be greater than 0."
            )
            return

        sub = await bot.db.subscription(parsed_id)

        if not sub:

            await safe_followup(
                interaction,
                "❌ No subscription exists for this user."
            )
            return

        current_expiry = datetime.fromisoformat(
            sub["expires_at"]
        )

        base = max(
            current_expiry,
            datetime.now(timezone.utc)
        )

        expires = base + timedelta(days=days)

        await bot.db.set_subscription(
            parsed_id,
            sub["plan"],
            sub["starts_at"],
            expires.isoformat()
        )

        await safe_followup(
            interaction,
            "✅ **Access Extended**\n\n"
            f"Customer: `{parsed_id}`\n"
            f"Added: **{days} days**\n"
            f"New expiry: "
            f"`{expires.strftime('%Y-%m-%d %H:%M UTC')}`"
        )

    # =====================================================
    # OWNER: ACCESS STATUS
    # =====================================================

    @bot.tree.command(
        name="access_status",
        description="OWNER ONLY: check customer subscription.",
        guild=owner_guild
    )
    @app_commands.describe(
        user_id="Customer Discord User ID"
    )
    async def access_status(
        interaction: discord.Interaction,
        user_id: str
    ):

        if not await safe_defer(interaction):
            return

        if not owner_check(interaction, owner_id):

            await safe_followup(
                interaction,
                "⛔ **Owner only.**"
            )
            return

        parsed_id = parse_user_id(user_id)

        if parsed_id is None:

            await safe_followup(
                interaction,
                "❌ Invalid Discord User ID."
            )
            return

        sub = await bot.db.subscription(parsed_id)

        if not sub:

            await safe_followup(
                interaction,
                "📋 No subscription found."
            )
            return

        active = subscription_is_valid(sub)

        embed = discord.Embed(
            title="🔐 Customer Subscription",
            color=(
                0x2ECC71
                if active
                else 0xE74C3C
            )
        )

        embed.add_field(
            name="👤 User ID",
            value=f"`{parsed_id}`",
            inline=False
        )

        embed.add_field(
            name="📦 Plan",
            value=f"**{sub['plan']}**",
            inline=True
        )

        embed.add_field(
            name="📊 Status",
            value=(
                "🟢 ACTIVE"
                if active
                else "🔴 EXPIRED"
            ),
            inline=True
        )

        embed.add_field(
            name="⏱ Expires",
            value=f"`{sub['expires_at']}`",
            inline=False
        )

        await safe_followup(
            interaction,
            embed=embed
        )

    # =====================================================
    # OWNER: HELP
    # =====================================================

    @bot.tree.command(
        name="owner_help",
        description="OWNER ONLY: show owner commands.",
        guild=owner_guild
    )
    async def owner_help(
        interaction: discord.Interaction
    ):

        if not await safe_defer(interaction):
            return

        if not owner_check(interaction, owner_id):

            await safe_followup(
                interaction,
                "⛔ **Owner only.**"
            )
            return

        embed = discord.Embed(
            title="👤 InstaMonitor Owner Panel",
            color=0x5865F2
        )

        embed.description = (
            "**Customer Management**\n\n"
            "👤 `/grant_access`\n"
            "Give a customer a subscription.\n\n"
            "💳 `/extend_access`\n"
            "Add days to a subscription.\n\n"
            "🔐 `/access_status`\n"
            "Check customer access.\n\n"
            "👤 `/owner_help`\n"
            "Show this panel."
        )

        await safe_followup(
            interaction,
            embed=embed
        )
    # =========================================================
    # CUSTOMER: SUMMARY
    # =========================================================
    @bot.tree.command(
        name="summary",
        description="View your monitoring summary and statistics."
    )
    async def summary(interaction: discord.Interaction):
        if interaction.guild is None:
            await interaction.response.send_message(
                "❌ This command must be used inside a server.",
                ephemeral=True
            )
            return

        try:
            owner_id = interaction.user.id

            cur = await bot.db.conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN COALESCE(monitoring_active, 1)=1 THEN 1 ELSE 0 END) AS monitoring,
                    SUM(CASE WHEN LOWER(COALESCE(status, '')) IN ('active','available') THEN 1 ELSE 0 END) AS active,
                    SUM(CASE WHEN LOWER(COALESCE(status, '')) IN ('unavailable','banned','disabled') THEN 1 ELSE 0 END) AS banned,
                    COALESCE(SUM(price_usd), 0) AS total_value
                FROM accounts
                WHERE owner_id=?
                """,
                (owner_id,)
            )
            row = await cur.fetchone()

            total = int(row[0] or 0)
            monitoring = int(row[1] or 0)
            active = int(row[2] or 0)
            banned = int(row[3] or 0)
            total_value = float(row[4] or 0)

            embed = discord.Embed(
                title="📊 Monitoring Summary",
                description="Your current account monitoring statistics.",
                color=discord.Color.blurple()
            )
            embed.add_field(name="👥 Total Accounts", value=str(total), inline=True)
            embed.add_field(name="📡 Monitoring", value=str(monitoring), inline=True)
            embed.add_field(name="🟢 Active", value=str(active), inline=True)
            embed.add_field(name="🔴 Banned", value=str(banned), inline=True)
            embed.add_field(
                name="💵 Total Service Value",
                value=f"${total_value:.2f}",
                inline=True
            )

            await interaction.response.send_message(embed=embed, ephemeral=True)

        except Exception:
            log.exception("Failed generating summary for owner=%s", interaction.user.id)
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "❌ Could not generate the summary right now.",
                    ephemeral=True
                )
            else:
                await interaction.followup.send(
                    "❌ Could not generate the summary right now.",
                    ephemeral=True
                )

