"""Queries over persisted LP history; no Riot requests required."""

from __future__ import annotations

import logging
from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import dropwhile
from typing import Collection, Sequence

from .daily_summary import PACIFIC, announced_lp_changes
from .history import format_lp_change, remake_result
from .match_cache import get_match_cache
from .queues import RANKED_QUEUE_IDS
from .store import (
    league_state_transaction, load_accounts, load_tft_accounts,
    load_tft_tracker_state, load_tracker_state, tft_state_transaction,
)
from .winrate import ranked_season, ranked_season_start

LOGGER = logging.getLogger(__name__)

# Saved standings are stamped near game end and cover ranked games only, so this
# allows for queueing, a game, and an unranked game or break in between.
SESSION_GAP_SECONDS = 2 * 60 * 60

# Losing a whole tier between two saved games means a season or set reset.
_RESET_DROP = 400


@tft_state_transaction()
def tft_rank_history(puuid: str) -> list[dict] | None:
    """Read one linked TFT identity's standings consistently across account relinks."""
    account = next((a for a in load_tft_accounts().values() if a.puuid == puuid), None)
    if account is None:
        return None
    state = load_tft_tracker_state().get(account.discord_id)
    return state.history if state else []


def _match_lp_changes(entries, puuid, match_ids, game_type) -> dict[str, int]:
    """Prefer tracker evidence, including explicit gaps, then use journaled per-game deltas."""
    missing = set(match_ids)
    changes = {}
    for entry in entries:
        match_id = entry.get("m")
        source = match_id or entry.get("s")
        if source in missing:
            missing.remove(source)
            if match_id and type(entry.get("d")) is int:
                changes[match_id] = entry["d"]
    if missing:
        changes.update(announced_lp_changes(game_type, puuid, missing))
    return changes


def _league_entries(puuids: Collection[str], queue_ids: Collection[int]) -> dict[str, list[dict]]:
    """Read players' saved League standings, linked accounts before tracked teammates."""
    with league_state_transaction():
        linked = {}
        for account in load_accounts().values():
            linked.setdefault(account.puuid, account.discord_id)
        states = load_tracker_state()
    return {puuid: [entry for key in (linked.get(puuid), f"teammate:{puuid}") if key in states
                    for queue_id in queue_ids for entry in states[key].history.get(queue_id, [])]
            for puuid in puuids}


def ranked_match_lp_changes(puuid: str, match_ids: list[str]) -> dict[str, int]:
    """Look up recorded Solo/Duo and Flex deltas, including tracked teammates; no Riot requests."""
    entries = _league_entries([puuid], RANKED_QUEUE_IDS)[puuid]
    return _match_lp_changes(entries, puuid, match_ids, "lol")


def match_standings(puuids: Collection[str], queue_id: int) -> dict[str, dict[str, dict]]:
    """Return players' saved standings in one ranked queue by PUUID and match ID; no Riot requests."""
    standings = {}
    for puuid, entries in _league_entries(puuids, [queue_id]).items():
        standings[puuid] = {}
        for entry in entries:
            match_id = entry.get("m") or entry.get("s")
            if match_id:  # Rank checks at startup name no match.
                standings[puuid].setdefault(match_id, entry)
    return standings


def rank_values(
    standings: dict[str, dict], match_ids: Sequence[str], net: int,
) -> tuple[int | None, ...]:
    """Return the rank values before and after these games, given in the order played.

    A player placed by the first ranked result starts at None, meaning unranked. When the
    saved standings cannot show the start, or it disagrees with the ``net`` LP recorded
    for the games, only the final value is returned, and nothing when that is unknown.
    """
    entries = [standings.get(match_id) for match_id in match_ids]
    if all(entries):
        entries.sort(key=lambda entry: entry.get("t", 0))
    if not entries or not entries[-1] or entries[-1].get("v") is None:
        return ()
    end = entries[-1]["v"]
    # Placement games have no standing of their own.
    known = list(dropwhile(lambda entry: entry is None, entries))
    placed = bool(known[0].get("placed"))
    if (len(known) < len(entries) and not placed) or any(
            entry is None or entry.get("v") is None for entry in known):
        return (end,)
    first = known[0]["v"]
    if not placed:
        if type(known[0].get("d")) is not int:
            return (end,)
        first -= known[0]["d"]
    if end - first != net:
        return (end,)
    return (None if placed else first), end


def remake_lp_changes(puuid: str) -> dict[str, int]:
    """Return this player's recorded LP for each saved remake, for ``history.player_result``."""
    remakes = get_match_cache().remake_match_ids(puuid)
    return ranked_match_lp_changes(puuid, list(remakes)) if remakes else {}


def tft_match_lp_changes(puuid: str, match_ids: list[str]) -> dict[str, int]:
    """Look up Ranked TFT deltas, including announcements that predate stored standings."""
    return _match_lp_changes(tft_rank_history(puuid) or [], puuid, match_ids, "tft")


@dataclass(frozen=True)
class LpSummary:
    net: int
    wins: int
    losses: int
    unattributed: int
    biggest_gain: int | None
    biggest_loss: int | None

    @property
    def games(self) -> int:
        """Handle games."""
        return self.wins + self.losses


def _window_start(days: int, now: datetime | None = None) -> float:
    """Return the Pacific midnight that opens a window of ``days`` ending today."""
    current = now.astimezone(PACIFIC) if now else datetime.now(PACIFIC)
    midnight = current.replace(hour=0, minute=0, second=0, microsecond=0)
    return (midnight - timedelta(days=days - 1)).timestamp()


def session_start(
    spans: Sequence[tuple[float, float]], opening: int, gap: float = SESSION_GAP_SECONDS,
    *, ends_at_gap: bool = False,
) -> int:
    """Walk back from one (start, end) game, in time order, to the first of its session.

    ``gap`` is the longest break within a session, in the unit of ``spans``; with
    ``ends_at_gap`` a break of exactly that length already ends it. Daily recaps
    pass their own, shorter gap (``recap_sessions``).
    """
    while 0 < opening < len(spans):
        pause = spans[opening][0] - spans[opening - 1][1]
        if pause > gap or (ends_at_gap and pause == gap):
            break
        opening -= 1
    return opening


def _reset_between(earlier: dict, later: dict, server: str | None) -> bool:
    """Return whether a League season or TFT set reset separates two saved standings."""
    if earlier.get("games") and later.get("games") and later["games"] < earlier["games"]:
        return True
    if server and ranked_season("Ranked", server, now=earlier.get("t", 0)) != ranked_season(
        "Ranked", server, now=later.get("t", 0)
    ):
        return True
    return earlier["v"] - (later["v"] - (later.get("d") or 0)) >= _RESET_DROP


def _in_order(history: list[dict]) -> list[dict]:
    """Sort by time: late-saved matches keep their own end time, so stored order may differ."""
    return sorted(
        (entry for entry in history if entry.get("v") is not None),
        key=lambda entry: entry.get("t", 0),
    )


def season_standings(history: list[dict], server: str) -> list[dict]:
    """Return the League standings since the current ranked year opened, oldest first."""
    start = ranked_season_start("Ranked", server)
    return [entry for entry in _in_order(history) if entry.get("t", 0) >= start]


def recent_standings(
    history: list[dict], days: int, *, server: str | None = None, now: datetime | None = None,
) -> list[dict]:
    """Return the standings from today and the preceding Pacific days, oldest first.

    ``/today`` and the LP graphs, chart and summary alike, share this selection.
    A session already running at the opening midnight is
    included from its first game, along with the one saved game before it, which
    shows where the session's first game started. That game is left out across a
    reset; ``server`` dates the League ones.
    """
    start = _window_start(days, now)
    standings = _in_order(history)
    times = [entry.get("t", 0) for entry in standings]
    first = bisect_left(times, start)
    # Saved standings know only when a game ended.
    session = session_start([(time, time) for time in times], first)
    if session == first:
        return standings[first:]
    # Standings without a match ID are baselines, not games.
    earlier = next(
        (entry for entry in reversed(standings[:session]) if entry.get("m") or entry.get("s")), None
    )
    if earlier is None or _reset_between(earlier, standings[session], server):
        return standings[session:]
    return [earlier, *standings[session:]]


def days_label(days: int) -> str:
    """Name a window of Pacific calendar days ending today."""
    return "Today" if days == 1 else f"Last {days} days"


def summarize(entries: list[dict], remakes: Collection[str] = ()) -> LpSummary:
    """Total the attributed LP; ``remakes`` names the match IDs that count only by their LP."""
    attributed = [(entry, int(entry["d"])) for entry in entries if entry.get("d") is not None]
    deltas = [delta for _, delta in attributed]
    results = [
        remake_result(delta) if (entry.get("m") or entry.get("s")) in remakes else entry.get("w")
        for entry, delta in attributed
    ]
    LOGGER.debug("Summarizing %s LP entries (%s attributed)", len(entries), len(attributed))
    return LpSummary(
        net=sum(deltas),
        wins=sum(result is True for result in results),
        losses=sum(result is False for result in results),
        unattributed=len(entries) - len(attributed),
        biggest_gain=max((delta for delta in deltas if delta > 0), default=None),
        biggest_loss=min((delta for delta in deltas if delta < 0), default=None),
    )


def league_summary_text(puuid: str, entries: list[dict]) -> str:
    """Summarize saved League standings; reads the database, so call it off the event loop."""
    return summary_text(summarize(entries, get_match_cache().remake_match_ids(puuid)))


def summary_text(summary: LpSummary) -> str:
    """Handle text."""
    # Several games have no single result, so only one lone loss can show -0.
    won = summary.wins == 1 if summary.games == 1 else None
    lines = [
        f"**Net LP:** {format_lp_change(summary.net, won)}",
        f"**Record:** {summary.wins}W–{summary.losses}L ({summary.games} attributed games)",
    ]
    if summary.biggest_gain is not None:
        lines.append(f"**Biggest gain:** +{summary.biggest_gain} LP")
    if summary.biggest_loss is not None:
        lines.append(f"**Biggest loss:** {summary.biggest_loss} LP")
    return "\n".join(lines)
