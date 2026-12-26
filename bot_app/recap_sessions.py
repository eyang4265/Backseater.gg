"""Session rules for daily recaps: the day a game counts for, and when a player has stopped.

A session is one player's run of League games of any mode with breaks shorter than
``SESSION_GAP_MS``. It counts in full for one recap day, picked by its start, so two
players of one match can have it in different recaps.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timedelta
from typing import Any, Mapping

from .daily_summary import PACIFIC
from .lp_history import session_start

# A break this long, from one game's end to the next one's start, ends a session.
SESSION_GAP_MS = 60 * 60 * 1000

# A session that starts at or after this Pacific time belongs to the day opening at 4 a.m.
SESSION_CUTOFF = time(3)

# A held recap is posted at this Pacific time at the latest.
RECAP_DEADLINE = time(16)

# How long an ended game may go without a result before it stops holding the recap.
RESULT_WAIT_MS = 2 * 60 * 60 * 1000

# Older checks say nothing about now; the pollers normally run every two minutes.
_CHECK_FRESH = timedelta(minutes=15)

# After a start past the deadline, the first checks get this long to find missed games.
_STARTUP_GRACE = timedelta(minutes=10)


class PollChecks:
    """When the live-game and match pollers last got answers; empty after a start."""

    def __init__(self) -> None:
        self.clear()

    def clear(self) -> None:
        """Forget every check, as after a restart."""
        self._begun: dict[str, datetime] = {}
        self._first_poll: datetime | None = None

    def note(self, kind: str, begun: datetime) -> None:
        """Record a completed ``live`` or ``matches`` check by the time it began."""
        self._begun[kind] = begun

    def starting(self, now: datetime) -> bool:
        """Whether the recap poll, which calls this every minute, began only just now."""
        self._first_poll = self._first_poll or now
        return now - self._first_poll < _STARTUP_GRACE

    def missing(self, now: datetime) -> str | None:
        """Name the check that has not completed recently, if any."""
        for kind, label in (("live", "live-game"), ("matches", "match")):
            if kind not in self._begun or now - self._begun[kind] > _CHECK_FRESH:
                return f"no recent {label} check"
        return None

    def seen_ms(self) -> int | None:
        """Return the time up to which both checks have looked."""
        if len(self._begun) < 2:
            return None
        return int(min(self._begun.values()).timestamp() * 1000)


CHECKS = PollChecks()


def recap_day(start_ms: int) -> date:
    """Return the recap day of a session starting at this time."""
    local = datetime.fromtimestamp(start_ms / 1000, PACIFIC)
    return local.date() if local.time() >= SESSION_CUTOFF else local.date() - timedelta(days=1)


def session_day(games: Mapping[str, tuple[int, int]], key: str) -> date:
    """Return the recap day of one of a player's (start, end) games by its whole session."""
    ordered = sorted(games, key=games.__getitem__)
    spans = [games[other] for other in ordered]
    first = session_start(spans, ordered.index(key), SESSION_GAP_MS, ends_at_gap=True)
    return recap_day(spans[first][0])


def player_games(events: Mapping[str, dict[str, Any]]) -> dict[str, dict[str, tuple[int, int]]]:
    """Return each player's League games in ms by event key; TFT is left out.

    An event without real times counts as an instant at its posting time.
    """
    games: dict[str, dict[str, tuple[int, int]]] = defaultdict(dict)
    for key, event in events.items():
        if key.startswith("lol:"):
            posted = event.get("posted_ms", 0)
            for player in event["players"]:
                games[player["puuid"]][key] = (event.get("start_ms", posted), event.get("end_ms", posted))
    return games


def game_days(events: Mapping[str, dict[str, Any]]) -> dict[tuple[str, str], date]:
    """Return the recap day of every (event key, player) in these events."""
    return {(key, puuid): session_day(games, key)
            for puuid, games in player_games(events).items() for key in games}
