"""The /matchhistory command and its player and game filters."""

from __future__ import annotations

import asyncio
import logging
import time

import discord
from discord.ext import commands

from ... import ddragon
from ...champstats import ROLE_POSITION_IDS
from ...emoji import champion_emoji, prefixed
from ...history import format_match_history_line, match_history_score
from ...lp_history import solo_match_lp_changes
from ...queues import queue_name
from ...render import make_embed, relative_time
from ...services.riot_api import RiotAPIError, get_client
from ..shared import (
    GUILD_IDS, MATCH_POSITION_DESCRIPTION, SERVERS, game_mode_choices, log_command,
    not_found_embed, riot_to_thread, set_player_author, target_at_latest_match_position, target_for,
)

LOGGER = logging.getLogger(__name__)

_MATCH_HISTORY_COUNT = 10
_MATCH_HISTORY_FILTER_LOOKBACK = 100
_MATCH_HISTORY_FETCH_BATCH = 5
_ROLE_SEARCH_SECONDS = 240


def _match_history_line(info, participant, catalog, *, lp_change: int | None = None) -> str:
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
    timestamp = (
        info.get("gameEndTimestamp")
        or info.get("gameStartTimestamp")
        or info.get("gameCreation")
    )
    return format_match_history_line(
        info,
        participant,
        champion_label=champion_label,
        time_label=relative_time(timestamp),
        lp_change=lp_change,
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


async def _history_id_batches(client, target, *, filtered, paginate):
    """Yield recent IDs in small batches, paging further for role searches."""
    count = _MATCH_HISTORY_FILTER_LOOKBACK if filtered else _MATCH_HISTORY_COUNT
    start = 0
    end_time = int(time.time())
    seen = set()
    while True:
        paging = {"start": start, "end_time": end_time} if paginate else {}
        page = await riot_to_thread(client.match_ids, target.puuid, target.server, count=count, **paging)
        ids = list(dict.fromkeys(match_id for match_id in page if match_id not in seen))
        if page and not ids:
            raise RiotAPIError("Riot returned a repeated match history page.")
        seen.update(ids)
        for batch_start in range(0, len(ids), _MATCH_HISTORY_FETCH_BATCH):
            yield ids[batch_start : batch_start + _MATCH_HISTORY_FETCH_BATCH]
        if not paginate or len(page) < count:
            return
        start += len(page)


class MatchHistoryCommands(commands.Cog):
    """Recent matches for a selected League player."""

    @discord.slash_command(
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
    @discord.option("position", int, description=MATCH_POSITION_DESCRIPTION, min_value=1, max_value=10, required=False)
    @discord.option("role", description="Filter by the role played in each game", choices=tuple(ROLE_POSITION_IDS), required=False)
    async def matchhistory(self, ctx, server, username, game_mode, champion, position, role=None):
        """Show the latest matching games and recorded Solo/Duo LP changes for a player."""
        log_command(
            ctx,
            server=server,
            username=username,
            game_mode=game_mode,
            champion=champion,
            position=position,
            role=role,
        )
        await ctx.defer()

        target = await target_for(ctx, server, username)
        if target is None:
            await ctx.respond(embed=not_found_embed(username, server, ctx=ctx))
            return
        if position is not None:
            try:
                target = await target_at_latest_match_position(target, position)
            except RiotAPIError as error:
                await ctx.respond(embed=make_embed(f"Could not fetch the latest match: {error}"))
                return
            if target is None:
                await ctx.respond(embed=make_embed(f"The latest match has no player in position {position}."))
                return

        client = get_client()
        role_positions = ROLE_POSITION_IDS.get(role)
        deadline = time.monotonic() + _ROLE_SEARCH_SECONDS if role else None
        catalog = await asyncio.to_thread(ddragon.catalog) if champion else None
        displayed = []
        checked = 0
        partial = False

        # Read cache-backed match details in small batches to share Riot's
        # request budget with the background poller.
        try:
            async for batch_ids in _history_id_batches(
                client, target, filtered=bool(game_mode or champion or role), paginate=bool(role)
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
                await ctx.respond(embed=make_embed(f"Could not fetch match history: {error}"))
                return
            partial = True

        filters = " · ".join(value for value in (role, game_mode, champion) if value)
        if not displayed:
            message = f"No matching games found for {target.riot_id}."
            if filters:
                message += f"\n{filters}"
            if checked:
                message += f"\nGames checked: {checked}"
            if partial:
                message += "\nSome history could not be checked."
            await ctx.respond(embed=make_embed(message))
            return

        match_ids = [match_id for match_id, _, _ in displayed]
        if not champion:
            catalog, lp_changes = await asyncio.gather(
                asyncio.to_thread(ddragon.catalog),
                asyncio.to_thread(solo_match_lp_changes, target.puuid, match_ids),
            )
        else:
            lp_changes = await asyncio.to_thread(solo_match_lp_changes, target.puuid, match_ids)
        lines = [
            _match_history_line(match["info"], participant, catalog, lp_change=lp_changes.get(match_id))
            for match_id, match, participant in displayed
        ]
        wins, losses = match_history_score([match for _, match, _ in displayed], target.puuid)
        embed = make_embed(
            "\n\n".join(lines),
            title=f"Match History — {target.riot_id} ({wins}W {losses}L)",
        )
        footer = " · ".join(value for value in (filters, "Partial history" if partial else "") if value)
        if footer:
            embed.set_footer(text=footer)
        set_player_author(embed, target)
        LOGGER.info("Sent match history for %s (%d shown, %d checked)", target.riot_id, len(lines), checked)
        await ctx.respond(embed=embed)
