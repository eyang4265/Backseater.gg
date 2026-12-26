"""Per-player match polling state."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

from .queues import FLEX_QUEUE_ID, SOLO_QUEUE_ID
from .ranks import RankSnapshot, is_demotion, is_promotion
from .state_files import (
    PROCESSED_MATCH_IDS_PATH,
    TFT_TRACKER_STATE_PATH,
    TRACKER_STATE_PATH,
    _write_lock,
    dedupe_tail,
    read_json,
    write_json,
)

LOGGER = logging.getLogger(__name__)

# Live-post pointers have no count cap; completion cleanup removes closed lobbies.


_QUEUE_STATE_KEYS = {SOLO_QUEUE_ID: "solo", FLEX_QUEUE_ID: "flex"}


@dataclass
class PlayerState:
    """Per-player ranks plus legacy match ids retained only for migration."""

    matches: list[str] = field(default_factory=list)
    ranks: dict[int, RankSnapshot | None] = field(default_factory=dict)
    history: dict[int, list[dict[str, Any]]] = field(default_factory=dict)

    @classmethod
    def from_json(cls, raw: Any) -> "PlayerState":
        """Handle json."""
        if isinstance(raw, list):
            return cls(matches=dedupe_tail(raw))
        if not isinstance(raw, dict):
            return cls()
        return cls(
            matches=dedupe_tail(raw.get("matches") or []),
            ranks={
                queue_id: RankSnapshot.from_state(raw.get(key))
                for queue_id, key in _QUEUE_STATE_KEYS.items()
            },
            history={
                int(queue_id): [entry for entry in entries if isinstance(entry, dict)]
                for queue_id, entries in (raw.get("history") or {}).items()
                if str(queue_id).isdigit() and isinstance(entries, list)
            },
        )

    def to_json(self) -> dict[str, Any]:
        """Handle json."""
        payload: dict[str, Any] = {
            "matches": self.matches,
            "history": {
                str(key): value
                for key, value in self.history.items()
            },
        }
        for queue_id, key in _QUEUE_STATE_KEYS.items():
            snapshot = self.ranks.get(queue_id)
            payload[key] = snapshot.to_state() if snapshot else None
        return payload

    def remember(self, match_ids: Iterable[str]) -> None:
        """Extend the legacy per-player list while old state is being migrated."""
        self.matches = dedupe_tail([*self.matches, *match_ids])

    def record_rank(
        self,
        queue_id: int,
        snapshot: RankSnapshot,
        *,
        match_id: str | None,
        won: bool | None,
        attributable: bool = True,
        timestamp: int | None = None,
    ) -> bool:
        """Store attributable rank points and rank-movement evidence for match summaries.

        The season's wins and games are kept too, so ``/match`` can show the win
        rate from that time. Older entries lack them, and readers must allow that.
        """
        source_id = match_id
        if source_id and any(
            entry.get("s", entry.get("m")) == source_id
            for entry in self.history.get(queue_id, [])
        ):
            return False
        value = snapshot.value
        if value is None:
            changed = self.ranks.get(queue_id) != snapshot
            self.ranks[queue_id] = snapshot
            return changed
        previous = self.ranks.get(queue_id)
        previous_value = previous.value if previous else None

        reset = bool(previous and snapshot.games < previous.games)
        delta = (
            value - previous_value
            if attributable and previous_value is not None and not reset
            else None
        )
        entry = {
            "t": int(timestamp if timestamp is not None else time.time()),
            "v": value,
            "d": delta,
            "m": match_id if attributable else None,
            "s": source_id,
            "w": won if attributable else None,
            "promotion": bool(attributable and not reset and is_promotion(previous, snapshot)),
            "demotion": bool(attributable and not reset and is_demotion(previous, snapshot)),
        }
        if attributable and match_id and previous is not None and not previous.is_ranked:
            entry["placed"] = True  # The player was unranked right before this game.
        if snapshot.games > 0:
            entry["wins"], entry["games"] = snapshot.wins, snapshot.games
        self.history.setdefault(queue_id, []).append(entry)
        self.ranks[queue_id] = snapshot
        LOGGER.debug(
            "Recorded rank point for queue %s: value=%s delta=%s match=%s",
            queue_id,
            value,
            delta,
            match_id,
        )
        return True


def load_tracker_state() -> dict[str, PlayerState]:
    """Load tracker state."""
    raw = read_json(TRACKER_STATE_PATH, {})
    if not isinstance(raw, dict):
        return {}
    return {str(key): PlayerState.from_json(value) for key, value in raw.items()}


def save_tracker_state(state: dict[str, PlayerState]) -> None:
    """Save tracker state."""
    write_json(
        TRACKER_STATE_PATH, {key: value.to_json() for key, value in state.items()}
    )


def load_processed_match_ids(
    tracker_state: dict[str, PlayerState] | None = None,
) -> set[str]:
    """Load the permanent global League match ledger, including legacy state.

    Older releases stored processed ids on every player. Until those legacy
    lists are cleared after a successful ledger write, unioning them here makes
    the migration crash-safe and prevents an already announced match replay.
    """
    raw = read_json(PROCESSED_MATCH_IDS_PATH, [])
    processed = {
        match_id for match_id in raw if isinstance(match_id, str)
    } if isinstance(raw, list) else set()
    if tracker_state is not None:
        for player_state in tracker_state.values():
            processed.update(player_state.matches)
    return processed


def remember_processed_match_ids(match_ids: Iterable[str]) -> set[str]:
    """Permanently add League match ids to the single global ledger."""
    with _write_lock:
        processed = load_processed_match_ids()
        processed.update(str(match_id) for match_id in match_ids if match_id)
        write_json(PROCESSED_MATCH_IDS_PATH, sorted(processed))
    return processed


@dataclass
class TftPlayerState:
    """Remember polled matches, the LP-delta baseline, and dated Ranked TFT standings."""

    matches: list[str] = field(default_factory=list)
    initialized: bool = False
    rank: RankSnapshot | None = None
    history: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_json(cls, raw: Any) -> "TftPlayerState":
        """Decode one TFT tracker record."""
        if not isinstance(raw, dict):
            return cls()
        rank = RankSnapshot.from_state(raw.get("rank"))
        state = cls(
            matches=dedupe_tail(raw.get("matches") or []),
            initialized=bool(raw.get("initialized", False)),
            rank=rank,
            history=list(raw.get("history") or []),
        )
        if "history" not in raw and rank and rank.updated_at:
            state.record_rank(rank)
        return state

    def to_json(self) -> dict[str, Any]:
        """Encode one TFT tracker record."""
        return {
            "matches": self.matches,
            "initialized": self.initialized,
            "rank": self.rank.to_state() if self.rank else None,
            "history": self.history,
        }

    def record_rank(
        self, snapshot: RankSnapshot, *, match_id: str | None = None, delta: int | None = None
    ) -> None:
        """Store the standing and any signed change attributable to a single TFT match."""
        self.rank = snapshot
        value = snapshot.value
        if value is not None:
            point = {"t": snapshot.updated_at or int(time.time()), "v": value, "tier": snapshot.tier}
            if match_id and delta is not None:
                point.update(m=match_id, d=delta)
            self.history.append(point)

    def remember(self, match_ids: Iterable[str]) -> None:
        """Remember completed TFT match ids."""
        self.matches = dedupe_tail([*self.matches, *match_ids])
        self.initialized = True


def load_tft_tracker_state() -> dict[str, TftPlayerState]:
    """Load independent TFT completed-match deduplication state."""
    raw = read_json(TFT_TRACKER_STATE_PATH, {})
    if not isinstance(raw, dict):
        return {}
    return {str(key): TftPlayerState.from_json(value) for key, value in raw.items()}


def save_tft_tracker_state(state: dict[str, TftPlayerState]) -> None:
    """Save independent TFT completed-match deduplication state."""
    write_json(
        TFT_TRACKER_STATE_PATH,
        {key: value.to_json() for key, value in state.items()},
    )
