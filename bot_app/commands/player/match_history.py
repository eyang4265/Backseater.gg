"""The /match-history command and its player and game filters."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import discord
from discord.ext import commands

from ... import ddragon
from ...account_labels import combined_name
from ...champstats import ROLE_POSITION_IDS
from ...emoji import champion_emoji, prefixed
from ...history import format_match_history_line, is_from_dropped_patch, match_history_score
from ...match_history import HistoryStatus, saved_first_pages
from ...lp_history import ranked_match_lp_changes
from ...queues import queue_name
from ...render import make_embed, relative_time
from ...riot import RiotAPIError, get_client
from ..account_switch import draw_reply, renders, send_player_reply, targets_to_show
from ..shared import (
    target_or_reply,
    GUILD_IDS, SERVERS, game_mode_choices, log_command,
    riot_to_thread, set_player_author,
)

LOGGER = logging.getLogger(__name__)

_MATCH_HISTORY_COUNT = 10
_MATCH_HISTORY_FILTER_LOOKBACK = 100
_MATCH_HISTORY_FETCH_BATCH = 5
_ROLE_SEARCH_SECONDS = 240


def _game_time(info) -> int | None:
    """When a game ended, or the closest time Riot gave."""
    return (
        info.get("gameEndTimestamp")
        or info.get("gameStartTimestamp")
        or info.get("gameCreation")
    )


def _match_history_line(
    info, participant, catalog, *, lp_change: int | None = None, account: str | None = None
) -> str:
    """Format one completed game for the compact match-history embed."""
    champion = catalog.by_key(participant.get("championId")) if catalog else None
    champion_name = (
        champion.name
        if champion
        else participant.get("championName", "Unknown champion")
    )
    champion_label = prefixed(
        champion_emoji(champion, name=champion_name), champion_name
    )
    return format_match_history_line(
        info,
        participant,
        champion_label=champion_label,
        time_label=relative_time(_game_time(info)),
        lp_change=lp_change,
        account=account,
    )


def _matches_history_filters(info, participant, catalog, game_mode, champion, role_positions) -> bool:
    """Check the selected participant's recorded role and champion in the requested mode."""
    if game_mode and game_mode.casefold() not in queue_name(info.get("queueId")).casefold():
        return False
    if role_positions:
        position = str(participant.get("teamPosition") or participant.get("individualPosition") or "").upper()
        if info.get("mapId") not in (None, 11) or position not in role_positions:
            return False
    if not champion:
        return True
    champion_data = catalog.by_key(participant.get("championId")) if catalog else None
    actual = champion_data.name if champion_data else participant.get("championName", "")
    return actual.casefold() == champion.casefold()


async def _history_id_batches(client, target, status, *, filtered, paginate):
    """Yield recent IDs in small batches, paging further for role searches."""
    pages = saved_first_pages(
        client, target.puuid, target.server, status, every_page=paginate,
        count=_MATCH_HISTORY_FILTER_LOOKBACK if filtered else _MATCH_HISTORY_COUNT,
    )
    while ids := await riot_to_thread(next, pages, None):
        for start in range(0, len(ids), _MATCH_HISTORY_FETCH_BATCH):
            yield ids[start : start + _MATCH_HISTORY_FETCH_BATCH]


async def _latest_games(target, catalog, *, game_mode, champion, role):
    """Return one account's latest matching games, how many were checked, and whether any are missing.

    Raises RiotAPIError when no games could be listed at all.
    """
    client = get_client()
    role_positions = ROLE_POSITION_IDS.get(role)
    deadline = time.monotonic() + _ROLE_SEARCH_SECONDS if role else None
    displayed = []
    checked = 0
    partial = False
    status = HistoryStatus()

    # Read cache-backed match details in small batches to share Riot's
    # request budget with the background poller.
    try:
        async for batch_ids in _history_id_batches(
            client, target, status, filtered=bool(game_mode or champion or role), paginate=bool(role)
        ):
            if deadline is not None and time.monotonic() >= deadline:
                partial = True
                break
            checked += len(batch_ids)
            fetched = await asyncio.gather(
                *(riot_to_thread(client.match, match_id, target.server) for match_id in batch_ids),
                return_exceptions=True,
            )
            for match_id, result in zip(batch_ids, fetched):
                if isinstance(result, Exception):
                    LOGGER.warning("Could not fetch match %s for history: %s", match_id, result)
                    partial = True
                    continue
                if is_from_dropped_patch(result):
                    continue
                info = result.get("info", {})
                participant = next(
                    (entry for entry in info.get("participants", []) if entry.get("puuid") == target.puuid),
                    None,
                )
                if participant is None or not _matches_history_filters(
                    info, participant, catalog, game_mode, champion, role_positions
                ):
                    continue
                displayed.append((match_id, result, participant))
                if len(displayed) == _MATCH_HISTORY_COUNT:
                    break
            if len(displayed) == _MATCH_HISTORY_COUNT:
                break
    except RiotAPIError as error:
        LOGGER.info("Match history fetch failed for %s: %s", target.riot_id, error)
        if not checked:
            raise
        partial = True
    return displayed, checked, partial or status.incomplete


def _account_markers(targets) -> list[str]:
    """Name each account briefly, with its tag only when two share a name."""
    names = [target.riot_id.rpartition("#")[0] or target.riot_id for target in targets]
    folded = [name.casefold() for name in names]
    return [
        target.riot_id if folded.count(name.casefold()) > 1 else name
        for target, name in zip(targets, names)
    ]


async def _history_reply(targets, *, game_mode, champion, role):
    """Build the latest matching games of one or more accounts, newest first.

    Each account supplies as many games as are shown, so none is missed. A game that
    two of them played is listed once for each.
    """
    combined = len(targets) > 1
    target = targets[0]
    name = combined_name(target.riot_id) if combined else target.riot_id
    catalog = await asyncio.to_thread(ddragon.catalog) if champion else None
    results = await asyncio.gather(
        *(_latest_games(item, catalog, game_mode=game_mode, champion=champion, role=role)
          for item in targets),
        return_exceptions=True,
    )
    failed = []
    for item, result in zip(targets, results):
        if isinstance(result, RiotAPIError):
            if not combined:
                return {"embed": make_embed(f"Could not fetch match history: {result}")}
            failed.append(item.riot_id)
        elif isinstance(result, BaseException):
            raise result
    if failed:
        return {"embed": make_embed(
            f"Could not fetch match history for {', '.join(failed)}, so there is no combined list."
        )}

    checked = sum(result[1] for result in results)
    partial = any(result[2] for result in results)
    # Each game stays with the index of the account that played it.
    displayed = [(index, *game) for index, result in enumerate(results) for game in result[0]]
    if combined:
        displayed.sort(key=lambda game: _game_time(game[2]["info"]) or 0, reverse=True)
        displayed = displayed[:_MATCH_HISTORY_COUNT]
    filters = " · ".join(value for value in (role, game_mode, champion) if value)
    if not displayed:
        message = f"No matching games found for {name}."
        if filters:
            message += f"\n{filters}"
        if checked:
            message += f"\nGames checked: {checked}"
        if partial:
            message += "\nSome history could not be checked."
        return {"embed": make_embed(message)}

    if not champion:
        catalog = await asyncio.to_thread(ddragon.catalog)
    lp_changes = []
    wins = losses = 0
    for index, item in enumerate(targets):
        played = [(match_id, match) for owner, match_id, match, _ in displayed if owner == index]
        changes = await asyncio.to_thread(
            ranked_match_lp_changes, item.puuid, [match_id for match_id, _ in played]
        ) if played else {}
        won, lost = match_history_score([match for _, match in played], item.puuid, changes)
        lp_changes.append(changes)
        wins, losses = wins + won, losses + lost
    markers = _account_markers(targets) if combined else [None]
    lines = [
        _match_history_line(
            match["info"], participant, catalog,
            lp_change=lp_changes[index].get(match_id), account=markers[index],
        )
        for index, match_id, match, participant in displayed
    ]
    embed = make_embed(
        "\n\n".join(lines),
        title=f"Match History ({wins}W {losses}L)",
    )
    footer = " · ".join(value for value in (filters, "Partial history" if partial else "") if value)
    if footer:
        embed.set_footer(text=footer)
    set_player_author(embed, target, name=name)
    LOGGER.info("Sent match history for %s (%d shown, %d checked)", name, len(lines), checked)
    return {"embed": embed}


@renders("match-history", combined=_history_reply)
async def _match_history_reply(target, **filters):
    """Build one account's latest matching games."""
    return await _history_reply([target], **filters)


class MatchHistoryCommands(commands.Cog):
    """Recent matches for a selected League player."""

    @discord.slash_command(
        name="match-history",
        guild_ids=GUILD_IDS,
        description="Show up to 10 games by role, champion, or mode, with recorded Solo/Duo LP changes",
    )
    @discord.option("server", description="Server", choices=SERVERS, required=False)
    @discord.option("username", description="League or Discord username (defaults to you)", required=False)
    @discord.option(
        "game_mode",
        description="Filter by game mode, such as Ranked Solo/Duo or ARAM",
        autocomplete=discord.utils.basic_autocomplete(game_mode_choices),
        required=False,
    )
    @discord.option("champion", description="Filter by champion", required=False)
    @discord.option("role", description="Filter by the role played in each game", choices=tuple(ROLE_POSITION_IDS), required=False)
    async def match_history(
        self, ctx, server, username, game_mode, champion, role=None
    ):
        """Show the latest matching games and recorded Solo/Duo LP changes for a player.

        Someone with several accounts gets one list across them, unless a Riot ID
        picked one.
        """
        log_command(
            ctx,
            server=server,
            username=username,
            game_mode=game_mode,
            champion=champion,
            role=role,
        )
        await ctx.defer()

        target = await target_or_reply(ctx, server, username)
        if target is None:
            return

        settings = {"game_mode": game_mode, "champion": champion, "role": role}
        targets = await targets_to_show(target, username=username)
        reply = await draw_reply("match-history", targets, settings)
        await send_player_reply(
            ctx, "match-history", target, reply, settings, combined=len(targets) > 1
        )
