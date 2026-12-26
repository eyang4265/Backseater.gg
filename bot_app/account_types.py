"""Register people as tracked accounts, teammates, or partymates, and switch between them.

Tracked accounts register separate League/TFT identities. Teammates and
partymates save a League identity without polling, using ⭐ and 👥 markers.
"""

from __future__ import annotations

from typing import NamedTuple

from .account_registry import RegistryError, track_account, untrack_account
from .riot import find_puuid, get_client
from .routing import DEFAULT_PLATFORM, lookup_platforms, not_found_text, split_riot_id
from .store import (
    Account, league_state_transaction, load_accounts, load_partymates,
    load_teammates, load_tft_accounts, main_account, remember_partymates, save_partymates,
    update_teammates,
)
from .tft_account_registry import TftAccountKeptError, track_tft_account, untrack_tft_account


class PartialRegistrationError(RegistryError):
    """League registration succeeded but TFT registration did not."""

    def __init__(self, league_account, error: RegistryError) -> None:
        self.league_account = league_account
        super().__init__(str(error))


class Registration(NamedTuple):
    """The saved League account and its TFT account, if any.

    ``tft_kept`` means ``tft`` is a different account that was saved before and stays.
    """

    league: Account
    tft: Account | None
    tft_kept: bool = False


def track_both_accounts(
    discord_id: int | str | None, name: str, tag: str, max_accounts: int, *, tft: bool = True
) -> Registration:
    """Register distinct League and TFT PUUIDs under one key, or only League.

    A person's first League account is their main; more become alts. An account
    that is already tracked is linked with its history kept, unless it belongs to
    someone else: then nothing changes.

    ``discord_id`` may be ``None``; ``track_account`` then settles a synthetic
    sentinel key, and the TFT half is linked under that same key so the two
    identities stay paired. A different TFT account already saved there is kept,
    with its LP history; only ``/tft-add`` replaces it.
    """
    league_account = track_account(
        discord_id,
        name,
        tag,
        DEFAULT_PLATFORM,
        max_accounts=max_accounts,
    )
    if not tft:
        return Registration(league_account, None)
    try:
        tft_account = track_tft_account(
            league_account.discord_id,
            name,
            tag,
            DEFAULT_PLATFORM,
            allow_reassign=True,
            max_accounts=max_accounts,
            keep_existing=True,
        )
    except TftAccountKeptError as kept:
        return Registration(league_account, kept.account, tft_kept=True)
    except RegistryError as error:
        raise PartialRegistrationError(league_account, error) from error
    return Registration(league_account, tft_account)


def register_companion(discord_id: str, name: str, tag: str, account_type: str) -> Account:
    """Resolve and save a teammate or partymate without fetching matches/ranks."""
    client = get_client()
    candidates = lookup_platforms(DEFAULT_PLATFORM)
    puuid = find_puuid(client, name, tag, DEFAULT_PLATFORM)
    if not puuid:
        raise RegistryError(not_found_text(name, tag, DEFAULT_PLATFORM))
    home = client.home_platform(puuid, candidates) or candidates[0]
    riot_id = client.riot_id(puuid, home) or f"{name}#{tag}"
    account = Account(discord_id=discord_id, puuid=puuid, server=home, riot_id=riot_id)
    return store_companion(account, account_type)


def store_companion(account: Account, account_type: str) -> Account:
    """Move one League identity between companion registries, excluding tracking."""
    with league_state_transaction():
        tracked = (*load_accounts().values(), *load_tft_accounts().values())
        if any(item.puuid == account.puuid for item in tracked):
            raise RegistryError(
                "That account is tracked. Use `/account add user:<user> "
                f"account_type:{account_type}` without a summoner to switch it."
            )
        existing = load_teammates().get(account.puuid) or load_partymates().get(account.puuid)
        if existing and not account.discord_id:
            account = Account(existing.discord_id, account.puuid, account.server, account.riot_id)
        if account_type == "teammate":
            update_teammates(lambda entries: entries.__setitem__(account.puuid, account))
        elif account_type == "partymate":
            update_teammates(lambda entries: entries.pop(account.puuid, None))
            remember_partymates([account])
        else:
            raise RegistryError("Choose teammate or partymate.")
        return account


def _remove_teammates_for(discord_id: str) -> None:
    """Drop every teammate entry tied to ``discord_id``."""
    def mutate(teammates: dict[str, Account]) -> None:
        for puuid, account in list(teammates.items()):
            if account.discord_id == discord_id:
                teammates.pop(puuid)

    update_teammates(mutate)


def switch_to_companion(discord_id: str, account_type: str) -> Account:
    """Switch a person's main tracked account, teammate, or partymate to a companion."""
    with league_state_transaction():
        # Read every registry before untracking, so a damaged one stops the
        # switch while the account is still saved.
        companions = (*load_teammates().values(), *load_partymates().values())
        account = main_account(load_accounts(), discord_id)
        if account is not None:
            untrack_account(account.discord_id)
            untrack_tft_account(account.discord_id)
            account = Account(discord_id, account.puuid, account.server, account.riot_id)
        else:
            account = next(
                (item for item in companions if item.discord_id == discord_id), None,
            )
        if account is None:
            raise RegistryError(f"<@{discord_id}> has no saved account to switch over.")
        return store_companion(account, account_type)


def promote_from_companion(
    discord_id: str, max_accounts: int, *, tft: bool = True
) -> Registration:
    """Re-track a user's teammate or partymate as a full account, or only for League.

    Resolution and seeding go back through :func:`track_both_accounts`, then
    the companion entry is dropped so the PUUID lives in exactly one registry.
    """
    entry = next(
        (
            account
            for account in (*load_teammates().values(), *load_partymates().values())
            if account.discord_id == discord_id
        ),
        None,
    )
    if entry is None:
        raise RegistryError(f"<@{discord_id}> has no teammate or partymate to switch over.")
    name, tag = split_riot_id(entry.riot_id, None)
    if not tag:
        raise RegistryError(
            f"The stored Riot id {entry.riot_id!r} is not in the form Name#Tag."
        )
    try:
        result = track_both_accounts(int(discord_id), name, tag, max_accounts, tft=tft)
    except PartialRegistrationError as error:
        _remove_teammates_for(discord_id)
        raise RegistryError(
            f"League account **{error.league_account.riot_id}** was tracked, but TFT "
            f"failed: {error}. Use `/tft-add` to retry the TFT identity."
        ) from error
    with league_state_transaction():
        _remove_teammates_for(discord_id)
        save_partymates({p: a for p, a in load_partymates().items() if a.discord_id != discord_id})
    return result
