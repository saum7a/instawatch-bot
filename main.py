import asyncio
import logging
import os

from aiohttp import web

from dotenv import load_dotenv

import discord
from discord.ext import commands

from database.db import Database
from monitoring.engine import MonitoringEngine
from bot.commands import register_commands


# =========================================================
# LOAD ENVIRONMENT
# =========================================================

load_dotenv()


# =========================================================
# LOGGING
# =========================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)

log = logging.getLogger("instawatch")


# =========================================================
# ENVIRONMENT
# =========================================================

TOKEN = os.getenv("DISCORD_TOKEN")

ADMIN_USER_ID = int(
    os.getenv("ADMIN_USER_ID", "0")
)

OWNER_GUILD_ID = int(
    os.getenv("OWNER_GUILD_ID", "0")
)

CHECK_INTERVAL = int(
    os.getenv(
        "CHECK_INTERVAL_SECONDS",
        "15",
    )
)

DATABASE_PATH = os.getenv(
    "DATABASE_PATH",
    "instawatch.db",
)

SCREENSHOT_ENABLED = (
    os.getenv(
        "SCREENSHOT_ENABLED",
        "true",
    ).lower()
    == "true"
)

INSTAGRAM_TIMEOUT = int(
    os.getenv(
        "INSTAGRAM_TIMEOUT_SECONDS",
        "30",
    )
)


# =========================================================
# VALIDATION
# =========================================================

if not TOKEN:
    raise RuntimeError(
        "DISCORD_TOKEN is missing in .env"
    )

if ADMIN_USER_ID == 0:
    raise RuntimeError(
        "ADMIN_USER_ID is missing or invalid in .env"
    )

if OWNER_GUILD_ID == 0:
    raise RuntimeError(
        "OWNER_GUILD_ID is missing or invalid in .env"
    )


# =========================================================
# BOT
# =========================================================

class InstaWatchBot(commands.Bot):

    def __init__(self):

        # Slash commands do not require the privileged Message Content
        # intent, but the bot DOES need the (non-privileged) `guilds`
        # intent switched on. Without it, Discord never sends the bot
        # gateway events for channels, roles, and permission overwrites,
        # so the bot's internal cache of "what can I access" stays
        # empty/stale. That causes exactly the bug we hit: local
        # permission pre-checks (channel.permissions_for(me)) silently
        # report "looks fine" while the real Discord API still rejects
        # the actual message send with 403 Missing Access (50001) —
        # because the bot's cache never reflected the channel's real,
        # current permission overwrites in the first place.
        intents = discord.Intents.none()
        intents.guilds = True

        super().__init__(
            command_prefix="!",
            intents=intents,
        )

        # -------------------------------------------------
        # DATABASE
        # -------------------------------------------------

        self.db = Database(
            DATABASE_PATH
        )

        # -------------------------------------------------
        # MONITORING ENGINE
        # -------------------------------------------------

        self.monitor = MonitoringEngine(
            db=self.db,
            bot=self,
            interval_seconds=CHECK_INTERVAL,
            screenshot_enabled=SCREENSHOT_ENABLED,
            timeout_seconds=INSTAGRAM_TIMEOUT,
        )

    # =====================================================
    # SETUP
    # =====================================================

    async def setup_hook(self):

        log.info(
            "Connecting to database..."
        )

        await self.db.connect()

        await self.db.initialize()

        log.info(
            "Database initialized."
        )

        # -------------------------------------------------
        # REGISTER COMMANDS
        # -------------------------------------------------

        register_commands(
            self,
            ADMIN_USER_ID,
            OWNER_GUILD_ID,
        )

        # -------------------------------------------------
        # START MONITORING
        # -------------------------------------------------

        log.info(
            "Starting monitoring engine..."
        )

        await self.monitor.start()

        # -------------------------------------------------
        # GLOBAL COMMAND SYNC
        # -------------------------------------------------

        log.info(
            "Syncing global customer slash commands..."
        )

        try:

            synced = await self.tree.sync()

            log.info(
                "Global slash commands synchronized: %s",
                len(synced),
            )

        except Exception:

            log.exception(
                "Global slash-command synchronization failed."
            )

    # =====================================================
    # CLOSE
    # =====================================================

    async def close(self):

        log.info(
            "Shutting down InstaMonitor..."
        )

        try:

            await self.monitor.stop()

        except Exception:

            log.exception(
                "Error stopping monitoring engine"
            )

        try:

            await self.db.close()

        except Exception:

            log.exception(
                "Error closing database"
            )

        await super().close()

        log.info(
            "InstaMonitor stopped."
        )


# =========================================================
# RENDER HEALTH SERVER
# =========================================================

async def health_root(request):
    return web.Response(text="InstaWatch is online")


async def health_check(request):
    engine_running = bool(bot.monitor.running)
    discord_ready = bool(bot.is_ready())
    status = "ready" if (engine_running and discord_ready) else "starting"
    return web.json_response({
        "status": status,
        "discord_ready": discord_ready,
        "monitor_running": engine_running,
        "guilds": len(bot.guilds),
    })


async def start_health_server():
    port = int(os.getenv("PORT", "10000"))
    app = web.Application()
    app.router.add_get("/", health_root)
    app.router.add_get("/health", health_check)
    app.router.add_get("/ready", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    log.info("Render health server listening on 0.0.0.0:%s", port)
    return runner


# =========================================================
# CREATE BOT
# =========================================================

bot = InstaWatchBot()


# =========================================================
# COMMAND SYNCHRONIZATION
# =========================================================

_commands_synced_guilds = set()


async def remove_stale_notification_command(
    guild: discord.Guild,
):
    """
    Remove old guild-level /set_notifications commands.

    This is specifically to repair the previous command schema
    where Discord was treating the 'channel' option as STRING
    instead of CHANNEL/TextChannel.
    """

    try:

        remote_commands = await bot.tree.fetch_commands(
            guild=guild
        )

    except Exception:

        log.exception(
            "Could not fetch commands from %s (%s).",
            guild.name,
            guild.id,
        )

        return

    for command in remote_commands:

        if command.name != "set_notifications":
            continue

        try:

            log.warning(
                "Removing old guild /set_notifications "
                "command from %s (%s). Command ID=%s",
                guild.name,
                guild.id,
                command.id,
            )

            await command.delete()

            log.info(
                "Old guild /set_notifications command "
                "removed from %s.",
                guild.name,
            )

        except discord.NotFound:

            log.info(
                "Old /set_notifications command was already removed."
            )

        except discord.Forbidden:

            log.error(
                "Discord refused deletion of old "
                "/set_notifications command in %s.",
                guild.name,
            )

        except discord.HTTPException:

            log.exception(
                "Discord API error deleting old "
                "/set_notifications command."
            )

        except Exception:

            log.exception(
                "Unexpected error deleting old "
                "/set_notifications command."
            )


async def sync_customer_commands_to_guild(
    guild: discord.Guild,
):
    """
    Synchronize the current global customer commands into a guild.

    This also removes the old broken /set_notifications guild
    command before syncing the current definition.
    """

    try:

        # -------------------------------------------------
        # REMOVE STALE COMMAND
        # -------------------------------------------------

        await remove_stale_notification_command(
            guild
        )

        # -------------------------------------------------
        # COPY CURRENT GLOBAL COMMANDS
        # -------------------------------------------------

        bot.tree.copy_global_to(
            guild=guild
        )

        # -------------------------------------------------
        # SYNC CURRENT GUILD TREE
        # -------------------------------------------------

        synced = await bot.tree.sync(
            guild=guild
        )

        _commands_synced_guilds.add(
            guild.id
        )

        log.info(
            "Customer commands synced to %s (%s): %s commands.",
            guild.name,
            guild.id,
            len(synced),
        )

        # -------------------------------------------------
        # VERIFY THE COMMAND SCHEMA
        # -------------------------------------------------

        try:

            remote_commands = (
                await bot.tree.fetch_commands(
                    guild=guild
                )
            )

            for command in remote_commands:

                if command.name != "set_notifications":
                    continue

                log.info(
                    "Verified /set_notifications "
                    "command ID=%s",
                    command.id,
                )

                for option in command.options:

                    log.info(
                        "/set_notifications option: "
                        "name=%s type=%s",
                        option.name,
                        option.type,
                    )

        except Exception:

            log.exception(
                "Could not verify guild command schema."
            )

        return True

    except discord.HTTPException:

        log.exception(
            "Failed to sync customer commands to "
            "%s (%s).",
            guild.name,
            guild.id,
        )

        return False

    except Exception:

        log.exception(
            "Unexpected command synchronization error "
            "for %s (%s).",
            guild.name,
            guild.id,
        )

        return False


# =========================================================
# GUILD JOIN
# =========================================================

@bot.event
async def on_guild_join(
    guild: discord.Guild
):

    log.info(
        "Joined new guild: %s (%s)",
        guild.name,
        guild.id,
    )

    await sync_customer_commands_to_guild(
        guild
    )


# =========================================================
# READY
# =========================================================

@bot.event
async def on_ready():

    log.info(
        "Logged in as %s (%s)",
        bot.user,
        bot.user.id,
    )

    # -----------------------------------------------------
    # SYNC EVERY GUILD
    # -----------------------------------------------------

    for guild in list(bot.guilds):

        if guild.id in _commands_synced_guilds:
            continue

        await sync_customer_commands_to_guild(
            guild
        )

    log.info(
        "InstaMonitor is ONLINE."
    )


async def run_bot():
    health_runner = await start_health_server()

    try:
        delay = 5
        while True:
            try:
                log.info("Starting Discord gateway connection...")
                await bot.start(TOKEN, reconnect=True)
                log.warning("Discord gateway connection ended; reconnecting...")
                delay = 5
            except asyncio.CancelledError:
                raise
            except KeyboardInterrupt:
                raise
            except Exception:
                log.exception("Discord gateway connection failed; retrying in %ss.", delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
    finally:
        try:
            await bot.close()
        finally:
            await health_runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(run_bot())
    except KeyboardInterrupt:
        log.info("Bot stopped by user.")
    except Exception:
        log.exception("Fatal bot error")
