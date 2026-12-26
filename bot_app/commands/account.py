"""Owner-only ``/account``: add, remove, and list saved accounts, and choose mains.

Registering and switching account types lives in ``account_types``; League
ownership, limits, and kept history live in ``account_registry``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import discord
from discord.ext import commands

from ..account_registry import (
    MAX_ACCOUNTS_PER_PERSON,
    DuplicateAccountError,
    RegistryError,
    set_main_account,
    untrack_account,
)
from ..account_types import (
    PartialRegistrationError,
    promote_from_companion,
    register_companion,
    switch_to_companion,
    track_both_accounts,
)
from ..config import get_settings
from ..owner_debug import hide_ids, owner_reply_private
from ..paginator import Paginator
from ..render import make_embed
from ..riot import RiotAPIError
from ..routing import DEFAULT_PLATFORM, split_riot_id
from ..store import Account, accounts_of, load_accounts, load_partymates, load_teammates
from .shared import (
    GUILD_IDS, account_choices, log_command, named_account, riot_to_thread, tracked_by_name,
)

LOGGER = logging.getLogger(__name__)

_USER_TEXT = "Whose accounts (defaults to you)"
_COMPANIONS = ("teammate", "partymate")
_LEAGUE_ONLY = "league only"


async def _owner_account_choices(ctx: discord.AutocompleteContext) -> list[discord.OptionChoice]:
    """Suggest linked accounts to the bot owner only; Discord runs no command check here."""
    if not await ctx.bot.is_owner(ctx.interaction.user):
        return []
    return await account_choices(ctx)


async def _removable_account_choices(ctx: discord.AutocompleteContext) -> list[discord.OptionChoice]:
    """Suggest what ``/account remove`` accepts, to the bot owner only."""
    if not await ctx.bot.is_owner(ctx.interaction.user):
        return []
    return await account_choices(ctx, unlinked=True)


def _account_line(account: Account) -> str:
    """One ⭐ tracked-account row, with its owner and whether it is an alt."""
    who = f"<@{account.owner}>" if account.owner else "*(unlinked)*"
    alt = " · alt" if account.owner and not account.main else ""
    return f"⭐ {who} — **{account.riot_id}** ({account.server}){alt}"


def _companion_line(account: Account, marker: str) -> str:
    """One teammate or partymate row, showing the tied Discord user when there is one."""
    tie = f" — <@{account.discord_id}>" if account.discord_id else ""
    return f"{marker} **{account.riot_id}** ({account.server}){tie}"


def _everyone_lines() -> list[str]:
    """Every tracked account, then teammates, then partymates, each sorted by Riot ID."""
    def by_name(accounts: Any) -> list[Account]:
        """Sort one section."""
        return sorted(accounts, key=lambda account: account.riot_id.casefold())

    tracked, mates = by_name(load_accounts().values()), by_name(load_teammates().values())
    registered = {account.puuid for account in (*tracked, *mates)}
    party = by_name(item for item in load_partymates().values() if item.puuid not in registered)
    lines = [_account_line(account) for account in tracked]
    if mates:
        lines.append(f"__Teammates ({len(mates)})__")
        lines.extend(_companion_line(account, "⭐") for account in mates)
    if party:
        lines.append(f"__Partymates ({len(party)}) — inferred__")
        lines.extend(_companion_line(account, "👥") for account in party)
    return lines


def _everyone_embed(items: list[str], page: int, pages: int) -> discord.Embed:
    """Render one page of everyone's accounts."""
    embed = make_embed(
        "\n".join(items) or "No accounts are currently tracked.", title="Tracked Accounts"
    )
    if pages > 1:
        embed.set_footer(text=f"Page {page + 1}/{pages}")
    return embed


def _list_text(owner: str) -> str:
    """One person's accounts, the main first."""
    accounts = accounts_of(load_accounts(), owner)
    if not accounts:
        return f"<@{owner}> has no linked League accounts."
    lines = [
        f"{'⭐ Main' if account.main else 'Alt'} — **{account.riot_id}** ({account.server})"
        for account in accounts
    ]
    return f"<@{owner}> · {len(accounts)}/{MAX_ACCOUNTS_PER_PERSON}\n" + "\n".join(lines)


def _chosen(owner: str, name: str) -> Account:
    """The linked account an option names."""
    account = named_account(accounts_of(load_accounts(), owner), name)
    if account is None:
        raise RegistryError(f"{name} is not linked to <@{owner}>.")
    return account


def _removable(owner: str, name: str) -> Account:
    """The caller's own account an option names, or else a tracked account nobody owns.

    A name shared by several accounts is refused rather than guessed, except that
    the caller's own account comes before unlinked ones.
    """
    accounts = load_accounts()
    own = accounts_of(accounts, owner)
    candidates = own + [account for account in accounts.values() if not account.owner]
    account = named_account(own, name) or named_account(candidates, name)
    if account is not None:
        return account
    if tracked_by_name(candidates, name):
        raise RegistryError(f"Several accounts are named {name}. Include the tag, as in `Name#Tag`.")
    raise RegistryError(
        f"{name} is not one of your accounts or an unlinked account. "
        "For someone else's account, also choose `user`."
    )


def _add_companion(owner: str, name: str | None, tag: str, kind: str) -> str:
    """Save a teammate or partymate, or switch the person's saved account to one."""
    if not name:
        account = switch_to_companion(owner, kind)
        return f"Switched <@{owner}>'s account **{account.riot_id}** to a {kind}."
    account = register_companion(owner, name, tag, kind)
    tie = f" for <@{owner}>" if owner else ""
    return f"Added {kind} **{account.riot_id}** on {account.server}{tie}."


def _add_tracked(owner: str, name: str | None, tag: str, *, tft: bool) -> str:
    """Track an account, or the person's saved companion; someone else's account is refused."""
    limit = get_settings().max_tracked_accounts
    try:
        if name:
            accounts = track_both_accounts(owner or None, name, tag, limit, tft=tft)
            heading = f"Tracking for <@{owner}>:" if owner else "Tracking:"
        else:
            accounts = promote_from_companion(owner, limit, tft=tft)
            heading = f"Switched <@{owner}>'s saved account back to a tracked account:"
    except PartialRegistrationError as error:
        return (
            f"League account **{error.league_account.riot_id}** was linked, "
            f"but TFT failed: {error}. Use `/tft-add` to retry the TFT identity."
        )
    except DuplicateAccountError as error:
        raise RegistryError(
            f"{error} Remove it from them with `/account remove` first; its LP history is kept."
        ) from error
    lines = [heading, f"**League:** {accounts.league.riot_id} on {accounts.league.server}"]
    if accounts.tft is not None:
        lines.append(f"**TFT:** {accounts.tft.riot_id} on {accounts.tft.server}")
    if accounts.tft_kept:
        lines[-1] += " — kept with its LP history. Use `/tft-add` to replace it."
    return "\n".join(lines)


def _add(owner: str, name: str | None, tag: str, kind: str) -> str:
    """Add or switch an account, then show the person's League accounts if there are any."""
    if kind in _COMPANIONS:
        text = _add_companion(owner, name, tag, kind)
    else:
        text = _add_tracked(owner, name, tag, tft=kind != _LEAGUE_ONLY)
    if accounts_of(load_accounts(), owner):
        text += f"\n\n{_list_text(owner)}"
    return text


def _remove(caller: str, user: str | None, name: str) -> str:
    """Stop tracking one of ``user``'s accounts, or without one the caller's or an unlinked one."""
    account = _chosen(user, name) if user else _removable(caller, name)
    untrack_account(account.discord_id)
    text = f"Removed **{account.riot_id}**. Its matches and LP history are kept."
    return f"{text}\n\n{_list_text(account.owner)}" if account.owner else text


def _set_main(owner: str, name: str) -> str:
    """Make one linked account the default."""
    account = set_main_account(owner, _chosen(owner, name).puuid)
    return f"**{account.riot_id}** is now the main.\n\n{_list_text(owner)}"


class AccountCommands(commands.Cog):
    """Add, remove, and list saved accounts, and choose a person's main."""

    account = discord.SlashCommandGroup(
        "account", "Manage saved accounts (owner only)",
        guild_ids=GUILD_IDS, checks=[commands.is_owner().predicate],
    )

    async def _reply(self, ctx: Any, change: Any, *details: Any) -> None:
        """Acknowledge, apply the change, and show its text or its error."""
        private = owner_reply_private(ctx)
        await ctx.defer(ephemeral=private)
        try:
            text = await riot_to_thread(change, *details)
        except (RegistryError, RiotAPIError, OSError) as error:
            LOGGER.info("/account failed: %s", error)
            text = str(error) if private else hide_ids(str(error))
        await ctx.respond(
            embed=make_embed(text), ephemeral=private,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @account.command(name="add", description="Add an account, or switch a person's account type (owner only)")
    @commands.is_owner()
    @discord.option(
        "summoner", description="Riot ID (Name#Tag) — omit with a user to switch account type", default=None
    )
    @discord.option(
        "user", discord.User, description="Discord user to link (omit to add it tied to nobody)", default=None
    )
    @discord.option(
        "account_type", str,
        description="Tracked polls League and TFT; teammate and partymate only mark shared lobbies",
        choices=["tracked", _LEAGUE_ONLY, *_COMPANIONS], default="tracked",
    )
    async def add_account(self, ctx, summoner=None, user=None, account_type="tracked"):
        """Add or link an account, keeping the history of one that is already tracked."""
        log_command(ctx, summoner=summoner, user=user, account_type=account_type)
        name, tag = split_riot_id(summoner, None)
        if summoner and not name or not summoner and user is None:
            text = "Give a Riot ID in the form `Name#Tag`." if summoner else "Provide a Riot ID or Discord user."
            await ctx.respond(embed=make_embed(text), ephemeral=owner_reply_private(ctx))
            return
        await self._reply(
            ctx, _add, str(user.id) if user else "", name, tag or DEFAULT_PLATFORM, account_type
        )

    @account.command(name="remove", description="Stop tracking a League account (owner only)")
    @commands.is_owner()
    @discord.option(
        "account", description="Linked or unlinked account", autocomplete=_removable_account_choices
    )
    @discord.option(
        "user", discord.User, description="Whose account (defaults to yours and unlinked ones)", default=None
    )
    async def remove_account(self, ctx, account, user=None):
        """Remove a person's or an unlinked account; the oldest one left replaces a removed main."""
        log_command(ctx, account=account, user=user)
        await self._reply(ctx, _remove, str(ctx.author.id), str(user.id) if user else None, account)

    @account.command(name="set-main", description="Choose which linked account lookups use (owner only)")
    @commands.is_owner()
    @discord.option("account", description="Linked account", autocomplete=_owner_account_choices)
    @discord.option("user", discord.User, description=_USER_TEXT, default=None)
    async def set_main(self, ctx, account, user=None):
        """Change the main without moving any history."""
        log_command(ctx, account=account, user=user)
        await self._reply(ctx, _set_main, str((user or ctx.author).id), account)

    @account.command(name="list", description="List everyone's saved accounts, or one person's (owner only)")
    @commands.is_owner()
    @discord.option("user", discord.User, description="Whose accounts (defaults to everyone)", default=None)
    async def list_accounts(self, ctx, user=None):
        """List one person's main and alts, or page through everyone, teammates, and partymates."""
        log_command(ctx, user=user)
        if user is not None:
            await self._reply(ctx, _list_text, str(user.id))
            return
        private = owner_reply_private(ctx)
        await ctx.defer(ephemeral=private)
        paginator = Paginator(
            await asyncio.to_thread(_everyone_lines) or [""],
            author_id=ctx.author.id, render_page=_everyone_embed, page_size=15,
        )
        paginator.message = await ctx.respond(
            embed=paginator.render(), view=paginator if paginator.max_page else None, ephemeral=private,
            allowed_mentions=discord.AllowedMentions.none(),
        )


def setup(bot: discord.Bot) -> None:
    """Register this command module with the bot."""
    bot.add_cog(AccountCommands())
