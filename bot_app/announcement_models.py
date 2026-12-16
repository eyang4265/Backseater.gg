"""Announcement value objects and their persistent JSON representation.

This module deliberately has no Discord, network, rendering, or storage
dependencies. Pollers and commands can exchange announcement data without
depending on the large presentation implementation in ``announce``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .ranks import RankSnapshot


@dataclass(frozen=True)
class TrackedPlayer:
    """A featured player with optional rank, LP movement, and missing-LP display."""

    puuid: str
    riot_id: str
    server: str | None = None
    lp_change: str | None = None
    rank: RankSnapshot | None = None
    previous_rank: RankSnapshot | None = None
    show_lp_unavailable: bool = False


@dataclass(frozen=True)
class MatchAnnouncement:
    """Everything needed to publish or restore a completed match."""

    text: str
    outcome: str | None
    match: dict[str, Any]
    highlight_puuids: set[str]
    game_type: str = "lol"
    lp_changes: dict[str, str] = field(default_factory=dict)
    result_unavailable: bool = False


@dataclass(frozen=True)
class LiveGameAnnouncement:
    """A lobby announcement with its original ranked role prediction."""

    text: str
    game: dict[str, Any]
    highlight_puuids: set[str]
    game_type: str = "lol"
    predicted_positions: tuple[str, ...] = ()


def match_announcement_payload(announcement: MatchAnnouncement) -> dict[str, Any]:
    """Serialize the data needed to rebuild a completed-match view."""
    return {
        "text": announcement.text,
        "outcome": announcement.outcome,
        "match": announcement.match,
        "highlight_puuids": sorted(announcement.highlight_puuids),
        "game_type": announcement.game_type,
        "lp_changes": dict(announcement.lp_changes),
        "result_unavailable": announcement.result_unavailable,
    }


def live_game_announcement_payload(
    announcement: LiveGameAnnouncement,
) -> dict[str, Any]:
    """Serialize the data needed to rebuild a live-game view."""
    return {
        "text": announcement.text,
        "game": announcement.game,
        "highlight_puuids": sorted(announcement.highlight_puuids),
        "game_type": announcement.game_type,
        "predicted_positions": list(announcement.predicted_positions),
    }


def match_announcement_from_payload(payload: dict[str, Any]) -> MatchAnnouncement:
    """Restore a completed-match announcement from JSON state."""
    return MatchAnnouncement(
        text=str(payload.get("text", "")),
        outcome=payload.get("outcome"),
        match=payload.get("match", {}),
        highlight_puuids=set(payload.get("highlight_puuids", [])),
        game_type=str(payload.get("game_type", "lol")),
        lp_changes=dict(payload.get("lp_changes", {}) or {}),
        result_unavailable=bool(payload.get("result_unavailable", False)),
    )


def live_game_announcement_from_payload(
    payload: dict[str, Any],
) -> LiveGameAnnouncement:
    """Restore a live-game announcement from JSON state."""
    return LiveGameAnnouncement(
        text=str(payload.get("text", "")),
        game=payload.get("game", {}),
        highlight_puuids=set(payload.get("highlight_puuids", [])),
        game_type=str(payload.get("game_type", "lol")),
        predicted_positions=tuple(payload.get("predicted_positions") or ()),
    )
