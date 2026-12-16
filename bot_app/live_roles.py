"""Learn ranked live roles from recent completed matches in the shared cache."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .match_cache import get_match_cache
from .positions import POSITION_LABELS, ROLE_ORDER
from .queues import RANKED_QUEUE_IDS

LOGGER = logging.getLogger(__name__)
DAY_MS = 86_400_000
HISTORY_MS = 90 * DAY_MS
_HALF_LIFE_MS = 30 * DAY_MS
_REFRESH_SECONDS = 300
_TEAM_IDS = (100, 200)


def ranked_role_labels(info: dict[str, Any]) -> dict[tuple[int, int], str]:
    """Return roles by team and champion for a complete, labeled ranked match."""
    if info.get("queueId") not in RANKED_QUEUE_IDS or not info.get("gameEndTimestamp"):
        return {}
    participants = info.get("participants") or []
    if len(participants) != 10 or any(p.get("gameEndedInEarlySurrender") for p in participants):
        return {}
    labels = {}
    for team_id in _TEAM_IDS:
        team = [p for p in participants if p.get("teamId") == team_id]
        roles = [POSITION_LABELS.get(p.get("teamPosition")) for p in team]
        champions = [p.get("championId") for p in team]
        if (
            len(team) != len(ROLE_ORDER)
            or set(roles) != set(ROLE_ORDER)
            or len(set(champions)) != len(team)
            or not all(isinstance(champion, int) and champion > 0 for champion in champions)
        ):
            return {}
        labels.update({(team_id, champion): role for champion, role in zip(champions, roles)})
    return labels


def weighted_role_counts(
    matches: Iterable[tuple[int, dict[tuple[int, int], str]]], now_ms: int
) -> dict[int, Counter[str]]:
    """Pool Solo/Duo and Flex counts with a 30-day half-life and 90-day window."""
    counts = defaultdict(Counter)
    for end_ms, labels in matches:
        age = now_ms - end_ms
        if not 0 <= age <= HISTORY_MS:
            continue
        weight = 2 ** (-age / _HALF_LIFE_MS)
        for (_, champion), role in labels.items():
            counts[champion][role] += weight
    return dict(counts)


@dataclass(frozen=True)
class _TrainingMatch:
    version: int
    end_ms: int
    labels: dict[tuple[int, int], str]


class LiveRoleModel:
    """Refresh cached match observations periodically and publish one score snapshot."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._matches: dict[str, _TrainingMatch] = {}
        self._counts: dict[int, Counter[str]] = {}
        self._refresh_at = 0.0

    def counts(self) -> dict[int, Counter[str]]:
        """Return recent counts, reading payloads only for new or replaced rows."""
        with self._lock:
            if time.monotonic() < self._refresh_at:
                return self._counts
            now_ms = int(time.time() * 1000)
            since_ms = now_ms - HISTORY_MS
            matches = {
                match_id: match for match_id, match in self._matches.items()
                if match.end_ms >= since_ms
            }
            versions = {match_id: match.version for match_id, match in matches.items()}
            try:
                for match_id, version, end_ms, info in get_match_cache().ranked_role_matches(
                    since_ms, now_ms, versions
                ):
                    matches[match_id] = _TrainingMatch(version, end_ms, ranked_role_labels(info))
            except sqlite3.DatabaseError:
                LOGGER.warning("Could not refresh live role training data", exc_info=True)
                self._refresh_at = time.monotonic() + 30
                return self._counts
            self._matches = matches
            self._counts = weighted_role_counts(
                ((match.end_ms, match.labels) for match in matches.values()), now_ms
            )
            self._refresh_at = time.monotonic() + _REFRESH_SECONDS
            return self._counts


live_role_model = LiveRoleModel()


def log_live_role_result(
    match_id: str, snapshot: dict[str, Any], info: dict[str, Any]
) -> None:
    """Compare the saved prediction with Riot's labels for the same ranked roster."""
    roles = snapshot.get("predicted_positions") or []
    participants = (snapshot.get("game") or {}).get("participants") or []
    if len(roles) != 10 or len(participants) != 10:
        return
    expected = ranked_role_labels(info)
    predicted = {
        (p.get("teamId"), p.get("championId")): role for p, role in zip(participants, roles)
    }
    if expected and predicted.keys() == expected.keys():
        correct = sum(role == expected[key] for key, role in predicted.items())
        LOGGER.info("Live role prediction for %s matched %d/%d Riot labels",
                    match_id, correct, len(predicted))
