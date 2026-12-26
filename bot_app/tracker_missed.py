"""Find the League games that were played while the bot was off, however many there are.

The regular check reads only each account's latest games. This lists every game since the
bot stopped and says which were never handled, so ``tracker`` can post them one at a
time through the regular collector. A game that is already saved counts as
missed like any other: only the processed-match ledger says a game was handled.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from . import catch_up
from .history import game_span, is_remake
from .ranks import RankSnapshot, rank_value
from .request_priority import carry_priority
from .riot import RiotAPIError, get_client
from .store import Account, PlayerState, load_accounts, load_processed_match_ids
from .tracker_ranks import _FETCH_WORKERS

LOGGER = logging.getLogger(__name__)

_PAGE = 100
# Riot filters lists by when a game began, so look back further than any game lasts.
_LONGEST_GAME_SECONDS = 3 * 60 * 60
# From this rank up, LP also falls without a game.
_DECAY_VALUE = rank_value("DIAMOND", "IV", 0)


@dataclass(frozen=True)
class MissedGame:
    """What ordering and LP need to know about a game, without its full result."""

    match_id: str
    end_ms: int
    queue_id: int | None
    remake: bool
    puuids: frozenset


@dataclass(frozen=True)
class RankEvidence:
    """What one player's other missed games say about the rank after this one."""

    last: bool = False
    alone: bool = False
    counted: int = 0
    complete: bool = False

    def certain(self, before: RankSnapshot | None, now: RankSnapshot | None) -> bool:
        """Whether today's rank includes exactly the games up to this one."""
        return bool(self.last and self.complete and before and now
                    and now.games - before.games == self.counted)

    def attributable(self, before: RankSnapshot | None, now: RankSnapshot | None) -> bool:
        """Whether the whole LP change since the saved rank belongs to this one game."""
        return (self.alone and self.counted == 1 and self.certain(before, now)
                and all((rank.value or 0) < _DECAY_VALUE for rank in (before, now)))


@dataclass
class MissedGames:
    """Every League game since the stop, and the unhandled ones to post, oldest first."""

    games: list[MissedGame] = field(default_factory=list)
    to_post: list[MissedGame] = field(default_factory=list)
    failed: set[str] = field(default_factory=set)
    incomplete: set[str] = field(default_factory=set)
    answered: bool = True

    def evidence(
        self, match_id: str, queue_id: int, puuid: str, state: PlayerState | None
    ) -> RankEvidence:
        """Compare this game with the player's others since their saved rank was updated."""
        ranked = [game for game in self.games if game.queue_id == queue_id and puuid in game.puuids]
        history = state.history.get(queue_id, []) if state else []
        source = (history[-1].get("s") or history[-1].get("m")) if history else None
        ids = [game.match_id for game in ranked]
        if source in ids:
            ranked = ranked[ids.index(source) + 1:]
        if not ranked:
            return RankEvidence()
        return RankEvidence(
            last=ranked[-1].match_id == match_id,
            alone=len(ranked) == 1,
            counted=sum(not game.remake for game in ranked),
            complete=puuid not in self.incomplete,
        )


def teammate_change_is_certain(
    remake: bool, before: RankSnapshot | None, now: RankSnapshot | None
) -> bool:
    """Whether a teammate, whose own games are not listed, gained this LP in this game."""
    return bool(not remake and before and now and now.games == before.games + 1
                and all((rank.value or 0) < _DECAY_VALUE for rank in (before, now)))


# Finished games do not change, so each is read once per run.
_DETAILS: dict[str, MissedGame] = {}


def forget_details() -> None:
    """Release what was read once the missed games are posted."""
    _DETAILS.clear()


def _details(match_id: str, match: dict[str, Any]) -> MissedGame | None:
    """Keep only the needed facts of a finished match; None when it has no end."""
    span = game_span(match)
    if span is None:
        return None
    info = match["info"]
    return MissedGame(
        match_id, span[1], info.get("queueId"), is_remake(info),
        frozenset(p["puuid"] for p in info.get("participants") or () if p.get("puuid")),
    )


def find_missed_games() -> MissedGames:
    """List and read every game since the stop. Blocking, and holds no state lock."""
    cutoff = catch_up.missed_since_ms()
    if not cutoff:
        return MissedGames()
    since = cutoff // 1000 - _LONGEST_GAME_SECONDS
    accounts = list(load_accounts().values())
    client = get_client()

    def list_ids(account: Account) -> list[str] | None:
        """Read one account's whole list since the stop, 100 games a page."""
        ids: list[str] = []
        while True:
            try:
                page = client.match_ids(
                    account.puuid, account.server, start=len(ids), count=_PAGE, start_time=since)
            except RiotAPIError as error:
                LOGGER.warning("Could not list the missed games of %s: %s", account.riot_id, error)
                return None
            ids += page
            if len(page) < _PAGE:
                return ids

    def read(item: tuple[str, str]) -> tuple[str, MissedGame | None]:
        """Read one game, saved ones first; reading a new one also saves it."""
        match_id, server = item
        if match_id in _DETAILS:
            return match_id, _DETAILS[match_id]
        try:
            game = _details(match_id, client.match(match_id, server))
        except RiotAPIError as error:
            LOGGER.warning("Could not read missed game %s: %s", match_id, error)
            return match_id, None
        if game is not None:
            _DETAILS[match_id] = game
        return match_id, game

    found = MissedGames()
    with ThreadPoolExecutor(max_workers=_FETCH_WORKERS) as pool:
        lists = list(pool.map(carry_priority(list_ids), accounts))
        servers = {match_id: match_id.partition("_")[0] or account.server
                   for account, ids in zip(accounts, lists) for match_id in ids or ()}
        details = dict(pool.map(carry_priority(read), servers.items()))
    found.answered = not accounts or any(ids is not None for ids in lists)
    for account, ids in zip(accounts, lists):
        unread = {match_id for match_id in ids or () if details[match_id] is None}
        found.failed |= unread if ids is not None else {account.riot_id}
        if unread or ids is None:
            found.incomplete.add(account.puuid)
    # Read last: a game handled meanwhile must not be collected again.
    processed = load_processed_match_ids()
    found.failed -= processed
    found.games = sorted(
        (game for game in details.values()
         if game and (game.end_ms >= cutoff or game.match_id not in processed)),
        key=lambda game: (game.end_ms, game.match_id))
    found.to_post = [game for game in found.games
                     if game.end_ms >= cutoff and game.match_id not in processed]
    LOGGER.info("Missed games: %d to post | %d could not be read", len(found.to_post), len(found.failed))
    return found
