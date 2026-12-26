"""Background League and Teamfight Tactics polling for tracked accounts."""

from __future__ import annotations

import logging
import asyncio
from datetime import datetime, timezone
from typing import Any, Iterable

from . import catch_up, deliveries
from .announcement_models import MatchAnnouncement
from .announce import (
    delete_live_game_messages,
    live_game_key_from_match_id,
    publish,
    publish_live_games,
    resolve_announcement_channel,
)
from .request_priority import POLL_EXECUTOR, run_background
from .store import load_live_game_messages, load_live_game_state, verify_state_files
from .tracker_ranks import (
    fetch_all_rank_snapshots,
    update_all_rank_snapshots,
    update_all_tft_rank_snapshots,
)
from .tracker_league import (
    MATCH_LOOKBACK,
    _AccountPoll,
    _LOBBIES,
    _fetch_matches,
    _poll_accounts,
    collect_new_live_games,
    collect_new_matches,
    live_lobbies,
    riot_answered,
)
from .tracker_missed import find_missed_games, forget_details
from .tracker_tft import collect_new_tft_live_games, collect_new_tft_matches, unread_missed_tft

LOGGER = logging.getLogger(__name__)

# Between posts of missed games: a slow, even flow that leaves room for everything else.
MISSED_POST_PAUSE_SECONDS = 3

def _verify_polling_state() -> None:
    """Stop a poll before it collects anything if a needed state file is damaged."""
    from . import channel_preferences, daily_summary

    verify_state_files((channel_preferences.STATE_PATH, daily_summary.STATE_PATH))


async def _clear_live_posts(bot: Any, announcements: Iterable[MatchAnnouncement]) -> None:
    """Delete the live-game posts of these finished League matches."""
    keys = {
        live_game_key_from_match_id(announcement.match.get("metadata", {}).get("matchId", ""))
        for announcement in announcements if announcement.game_type == "lol"
    } - {None}
    if keys:
        await delete_live_game_messages(bot, sorted(keys))


async def _publish_slowly(
    bot: Any, announcements: Iterable[MatchAnnouncement], channel: Any
) -> None:
    """Publish through the shared path, one post at a time with a pause after each."""
    for announcement in announcements:
        await _clear_live_posts(bot, [announcement])
        await publish(bot, [announcement], global_channel=channel)
        await asyncio.sleep(MISSED_POST_PAUSE_SECONDS)


async def _post_missed_games(bot: Any, channel: Any) -> int | None:
    """Post the League games played while the bot was off, oldest first.

    Returns how many games or accounts Riot would not return, or ``None`` when this has
    to go on in the next poll: a post is still waiting for Discord, or Riot is not
    answering at all. Each game is saved for posting, marked as handled, and posted
    before the next one is collected, so a restart continues where this one stopped.
    Games that finish meanwhile are found by listing again until nothing is left.
    """
    await _publish_slowly(bot, await asyncio.to_thread(deliveries.unfinished), channel)
    tried: set[str] = set()
    while True:
        if await asyncio.to_thread(deliveries.unfinished):
            LOGGER.info("Missed games: waiting for a post that has not reached Discord yet")
            return None
        missed = await run_background(find_missed_games, executor=POLL_EXECUTOR)
        if not missed.answered:
            return None
        games = [game for game in missed.to_post if game.match_id not in tried]
        if not games:
            return len(missed.failed | {game.match_id for game in missed.to_post})
        for game in games:
            tried.add(game.match_id)
            await _publish_slowly(bot, await run_background(
                collect_new_matches, missed, game.match_id, executor=POLL_EXECUTOR), channel)
            if await asyncio.to_thread(deliveries.unfinished):
                break


async def poll_and_announce(bot: Any) -> None:
    """Publish newly completed League and TFT matches through the shared renderer.

    For each finished League match the live-game announcement posted when the
    players entered that lobby is deleted first, then the completed-match
    announcement is posted in its place. A damaged state file stops the poll
    before any match is marked as handled, so nothing is skipped after repair.
    Posts left unfinished by an earlier poll or restart are continued first.
    A daily recap waits for a completed check, so an answered one is noted last.
    After time off, the games missed since then come first (``catch_up``).
    """
    from .recap_sessions import CHECKS

    begun = datetime.now(timezone.utc)
    LOGGER.info("Checking for completed League and TFT match announcements")
    await asyncio.to_thread(_verify_polling_state)
    channel = await resolve_announcement_channel(bot)
    if channel is None:
        LOGGER.warning(
            "Skipping match collection until the fallback channel is available"
        )
        return
    catching_up = bool(await asyncio.to_thread(catch_up.missed_since_ms))
    failed = 0
    if catching_up:
        failed = await _post_missed_games(bot, channel)
        if failed is None:
            return
    league, tft = await asyncio.gather(
        run_background(collect_new_matches, executor=POLL_EXECUTOR),
        run_background(collect_new_tft_matches, executor=POLL_EXECUTOR),
    )
    # The game behind any completed League match is over, so first delete the
    # live-game announcement that was posted when the players entered it, then
    # post the completed-match announcement in its place.
    collected = [*league, *tft]
    known = {deliveries.announcement_key(announcement) for announcement in collected}
    waiting = [
        announcement
        for announcement in await asyncio.to_thread(deliveries.unfinished)
        if deliveries.announcement_key(announcement) not in known
    ]
    if catching_up:
        await _publish_slowly(bot, [*waiting, *collected], channel)
        if not await asyncio.to_thread(deliveries.unfinished):
            await asyncio.to_thread(catch_up.finish_missed, failed + len(unread_missed_tft()))
            forget_details()
    else:
        await _clear_live_posts(bot, [*waiting, *league])
        await publish(bot, [*waiting, *collected], global_channel=channel)
    if riot_answered("matches"):
        CHECKS.note("matches", begun)


def _stale_live_game_message_keys() -> list[str]:
    """Recorded live-game post keys whose lobby is no longer in the live state."""
    live = set(load_live_game_state().values())
    return [key for key in load_live_game_messages() if key not in live]


async def poll_live_games_and_announce(bot: Any) -> None:
    """Publish first-seen League live lobbies through the shared renderer.

    TFT live lobbies are disabled: Riot's Spectator-TFT-V5 endpoint returns
    HTTP 403 for this key, so ``collect_new_tft_live_games`` never succeeded.
    The collector and its shared renderers are kept so re-enabling it once the
    key is authorized is a one-line change here. The running lobbies are saved
    last, because a daily recap is held while one of its players is mid-session.
    """
    from .daily_summary import note_live_games

    begun = datetime.now(timezone.utc)
    LOGGER.info("Checking for League live-game announcements")
    await asyncio.to_thread(_verify_polling_state)
    channel = await resolve_announcement_channel(bot)
    if channel is None:
        LOGGER.warning(
            "Skipping live-game collection until the fallback channel is available"
        )
        return
    # Snapshot stale posts before collection. A lobby that becomes stale during
    # this pass is retained until the next pass, allowing the completed-match
    # poller to fetch rotating modes directly from its persisted game id.
    stale = await asyncio.to_thread(_stale_live_game_message_keys)
    league = await run_background(collect_new_live_games, executor=POLL_EXECUTOR)
    await publish_live_games(bot, league, global_channel=channel)
    # A recorded live-game post whose lobby no longer appears in the live state
    # belongs to a game that ended (or was dodged) without a completed-match
    # announcement to clear it; delete it here instead.
    if stale:
        await delete_live_game_messages(bot, stale)
    if riot_answered("live"):
        await asyncio.to_thread(lambda: note_live_games(live_lobbies(), begun))


# Moved definitions stay importable from here.
__all__ = [
    "MATCH_LOOKBACK",
    "_AccountPoll",
    "_LOBBIES",
    "_fetch_matches",
    "_poll_accounts",
    "collect_new_tft_live_games",
    "fetch_all_rank_snapshots",
    "poll_and_announce",
    "poll_live_games_and_announce",
    "update_all_rank_snapshots",
    "update_all_tft_rank_snapshots",
]
