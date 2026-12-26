"""Announcement value objects and their persistent JSON representation.

This module deliberately has no Discord, network, rendering, or storage
dependencies. Pollers and commands can exchange announcement data without
depending on the large presentation implementation in ``announce``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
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
class AccountSwitch:
    """The other accounts of one person that a match or live-game post can change to.

    ``recent_game`` is which of the chosen account's latest games to show, from 0. A
    live-game post does not use it.
    ``accounts`` holds ``(puuid, riot_id, is_main)`` rows, and ``puuid`` is the
    account the post was made for.
    """

    puuid: str
    recent_game: int
    accounts: tuple[tuple[str, str, bool], ...]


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
    account_switch: AccountSwitch | None = None


@dataclass(frozen=True)
class LiveGameAnnouncement:
    """A lobby announcement with its original ranked role prediction."""

    text: str
    game: dict[str, Any]
    highlight_puuids: set[str]
    game_type: str = "lol"
    predicted_positions: tuple[str, ...] = ()
    account_switch: AccountSwitch | None = None


def _switch_from_payload(payload: dict[str, Any]) -> AccountSwitch | None:
    """Restore the account dropdown's data, if the post had one."""
    switch = payload.get("account_switch")
    return AccountSwitch(
        str(switch["puuid"]), int(switch["recent_game"]),
        tuple((str(puuid), str(name), bool(main)) for puuid, name, main in switch["accounts"]),
    ) if switch else None


def match_announcement_payload(announcement: MatchAnnouncement) -> dict[str, Any]:
    """Serialize the data needed to rebuild a completed-match view."""
    switch = announcement.account_switch
    return {
        "text": announcement.text,
        "outcome": announcement.outcome,
        "match": announcement.match,
        "highlight_puuids": sorted(announcement.highlight_puuids),
        "game_type": announcement.game_type,
        "lp_changes": dict(announcement.lp_changes),
        "result_unavailable": announcement.result_unavailable,
        **({"account_switch": asdict(switch)} if switch else {}),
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
        **({"account_switch": asdict(announcement.account_switch)} if announcement.account_switch else {}),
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
        account_switch=_switch_from_payload(payload),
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
        account_switch=_switch_from_payload(payload),
    )
