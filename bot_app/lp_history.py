"""Queries over persisted LP history; no Riot requests required."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .daily_summary import announced_lp_changes
from .queues import SOLO_QUEUE_ID
from .store import (
    PlayerState, league_state_transaction, load_accounts, load_tft_accounts,
    load_tft_tracker_state, load_tracker_state, tft_state_transaction,
)

LOGGER = logging.getLogger(__name__)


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


def solo_match_lp_changes(puuid: str, match_ids: list[str]) -> dict[str, int]:
    """Look up Solo/Duo deltas for the selected player, including tracked teammates."""
    with league_state_transaction():
        account = next((a for a in load_accounts().values() if a.puuid == puuid), None)
        states = load_tracker_state()
        linked = states.get(account.discord_id) if account else None
        teammate = states.get(f"teammate:{puuid}")
        entries = [entry for state in (linked, teammate) if state
                   for entry in state.history.get(SOLO_QUEUE_ID, [])]
    return _match_lp_changes(entries, puuid, match_ids, "lol")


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


def since_local_midnight(
    state: PlayerState,
    queue_id: int,
    timezone_name: str,
    *,
    now: datetime | None = None,
) -> list[dict]:
    """Return queue history recorded since the current local day began."""
    return since_local_days(state, queue_id, timezone_name, days=1, now=now)


def since_local_days(
    state: PlayerState,
    queue_id: int,
    timezone_name: str,
    *,
    days: int,
    now: datetime | None = None,
) -> list[dict]:
    """Return history from today and the preceding local calendar days."""
    if days < 1:
        raise ValueError("days must be at least 1")
    zone = ZoneInfo(timezone_name)
    current = now.astimezone(zone) if now else datetime.now(zone)
    local_midnight = current.replace(hour=0, minute=0, second=0, microsecond=0)
    cutoff = (local_midnight - timedelta(days=days - 1)).timestamp()
    entries = [
        entry
        for entry in state.history.get(queue_id, [])
        if entry.get("t", 0) >= cutoff
    ]
    LOGGER.debug(
        "LP history for %s local day(s) (%s, queue_id=%s): %s entries",
        days,
        timezone_name,
        queue_id,
        len(entries),
    )
    return entries


def summarize(entries: list[dict]) -> LpSummary:
    """Summarize summarize."""
    attributed_deltas = [
        (entry, int(entry["d"])) for entry in entries if entry.get("d") is not None
    ]
    gains = [delta for _, delta in attributed_deltas if delta > 0]
    losses = [delta for _, delta in attributed_deltas if delta < 0]
    LOGGER.debug(
        "Summarizing %s LP entries (%s attributed)", len(entries), len(attributed_deltas)
    )
    return LpSummary(
        net=sum(delta for _, delta in attributed_deltas),
        wins=sum(entry.get("w") is True for entry, _ in attributed_deltas),
        losses=sum(entry.get("w") is False for entry, _ in attributed_deltas),
        unattributed=sum(entry.get("d") is None for entry in entries),
        biggest_gain=max(gains, default=None),
        biggest_loss=min(losses, default=None),
    )


def summary_text(summary: LpSummary) -> str:
    """Handle text."""
    sign = "+" if summary.net >= 0 else ""
    lines = [
        f"**Net LP:** {sign}{summary.net}",
        f"**Record:** {summary.wins}W–{summary.losses}L ({summary.games} attributed games)",
    ]
    if summary.biggest_gain is not None:
        lines.append(f"**Biggest gain:** +{summary.biggest_gain} LP")
    if summary.biggest_loss is not None:
        lines.append(f"**Biggest loss:** {summary.biggest_loss} LP")
    return "\n".join(lines)
