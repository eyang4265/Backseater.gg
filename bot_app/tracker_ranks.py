"""Refresh saved League and TFT standings for every linked account."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor

from .ranks import RankSnapshot, fetch_ranks, fetch_tft_rank
from .history import is_remake
from .match_cache import get_match_cache
from .request_priority import carry_priority
from .riot import RiotAPIError, get_client
from .store import (
    Account,
    PlayerState,
    TftPlayerState,
    load_accounts,
    load_live_game_state,
    load_processed_match_ids,
    load_tft_accounts,
    load_tft_tracker_state,
    load_tracker_state,
    league_state_transaction,
    save_tft_tracker_state,
    save_tracker_state,
    tft_state_transaction,
)
from .winrate import ranked_season

LOGGER = logging.getLogger(__name__)

_FETCH_WORKERS = 8


def fetch_all_rank_snapshots() -> tuple[dict[str, dict[int, RankSnapshot]], int]:
    """Fetch current ranks without mutating LP-attribution baselines."""
    accounts = load_accounts()
    snapshots: dict[str, dict[int, RankSnapshot]] = {}
    failed = 0

    def fetch(account: Account) -> tuple[Account, dict[int, RankSnapshot] | None]:
        """Fetch one item for the enclosing operation."""
        return account, fetch_ranks(account.puuid, account.server)

    with ThreadPoolExecutor(
        max_workers=min(_FETCH_WORKERS, max(len(accounts), 1))
    ) as pool:
        for account, ranks in pool.map(carry_priority(fetch), accounts.values()):
            if ranks is None:
                failed += 1
                LOGGER.warning("Could not fetch ranks for %s", account.riot_id)
                continue
            snapshots[account.discord_id] = ranks
    return snapshots, failed


def _moved_without_a_game(
    saved: RankSnapshot, current: RankSnapshot, server: str
) -> bool:
    """Whether a standing changed with no ranked game counted since, as by LP decay.

    An unchanged win and loss count in the same ranked year means that the new LP
    includes no game that the saved one lacks.
    """
    return bool(
        current.is_ranked and saved.is_ranked and current.value != saved.value
        and (current.wins, current.losses) == (saved.wins, saved.losses)
        and saved.updated_at and current.updated_at
        and ranked_season("Ranked", server, now=saved.updated_at)
        == ranked_season("Ranked", server, now=current.updated_at)
    )


def _has_no_unprocessed_game(account: Account, processed: set[str]) -> bool:
    """Whether Riot lists recent games and the poller has handled all of them.

    Call it after fetching the rank, so a game that is in that rank can be in the list.
    A remake costs LP without counting as a loss, and that LP can arrive after the game
    was handled. So a remake, or a game that is not saved to check, also means no.
    """
    try:
        match_ids = get_client().match_ids(account.puuid, account.server)
    except RiotAPIError as error:
        LOGGER.info("Keeping the saved rank of %s: %s", account.riot_id, error)
        return False
    if not match_ids or not processed.issuperset(match_ids):
        return False
    saved = [get_match_cache().get(match_id) for match_id in match_ids]
    return all(match is not None and not is_remake(match.get("info", {})) for match in saved)


@league_state_transaction()
def update_all_rank_snapshots() -> tuple[int, int]:
    """Fetch every tracked account's ranks, fill missing baselines, and follow decay.

    Run at startup to establish baselines for new state. A baseline that exists is
    replaced only when its LP moved without a game, since anything else could erase
    an unprocessed game's LP change. That needs :func:`_moved_without_a_game`,
    no lobby waiting for its result, and one more request, which must show no
    unprocessed game. In any doubt the saved rank stays, and
    :meth:`PlayerState.record_rank` moves it at the next game. No history entry is
    added. The transaction keeps the match poller out meanwhile.

    Both queues come from one request per account; the previous version issued
    two identical requests, one per queue.
    """
    state = load_tracker_state()
    snapshots, failed = fetch_all_rank_snapshots()
    dirty = False
    for discord_id, ranks in snapshots.items():
        entry = state.setdefault(discord_id, PlayerState())
        for queue_id, snapshot in ranks.items():
            if entry.ranks.get(queue_id) is None:
                entry.ranks[queue_id] = snapshot
                dirty = True
    if _follow_decay(state, snapshots) or dirty:
        save_tracker_state(state)
    return len(snapshots), failed


def _follow_decay(
    state: dict[str, PlayerState], snapshots: dict[str, dict[int, RankSnapshot]]
) -> bool:
    """Replace saved ranks whose LP certainly moved without a game; return if any did."""
    accounts, in_game = load_accounts(), load_live_game_state()
    moved = {
        discord_id: queues
        for discord_id, ranks in snapshots.items()
        if discord_id in accounts and discord_id not in in_game and (queues := {
            queue_id: snapshot
            for queue_id, snapshot in ranks.items()
            if _moved_without_a_game(
                state[discord_id].ranks[queue_id], snapshot, accounts[discord_id].server)
        })
    }
    if not moved:
        return False
    processed = load_processed_match_ids(state)

    def settled(discord_id: str) -> bool:
        """Check one account's newest games."""
        return _has_no_unprocessed_game(accounts[discord_id], processed)

    with ThreadPoolExecutor(max_workers=min(_FETCH_WORKERS, len(moved))) as pool:
        confirmed = [key for key, ok in zip(moved, pool.map(carry_priority(settled), moved)) if ok]
    for discord_id in confirmed:
        state[discord_id].ranks.update(moved[discord_id])
        LOGGER.info("Updated the saved rank of %s, which moved without a game",
                    accounts[discord_id].riot_id)
    return bool(confirmed)


@tft_state_transaction()
def update_all_tft_rank_snapshots() -> tuple[int, int]:
    """Fill the missing Ranked TFT baseline for every tracked TFT account.

    The TFT completed-match poller only ever learns an account's Ranked TFT
    standing as a side effect of announcing a ranked game, and it compares that
    game against the *previous* baseline — so with no baseline the first ranked
    game after start shows no LP delta.  This mirrors
    :func:`update_all_rank_snapshots` for League: run once at startup, it seeds
    ``TftPlayerState.rank`` wherever it is still ``None`` without disturbing a
    baseline a real game has already moved. Seeded accounts are not requested.
    """
    accounts = load_tft_accounts()
    if not accounts:
        return 0, 0
    state = load_tft_tracker_state()
    accounts = {
        discord_id: account
        for discord_id, account in accounts.items()
        if state.get(discord_id, TftPlayerState()).rank is None
    }
    if not accounts:
        return 0, 0

    def fetch(account: Account) -> tuple[str, RankSnapshot | None]:
        """Fetch one account's current Ranked TFT standing."""
        return account.discord_id, fetch_tft_rank(account.puuid, account.server)

    with ThreadPoolExecutor(
        max_workers=min(_FETCH_WORKERS, max(len(accounts), 1))
    ) as pool:
        results = list(pool.map(carry_priority(fetch), accounts.values()))

    seeded = 0
    failed = 0
    dirty = False
    for discord_id, snapshot in results:
        if snapshot is None:
            failed += 1
            continue
        entry = state.setdefault(discord_id, TftPlayerState())
        if entry.rank is None:
            entry.record_rank(snapshot)
            dirty = True
            seeded += 1
    if dirty:
        save_tft_tracker_state(state)
    return seeded, failed
