"""Formatting and publishing League and Teamfight Tactics announcements.

Both pollers and ``/match`` share this. The two pollers previously carried
their own copy of the publish step — resolve channel, build embed, build
columns, build chart, send — which is where they drifted apart.
"""

from __future__ import annotations

import logging
import asyncio
import io
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Sequence

import aiohttp
import discord

from . import deliveries
from .announcement_models import (
    LiveGameAnnouncement,
    MatchAnnouncement,
    TrackedPlayer,
    live_game_announcement_payload,
    match_announcement_payload,
)
from .charts import DAMAGE_CHART_FILENAME
from .channel_preferences import disabled_guilds, channel_is_disabled
from .config import get_settings
from .store import (
    load_accounts,
    load_tft_accounts,
    load_guild_channels,
    pop_live_game_messages,
    pop_live_game_snapshots,
    remember_embed_button_state,
    remember_live_game_message,
    remember_live_game_snapshot,
)
from .announce_formatting import (
    _live_game_key,
    format_live_game,
    format_match,
    live_game_key_from_match_id,
)
from .announce_embeds import (
    _CHART_CACHE,
    _build_match_chart,
    _fetch_match_timeline,
    build_announcement_embed,
    build_live_game_embed,
    build_rating_embed,
    gold_embed,
)
from .announce_views import (
    GoldView,
    LiveGameAnnouncementView,
    MatchAnnouncementView,
    _ChartSelect,
    _InventoryChartSelect,
    _LiveDisplaySelect,
    _MatchDisplaySelect,
    _MatchInventoryView,
    _MatchRatingView,
    _RatingChartSelect,
    _TftMatchDisplaySelect,
    register_persistent_embed_views,
)

LOGGER = logging.getLogger(__name__)

_UNSET = object()


async def delete_live_game_messages(bot: Any, game_keys: Sequence[str]) -> None:
    """Delete every automatic live-game announcement posted for ``game_keys``.

    Called by the match poller once a lobby's game is over (announced, or seen
    to have ended), so the "in a live game" post doesn't linger. Missing
    messages, channels, or permissions are swallowed — the record is dropped
    either way.
    """
    pairs, _snapshots = await asyncio.gather(
        asyncio.to_thread(pop_live_game_messages, game_keys),
        asyncio.to_thread(pop_live_game_snapshots, game_keys),
    )
    if not pairs:
        return
    LOGGER.info("Deleting %d finished live-game announcement(s)", len(pairs))
    for channel_id, message_id in pairs:
        try:
            channel = bot.get_channel(channel_id) or await bot.fetch_channel(
                channel_id
            )
            if channel is None:
                continue
            message = await channel.fetch_message(message_id)
            await message.delete()
            LOGGER.debug(
                "Deleted live-game announcement channel=%s message=%s",
                channel_id,
                message_id,
            )
        except (discord.DiscordException, AttributeError) as error:
            LOGGER.debug(
                "Could not delete live-game announcement channel=%s message=%s: %s",
                channel_id,
                message_id,
                error,
            )


async def remember_match_view_state(
    message: Any, channel_id: int, announcement: MatchAnnouncement
) -> None:
    """Persist a completed-match embed's button state so it survives a bot restart.

    Every poster of a MatchAnnouncementView must call this — the poller does,
    but a caller that skips it (as the /match command previously did) leaves
    that message's buttons dead after the next restart, since there's nothing
    for register_persistent_embed_views to restore from.
    """
    message_id = getattr(message, "id", None)
    if isinstance(message_id, int) and isinstance(channel_id, int):
        await asyncio.to_thread(
            remember_embed_button_state,
            message_id,
            channel_id,
            "match",
            match_announcement_payload(announcement),
        )


async def remember_live_game_view_state(
    message: Any, channel_id: int, announcement: LiveGameAnnouncement
) -> None:
    """Persist a live-game embed's button state so it survives a bot restart.

    Every poster of a LiveGameAnnouncementView must call this — the poller does,
    and /live-game must too, since otherwise that message's buttons are dead
    after the next restart with nothing for register_persistent_embed_views to
    restore from.
    """
    message_id = getattr(message, "id", None)
    if isinstance(message_id, int) and isinstance(channel_id, int):
        await asyncio.to_thread(
            remember_embed_button_state,
            message_id,
            channel_id,
            "live_game",
            live_game_announcement_payload(announcement),
        )


async def resolve_announcement_channel(bot: Any) -> Any | None:
    """Resolve the default transport channel; publishing applies per-server opt-outs."""
    channel_id = get_settings().announcement_channel_id
    channel = bot.get_channel(channel_id)
    if channel is not None:
        return channel
    LOGGER.debug("Announcement channel %s not cached; fetching", channel_id)
    try:
        return await bot.fetch_channel(channel_id)
    except discord.DiscordException:
        LOGGER.exception("Could not access announcement channel %s", channel_id)
        return None


async def resolve_announcement_channels(
    bot: Any,
    highlight_puuids: set[str] | None = None,
    *,
    configured: dict[str, int] | None = None,
    accounts: dict[str, Any] | None = None,
    member_cache: dict[tuple[int, int], bool] | None = None,
    channel_cache: dict[int, Any | None] | None = None,
    global_channel: Any = _UNSET,
) -> list[Any]:
    """Resolve enabled membership routes and honor server opt-outs on the default channel."""
    disabled = await asyncio.to_thread(disabled_guilds, "matches")
    configured_routes = (
        configured
        if configured is not None
        else await asyncio.to_thread(load_guild_channels)
    )
    if accounts is not None:
        resolved_accounts = accounts
    else:
        league_accounts, tft_accounts = await asyncio.gather(
            asyncio.to_thread(load_accounts),
            asyncio.to_thread(load_tft_accounts),
        )
        resolved_accounts = {
            **{f"lol:{key}": value for key, value in league_accounts.items()},
            **{f"tft:{key}": value for key, value in tft_accounts.items()},
        }
    if member_cache is None:
        member_cache = {}
    if channel_cache is None:
        channel_cache = {}
    if global_channel is _UNSET:
        global_channel = await resolve_announcement_channel(bot)
    if global_channel is not None and channel_is_disabled(global_channel, disabled):
        global_channel = None

    discord_ids = {
        int(account.owner or account.discord_id)
        for account in resolved_accounts.values()
        if not highlight_puuids or account.puuid in highlight_puuids
    }
    channels = [global_channel] if global_channel is not None else []
    channel_ids = (
        {getattr(global_channel, "id", None)} if global_channel is not None else set()
    )
    for guild_id, channel_id in configured_routes.items():
        if str(guild_id) in disabled:
            continue
        guild = bot.get_guild(int(guild_id))
        if guild is None:
            continue
        has_member = False
        for discord_id in discord_ids:
            cache_key = (int(guild_id), discord_id)
            if cache_key in member_cache:
                has_member = member_cache[cache_key]
                if has_member:
                    break
                continue
            if guild.get_member(discord_id) is not None:
                member_cache[cache_key] = True
                has_member = True
                break
            try:
                await guild.fetch_member(discord_id)
                member_cache[cache_key] = True
                has_member = True
                break
            except discord.NotFound:
                member_cache[cache_key] = False
                continue
            except discord.DiscordException as error:
                LOGGER.warning(
                    "Could not verify member %s in guild %s; routing anyway: %s",
                    discord_id,
                    guild_id,
                    error,
                )
                member_cache[cache_key] = True
                has_member = True
                break
        if not has_member:
            continue
        if channel_id in channel_ids:
            continue
        if channel_id in channel_cache:
            channel = channel_cache[channel_id]
        else:
            channel = bot.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await bot.fetch_channel(channel_id)
                except discord.DiscordException:
                    LOGGER.exception(
                        "Could not access announcement channel %s", channel_id
                    )
                    channel = None
            channel_cache[channel_id] = channel
        if channel is None:
            continue
        channels.append(channel)
        channel_ids.add(channel_id)
    LOGGER.debug("Resolved %d announcement channel(s)", len(channels))
    return channels


class _Routes:
    """Destination channels for one batch, with member and channel lookups shared."""

    def __init__(self, bot: Any, configured: dict, accounts: dict, global_channel: Any) -> None:
        """Hold one batch's saved routes, accounts, and lookup caches."""
        self.accounts = accounts
        self._bot = bot
        self._configured = configured
        self._global_channel = global_channel
        self._member_cache: dict[tuple[int, int], bool] = {}
        self._channel_cache: dict[int, Any | None] = {}

    @classmethod
    async def load(cls, bot: Any, global_channel: Any) -> _Routes:
        """Read saved routes and accounts once for the whole batch."""
        configured, league_accounts, tft_accounts = await asyncio.gather(
            asyncio.to_thread(load_guild_channels),
            asyncio.to_thread(load_accounts),
            asyncio.to_thread(load_tft_accounts),
        )
        accounts = {
            **{f"lol:{key}": value for key, value in league_accounts.items()},
            **{f"tft:{key}": value for key, value in tft_accounts.items()},
        }
        if global_channel is _UNSET:
            global_channel = await resolve_announcement_channel(bot)
        return cls(bot, configured, accounts, global_channel)

    async def channels(self, highlight_puuids: set[str]) -> list[Any]:
        """Resolve the enabled channels for these players."""
        return await resolve_announcement_channels(
            self._bot,
            highlight_puuids,
            configured=self._configured,
            accounts=self.accounts,
            member_cache=self._member_cache,
            channel_cache=self._channel_cache,
            global_channel=self._global_channel,
        )


# The request may have reached Discord even though no answer came back.
_UNCERTAIN_SEND_ERRORS = (discord.DiscordServerError, aiohttp.ClientError, OSError, asyncio.TimeoutError)

_REPEAT_SEND_SECONDS = 3


async def _send_match(channel: Any, key: str, build_options: Any) -> Any | None:
    """Send one post, repeating an uncertain send once with the same nonce."""
    for repeated in (False, True):
        if repeated:
            await asyncio.sleep(_REPEAT_SEND_SECONDS)
        attempt = await asyncio.to_thread(deliveries.start, key, channel.id)
        if attempt is None:
            return None
        try:
            return await channel.send(
                **build_options(), nonce=deliveries.nonce(key, channel.id), enforce_nonce=True
            )
        except Exception as error:
            LOGGER.exception("Could not post a match announcement to %s", channel.id)
            # Discord refused the post, so it was not created.
            refused = isinstance(error, discord.HTTPException) and 400 <= error.status < 500
            if refused and error.status != 429:
                await asyncio.to_thread(deliveries.close, key, channel.id, "failed")
                return None
            # No connection was made, or the request itself could not be built.
            unsent = refused or isinstance(error, aiohttp.ClientConnectorError) or not isinstance(
                error, _UNCERTAIN_SEND_ERRORS
            )
            # After an uncertain first try, only its nonce makes another send safe.
            if unsent and attempt == "first":
                await asyncio.to_thread(deliveries.retry, key, channel.id, attempted=True)
                return None
    return None


async def _follow_up_match(
    key: str, channel_id: int, message: Any, announcement: MatchAnnouncement,
    names: dict[str, str], posted: datetime | None = None,
) -> None:
    """Save the recap entry and controls; a failure here never posts again."""
    from .daily_summary import record_announcement

    saved = True
    try:
        await asyncio.to_thread(record_announcement, channel_id, announcement, now=posted, names=names)
    except Exception:
        LOGGER.exception("Could not add match %s to the recap for %s", key, channel_id)
        saved = False
    try:
        await remember_match_view_state(message, channel_id, announcement)
    except Exception:
        LOGGER.exception("Could not save the controls for %s in %s", key, channel_id)
        saved = False
    if saved:
        await asyncio.to_thread(deliveries.close, key, channel_id, "done")
    else:
        await asyncio.to_thread(deliveries.retry, key, channel_id)


async def _deliver_match(announcement: MatchAnnouncement, routes: _Routes) -> None:
    """Finish whatever is still outstanding for one post."""
    key = deliveries.announcement_key(announcement)
    progress = await asyncio.to_thread(deliveries.open_post, key)
    if progress is None:
        return
    names = {account.puuid: account.riot_id for account in routes.accounts.values()}
    for item in progress.values():
        if item.status == "sent" and item.due:
            await _follow_up_match(
                key, item.channel_id, SimpleNamespace(id=item.message_id), announcement, names,
                datetime.fromtimestamp(item.sent_ms / 1000, timezone.utc),
            )
    waiting = {
        item.channel_id for item in progress.values()
        if item.status in ("pending", "sending") and item.due
    }
    if waiting or not progress:
        channels = await routes.channels(announcement.highlight_puuids)
        if not progress:
            if not channels:
                LOGGER.warning("Match announcement resolved to zero channels")
                await asyncio.to_thread(deliveries.finish, key)
                return
            waiting = {channel.id for channel in channels}
            await asyncio.to_thread(deliveries.choose_channels, key, waiting)
        ready = [channel for channel in channels if channel.id in waiting]
        for channel_id in waiting - {channel.id for channel in ready}:
            if progress[channel_id].status == "pending":
                await asyncio.to_thread(deliveries.retry, key, channel_id)
        if ready:
            await _render_and_send_match(key, ready, announcement, names, progress)
    await asyncio.to_thread(deliveries.finish_if_complete, key)


async def _render_and_send_match(
    key: str, channels: Sequence[Any], announcement: MatchAnnouncement,
    names: dict[str, str], progress: dict[int, deliveries.Delivery],
) -> None:
    """Build the shared embed once, then send it to each waiting channel."""
    try:
        embed, chart = await build_announcement_embed(announcement)
        chart_bytes: bytes | None = None
        chart_filename = DAMAGE_CHART_FILENAME
        if chart is not None:
            chart.fp.seek(0)
            chart_bytes = chart.fp.read()
            chart_filename = chart.filename
            chart.close()
    except Exception:
        LOGGER.exception("Could not render a match announcement")
        for channel in channels:
            if channel.id not in progress or progress[channel.id].status == "pending":
                await asyncio.to_thread(deliveries.retry, key, channel.id)
        return

    def build_options() -> dict[str, Any]:
        """Create fresh send options, since an attachment can be sent only once."""
        options: dict[str, Any] = {
            "embed": embed,
            "file": discord.File(io.BytesIO(chart_bytes), filename=chart_filename)
            if chart_bytes is not None else None,
            "view": MatchAnnouncementView(announcement),
        }
        if (
            announcement.game_type == "lol"
            and announcement.match.get("info", {}).get("queueId") in {450, 2400}
        ):
            options["delete_after"] = 3600
        return options

    for channel in channels:
        try:
            message = await _send_match(channel, key, build_options)
            if message is None:
                continue
            await asyncio.to_thread(deliveries.sent, key, channel.id, message.id)
            await _follow_up_match(key, channel.id, message, announcement, names)
            LOGGER.debug("Posted match announcement to channel=%s message=%s", channel.id, message.id)
        except Exception:
            LOGGER.exception("Could not track a match announcement to %s", channel.id)


async def publish(
    bot: Any,
    announcements: Sequence[MatchAnnouncement],
    *,
    global_channel: Any = _UNSET,
) -> None:
    """Post each announcement to its channels and track every delivery.

    Automatic ARAM results expire one hour after posting. One failure is logged
    and skipped rather than dropping the rest of the batch. Clear failures are
    tried again on later polls; a post Discord may already have is not.
    """
    if not announcements:
        return

    LOGGER.info("Publishing %d match announcement(s)", len(announcements))
    await asyncio.to_thread(deliveries.queue, announcements)
    routes = await _Routes.load(bot, global_channel)
    for announcement in announcements:
        try:
            await _deliver_match(announcement, routes)
        except Exception:
            LOGGER.exception("Could not deliver a match announcement")


async def publish_live_games(
    bot: Any,
    announcements: Sequence[LiveGameAnnouncement],
    *,
    global_channel: Any = _UNSET,
) -> None:
    """Post newly detected live lobbies to the normal announcement channel."""
    if not announcements:
        return
    LOGGER.info("Publishing %d live-game announcement(s)", len(announcements))
    routes = await _Routes.load(bot, global_channel)
    for announcement in announcements:
        channels = await routes.channels(announcement.highlight_puuids)
        if not channels:
            LOGGER.warning("Live-game announcement resolved to zero channels")
            continue
        try:
            embed = await build_live_game_embed(announcement)
        except Exception:
            LOGGER.exception("Could not render a live-game announcement")
            continue
        for channel in channels:
            try:
                message = await channel.send(
                    embed=embed,
                    view=LiveGameAnnouncementView(announcement),
                )
                await remember_live_game_view_state(message, channel.id, announcement)
                game_key = _live_game_key(announcement.game)
                if game_key is not None:
                    await asyncio.gather(
                        asyncio.to_thread(
                            remember_live_game_message,
                            game_key,
                            channel.id,
                            message.id,
                        ),
                        asyncio.to_thread(
                            remember_live_game_snapshot,
                            game_key,
                            live_game_announcement_payload(announcement),
                        ),
                    )
                LOGGER.debug("Posted live-game announcement to channel=%s message=%s", channel.id, message.id)
            except Exception:
                LOGGER.exception(
                    "Could not post a live-game announcement to %s", channel.id
                )


# Moved definitions stay importable from here.
__all__ = [
    "GoldView",
    "TrackedPlayer",
    "_CHART_CACHE",
    "_ChartSelect",
    "_InventoryChartSelect",
    "_LiveDisplaySelect",
    "_MatchDisplaySelect",
    "_MatchInventoryView",
    "_MatchRatingView",
    "_RatingChartSelect",
    "_TftMatchDisplaySelect",
    "_build_match_chart",
    "_fetch_match_timeline",
    "build_rating_embed",
    "delete_live_game_messages",
    "format_live_game",
    "format_match",
    "gold_embed",
    "live_game_key_from_match_id",
    "publish",
    "publish_live_games",
    "register_persistent_embed_views",
    "remember_live_game_view_state",
    "remember_match_view_state",
    "resolve_announcement_channel",
    "resolve_announcement_channels",
]
