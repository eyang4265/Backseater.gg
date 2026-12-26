"""Linked accounts, teammates, and party members."""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Iterable

from .config import DATA_DIR
from .state_files import (
    DATA_PATH,
    StateFileError,
    TEAMMATE_DATA_PATH,
    TFT_DATA_PATH,
    _league_state_lock,
    _tft_state_lock,
    _write_lock,
    read_json,
    write_json,
)

LOGGER = logging.getLogger(__name__)

PARTYMATE_DATA_PATH = DATA_DIR / "partymates.json"


def is_placeholder_key(key: str) -> bool:
    """True for a key that is no Discord ID, such as ``000000000000000001``.

    Real Discord IDs never start with a zero.
    """
    return not key or key.startswith("0")


@dataclass(frozen=True)
class Account:
    """One saved Riot account.

    ``discord_id`` is the key a tracked account and its LP history, rank, and
    live game are saved under. It is a Discord ID or a placeholder, and stays the
    same when the account gets an owner or becomes the main. For League accounts
    ``owner`` is the Discord user the account belongs to, or empty for nobody,
    and ``main`` marks the one account that user's lookups default to. Both are
    worked out from the key when they are not given.
    """

    discord_id: str
    puuid: str
    server: str
    riot_id: str
    owner: str | None = None
    main: bool | None = None

    def __post_init__(self) -> None:
        """Fill in the owner and main mark that the key alone implies."""
        if self.owner is None:
            key = self.discord_id
            object.__setattr__(self, "owner", "" if is_placeholder_key(key) else key)
        if self.main is None:
            object.__setattr__(self, "main", bool(self.owner))

    def to_json(self) -> dict[str, str]:
        """Return the identity fields shared by the League and TFT files."""
        return {"puuid": self.puuid, "server": self.server, "riotId": self.riot_id}


def accounts_of(accounts: dict[str, Account], owner: str | None) -> list[Account]:
    """One Discord user's League accounts: the main first, then oldest first."""
    if not owner:
        return []
    return sorted(
        (account for account in accounts.values() if account.owner == owner),
        key=lambda account: not account.main,
    )


def main_account(accounts: dict[str, Account], owner: str | None) -> Account | None:
    """The account one Discord user's lookups default to, if they have any."""
    return next(iter(accounts_of(accounts, owner)), None)


def main_of_alt(accounts: dict[str, Account], account: Account) -> Account | None:
    """The main an alt belongs to, or ``None`` for a main or unowned account."""
    return None if account.main else main_account(accounts, account.owner)


def _with_one_main_each(accounts: dict[str, Account]) -> dict[str, Account]:
    """Leave every owner exactly one main.

    The marked account wins, then the one saved under the owner's own Discord ID,
    then the oldest. This is also what picks the next main after a removal.
    """
    chosen: dict[str, tuple[tuple[bool, bool], str]] = {}
    for key, account in accounts.items():
        if account.owner:
            rank = (not account.main, key != account.owner)
            if account.owner not in chosen or rank < chosen[account.owner][0]:
                chosen[account.owner] = (rank, key)
    mains = {key for _rank, key in chosen.values()}
    return {
        key: account if account.main == (key in mains) else replace(account, main=key in mains)
        for key, account in accounts.items()
    }


def load_accounts() -> dict[str, Account]:
    """Every tracked League account, keyed by the ID its saved state uses.

    Files from before owners and mains were saved load the same way: each account
    belongs to the Discord ID it is keyed by and is that person's main.
    """
    raw = read_json(DATA_PATH, {})
    accounts: dict[str, Account] = {}
    for discord_id, entry in raw.items() if isinstance(raw, dict) else ():
        if not isinstance(entry, dict) or not entry.get("puuid"):
            LOGGER.warning("Skipping malformed account entry for %s", discord_id)
            continue
        accounts[str(discord_id)] = Account(
            discord_id=str(discord_id),
            puuid=entry["puuid"],
            server=entry.get("server") or "NA1",
            riot_id=entry.get("riotId") or "Unknown player",
            owner=str(entry["owner"] or "") if "owner" in entry else None,
            main=bool(entry["main"]) if "main" in entry else None,
        )
    return _with_one_main_each(accounts)


def _is_old_format(raw: object) -> bool:
    """Whether any saved entry predates the owner and main marks."""
    return isinstance(raw, dict) and any(
        isinstance(entry, dict) and not {"owner", "main"} <= set(entry) for entry in raw.values()
    )


def _back_up_accounts() -> None:
    """Keep an exact private copy of the account file beside it."""
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    backup = DATA_PATH.with_name(f"{DATA_PATH.stem}.before-main-alts-{stamp}.json")
    temporary = backup.with_suffix(".json.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(DATA_PATH.read_bytes())
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(backup)
    LOGGER.info("Backed up the account list to %s", backup.name)


def migrate_accounts() -> bool:
    """Save an owner and main mark on every account once; return whether it did.

    A damaged entry stops the migration, since saving would drop it. The file is
    replaced whole after its backup exists, so an interruption leaves the old file.
    """
    with _league_state_lock, _write_lock:
        raw = read_json(DATA_PATH, {})
        if not _is_old_format(raw):
            return False
        accounts = load_accounts()
        if len(accounts) != len(raw):
            raise StateFileError(f"{DATA_PATH.name} has a damaged entry; nothing was changed")
        save_accounts(accounts)
        return True


def save_accounts(accounts: dict[str, Account]) -> None:
    """Save tracked accounts and retire any matching inferred partymates.

    A file in the old format is backed up before it is replaced.
    """
    with _league_state_lock, _write_lock:
        if _is_old_format(read_json(DATA_PATH, {})):
            _back_up_accounts()
        write_json(
            DATA_PATH,
            {
                key: {**account.to_json(), "owner": account.owner, "main": account.main}
                for key, account in _with_one_main_each(accounts).items()
            },
            indent=4,
        )
        LOGGER.info("Saved %d tracked accounts", len(accounts))
        _tracked_puuid_cache.invalidate()
        _prune_partymates()


def load_teammates() -> dict[str, Account]:
    """Every ``/teammate`` PUUID, keyed by PUUID.

    Teammates are not tracked accounts: the pollers never fetch their games
    and they never trigger an announcement of their own.  They exist only so
    that a completed-match announcement or ``/match`` for a tracked account
    account also bolds a teammate who happened to share that lobby.  The
    ``discord_id`` field is optional — it is only set when ``/teammate`` was
    told which Discord user the PUUID belongs to — and is left blank
    otherwise.
    """
    raw = read_json(TEAMMATE_DATA_PATH, {})
    teammates: dict[str, Account] = {}
    for puuid, entry in raw.items() if isinstance(raw, dict) else ():
        if not isinstance(entry, dict) or not puuid:
            LOGGER.warning("Skipping malformed teammates.json entry for %s", puuid)
            continue
        discord_id = entry.get("discordId")
        teammates[str(puuid)] = Account(
            discord_id=str(discord_id) if discord_id else "",
            puuid=str(puuid),
            server=entry.get("server") or "NA1",
            riot_id=entry.get("riotId") or "Unknown teammate",
        )
    return teammates


def save_teammates(teammates: dict[str, Account]) -> None:
    """Persist teammates and retire matching inferred partymates atomically."""
    with _league_state_lock, _write_lock:
        write_json(
            TEAMMATE_DATA_PATH,
            {
                account.puuid: {
                    "server": account.server,
                    "riotId": account.riot_id,
                    **({"discordId": account.discord_id} if account.discord_id else {}),
                }
                for account in teammates.values()
            },
            indent=4,
        )
        LOGGER.info("Saved %d teammate PUUIDs", len(teammates))
        _teammate_puuid_cache.invalidate()
        _prune_partymates()


def update_teammates(
    mutate: Callable[[dict[str, Account]], None],
) -> dict[str, Account]:
    """Atomically read, mutate, and persist the teammate PUUID registry."""
    with _league_state_lock, _write_lock:
        teammates = load_teammates()
        mutate(teammates)
        save_teammates(teammates)
        return teammates


def _load_partymate_registry() -> dict[str, Account]:
    """Read raw inferred identities, including any legacy registry overlaps.

    The teammate-compatible identity format retains server and Riot ID, with
    an optional Discord ID. Membership is historical inferred evidence only;
    it never confirms a current party or initiates independent account polling.
    """
    raw = read_json(PARTYMATE_DATA_PATH, {})
    partymates: dict[str, Account] = {}
    for puuid, entry in raw.items() if isinstance(raw, dict) else ():
        if not isinstance(entry, dict) or not puuid:
            LOGGER.warning("Skipping malformed partymates.json entry for %s", puuid)
            continue
        discord_id = entry.get("discordId")
        partymates[str(puuid)] = Account(
            discord_id=str(discord_id) if discord_id else "",
            puuid=str(puuid),
            server=entry.get("server") or "NA1",
            riot_id=entry.get("riotId") or "Unknown partymate",
        )
    return partymates


def _partymate_exclusions() -> set[str]:
    """PUUIDs belonging to explicitly tracked or teammate identities."""
    return {
        account.puuid
        for account in (
            *load_accounts().values(), *load_tft_accounts().values(),
            *load_teammates().values(),
        )
    }


def load_partymates() -> dict[str, Account]:
    """Return inferred identities excluding tracked accounts and teammates.

    Reads without the League state lock, which a poll holds during its Riot
    requests. Files are replaced whole, so a reader never sees half of one.
    Callers that write the result back must hold ``league_state_transaction``.
    """
    excluded = _partymate_exclusions()
    return {p: a for p, a in _load_partymate_registry().items() if p not in excluded}


def _prune_partymates() -> None:
    """Retire stored overlaps after account registration without blocking it."""
    try:
        raw = _load_partymate_registry()
        excluded = _partymate_exclusions()
        if excluded.intersection(raw):
            save_partymates(raw)
    except (OSError, StateFileError):
        LOGGER.warning("Could not prune registered identities from partymates", exc_info=True)


def save_partymates(partymates: dict[str, Account]) -> None:
    """Persist inferred identities atomically, excluding tracked/teammate PUUIDs."""
    with _league_state_lock, _write_lock:
        excluded = _partymate_exclusions()
        partymates = {a.puuid: a for a in partymates.values() if a.puuid not in excluded}
        write_json(
            PARTYMATE_DATA_PATH,
            {
                account.puuid: {
                    "server": account.server,
                    "riotId": account.riot_id,
                    **({"discordId": account.discord_id} if account.discord_id else {}),
                }
                for account in partymates.values()
            },
            indent=4,
        )
        LOGGER.info("Saved %d partymate PUUIDs", len(partymates))


def remember_partymates(accounts: Iterable[Account]) -> dict[str, Account]:
    """Merge detected identities without losing records or rewriting unchanged data.

    Preserve known Discord IDs and Riot IDs when a later lobby lacks them.
    Tracked/teammate identities are excluded, including legacy overlaps.
    Concurrent detections and registrations share the League state lock.
    """
    with _league_state_lock, _write_lock:
        previous = _load_partymate_registry()
        excluded = _partymate_exclusions()
        partymates = {p: a for p, a in previous.items() if p not in excluded}
        for account in accounts:
            if not account.puuid or not account.server or account.puuid in excluded:
                continue
            existing = partymates.get(account.puuid)
            partymates[account.puuid] = Account(
                discord_id=account.discord_id or (existing.discord_id if existing else ""),
                puuid=account.puuid,
                server=account.server,
                riot_id=account.riot_id or (existing.riot_id if existing else "Unknown partymate"),
            )
        if partymates != previous:
            save_partymates(partymates)
        return partymates


def load_tft_accounts() -> dict[str, Account]:
    """Every separately linked TFT account, keyed by Discord id."""
    raw = read_json(TFT_DATA_PATH, {})
    accounts: dict[str, Account] = {}
    for discord_id, entry in raw.items() if isinstance(raw, dict) else ():
        if not isinstance(entry, dict) or not entry.get("puuid"):
            LOGGER.warning("Skipping malformed TFT account entry for %s", discord_id)
            continue
        accounts[str(discord_id)] = Account(
            discord_id=str(discord_id),
            puuid=entry["puuid"],
            server=entry.get("server") or "NA1",
            riot_id=entry.get("riotId") or "Unknown TFT player",
        )
    return accounts


def save_tft_accounts(accounts: dict[str, Account]) -> None:
    """Atomically save the independent TFT account registry."""
    write_json(
        TFT_DATA_PATH,
        {discord_id: account.to_json() for discord_id, account in accounts.items()},
        indent=4,
    )
    LOGGER.info("Saved %d tracked TFT accounts", len(accounts))


def update_tft_accounts(
    mutate: Callable[[dict[str, Account]], None],
) -> dict[str, Account]:
    """Atomically read, mutate, and persist the TFT account registry."""
    with _tft_state_lock, _write_lock:
        accounts = load_tft_accounts()
        mutate(accounts)
        save_tft_accounts(accounts)
        return accounts


def update_accounts(mutate: Callable[[dict[str, Account]], None]) -> dict[str, Account]:
    """Atomically read, mutate, and persist the tracked-account registry."""
    with _league_state_lock, _write_lock:
        accounts = load_accounts()
        mutate(accounts)
        accounts = _with_one_main_each(accounts)
        save_accounts(accounts)
        return accounts


class _TrackedPuuidCache:
    """Caches the tracked-puuid set, invalidated by the registry's mtime.

    Column builders ask for this once per participant; without the cache that
    was a JSON parse per player per embed.
    """

    def __init__(self) -> None:
        """Initialize the instance."""
        self._lock = threading.Lock()
        self._mtime: float | None = None
        self._puuids: frozenset[str] = frozenset()
        self.complete = False  # Whether every saved entry could be read.

    def get(self) -> frozenset[str]:
        """Return get."""
        try:
            mtime = DATA_PATH.stat().st_mtime
        except OSError:
            return frozenset()
        with self._lock:
            if mtime != self._mtime:
                accounts = load_accounts()
                self.complete = len(accounts) == len(read_json(DATA_PATH, {}))
                self._puuids = frozenset(a.puuid for a in accounts.values())
                self._mtime = mtime
            return self._puuids

    def invalidate(self) -> None:
        """Handle invalidate."""
        with self._lock:
            self._mtime = None
            self._puuids = frozenset()


_tracked_puuid_cache = _TrackedPuuidCache()


class _TeammatePuuidCache:
    """Caches the teammate-puuid set, invalidated by teammates.json's mtime."""

    def __init__(self) -> None:
        """Initialize the instance."""
        self._lock = threading.Lock()
        self._mtime: float | None = None
        self._puuids: frozenset[str] = frozenset()

    def get(self) -> frozenset[str]:
        """Return the cached teammate puuid set, refreshing on file change."""
        try:
            mtime = TEAMMATE_DATA_PATH.stat().st_mtime
        except OSError:
            return frozenset()
        with self._lock:
            if mtime != self._mtime:
                self._puuids = frozenset(load_teammates())
                self._mtime = mtime
            return self._puuids

    def invalidate(self) -> None:
        """Drop the cached set so the next read reloads from disk."""
        with self._lock:
            self._mtime = None
            self._puuids = frozenset()


_teammate_puuid_cache = _TeammatePuuidCache()


def tracked_puuids() -> frozenset[str]:
    """PUUIDs of every tracked account, used to bold them in lobbies."""
    return _tracked_puuid_cache.get()


def puuids_to_save() -> frozenset[str] | None:
    """Tracked mains and alts, whose games are saved, or ``None`` when that is uncertain.

    A missing, empty, damaged, or partly readable account list is uncertain, and then
    every game is saved rather than risk losing one.
    """
    try:
        puuids = tracked_puuids()
    except StateFileError:
        return None
    return puuids if puuids and _tracked_puuid_cache.complete else None


def teammate_puuids() -> frozenset[str]:
    """Puuids added through ``/teammate``.

    Bolded in completed-match announcements and ``/match`` alongside real
    tracked players, but only when the same lobby also holds a registered
    account — a teammate never surfaces a match on their own.
    """
    return _teammate_puuid_cache.get()


def puuid_for_discord_id(discord_id: int | str) -> str | None:
    """The PUUID of a Discord user's main account."""
    account = main_account(load_accounts(), str(discord_id))
    return account.puuid if account else None
