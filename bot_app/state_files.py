"""Paths, locks, and crash-safe JSON files for the bot's saved state."""

from __future__ import annotations

import logging
import json
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable

from .config import DATA_DIR, JSON_DIR, migrate_legacy_runtime_file

LOGGER = logging.getLogger(__name__)

DATA_PATH = DATA_DIR / "accounts.json"

TFT_DATA_PATH = DATA_DIR / "tft_accounts.json"

TEAMMATE_DATA_PATH = DATA_DIR / "teammates.json"

TRACKER_STATE_PATH = DATA_DIR / "match_tracker_state.json"

PROCESSED_MATCH_IDS_PATH = DATA_DIR / "processed_match_ids.json"

TFT_TRACKER_STATE_PATH = DATA_DIR / "tft_match_tracker_state.json"

LIVE_GAME_STATE_PATH = DATA_DIR / "live_game_state.json"

LIVE_GAME_MESSAGE_PATH = DATA_DIR / "live_game_messages.json"

LIVE_GAME_SNAPSHOT_PATH = DATA_DIR / "live_game_snapshots.json"

TFT_LIVE_GAME_STATE_PATH = DATA_DIR / "tft_live_game_state.json"

GUILD_STATE_PATH = DATA_DIR / "guilds.json"

EMBED_BUTTON_STATE_PATH = DATA_DIR / "embed_button_state.json"

_LEGACY_RUNTIME_PATHS = {
    DATA_PATH: JSON_DIR / "data.json",
    TFT_DATA_PATH: JSON_DIR / "tft_data.json",
    TEAMMATE_DATA_PATH: JSON_DIR / "teammates.json",
    TRACKER_STATE_PATH: JSON_DIR / "match_tracker_state.json",
    TFT_TRACKER_STATE_PATH: JSON_DIR / "tft_match_tracker_state.json",
    LIVE_GAME_STATE_PATH: JSON_DIR / "live_game_state.json",
    LIVE_GAME_MESSAGE_PATH: JSON_DIR / "live_game_messages.json",
    TFT_LIVE_GAME_STATE_PATH: JSON_DIR / "tft_live_game_state.json",
    GUILD_STATE_PATH: JSON_DIR / "guilds.json",
    EMBED_BUTTON_STATE_PATH: JSON_DIR / "embed_button_state.json",
}

_write_lock = threading.RLock()

_league_state_lock = threading.RLock()

_tft_state_lock = threading.RLock()


@contextmanager
def league_state_transaction():
    """Serialize a complete League state read-modify-write operation."""
    with _league_state_lock:
        yield


@contextmanager
def tft_state_transaction():
    """Serialize a complete TFT state read-modify-write operation."""
    with _tft_state_lock:
        yield


class StateFileError(RuntimeError):
    """A saved state file exists but cannot be read safely."""


def read_json(path: Path, default: Any) -> Any:
    """Read saved state, using ``default`` only when the file does not exist.

    Raises :class:`StateFileError` for a damaged or unreadable file, leaving it
    untouched for repair. Use :func:`read_cache_json` for disposable files.
    """
    legacy = _LEGACY_RUNTIME_PATHS.get(path)
    if legacy is not None:
        migrate_legacy_runtime_file(path, legacy)
    try:
        with path.open(encoding="utf-8") as handle:
            payload = json.load(handle)
            LOGGER.debug("Read %s", path)
            return payload
    except FileNotFoundError:
        LOGGER.debug("%s does not exist; using default", path)
        return default
    except (json.JSONDecodeError, OSError, ValueError) as error:
        raise StateFileError(f"{path.name} is unreadable: {error}") from error


def read_cache_json(path: Path, default: Any) -> Any:
    """Read a file that can be rebuilt, treating a damaged one as missing."""
    try:
        return read_json(path, default)
    except StateFileError as error:
        LOGGER.warning("%s; using default", error)
        return default


_verified_state_files: dict[Path, tuple[int, int]] = {}


def verify_state_files(extra_paths: Iterable[Path] = ()) -> None:
    """Raise :class:`StateFileError` if a file polling depends on is damaged.

    Pollers call this before collecting. Collection records a game as handled
    before it is posted, so finding the damage any later would lose the post.
    Files unchanged since their last successful check are not parsed again.
    """
    for path in (
        DATA_PATH,
        TFT_DATA_PATH,
        TEAMMATE_DATA_PATH,
        TRACKER_STATE_PATH,
        PROCESSED_MATCH_IDS_PATH,
        TFT_TRACKER_STATE_PATH,
        LIVE_GAME_STATE_PATH,
        LIVE_GAME_MESSAGE_PATH,
        LIVE_GAME_SNAPSHOT_PATH,
        GUILD_STATE_PATH,
        *extra_paths,
    ):
        try:
            status = path.stat()
            signature = (status.st_mtime_ns, status.st_size)
        except OSError:
            signature = None
        if signature is not None and _verified_state_files.get(path) == signature:
            continue
        read_json(path, None)
        if signature is not None:
            _verified_state_files[path] = signature


def write_json(path: Path, payload: Any, *, indent: int = 2) -> None:
    """Atomically replace ``path`` with ``payload``, flushed to disk first."""
    temporary = path.with_suffix(path.suffix + ".tmp")
    with _write_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=indent)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
        LOGGER.debug("Wrote %s", path)


def dedupe_tail(ids: Iterable[str], limit: int | None = None) -> list[str]:
    """De-duplicate ids in order, optionally keeping only the last ``limit``.

    The previous implementation sliced a ``set``, whose iteration order is
    unrelated to recency — so trimming could discard the *newest* ids and let
    already-announced matches be re-announced later.
    """
    seen: set[str] = set()
    ordered: list[str] = []
    for match_id in ids:
        if match_id not in seen:
            seen.add(match_id)
            ordered.append(match_id)
    return ordered[-limit:] if limit is not None else ordered
