"""Collect new TFT matches and live lobbies."""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from . import catch_up, deliveries
from .announce import (
    LiveGameAnnouncement,
    MatchAnnouncement,
    TrackedPlayer,
    format_live_game,
    format_match,
)
from .history import format_lp_change, tft_result
from .queues import TFT_RANKED_QUEUE_ID
from .ranks import RankSnapshot, fetch_tft_rank, lp_difference
from .request_priority import carry_priority
from .riot import RiotAPIError, get_client
from .store import (
    Account,
    TftPlayerState,
    load_tft_live_game_state,
    load_tft_accounts,
    load_tft_tracker_state,
    save_tft_live_game_state,
    save_tft_tracker_state,
    tft_state_transaction,
)
from .tracker_ranks import _FETCH_WORKERS
from .tracker_league import MATCH_LOOKBACK

LOGGER = logging.getLogger(__name__)

_TFT_RANK_GRACE_SECONDS = 240

# Accounts and matches the latest check could not read while missed games are due.
_UNREAD: set[str] = set()


def unread_missed_tft() -> set[str]:
    """What the latest check could not read, noted only while missed games are due."""
    return set(_UNREAD)


def _tft_end_ms(match: dict[str, Any]) -> int:
    info = match.get("info", {})
    return int(info.get("game_datetime") or info.get("gameDatetime") or 0)


def _match_ids_since(account: Account, since_ms: int) -> list[str]:
    """List an account's newest games, with more pages until one ends before ``since_ms``."""
    client = get_client()
    ids: list[str] = []
    while True:
        options = {"start": len(ids)} if ids else {}
        page = client.tft_match_ids(account.puuid, account.server, count=MATCH_LOOKBACK, **options)
        ids += page
        if (not since_ms or len(page) < MATCH_LOOKBACK
                or _tft_end_ms(client.tft_match(page[-1], account.server)) < since_ms):
            return list(dict.fromkeys(ids))


@tft_state_transaction()
def collect_new_tft_matches() -> list[MatchAnnouncement]:
    """Collect unseen TFT matches, allowing briefly for delayed ranked standings.

    After time off, every game since the bot stopped is listed (``catch_up``).
    """
    _UNREAD.clear()
    missed_since = catch_up.missed_since_ms()
    accounts = load_tft_accounts()
    state = load_tft_tracker_state()
    if not accounts:
        return []

    def fetch_ids(account: Account) -> tuple[Account, list[str] | None]:
        try:
            return account, _match_ids_since(account, missed_since)
        except RiotAPIError as error:
            LOGGER.warning("Could not fetch TFT match ids for %s: %s", account.riot_id, error)
            return account, None

    with ThreadPoolExecutor(max_workers=min(_FETCH_WORKERS, len(accounts))) as pool:
        histories = list(pool.map(carry_priority(fetch_ids), accounts.values()))

    pending: dict[str, list[Account]] = {}
    dirty = False
    for account, match_ids in histories:
        if match_ids is None:
            if missed_since:
                _UNREAD.add(account.riot_id)
            continue
        player_state = state.setdefault(account.discord_id, TftPlayerState())
        if not player_state.initialized:
            player_state.remember(match_ids)
            dirty = True
            continue
        known = set(player_state.matches)
        for match_id in reversed(match_ids):
            if match_id not in known:
                pending.setdefault(match_id, []).append(account)

    def fetch_match(item: tuple[str, list[Account]]) -> tuple[str, dict[str, Any] | None]:
        match_id, match_accounts = item
        try:
            return match_id, get_client().tft_match(match_id, match_accounts[0].server)
        except RiotAPIError as error:
            LOGGER.warning("Could not fetch TFT match %s: %s", match_id, error)
            return match_id, None

    with ThreadPoolExecutor(max_workers=min(_FETCH_WORKERS, max(len(pending), 1))) as pool:
        fetched = dict(pool.map(carry_priority(fetch_match), pending.items())) if pending else {}

    if missed_since:
        _UNREAD.update(match_id for match_id, match in fetched.items() if match is None)

    order = sorted(
        (match_id for match_id, match in fetched.items() if match is not None),
        key=lambda match_id: _tft_end_ms(fetched[match_id]),
    )

    def _tft_queue_id(match: dict[str, Any]) -> Any:
        info = match.get("info", {})
        return info.get("queue_id") or info.get("queueId")

    # Every new Ranked TFT match per account, oldest first, so LP is attributed
    # to a single game only when it is that account's lone ranked game this poll
    # (mirroring the League match poller).
    ranked_by_account: dict[str, list[str]] = {}
    for match_id in order:
        if _tft_queue_id(fetched[match_id]) != TFT_RANKED_QUEUE_ID:
            continue
        for account in pending[match_id]:
            ranked_by_account.setdefault(account.discord_id, []).append(match_id)

    announcements: list[MatchAnnouncement] = []
    now = time.time()
    quiet_before = catch_up.cutoff_ms()
    for match_id in order:
        match = fetched[match_id]
        is_ranked = _tft_queue_id(match) == TFT_RANKED_QUEUE_ID
        match_accounts = pending[match_id]
        ranks: dict[str, RankSnapshot] = {}
        waiting_for_rank = False
        if is_ranked:
            age = now - _tft_end_ms(match) / 1000
            for account in match_accounts:
                in_queue = ranked_by_account[account.discord_id]
                if in_queue[-1] != match_id:
                    continue
                current = fetch_tft_rank(account.puuid, account.server)
                if current is not None:
                    ranks[account.discord_id] = current
                before = state[account.discord_id].rank
                if (
                    len(in_queue) == 1
                    and before is not None
                    and before.is_ranked
                    and 0 <= age < _TFT_RANK_GRACE_SECONDS
                    and (current is None or not current.is_ranked or current.games == before.games)
                ):
                    waiting_for_rank = True
        if waiting_for_rank:
            # Keep the match and the old LP baseline available for the next poll.
            continue

        results = {
            participant.get("puuid"): tft_result(participant)
            for participant in match.get("info", {}).get("participants") or ()
        }
        players: list[TrackedPlayer] = []
        for account in match_accounts:
            player_state = state[account.discord_id]
            current = ranks.get(account.discord_id)
            delta = None
            if current is not None:
                before = player_state.rank
                if (
                    len(ranked_by_account[account.discord_id]) == 1
                    and before is not None
                    and current.games == before.games + 1
                ):
                    delta = lp_difference(before, current)
                player_state.record_rank(current, match_id=match_id, delta=delta)
            players.append(
                TrackedPlayer(
                    puuid=account.puuid,
                    riot_id=account.riot_id,
                    server=account.server,
                    lp_change=(
                        f"{format_lp_change(delta, results.get(account.puuid))} LP"
                        if delta is not None else None
                    ),
                    rank=current,
                    show_lp_unavailable=is_ranked,
                )
            )
        announcement = format_match(
            match,
            players,
            require_ranked_queue=False,
            game_type="tft",
        )
        # Remember every match that actually came back, announced or not, so an
        # unformattable game is not re-fetched on every subsequent poll.  Only a
        # failed fetch stays pending, since that failure is transient.
        for account in pending[match_id]:
            state.setdefault(account.discord_id, TftPlayerState()).remember([match_id])
        dirty = True
        if announcement is None or _tft_end_ms(match) < quiet_before:
            continue
        announcements.append(announcement)

    # Save the posts first: once a match is remembered it is not collected again.
    deliveries.queue(announcements)
    if dirty:
        save_tft_tracker_state(state)
    if announcements:
        LOGGER.info("Collected %d new TFT match announcement(s)", len(announcements))
    return announcements


@tft_state_transaction()
def collect_new_tft_live_games() -> list[LiveGameAnnouncement]:
    """Find TFT lobbies that tracked accounts entered since the previous poll."""
    accounts = load_tft_accounts()
    previous = load_tft_live_game_state()
    current = {
        discord_id: previous[discord_id]
        for discord_id in accounts
        if discord_id in previous
    }
    previous_keys = set(previous.values())
    grouped: dict[str, tuple[dict[str, Any], list[TrackedPlayer], str, str]] = {}

    def fetch(account: Account) -> tuple[Account, dict[str, Any] | None]:
        try:
            return account, get_client().tft_active_game(account.puuid, account.server)
        except RiotAPIError as error:
            LOGGER.warning("Could not fetch active TFT game for %s: %s", account.riot_id, error)
            return account, None

    if not accounts:
        return []
    with ThreadPoolExecutor(max_workers=min(_FETCH_WORKERS, len(accounts))) as pool:
        games = list(pool.map(carry_priority(fetch), accounts.values()))

    for account, game in games:
        if not game:
            continue
        game_id = game.get("gameId")
        if game_id is None:
            LOGGER.warning("Active TFT game for %s had no gameId", account.riot_id)
            continue
        match_id = str(game_id)
        if "_" not in match_id:
            match_id = f"{account.server}_{match_id}"
        key = f"tft:{match_id}"
        current[account.discord_id] = key
        if key in previous_keys:
            continue
        if key not in grouped:
            grouped[key] = (game, [], account.server, match_id)
        grouped[key][1].append(
            TrackedPlayer(account.puuid, account.riot_id, account.server)
        )

    if current != previous:
        save_tft_live_game_state(current)

    announcements: list[LiveGameAnnouncement] = []
    for key, (game, players, server, match_id) in grouped.items():
        try:
            completed = get_client().tft_match(match_id, server)
        except RiotAPIError:
            completed = None
        if isinstance(completed, dict) and completed.get("info"):
            continue
        announcement = format_live_game(game, players, game_type="tft")
        if announcement is not None:
            announcements.append(announcement)
    if announcements:
        LOGGER.info("Collected %d new TFT live-game announcement(s)", len(announcements))
    return announcements
