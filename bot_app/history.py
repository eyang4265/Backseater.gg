"""Shared result rules and pure formatting for League match histories.

Every win/loss counter uses ``player_result`` so they agree on remakes, and every
displayed LP change uses ``format_lp_change``.
"""

from __future__ import annotations

from typing import Any, Mapping

from .queues import SOLO_QUEUE_ID, queue_name

# League games from before patch 26.1 are neither saved nor counted. Riot records patch
# 26.x as gameVersion 16.x, so this is Riot's major number, not the one players use.
OLDEST_GAME_VERSION_MAJOR = 16
# Match lists start here (2026-01-01 UTC, epoch seconds): just before patch 26.1, so
# older games are not listed, let alone downloaded, on every scan.
MATCH_LIST_START = 1767225600
# How reports over every counted game name that span.
HISTORY_LABEL = "Since patch 26.1"


def is_from_dropped_patch(match: Mapping[str, Any]) -> bool:
    """Return whether a League match is from before patch 26.1; unknown versions are not."""
    major = str((match.get("info") or {}).get("gameVersion") or "").strip().partition(".")[0]
    return major.isdecimal() and int(major) < OLDEST_GAME_VERSION_MAJOR


def is_remake(info: Mapping[str, Any]) -> bool:
    """Return whether Riot ended this League game as a remake.

    Riot's flag is the only definition. A length limit would also drop real games
    surrendered after three to five minutes.
    """
    return any(p.get("gameEndedInEarlySurrender") for p in info.get("participants") or ())


def remake_result(lp_change: int | None) -> bool | None:
    """Count a remake by its recorded LP: gained is a win, lost is a loss, else neither."""
    return lp_change > 0 if lp_change else None


def player_result(
    info: Mapping[str, Any], participant: Mapping[str, Any], lp_change: int | None = None
) -> bool | None:
    """Return True for a win, False for a loss, or None when the game does not count.

    Other games always follow Riot's win flag. ``lp_change`` is the change recorded
    for this player and game; see ``lp_history.remake_lp_changes``. Minimum lengths
    for build and lane statistics are separate filters that callers apply themselves.
    """
    if is_remake(info):
        return remake_result(lp_change)
    win = participant.get("win")
    return win if isinstance(win, bool) else None


def tft_result(participant: Mapping[str, Any]) -> bool | None:
    """Return whether a TFT placement is a top four, or None without a placement."""
    placement = int(participant.get("placement") or 0)
    return placement <= 4 if placement > 0 else None


def game_span(match: Mapping[str, Any]) -> tuple[int, int] | None:
    """Return a finished League match's start and end in ms, or None without an end.

    Games without results from Riot use their live lobby's start, else the estimated length.
    """
    info = match.get("info") or {}
    end = info.get("gameEndTimestamp")
    if not end:
        return None
    lobby = (match.get("liveGameSnapshot") or {}).get("game") or {}
    start = (info.get("gameStartTimestamp") or lobby.get("gameStartTime")
             or end - 1000 * (info.get("estimatedGameDuration") or 0))
    return int(min(start, end)), int(end)


def format_lp_change(delta: int, won: bool | None = None) -> str:
    """Sign a recorded LP change; a known zero shows -0 for a loss and +0 otherwise.

    Callers leave out unknown changes. Totals over several games have no single
    result, so they omit ``won``. In TFT, a top four is the win.
    """
    return "-0" if delta == 0 and won is False else f"{delta:+d}"


def result_label(
    info: Mapping[str, Any], participant: Mapping[str, Any], lp_change: int | None = None
) -> str:
    """Name the ``player_result``: Victory, Defeat, or Remake when a remake does not count."""
    result = player_result(info, participant, lp_change)
    if result is None:
        return "Remake" if is_remake(info) else "No result"
    return "Victory" if result else "Defeat"


def match_history_score(
    matches: list[dict[str, Any]], puuid: str, lp_changes: Mapping[str, int] | None = None
) -> tuple[int, int]:
    """Return the player's wins and losses, using recorded LP by match ID for remakes."""
    results = []
    for match in matches:
        info = match.get("info", {})
        participant = next(
            (entry for entry in info.get("participants", []) if entry.get("puuid") == puuid), None
        )
        if participant is not None:
            match_id = match.get("metadata", {}).get("matchId")
            results.append(player_result(info, participant, (lp_changes or {}).get(match_id)))
    return results.count(True), results.count(False)


def _format_duration(total_seconds: int) -> str:
    """Format duration."""
    minutes, seconds = divmod(max(int(total_seconds), 0), 60)
    return f"{minutes}:{seconds:02d}"


def format_match_history_line(
    info: dict[str, Any],
    participant: dict[str, Any],
    *,
    champion_label: str,
    time_label: str,
    lp_change: int | None = None,
    account: str | None = None,
) -> str:
    """Format one result with its recorded Ranked Solo/Duo LP change when available.

    ``account`` names the account that played it, in a list covering several.
    A remake with no recorded gain or loss is labelled Remake instead of a result.
    """
    cs = participant.get("totalMinionsKilled", 0) + participant.get(
        "neutralMinionsKilled", 0
    )
    result = player_result(info, participant, lp_change)
    outcome = result_label(info, participant, lp_change)
    if result is not None and info.get("queueId") == SOLO_QUEUE_ID and lp_change is not None:
        outcome += f" · {format_lp_change(lp_change, result)} LP"
    if account:
        outcome += f" · {account}"
    kda = f"{participant.get('kills', 0)}/{participant.get('deaths', 0)}/{participant.get('assists', 0)}"
    return (
        f"{ {True: '🟦', False: '🟥', None: '⬜'}[result]} **{champion_label}** — {outcome}\n"
        f"{queue_name(info.get('queueId'))} · {kda} · {cs} CS · "
        f"{_format_duration(info.get('gameDuration', 0))} · {time_label}"
    )
