"""Bot entry point: builds the Discord client and runs the background pollers."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import discord
from discord.ext import commands, tasks

from bot_app import ddragon
from bot_app.commands import register_all
from bot_app.commands.account_switch import register_account_switch
from bot_app.commands.help_menu import register_help_view
from bot_app.commands.shared import (
    log_command,
    log_command_completion,
    log_command_error,
)
from bot_app.config import Settings, get_settings
from bot_app.http_debug import install_rate_limit_debug_logging
from bot_app.logging_config import configure_logging
from bot_app.match_cache import get_match_cache
from bot_app.owner_notifications import OwnerErrorNotifier
from bot_app.queues import validate_current_queue_ids
from bot_app.daily_summary import poll_daily_summary
from bot_app.worlds import poll_worlds
from bot_app.worlds_schedule import poll_worlds_schedule
from bot_app.worlds_schedule_posts import poll_worlds_schedule_posts
from bot_app.worlds_polling import schedule_aware
from bot_app.worlds_routing import remove_worlds_channel
from bot_app.request_priority import background_requests
from bot_app.runtime import configure_bot
from bot_app.singleton import acquire_singleton_lock
from bot_app.store import StateFileError, migrate_accounts
from bot_app.render import make_embed
from bot_app.riot import RiotUnavailableError
from bot_app.guild_routing import unset_guild_channel
from bot_app.channel_preferences import clear_server_preferences
from bot_app.announce import register_persistent_embed_views
from bot_app.command_views import register_persistent_command_views
from bot_app.post_records import answer_expired_click, clear_expired_posts
from bot_app.worlds_stats_views import register_worlds_stats_views
from bot_app.tracker import (
    poll_and_announce,
    poll_live_games_and_announce,
    update_all_rank_snapshots,
    update_all_tft_rank_snapshots,
)

LOGGER = logging.getLogger(__name__)


Poller = Callable[[discord.Bot], Awaitable[None]]

def mention_reply_content(latency_seconds: float) -> str:
    """Return the concise response sent when the bot is mentioned."""
    latency_ms = max(round(latency_seconds * 1000), 0)
    return f"🏓 Pong! **{latency_ms} ms**\nDo `/help` for the list of commands."


async def handle_application_command_error(ctx, error: Exception) -> bool:
    """Render expected permission and Riot lookup failures; return whether it was handled."""
    original = getattr(error, "original", error)
    if isinstance(original, RiotUnavailableError):
        LOGGER.info("Lookup stopped: Riot is unavailable (HTTP %s)", original.status_code)
        await ctx.respond(embed=make_embed(str(original)))
        return True
    if isinstance(error, commands.MissingPermissions):
        text = "You need the Manage Server permission to use this command."
    elif isinstance(error, commands.NotOwner):
        text = "Only the bot owner can use this command."
    else:
        return False
    await ctx.respond(embed=make_embed(text), ephemeral=True)
    return True


@dataclass
class ConnectState:
    """Once-per-process flags for :func:`sync_and_restore_views`."""

    commands_synced: bool = False
    persistent_views_restored: bool = False


async def sync_and_restore_views(
    bot: discord.Bot,
    settings: Settings,
    state: ConnectState,
    notifier: OwnerErrorNotifier | None = None,
) -> None:
    """Sync slash commands until successful and restore views once per process.

    These two are independent: a failed command sync (a bad option
    definition, a Discord API hiccup) must not stop button state from being
    restored, since that would leave every existing embed's buttons dead
    until the next successful sync.
    """
    if bot.auto_sync_commands and not state.commands_synced:
        if settings.sync_commands_enabled:
            try:
                await bot.sync_commands()
                state.commands_synced = True
                LOGGER.info(
                    "Synchronized application commands", extra={"category": "STARTUP"}
                )
            except Exception as error:
                LOGGER.exception(
                    "Could not synchronize application commands",
                    extra={"category": "STARTUP"},
                )
                if notifier is not None:
                    await notifier.notify("command synchronization", error)
        else:
            state.commands_synced = True
            LOGGER.warning(
                "Skipping command sync (sync_commands_enabled is false)",
                extra={"category": "STARTUP"},
            )
    if state.persistent_views_restored:
        return
    try:
        restored = (register_persistent_embed_views(bot) + register_persistent_command_views(bot)
                    + register_account_switch(bot) + register_help_view(bot)
                    + register_worlds_stats_views(bot))
    except Exception as error:
        LOGGER.exception(
            "Could not restore persistent embed views",
            extra={"category": "STARTUP"},
        )
        if notifier is not None:
            await notifier.notify("persistent view restoration", error)
        return
    LOGGER.info(
        "Registered %d persistent embed views",
        restored,
        extra={"category": "STARTUP"},
    )
    state.persistent_views_restored = True


def build_bot(settings: Settings) -> discord.Bot:
    """Build bot."""
    intents = discord.Intents.default()
    bot = discord.Bot(intents=intents, owner_id=settings.discord_owner_id)
    configure_bot(bot)
    register_all(bot)
    bot.add_listener(answer_expired_click, "on_interaction")

    @bot.before_invoke
    async def log_every_command(ctx) -> None:
        """Log every parsed slash command through the shared diagnostics path."""
        log_command(ctx)

    @bot.after_invoke
    async def log_every_command_completion(ctx) -> None:
        """Log completion timing after each parsed slash command invocation."""
        log_command_completion(ctx)

    return bot


def make_poller(
    bot: discord.Bot,
    poll: Poller,
    *,
    interval_seconds: int,
    initial_delay_seconds: float = 0,
    notifier: OwnerErrorNotifier | None = None,
) -> tasks.Loop[None]:
    """A started-on-ready task loop for one poller, at background priority."""

    @tasks.loop(seconds=interval_seconds)
    async def loop() -> None:
        """Run the recurring background operation."""
        try:
            with background_requests():
                await poll(bot)
        except Exception as error:
            LOGGER.exception("%s failed", poll.__name__)
            if notifier is not None:
                await notifier.notify(f"background poller {poll.__name__}", error)

    @loop.before_loop
    async def wait_until_ready() -> None:
        """Wait until the bot is ready before polling."""
        await bot.wait_until_ready()
        if initial_delay_seconds:
            await asyncio.sleep(initial_delay_seconds)

    return loop


def main() -> None:
    """Start the bot with Worlds announcement pollers disabled."""
    settings = get_settings()
    configure_logging(settings.log_level)
    # These libraries log their own request/event traffic at DEBUG (every HTTP
    # request line, every raw gateway payload); cap them so LOG_LEVEL=DEBUG
    # still surfaces this bot's own diagnostics without that firehose.
    for noisy_logger in ("urllib3", "discord.gateway"):
        logging.getLogger(noisy_logger).setLevel(logging.INFO)
    install_rate_limit_debug_logging()
    acquire_singleton_lock()
    get_match_cache()  # Refuses to start when the match database files are wrong.
    LOGGER.info(
        "Starting bot | poll interval=%ss | log level=%s | match cache=%s",
        settings.poll_interval_seconds,
        settings.log_level.upper(),
        "enabled" if settings.match_cache_enabled else "disabled",
        extra={"category": "STARTUP"},
    )

    LOGGER.info(
        "Daily recaps scheduled from 04:00 America/Los_Angeles, once nobody is mid-session",
        extra={"category": "STARTUP"},
    )

    stale_queue_ids = validate_current_queue_ids()
    if stale_queue_ids:
        LOGGER.warning(
            "CURRENT_QUEUE_IDS in bot_app/queues.py has ids with no matching"
            " QUEUE_NAMES entry: %s",
            stale_queue_ids,
            extra={"category": "STARTUP"},
        )

    try:
        if migrate_accounts():
            LOGGER.info("Saved owners and mains for League accounts", extra={"category": "STARTUP"})
    except (OSError, StateFileError):
        # Both formats load, so tracking continues with the untouched file.
        LOGGER.exception("Could not update the account list format")

    bot = build_bot(settings)
    notifier = OwnerErrorNotifier(
        bot,
        settings.discord_owner_id,
        secrets=(settings.discord_token, settings.riot_api_key, settings.tft_api_key),
    )
    LOGGER.info("Worlds automatic announcements disabled", extra={"category": "STARTUP"})
    connect_state = ConnectState()
    match_poller = make_poller(
        bot,
        poll_and_announce,
        interval_seconds=settings.poll_interval_seconds,
        notifier=notifier,
    )
    pollers = [
        make_poller(
            bot,
            poll_daily_summary,
            interval_seconds=60,
            notifier=notifier,
        ),
        match_poller,
        make_poller(bot, clear_expired_posts, interval_seconds=3600, notifier=notifier),
        make_poller(
            bot,
            poll_live_games_and_announce,
            interval_seconds=settings.poll_interval_seconds,
            initial_delay_seconds=settings.poll_interval_seconds / 3,
            notifier=notifier,
        ),
        # Worlds announcements disabled; retain poller wiring for re-enabling.
        # make_poller(bot, schedule_aware(poll_worlds), interval_seconds=60, notifier=notifier),
        # make_poller(bot, schedule_aware(poll_worlds_schedule, daily=True), interval_seconds=60, notifier=notifier),
        # make_poller(bot, schedule_aware(poll_worlds_schedule_posts), interval_seconds=60, notifier=notifier),
    ]

    @bot.event
    async def on_connect() -> None:
        """Handle connect."""
        await sync_and_restore_views(bot, settings, connect_state, notifier)

    @bot.event
    async def on_message(message: discord.Message) -> None:
        """Reply with latency and command-directory guidance when mentioned."""
        if message.author.bot:
            return
        if bot.user is not None and bot.user.id in message.raw_mentions:
            await message.channel.send(mention_reply_content(bot.latency))

    @bot.event
    async def on_ready() -> None:
        """Handle ready."""
        LOGGER.info(
            "Logged in as %s (%dms latency)",
            bot.user,
            round(bot.latency * 1000),
            extra={"category": "STARTUP"},
        )

        if not match_poller.is_running():
            await asyncio.to_thread(ddragon.recent_patch_prefixes, 6)
            with background_requests():
                updated, failed = await asyncio.to_thread(update_all_rank_snapshots)
            LOGGER.info(
                "League ranks fetched: %d | failed: %d",
                updated,
                failed,
                extra={"category": "STARTUP"},
            )
            with background_requests():
                tft_seeded, tft_failed = await asyncio.to_thread(
                    update_all_tft_rank_snapshots
                )
            LOGGER.info(
                "TFT rank baselines seeded: %d | failed: %d",
                tft_seeded,
                tft_failed,
                extra={"category": "STARTUP"},
            )

        for poller in pollers:
            if not poller.is_running():
                poller.start()
        LOGGER.info(
            "Background pollers running (%d)",
            len(pollers),
            extra={"category": "STARTUP"},
        )

    @bot.event
    async def on_guild_remove(guild: discord.Guild) -> None:
        """Clear this server's announcement routes and opt-outs."""
        await asyncio.to_thread(unset_guild_channel, guild.id)
        await asyncio.to_thread(remove_worlds_channel, guild.id)
        await asyncio.to_thread(clear_server_preferences, guild.id)

    @bot.event
    async def on_application_command_error(ctx, error: Exception) -> None:
        """Render expected failures and alert the owner about unexpected ones."""
        if await handle_application_command_error(ctx, error):
            return
        log_command_error(ctx, error)
        original = getattr(error, "original", error)
        await notifier.notify("application command", original)

    @bot.event
    async def on_error(event_method: str, *args, **kwargs) -> None:
        """Log and report otherwise-unhandled Discord event exceptions."""
        error = sys.exc_info()[1] or RuntimeError("Unknown Discord event failure")
        LOGGER.exception("Unhandled Discord event error in %s", event_method)
        await notifier.notify(f"Discord event {event_method}", error)

    try:
        bot.run(settings.discord_token)
    finally:
        LOGGER.info("Bot process stopped", extra={"category": "SHUTDOWN"})


if __name__ == "__main__":
    main()
