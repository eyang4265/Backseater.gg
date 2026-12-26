"""Private runtime persistence for accounts and poller state.

Every writer goes through :func:`write_json`, which writes to a sibling temp
file, flushes it to disk, and renames, so a crash mid-write can't truncate a
state file. :func:`read_json` raises :class:`StateFileError` for a damaged file
rather than returning an empty default that the next save would write over it.
Persistent Discord component records are delegated to incremental SQLite
storage. Legacy ``json/`` files are copied into the gitignored runtime directory
on first use and retained only as migration backups.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, Sequence

from .state_files import (
    DATA_PATH,
    EMBED_BUTTON_STATE_PATH,
    GUILD_STATE_PATH,
    PROCESSED_MATCH_IDS_PATH,
    StateFileError,
    TFT_DATA_PATH,
    _write_lock,
    dedupe_tail,
    league_state_transaction,
    read_cache_json,
    read_json,
    tft_state_transaction,
    verify_state_files,
    write_json,
)
from .store_accounts import (
    Account,
    PARTYMATE_DATA_PATH,
    _teammate_puuid_cache,
    accounts_of,
    is_placeholder_key,
    load_accounts,
    load_partymates,
    load_teammates,
    load_tft_accounts,
    main_account,
    main_of_alt,
    migrate_accounts,
    remember_partymates,
    save_accounts,
    save_partymates,
    save_teammates,
    save_tft_accounts,
    teammate_puuids,
    tracked_puuids,
    update_accounts,
    update_teammates,
    update_tft_accounts,
)
from .store_tracker import (
    PlayerState,
    TftPlayerState,
    load_processed_match_ids,
    load_tft_tracker_state,
    load_tracker_state,
    remember_processed_match_ids,
    save_tft_tracker_state,
    save_tracker_state,
)
from .store_live import (
    load_live_game_messages,
    load_live_game_snapshots,
    load_live_game_state,
    load_tft_live_game_state,
    pop_live_game_messages,
    pop_live_game_snapshots,
    remember_live_game_message,
    remember_live_game_snapshot,
    save_live_game_state,
    save_tft_live_game_state,
)

LOGGER = logging.getLogger(__name__)

def _load_legacy_embed_button_states() -> list[dict[str, Any]]:
    """Read valid component records from the pre-SQLite JSON file."""
    raw = read_json(EMBED_BUTTON_STATE_PATH, [])
    if not isinstance(raw, list):
        return []
    return [
        entry
        for entry in raw
        if isinstance(entry, dict)
        and isinstance(entry.get("message_id"), int)
        and isinstance(entry.get("kind"), str)
        and isinstance(entry.get("payload"), dict)
    ]


def load_embed_button_states(
    kinds: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Load persistent views from SQLite, importing the legacy JSON once.

    ``kinds`` limits the result to those view kinds, such as ``("live_game",)``.

    The former JSON implementation rewrote every full Match-V5 payload for
    every new message.  Existing installations retain that file as a
    backward-compatible import source, while all current reads and writes are
    incremental SQLite operations. A damaged legacy file is logged and left in
    place, since it must not stop startup or polling.
    """
    from .match_cache import get_match_cache

    cache = get_match_cache()
    stored = cache.load_embed_button_states(kinds)
    # An empty filtered result is only a reason to import if nothing is stored.
    # Saved post matches mean the import already ran and its records expired.
    if stored or cache.has_embed_button_states():
        return stored

    try:
        legacy = _load_legacy_embed_button_states()
    except StateFileError as error:
        LOGGER.warning("Could not import legacy persistent views: %s", error)
        return []
    if legacy:
        imported = cache.import_embed_button_states(legacy)
        if imported:
            LOGGER.info("Imported %d legacy persistent view records into SQLite", imported)
            stored = cache.load_embed_button_states(kinds)
            if stored:
                return stored
    return [entry for entry in legacy if kinds is None or entry["kind"] in kinds]


def load_embed_button_state(message_id: int) -> dict[str, Any] | None:
    """Load one message's saved view, or ``None`` when there is no record."""
    from .match_cache import get_match_cache

    return get_match_cache().load_embed_button_state(message_id)


def remember_embed_button_state(
    message_id: int, channel_id: int, kind: str, payload: dict[str, Any]
) -> None:
    """Incrementally remember one persistent component view in SQLite."""
    from .match_cache import get_match_cache

    if get_match_cache().remember_embed_button_state(
        message_id, channel_id, kind, payload
    ):
        return

    # Preserve the old atomic JSON path as a degradation mode if SQLite is
    # corrupt or unavailable; persistence should fail soft, not kill a command.
    with _write_lock:
        try:
            states = _load_legacy_embed_button_states()
        except StateFileError as error:
            LOGGER.warning("Could not save persistent view %s: %s", message_id, error)
            return
        states = [entry for entry in states if entry.get("message_id") != message_id]
        states.append(
            {
                "message_id": message_id,
                "channel_id": channel_id,
                "kind": kind,
                "payload": payload,
            }
        )
        write_json(EMBED_BUTTON_STATE_PATH, states, indent=2)


def load_guild_channels() -> dict[str, int]:
    """Load guild channels."""
    raw = read_json(GUILD_STATE_PATH, {})
    if not isinstance(raw, dict):
        return {}
    result: dict[str, int] = {}
    for guild_id, entry in raw.items():
        channel_id = (
            entry.get("announcement_channel_id") if isinstance(entry, dict) else None
        )
        if isinstance(channel_id, int) and channel_id > 0:
            result[str(guild_id)] = channel_id
    return result


def save_guild_channels(channels: dict[str, int]) -> None:
    """Save guild channels."""
    write_json(
        GUILD_STATE_PATH,
        {
            guild_id: {"announcement_channel_id": channel_id}
            for guild_id, channel_id in channels.items()
        },
    )


def update_guild_channels(
    mutate: Callable[[dict[str, int]], None],
) -> dict[str, int]:
    """Atomically read, mutate, and persist per-guild announcement routes."""
    with _write_lock:
        channels = load_guild_channels()
        mutate(channels)
        save_guild_channels(channels)
        return channels


# Moved definitions stay importable from here.
__all__ = [
    "Account",
    "DATA_PATH",
    "PARTYMATE_DATA_PATH",
    "PROCESSED_MATCH_IDS_PATH",
    "PlayerState",
    "TFT_DATA_PATH",
    "TftPlayerState",
    "_teammate_puuid_cache",
    "accounts_of",
    "dedupe_tail",
    "is_placeholder_key",
    "league_state_transaction",
    "load_accounts",
    "load_embed_button_state",
    "load_embed_button_states",
    "load_guild_channels",
    "load_live_game_messages",
    "load_live_game_snapshots",
    "load_live_game_state",
    "load_partymates",
    "load_processed_match_ids",
    "load_teammates",
    "load_tft_accounts",
    "load_tft_live_game_state",
    "load_tft_tracker_state",
    "load_tracker_state",
    "main_account",
    "main_of_alt",
    "migrate_accounts",
    "pop_live_game_messages",
    "pop_live_game_snapshots",
    "read_cache_json",
    "remember_embed_button_state",
    "remember_live_game_message",
    "remember_live_game_snapshot",
    "remember_partymates",
    "remember_processed_match_ids",
    "save_accounts",
    "save_guild_channels",
    "save_live_game_state",
    "save_partymates",
    "save_teammates",
    "save_tft_accounts",
    "save_tft_live_game_state",
    "save_tft_tracker_state",
    "save_tracker_state",
    "teammate_puuids",
    "tft_state_transaction",
    "tracked_puuids",
    "update_accounts",
    "update_guild_channels",
    "update_teammates",
    "update_tft_accounts",
    "verify_state_files",
]
