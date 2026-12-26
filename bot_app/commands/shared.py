"""Shared plumbing for slash-command handlers."""

from __future__ import annotations

import asyncio
import functools
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import discord

from ..account_labels import account_labels
from ..config import ConfigError, get_settings
from ..players import Target
from ..queues import current_queue_names
from ..request_priority import carry_priority
from ..render import make_embed, profile_author_icon
from ..riot import find_puuid, get_client
from ..routing import (
    SERVERS,
    lookup_platforms,
    not_found_text,
    opgg_url,
    split_riot_id,
)
from ..store import (
    Account,
    accounts_of,
    load_accounts,
    load_teammates,
    load_tft_accounts,
    main_account,
    remember_embed_button_state,
)

LOGGER = logging.getLogger(__name__)
_RIOT_COMMAND_EXECUTOR = ThreadPoolExecutor(
    max_workers=8, thread_name_prefix="riot-command"
)

try:
    GUILD_IDS = list(get_settings().guild_ids) or None
except ConfigError:
    GUILD_IDS = None


def game_mode_choices(_ctx: discord.AutocompleteContext) -> tuple[str, ...]:
    """Game mode suggestions, refreshed at bot startup to drop retired modes."""
    return current_queue_names()


def _invoked_command(ctx: Any) -> Any:
    """The command being run, looking inside a group.

    Pycord runs the logging hook for a group before it picks the subcommand, so
    ``ctx.command`` is still the group then.
    """
    command = getattr(ctx, "command", "unknown")
    subcommands = getattr(command, "subcommands", None)
    options = getattr(ctx, "selected_options", None)
    if isinstance(subcommands, list) and isinstance(options, list) and options:
        return next((item for item in subcommands if item.name == options[0].get("name")), command)
    return command


def log_command(ctx: Any, **fields: Any) -> None:
    """Log the merged invocation options, using only lengths for private text."""
    if getattr(ctx, "_debug_command_logged", False):
        return
    supplied_fields = command_option_fields(ctx)
    supplied_fields.update(fields)
    command = _invoked_command(ctx)
    if getattr(command, "name", command) == "msg" and "message" in supplied_fields:
        value = supplied_fields.pop("message")
        if isinstance(value, str):
            supplied_fields["message_length"] = len(value)
    supplied = " | ".join(
        f"{key}={value}"
        for key, value in supplied_fields.items()
        if value is not None
    )
    author = getattr(ctx, "author", "unknown")
    channel = getattr(ctx, "channel", "unknown")
    LOGGER.info(
        "/%s by %s in %s%s",
        command,
        author,
        channel,
        f" | {supplied}" if supplied else "",
    )
    setattr(ctx, "_debug_command_logged", True)
    setattr(ctx, "_debug_command_started_at", time.perf_counter())


def command_option_fields(ctx: Any) -> dict[str, Any]:
    """Extract every caller-supplied option from Discord's invocation payload.

    Pycord normally exposes ``selected_options``, but some command shapes only
    retain the complete option list on the raw interaction. Nested subcommand
    options are flattened so the INFO invocation line never silently drops an
    argument the caller entered.
    """

    def collect(options: Any, fields: dict[str, Any]) -> None:
        if not isinstance(options, (list, tuple)):
            return
        for option in options:
            if not isinstance(option, dict):
                continue
            nested = option.get("options")
            if nested:
                collect(nested, fields)
            if "name" in option and "value" in option:
                fields[str(option["name"])] = option["value"]

    fields: dict[str, Any] = {}
    interaction = getattr(ctx, "interaction", None)
    data = getattr(interaction, "data", None)
    if isinstance(data, dict):
        collect(data.get("options"), fields)
    collect(getattr(ctx, "selected_options", None), fields)
    return fields


_USER_OPTION_TYPE = 6


def supplied_options(ctx: Any) -> tuple[tuple[str, str], ...]:
    """Every option the caller actually filled in, rendered for display.

    User-typed options arrive as a raw snowflake, so they are rendered as a
    mention; an embed shows the name without notifying anyone.
    """
    selected = getattr(ctx, "selected_options", None) or ()
    rendered: list[tuple[str, str]] = []
    for option in selected:
        if not isinstance(option, dict) or "name" not in option:
            continue
        value = option.get("value")
        if value is None or value == "":
            continue
        if option.get("type") == _USER_OPTION_TYPE and str(value).isdigit():
            rendered.append((str(option["name"]), f"<@{value}>"))
        else:
            rendered.append((str(option["name"]), f"`{value}`"))
    return tuple(rendered)


def supplied_options_text(ctx: Any) -> str:
    """The "you entered" trailer echoing a failed lookup's own inputs back.

    A lookup that fails is exactly when the caller needs to see what the bot
    thought they asked for — a typo'd tag, a stale ``user``, or an option they
    forgot they left set from the previous invocation.
    """
    if ctx is None:
        return ""
    options = supplied_options(ctx)
    if not options:
        return "\n\n**You entered:** nothing — defaulted to your own linked account."
    listed = " · ".join(f"{name}: {value}" for name, value in options)
    return f"\n\n**You entered:** {listed}"


def log_command_completion(ctx: Any) -> None:
    """Log how long every parsed command took, without naming anyone."""
    started = getattr(ctx, "_debug_command_started_at", None)
    elapsed_ms = (time.perf_counter() - started) * 1000 if started else 0
    LOGGER.info("/%s completed in %.0fms", getattr(ctx, "command", "unknown"), elapsed_ms)


def log_command_error(ctx: Any, error: Exception) -> None:
    """Write an exception with the same invocation context as normal commands."""
    LOGGER.error(
        "/%s by %s in %s failed: %s",
        getattr(ctx, "command", "unknown"),
        getattr(ctx, "author", "unknown"),
        getattr(ctx, "channel", "unknown"),
        error,
        exc_info=(type(error), error, error.__traceback__),
    )


async def remember_view_state(message: Any, kind: str, payload: dict[str, Any]) -> None:
    """Persist one message's component-view state, if the message id is usable.

    Discord's REST-fallback responses can hand back a message with a
    non-integer/placeholder id; those aren't safe to key persistence on.
    """
    if message is not None and isinstance(message.id, int) and isinstance(message.channel.id, int):
        await asyncio.to_thread(
            remember_embed_button_state, message.id, message.channel.id, kind, payload
        )


def _tracked_players_in_participants(
    participants: list[dict[str, Any]], target: Target
) -> list[Any]:
    """Return tracked accounts and linked teammates present, plus the selected target."""
    from ..announce import TrackedPlayer

    registered = {account.puuid: account for account in load_teammates().values()}
    registered.update({account.puuid: account for account in load_accounts().values()})
    players = []
    for participant in participants:
        account = registered.get(participant.get("puuid"))
        if account is None:
            continue
        players.append(TrackedPlayer(account.puuid, account.riot_id, account.server))
    if target.puuid not in registered:
        players.append(TrackedPlayer(target.puuid, target.riot_id, target.server))
    return players


def tracked_players_in_lobby(game: dict[str, Any], target: Target) -> list[Any]:
    """Build descriptors for every tracked player and linked teammate in a live-game command."""
    return _tracked_players_in_participants(
        game.get("participants", []) or [], target
    )


def tracked_players_in_match(match: dict[str, Any], target: Target) -> list[Any]:
    """Build descriptors for every tracked player and linked teammate in a completed-match command."""
    return _tracked_players_in_participants(
        match.get("info", {}).get("participants", []) or [], target
    )


def tracked_tft_players_in_lobby(
    game: dict[str, Any], target: Target
) -> list[Any]:
    """Build descriptors from the independent TFT account registry."""
    from ..announce import TrackedPlayer

    registered = {
        account.puuid: account for account in load_tft_accounts().values()
    }
    players = []
    for participant in game.get("participants", []) or []:
        account = registered.get(participant.get("puuid"))
        if account is not None:
            players.append(TrackedPlayer(account.puuid, account.riot_id, account.server))
    if target.puuid not in registered:
        players.append(TrackedPlayer(target.puuid, target.riot_id, target.server))
    return players


async def recent_match_id(target: Target, index: int = 0, *, tft: bool = False) -> str | None:
    """Return the ID of a player's recent game (0 is the latest), or None without one."""
    client = get_client()
    match_ids = await riot_to_thread(
        client.tft_match_ids if tft else client.match_ids, target.puuid, target.server, count=index + 1
    )
    return match_ids[index] if index < len(match_ids) else None


async def latest_match_id_or_reply(
    ctx: Any, target: Target, *, tft: bool = False, missing: str = "No matching game found.",
) -> str | None:
    """Return the ID of a player's latest game, or say there is none and return None.

    Riot errors are left to the command, which has its own wording.
    """
    selected = await recent_match_id(target, tft=tft)
    if selected is None:
        await ctx.respond(embed=make_embed(missing))
    return selected


def _discord_user_id(user: Any) -> str | None:
    """Normalize a typed user, raw numeric id, or exact Discord mention."""
    if user is None:
        return None
    identifier = getattr(user, "id", None)
    if identifier is not None:
        return str(identifier)
    text = str(user).strip()
    if text.isdigit():
        return text
    match = re.fullmatch(r"<@!?(\d+)>", text)
    return match.group(1) if match else None


def account_target(account: Account, *, include_icon: bool = True) -> Target:
    """Build a command target from a saved account, without Riot requests."""
    return Target(
        puuid=account.puuid,
        server=account.server,
        riot_id=account.riot_id,
        icon_url=profile_author_icon(account.puuid, account.server) if include_icon else None,
    )


def named_account(accounts: Any, name: str) -> Account | None:
    """Find an account by Riot ID, or by its name alone when only one has it."""
    wanted = name.strip().casefold()
    full = [item for item in accounts if item.riot_id.casefold() == wanted]
    short = [item for item in accounts if item.riot_id.rpartition("#")[0].casefold() == wanted]
    matches = full or short
    return matches[0] if len(matches) == 1 else None


def tracked_by_name(accounts: Any, name: str, server: str | None = None) -> Account | None:
    """Find a tracked account by its name without the tag, ignoring case.

    When several share the name, one on ``server`` comes first, then someone's
    main over alts and accounts with no owner, then one with the NA1 tag, then the
    first Riot ID in alphabetical order.
    """
    wanted = name.strip().casefold()

    def preference(account: Account) -> tuple[bool, bool, bool, str]:
        """Sort key; False sorts before True."""
        riot_id = account.riot_id.casefold()
        return account.server != server, not account.main, not riot_id.endswith("#na1"), riot_id

    matches = [item for item in accounts if item.riot_id.rpartition("#")[0].casefold() == wanted]
    return min(matches, key=preference, default=None)


async def account_choices(
    ctx: discord.AutocompleteContext, *, unlinked: bool = False
) -> list[discord.OptionChoice]:
    """Suggest the linked accounts of the ``user`` already entered, or the caller's.

    With ``unlinked``, tracked accounts that belong to nobody follow the caller's.
    """
    user = (getattr(ctx, "options", None) or {}).get("user")
    tracked = await asyncio.to_thread(load_accounts)
    accounts = accounts_of(tracked, _discord_user_id(user or ctx.interaction.user))
    typed = str(ctx.value or "").strip().casefold()
    labels = account_labels([(item.riot_id, item.main) for item in accounts])
    if unlinked and not user:
        loose = sorted(
            (item for item in tracked.values() if not item.owner),
            key=lambda item: item.riot_id.casefold(),
        )
        accounts += loose
        labels += [f"Unlinked: {item.riot_id}"[:100] for item in loose]
    return [
        discord.OptionChoice(name=label, value=item.riot_id)
        for label, item in zip(labels, accounts)
        if typed in item.riot_id.casefold() or typed in label.casefold()
    ][:25]  # Discord's limit


def _linked_target(identifier: str | None, *, include_icon: bool = True) -> Target | None:
    """Resolve a stored account by Discord user id.

    The user's main tracked account wins; failing that, a teammate PUUID tied
    to the same Discord user is used, so a ``username`` mention of a teammate
    resolves even though the pollers never track them.
    """
    if not identifier:
        return None
    account = main_account(load_accounts(), identifier)
    if account is None:
        account = next(
            (
                mate
                for mate in load_teammates().values()
                if mate.discord_id == identifier
            ),
            None,
        )
    return account_target(account, include_icon=include_icon) if account else None


def _summoner_target(
    server: str | None,
    summoner: str | None,
    tag: str | None,
    *,
    include_icon: bool = True,
) -> Target | None:
    """Resolve a riot id directly, sweeping every platform for its owner.

    ``RiotUnavailableError`` is left to the global command error handler, so None
    always means that Riot has no such player.
    """
    lookup_servers = lookup_platforms(server)
    client = get_client()
    puuid = find_puuid(client, summoner or "", tag, server)
    if puuid is None:
        LOGGER.debug("_summoner_target: no puuid found for %s across %s", summoner, lookup_servers)
        return None

    matched_server = client.home_platform(puuid, lookup_servers) or lookup_servers[0]

    stored = next(
        (
            a.server
            for a in (*load_accounts().values(), *load_teammates().values())
            if a.puuid == puuid
        ),
        None,
    )
    if stored:
        LOGGER.debug("_summoner_target: using stored server %s over probed %s", stored, matched_server)

    return _resolved_target(puuid, stored or matched_server, include_icon=include_icon)


def is_discord_mention(username: str | None) -> bool:
    """Whether a raw option value is a Discord mention (``<@id>``/``<@!id>``)."""
    return bool(username) and username.strip().startswith("<@") and username.strip().endswith(">")


def resolve_username(
    ctx: Any,
    server: str | None,
    username: str | None,
    *,
    include_icon: bool = True,
) -> Target | None:
    """Work out which account a command's ``username`` option refers to.

    An empty ``username`` or a Discord user means that person's main, and a Riot ID
    means exactly that account. A Discord mention (Discord renders a typed ``@name``
    inside a string option as ``<@id>``) is looked up directly against tracked accounts. A name without a tag means the
    tracked account with that name (``tracked_by_name``), unless ``server`` asks
    for another server. Other values are looked up at Riot; there a missing tag is
    taken to be the platform's own, so NA1 first by default. Whitespace around the
    ``#`` separator is trimmed, including a pasted line break. A supplied server only
    decides which platform is tried first: NA, EUW, and KR are always swept
    afterwards, so a mis-specified server still finds the account. Which
    platform the account actually lives on is then settled by a summoner-v4
    probe, because the riot-id lookup is regionally routed but answers for
    every region and so would otherwise always report the first platform
    tried. A tracked account's stored server still wins over all of that.
    """
    if username is None:
        LOGGER.debug("resolve_username: no username supplied, using caller's own linked account")
        return _linked_target(str(ctx.author.id), include_icon=include_icon)

    if is_discord_mention(username):
        LOGGER.debug("resolve_username: %s is a Discord mention, looking up tracked account", username)
        return _linked_target(_discord_user_id(username), include_icon=include_icon)

    if "#" not in username:
        tracked = tracked_by_name(load_accounts().values(), username, server)
        if tracked is not None and server in (None, tracked.server):
            LOGGER.debug("resolve_username: %s is tracked as %s", username, tracked.riot_id)
            return account_target(tracked, include_icon=include_icon)

    name, tag, server = _typed_riot_id(username, server)
    LOGGER.debug("resolve_username: resolving riot id name=%s tag=%s server=%s", name, tag, server)
    return _summoner_target(server, name, tag, include_icon=include_icon)


def _typed_riot_id(username: str, server: str | None) -> tuple[str, str | None, str | None]:
    """Read ``(name, tag, server)``; a server code as the tag means that server."""
    name, tag = split_riot_id(username, None)
    if server is None and tag and tag.upper() in SERVERS:
        server, tag = tag.upper(), None
    return name or "", tag or None, server


def _resolved_target(puuid: str, server: str, *, include_icon: bool = True) -> Target:
    """Handle target."""
    client = get_client()
    riot_id = client.riot_id(puuid, server) or "Unknown player"
    return Target(
        puuid=puuid,
        server=server,
        riot_id=riot_id,
        icon_url=profile_author_icon(puuid, server) if include_icon else None,
    )


async def target_for(
    ctx: Any,
    server: str | None,
    username: str | None,
    *,
    include_icon: bool = True,
) -> Target | None:
    """Resolve a command's ``username`` option without blocking the event loop."""
    return await riot_to_thread(
        resolve_username,
        ctx,
        server,
        username,
        include_icon=include_icon,
    )


async def target_or_reply(
    ctx: Any, server: str | None, username: str | None, **options: Any
) -> Target | None:
    """Resolve a player, or send the shared "no such player" reply and return None."""
    target = await target_for(ctx, server, username, **options)
    if target is None:
        await ctx.respond(embed=not_found_embed(username, server, ctx=ctx))
    return target


def resolve_tft_username(
    ctx: Any, server: str | None, username: str | None
) -> Target | None:
    """Resolve only against TFT-linked accounts and TFT-key API lookups."""
    accounts = load_tft_accounts()
    if username is None or is_discord_mention(username):
        identifier = (
            str(ctx.author.id)
            if username is None
            else _discord_user_id(username)
        )
        account = accounts.get(identifier) if identifier else None
        return (
            Target(account.puuid, account.server, account.riot_id)
            if account is not None
            else None
        )

    name, tag = split_riot_id(username, None)
    if server is None and tag and tag.upper() in SERVERS:
        server, tag = tag.upper(), None
    candidates = lookup_platforms(server)
    client = get_client()
    puuid = None
    for candidate in candidates:
        puuid = client.tft_puuid(name or "", tag or candidate, candidate)
        if puuid:
            break
    if not puuid:
        return None
    stored = next((item for item in accounts.values() if item.puuid == puuid), None)
    platform = (
        stored.server
        if stored is not None
        else client.tft_home_platform(puuid, candidates) or candidates[0]
    )
    riot_id = (
        stored.riot_id
        if stored is not None
        else client.tft_riot_id(puuid, platform) or f"{name}#{tag}"
    )
    return Target(puuid, platform, riot_id)


async def tft_target_for(
    ctx: Any, server: str | None, username: str | None
) -> Target | None:
    """Resolve a TFT command target without using the League registry."""
    return await riot_to_thread(resolve_tft_username, ctx, server, username)


def tft_not_found_embed(
    username: str | None, server: str | None, *, ctx: Any = None
) -> discord.Embed:
    """Explain a failed TFT-specific account lookup."""
    if username is None or is_discord_mention(username):
        return make_embed(
            "That Discord user has no tracked TFT account."
            + supplied_options_text(ctx)
        )
    name, tag = split_riot_id(username, None)
    who = f"{name}#{tag}" if name and tag else (name or "That TFT account")
    return make_embed(
        f"{who} could not be found for TFT on {searched_servers(server)}."
        + supplied_options_text(ctx)
    )


async def riot_to_thread(function, /, *args, **kwargs):
    """Run blocking command-side Riot work on its own bounded executor.

    Keeping rate-limiter sleepers out of asyncio's default executor prevents a
    burst of history/counter requests from delaying chart and persistence work.
    """
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        _RIOT_COMMAND_EXECUTOR, carry_priority(functools.partial(function, *args, **kwargs))
    )


def searched_servers(server: str | None) -> str:
    """Name the platforms a lookup swept, for user-facing "not found" messages."""
    searched = lookup_platforms(server)
    return ", ".join(searched[:-1]) + f", or {searched[-1]}"


def not_found_embed(
    username: str | None,
    server: str | None,
    *,
    ctx: Any = None,
) -> discord.Embed:
    """The shared "no such player" reply, echoing the caller's own options back.

    It names the full Riot IDs that were tried. Pass ``ctx`` so the embed can
    also list every option that was actually supplied.
    """
    if username is None or is_discord_mention(username):
        LOGGER.info("Lookup failed: Discord user %s has no tracked Riot account", username)
        return make_embed(
            "That Discord user has no tracked Riot account."
            + supplied_options_text(ctx)
        )
    text = not_found_text(*_typed_riot_id(username, server))
    LOGGER.info("Lookup failed: %s", text)
    return make_embed(text + supplied_options_text(ctx))


def set_player_author(
    embed: discord.Embed, target: Target, *, name: str | None = None
) -> None:
    """Put the player's identity, icon, and OP.GG link in the embed."""
    riot_id = target.riot_id
    embed.set_author(
        name=name or riot_id,
        icon_url=target.icon_url,
        url=opgg_url(target.server, riot_id),
    )


def set_tft_player_author(
    embed: discord.Embed, target: Target, *, name: str | None = None
) -> None:
    """Set TFT identity without attaching a League-specific OP.GG URL."""
    embed.set_author(name=name or target.riot_id)
