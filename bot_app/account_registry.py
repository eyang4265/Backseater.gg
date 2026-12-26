"""Self-service tracked-account registry operations."""

from __future__ import annotations

import logging
from dataclasses import replace

from .ranks import fetch_ranks
from .routing import lookup_platforms, not_found_text
from .riot import RiotAPIError, find_puuid, get_client
from .store import (
    Account,
    PlayerState,
    accounts_of,
    is_placeholder_key,
    league_state_transaction,
    load_accounts,
    load_live_game_state,
    load_tft_accounts,
    load_tracker_state,
    main_account,
    save_live_game_state,
    remember_processed_match_ids,
    save_tracker_state,
    update_accounts,
    update_teammates,
)
from .tracker import MATCH_LOOKBACK

LOGGER = logging.getLogger(__name__)

MAX_ACCOUNTS_PER_PERSON = 3


class RegistryError(RuntimeError):
    pass


class DuplicateAccountError(RegistryError):
    def __init__(self, owner_discord_id: str) -> None:
        """Initialize the instance."""
        self.owner_discord_id = owner_discord_id
        super().__init__(
            f"That Riot account is already tracked by <@{owner_discord_id}>."
        )

    def __str__(self) -> str:
        """Return the human-readable representation."""
        return str(self.args[0])


def _next_unlinked_key(accounts: dict[str, Account], *also_used) -> str:
    """Smallest free 18-digit placeholder key, for an unowned account or an alt.

    ``also_used`` holds other ID collections to avoid, such as TFT registrations
    and saved histories, so an account never takes over someone else's records.
    """
    used = set(accounts).union(*also_used)
    index = 1
    while f"{index:018d}" in used:
        index += 1
    return f"{index:018d}"


def _archive_key(identity: str) -> str:
    """Where the LP history of an account that is no longer tracked is kept."""
    return f"removed:{identity}"


def _forget_state(*keys: str) -> None:
    """Drop saved state that already has a copy under the account's current key."""
    state, live = load_tracker_state(), load_live_game_state()
    if any(key in state for key in keys):
        save_tracker_state({key: value for key, value in state.items() if key not in keys})
    if any(key in live for key in keys):
        save_live_game_state({key: value for key, value in live.items() if key not in keys})


def _check_room(accounts: dict[str, Account], owner: str) -> None:
    """Refuse a fourth account for one person."""
    if len(accounts_of(accounts, owner)) >= MAX_ACCOUNTS_PER_PERSON:
        raise RegistryError(
            f"<@{owner}> already has {MAX_ACCOUNTS_PER_PERSON} League accounts. "
            "Remove one with `/account remove` first."
        )


def _give_to(accounts: dict[str, Account], key: str, owner: str) -> str:
    """Set a tracked account's owner in place and return the key it ends up under.

    LP history, rank, and live-game state stay with the account. Only an account
    saved under its previous owner's Discord ID gets a new key, because that ID
    must keep meaning that person; its state is copied there first, so stopping
    halfway loses nothing.
    """
    account = accounts[key]
    if account.owner == owner:
        return key
    _check_room(accounts, owner)
    is_first = not accounts_of(accounts, owner)
    new_key = key
    if not is_placeholder_key(key):
        state, live = load_tracker_state(), load_live_game_state()
        new_key = owner if owner not in accounts else _next_unlinked_key(
            accounts, state, load_tft_accounts()
        )
        if key in state:
            state[new_key] = state[key]
            save_tracker_state(state)
        if key in live:
            live[new_key] = live[key]
            save_live_game_state(live)
        accounts.pop(key)
    accounts[new_key] = replace(account, discord_id=new_key, owner=owner, main=is_first)
    return new_key


def link_account(
    puuid: str, owner: int | str, *, main: bool = False, allow_reassign: bool = False
) -> Account:
    """Give an account that is already tracked to a Discord user, without Riot calls.

    Its history and tracking continue unchanged. A person's first account becomes
    their main, and ``main`` makes this one the main either way.
    """
    owner = str(owner)
    key = ""
    before = ""

    def mutate(accounts: dict[str, Account]) -> None:
        """Set the owner, and the main when asked."""
        nonlocal key, before
        before = next((k for k, item in accounts.items() if item.puuid == puuid), "")
        if not before:
            raise RegistryError("That account is not tracked.")
        current = accounts[before].owner
        if current and current != owner and not allow_reassign:
            raise DuplicateAccountError(current)
        key = _give_to(accounts, before, owner)
        if main:
            _mark_main(accounts, owner, key)

    with league_state_transaction():
        account = update_accounts(mutate)[key]
        if key != before:
            _forget_state(before)
    LOGGER.info("Linked %s to discord_id=%s", account.riot_id, owner)
    return account


def _mark_main(accounts: dict[str, Account], owner: str, key: str) -> None:
    """Mark one of a person's accounts as the main and the others as alts."""
    for account in accounts_of(accounts, owner):
        accounts[account.discord_id] = replace(account, main=account.discord_id == key)


def set_main_account(owner: int | str, puuid: str) -> Account:
    """Choose which of a person's accounts their lookups default to.

    Only the marks change, so each account keeps its own saved history.
    """
    owner = str(owner)

    def mutate(accounts: dict[str, Account]) -> None:
        """Move the main mark."""
        chosen = next((a for a in accounts_of(accounts, owner) if a.puuid == puuid), None)
        if chosen is None:
            raise RegistryError("That account is not linked to this person.")
        _mark_main(accounts, owner, chosen.discord_id)

    account = main_account(update_accounts(mutate), owner)
    assert account is not None
    LOGGER.info("Main account for discord_id=%s is now %s", owner, account.riot_id)
    return account


def track_account(
    discord_id: int | str | None,
    summoner: str,
    tag: str,
    server: str,
    *,
    allow_reassign: bool = False,
    max_accounts: int = 25,
) -> Account:
    """Resolve an account and track it, or link it if it is already tracked.

    ``server`` only picks which platform is checked first; NA, EUW, and KR are
    always swept afterwards, and the account is stored on whichever platform
    summoner-v4 says actually hosts it rather than on whichever regional
    account-v1 route happened to answer first.

    ``discord_id`` may be ``None`` for an account that belongs to nobody. A
    person's first account is their main and later ones are alts, up to
    ``MAX_ACCOUNTS_PER_PERSON``. An account that is already tracked keeps its LP
    history, rank, and live game, and only its owner, name, and server change.
    One that was tracked before gets its saved history back. For a new account,
    recent ids enter the permanent global ledger, preventing registration from
    backfilling announcements.
    """
    LOGGER.info("Tracking account request: discord_id=%s summoner=%s#%s", discord_id, summoner, tag)
    client = get_client()
    candidates = lookup_platforms(server)
    LOGGER.debug("Sweeping candidate platforms=%s", candidates)
    puuid = find_puuid(client, summoner, tag, server)
    if not puuid:
        LOGGER.info("Account lookup failed for %s#%s across %s", summoner, tag, candidates)
        raise RegistryError(not_found_text(summoner, tag, server))
    server = client.home_platform(puuid, candidates) or candidates[0]
    riot_id = client.riot_id(puuid, server) or f"{summoner}#{tag}"
    LOGGER.debug("Resolved home platform=%s riot_id=%s", server, riot_id)
    already_tracked = any(item.puuid == puuid for item in load_accounts().values())
    match_ids: list[str] = []
    ranks = None
    if not already_tracked:
        try:
            match_ids = client.match_ids(puuid, server, count=MATCH_LOOKBACK)
        except RiotAPIError as error:
            LOGGER.info("Failed to seed recent matches for %s: %s", riot_id, error)
            raise RegistryError(f"Could not seed recent matches: {error}") from error
        LOGGER.debug("Seeded %d recent match ids for %s", len(match_ids), riot_id)
        ranks = fetch_ranks(puuid, server)
    owner = "" if discord_id is None else str(discord_id)
    key = before = ""

    def mutate(accounts: dict[str, Account]) -> None:
        """Update the tracked account in place, or add it."""
        nonlocal key, before
        before = next((k for k, item in accounts.items() if item.puuid == puuid), "")
        if before:
            current = accounts[before].owner
            if owner and current and current != owner and not allow_reassign:
                raise DuplicateAccountError(current)
            accounts[before] = replace(accounts[before], server=server, riot_id=riot_id)
            key = _give_to(accounts, before, owner) if owner else before
            return
        if already_tracked:
            raise RegistryError("That account was just removed. Try again.")
        if owner:
            _check_room(accounts, owner)
        if len(accounts) >= max_accounts:
            raise RegistryError(
                f"The tracked-account limit ({max_accounts}) has been reached."
            )
        state = load_tracker_state()
        key = owner if owner and owner not in accounts else _next_unlinked_key(
            accounts, state, load_tft_accounts()
        )
        if key in state:
            # Left behind by an earlier account whose identity is not recorded.
            state.setdefault(_archive_key(key), state[key])
        archived = state.get(_archive_key(puuid))
        state[key] = PlayerState(
            ranks=dict(ranks or {}), history=archived.history if archived else {}
        )
        save_tracker_state(state)
        remember_processed_match_ids(match_ids)
        live = load_live_game_state()
        if live.pop(key, None) is not None:
            save_live_game_state(live)
        accounts[key] = Account(
            key, puuid, server, riot_id, owner, bool(owner) and not accounts_of(accounts, owner)
        )

    with league_state_transaction():
        account = update_accounts(mutate)[key]
        if before and key != before:
            _forget_state(before)
        elif not before:
            _forget_state(_archive_key(puuid))
        update_teammates(lambda teammates: teammates.pop(puuid, None))
    LOGGER.info(
        "Tracked account %s for discord_id=%s on %s", riot_id, account.owner or None, server
    )
    return account


def untrack_account(discord_id: int | str) -> Account | None:
    """Stop tracking the account saved under this key, keeping its LP history.

    The history moves to an archive under the account's PUUID, where tracking it
    again finds it; saved matches are never touched. If it was a person's main,
    their oldest remaining account becomes the main.
    """
    target_id = str(discord_id)
    removed: Account | None = None

    def mutate(accounts: dict[str, Account]) -> None:
        """Copy the history to its archive, then drop the account."""
        nonlocal removed
        removed = accounts.pop(target_id, None)
        state = load_tracker_state()
        if removed is not None and target_id in state:
            state[_archive_key(removed.puuid)] = state[target_id]
            save_tracker_state(state)

    with league_state_transaction():
        update_accounts(mutate)
        if removed is not None:
            _forget_state(target_id)
    if removed is not None:
        LOGGER.info("Untracked account %s for discord_id=%s", removed.riot_id, target_id)
    else:
        LOGGER.debug("Untrack requested for discord_id=%s but no account was tracked", target_id)
    return removed
