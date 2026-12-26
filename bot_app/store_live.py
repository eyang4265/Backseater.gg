"""Live-game polling state, posted messages, and lobby snapshots."""

from __future__ import annotations

from typing import Any, Iterable

from .state_files import (
    LIVE_GAME_MESSAGE_PATH,
    LIVE_GAME_SNAPSHOT_PATH,
    LIVE_GAME_STATE_PATH,
    TFT_LIVE_GAME_STATE_PATH,
    _write_lock,
    read_json,
    write_json,
)

def load_live_game_state() -> dict[str, str]:
    """Tracked Discord id -> the live game it is currently in.

    The live poller retires an entry as soon as the player is confirmed to be
    in no game, so this maps only to lobbies still in progress.
    """
    raw = read_json(LIVE_GAME_STATE_PATH, {})
    if not isinstance(raw, dict):
        return {}
    return {
        str(discord_id): str(game_id) for discord_id, game_id in raw.items() if game_id
    }


def save_live_game_state(state: dict[str, str]) -> None:
    """Save live game state."""
    write_json(LIVE_GAME_STATE_PATH, state)


def load_live_game_messages() -> dict[str, list[list[int]]]:
    """Live-game key (``platform:gameId``) -> the ``[channel_id, message_id]``
    pairs of every automatic live-game announcement posted for that lobby.

    These records let the match poller delete the "in a live game" post once the
    game is over. ``/live-game`` responses are deliberately never recorded here.
    """
    raw = read_json(LIVE_GAME_MESSAGE_PATH, {})
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, list[list[int]]] = {}
    for key, pairs in raw.items():
        if not isinstance(pairs, list):
            continue
        valid = [
            [int(pair[0]), int(pair[1])]
            for pair in pairs
            if isinstance(pair, (list, tuple))
            and len(pair) == 2
            and all(isinstance(part, int) for part in pair)
        ]
        if valid:
            cleaned[str(key)] = valid
    return cleaned


def save_live_game_messages(records: dict[str, list[list[int]]]) -> None:
    """Atomically persist the posted live-game announcement message records."""
    write_json(LIVE_GAME_MESSAGE_PATH, records)


def load_live_game_snapshots() -> dict[str, dict[str, Any]]:
    """Live-game key -> shared announcement payload captured when it was posted."""
    raw = read_json(LIVE_GAME_SNAPSHOT_PATH, {})
    if not isinstance(raw, dict):
        return {}
    return {
        str(key): payload
        for key, payload in raw.items()
        if isinstance(payload, dict)
        and isinstance(payload.get("game"), dict)
        and isinstance(payload.get("highlight_puuids"), list)
    }


def remember_live_game_snapshot(game_key: str, payload: dict[str, Any]) -> None:
    """Persist the live payload needed if Match-V5 later denies the result."""
    if not isinstance(payload.get("game"), dict):
        return
    with _write_lock:
        snapshots = load_live_game_snapshots()
        snapshots.pop(game_key, None)
        snapshots[game_key] = payload
        write_json(LIVE_GAME_SNAPSHOT_PATH, snapshots)


def pop_live_game_snapshots(game_keys: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Remove and return stored live announcement payloads for ``game_keys``."""
    wanted = {str(key) for key in game_keys}
    if not wanted:
        return {}
    with _write_lock:
        snapshots = load_live_game_snapshots()
        popped = {
            key: snapshots.pop(key)
            for key in wanted
            if key in snapshots
        }
        if popped:
            write_json(LIVE_GAME_SNAPSHOT_PATH, snapshots)
        return popped


def remember_live_game_message(
    game_key: str, channel_id: int, message_id: int
) -> None:
    """Record one posted live-game announcement message under its lobby key."""
    if not (isinstance(channel_id, int) and isinstance(message_id, int)):
        return
    with _write_lock:
        records = load_live_game_messages()
        pairs = records.pop(game_key, [])
        if [channel_id, message_id] not in pairs:
            pairs.append([channel_id, message_id])
        records[game_key] = pairs
        save_live_game_messages(records)


def pop_live_game_messages(game_keys: Iterable[str]) -> list[tuple[int, int]]:
    """Remove and return every ``(channel_id, message_id)`` recorded for ``game_keys``."""
    wanted = {str(key) for key in game_keys}
    if not wanted:
        return []
    with _write_lock:
        records = load_live_game_messages()
        popped: list[tuple[int, int]] = []
        changed = False
        for key in wanted:
            for channel_id, message_id in records.pop(key, []):
                popped.append((channel_id, message_id))
                changed = True
        if changed:
            save_live_game_messages(records)
        return popped


def load_tft_live_game_state() -> dict[str, str]:
    """Tracked Discord id -> the TFT lobby most recently announced for it."""
    raw = read_json(TFT_LIVE_GAME_STATE_PATH, {})
    if not isinstance(raw, dict):
        return {}
    return {
        str(discord_id): str(game_id) for discord_id, game_id in raw.items() if game_id
    }


def save_tft_live_game_state(state: dict[str, str]) -> None:
    """Atomically save TFT live-lobby deduplication state."""
    write_json(TFT_LIVE_GAME_STATE_PATH, state)
