"""Public /winrate: one player's filtered win rates, or the shared record of a pair or group."""
import asyncio
import logging
import time as clock
import discord
from discord.ext import commands
from .account_switch import renders, send_player_reply
from .shared import (
    GUILD_IDS, SERVERS, log_command,
    not_found_embed, target_for, target_or_reply,
)
from .history_scan_limit import limit_history_scan, run_limited_scan
from .winrate_groups import GROUP_SIZES, WinrateGroupsView, group_embed, group_records
from .. import ddragon
from ..champstats import ALL_GAMES, ALL_ROLES, ARAM, ARENA, ROLE_VALUES, WINRATE_SCOPES, winrate_queue_ids
from ..duo_winrate import duo_embed
from ..history import is_from_dropped_patch
from ..lp_history import remake_lp_changes
from ..match_cache import get_match_cache
from ..match_history import HistoryStatus, history_pages
from ..party_records import aggregate_parties
from ..players import Target
from ..request_priority import run_background
from ..riot import RiotAPIError, get_client
from ..render import make_embed
from ..store import load_accounts, load_embed_button_state, load_partymates, load_teammates
from ..winrate import record, ranked_season, ranked_season_start, graph_report
from ..winrate_view import SAVED_NOTE, WinrateView, filter_line, record_embed

LOGGER = logging.getLogger(__name__)


# With at least this many games to fetch, the saved record is shown while they load.
_SHOW_SAVED_FROM = 10


def load_record(target, champion, queue, role, time, items, side, *, graphs=False, on_saved=None):
    """Merge history within the ranked year for ranked scopes; disclose gaps.

    ``on_saved(games, wins, missing)`` is called before a long fetch with the record
    of the saved games.
    """
    payloads = list(get_match_cache().player_match_payloads(target.puuid))
    client = get_client()
    seen = {p.get("metadata", {}).get("matchId") for p in payloads}
    end_time = int(clock.time())
    start_time = ranked_season_start(queue, target.server)
    status = HistoryStatus()
    listed = [match_id for page in history_pages(client, target.puuid, target.server, status,
                                                 start_time=start_time, end_time=end_time)
              for match_id in page]
    missing = [match_id for match_id in dict.fromkeys(listed) if match_id not in seen]
    remake_lp = remake_lp_changes(target.puuid)
    if on_saved is not None and len(missing) >= _SHOW_SAVED_FROM:
        on_saved(*record(payloads, target.puuid, champion, queue, role, start_time=start_time,
                         remake_lp=remake_lp), len(missing))
    partial = status.incomplete
    for match_id in missing:
        try:
            payload = client.match(match_id, target.server)
            if not is_from_dropped_patch(payload):
                payloads.append(payload)
        except RiotAPIError:
            partial = True
    metadata = ddragon.item_metadata() if items is not None or graphs else {}
    if missing:
        remake_lp = remake_lp_changes(target.puuid)  # The new games may include remakes.
    if graphs:
        return graph_report(payloads, target.puuid, champion, queue, role, side, metadata, start_time, partial, remake_lp)
    return (*record(payloads, target.puuid, champion, queue, role, time, items, side, metadata, start_time=start_time, remake_lp=remake_lp), partial)


class WinrateCommands(commands.Cog):
    """Combine filters and upload graphs through full channel messages."""

    @discord.slash_command(guild_ids=GUILD_IDS, description="Win rate for one player, two players together, or groups of three to five")
    @discord.option("username", description="League or Discord username (defaults to you)", required=False)
    @discord.option("champion", description="Champion that this player played (default all)", required=False)
    @discord.option("queue", description="Games to count (default All Games)", choices=WINRATE_SCOPES, required=False)
    @discord.option("role", description="Role that this player had (default All Roles)", choices=ROLE_VALUES, required=False)
    @discord.option("server", description="Player server", choices=SERVERS, required=False)
    @discord.option("teammate", description="Second player's League or Discord username, for games played together", required=False)
    @discord.option("group", description="Show groups of three to five known players; add a teammate to narrow them", choices=list(GROUP_SIZES), required=False)
    async def winrate(self, ctx, username=None, champion=None, queue=ALL_GAMES, role=ALL_ROLES, server=None,
                      teammate=None, group=None):
        """Show one player's history graphs, or the saved record of a pair or group."""
        log_command(ctx, username=username, champion=champion, queue=queue, role=role, server=server,
                    teammate=teammate, group=group)
        if role != ALL_ROLES and queue in (ARAM, ARENA):
            await ctx.respond(f"{queue} has no roles. Leave out `role`, or choose another `queue`.", ephemeral=True)
        elif group is not None and queue == ARENA:
            await ctx.respond("Arena is not counted for groups. Choose another `queue`.", ephemeral=True)
        elif teammate is None and group is None:
            await _player_winrate(self, ctx, username, champion, queue, role, server)
        else:
            await _shared_winrate(ctx, username, champion, queue, role, server, teammate, group)


async def _champion_name(ctx, champion):
    """Return the champion's full name, or reply that there is no such champion."""
    catalog = await asyncio.to_thread(ddragon.catalog)
    found = catalog.by_query(champion) if catalog else None
    if found is None:
        await ctx.respond(embed=make_embed("Unknown champion."))
        return None
    return found.name


async def _shared_winrate(ctx, username, champion, queue, role, server, teammate, group):
    """Answer pairs and groups from saved matches only, without a history scan or cooldown."""
    await ctx.defer()
    target = await target_or_reply(ctx, server, username, include_icon=False)
    if target is None:
        return
    companion = None
    if teammate is not None:
        companion = await target_for(ctx, server or target.server, teammate, include_icon=False)
        if companion is None:
            await ctx.respond(embed=not_found_embed(teammate, server or target.server, ctx=ctx))
            return
        if companion.puuid == target.puuid:
            await ctx.respond(embed=make_embed("Choose a teammate other than the selected player."))
            return
    if champion and (champion := await _champion_name(ctx, champion)) is None:
        return
    settings = {
        "teammate": companion and {
            "puuid": companion.puuid, "server": companion.server, "riot_id": companion.riot_id},
        "queue": queue, "champion": champion, "role": role, "group": group,
    }
    reply = await _shared_reply(target, **settings)
    await send_player_reply(ctx, "winrate together", target, reply, settings)


def _without_game_mode(settings):
    """Read a post saved while ``game_mode`` was its own option, which overruled ``queue``.

    A mode that ``queue`` does not offer keeps its name, which still selects its games.
    """
    mode = settings["game_mode"] or settings["queue"] or ALL_GAMES
    queue = next((choice for choice in WINRATE_SCOPES if choice.casefold() == mode.casefold()), mode)
    return {"teammate": settings["teammate"], "group": settings["group"],
            "queue": queue, "champion": None, "role": ALL_ROLES}


async def _keep_two_players(interaction, target, settings):
    """Refuse to pair an account with itself; the teammate may be the same person's alt."""
    if "game_mode" in settings:
        settings = _without_game_mode(settings)
    if settings["teammate"] and settings["teammate"]["puuid"] == target.puuid:
        await interaction.followup.send("That account is already the teammate.", ephemeral=True)
        return None
    return settings


@renders("winrate together", prepare=_keep_two_players)
async def _shared_reply(target, *, teammate, queue, champion, role, group):
    """Build a pair's record, or one player's groups; the account dropdown changes ``target``."""
    companion = Target(**teammate) if teammate else None
    if group is None:
        return {"embed": await asyncio.to_thread(
            duo_embed, target, companion, queue=queue, champion=champion, role=role)}
    title = f"Group Win Rate — {target.riot_id}" + (f" + {companion.riot_id}" if companion else "")
    groups = await asyncio.to_thread(
        load_groups, target, companion, GROUP_SIZES[group], queue, champion, role)
    if len(groups) < 2:
        # A group names its own queue, so only an empty page needs the one asked for.
        filters = filter_line("" if groups else queue, champion, role)
        return {"embed": group_embed(groups, title, SAVED_NOTE, filters=filters)}
    view = WinrateGroupsView(groups, title, SAVED_NOTE, filters=filter_line("", champion, role))
    return {"embed": view.render(), "view": view}


def load_groups(target, companion, size, queue=ALL_GAMES, champion=None, role=ALL_ROLES):
    """Return the player's saved groups, or only those that include ``companion``.

    A named teammate counts as a known player even when no account list has them.
    ``champion`` and ``role`` are what ``target`` played.
    """
    names = {account.puuid: account.riot_id
             for registry in (load_partymates(), load_teammates(), load_accounts())
             for account in registry.values()}
    names.update({player.puuid: player.riot_id for player in (target, companion) if player})
    rows = aggregate_parties(get_match_cache().player_match_payloads(target.puuid), target.puuid,
                             names, size, remake_lp_changes(target.puuid),
                             winrate_queue_ids(queue), champion, role)
    return group_records([row for row in rows if companion is None or companion.puuid in row.roster], names)


def _heading(target, champion, queue, role):
    """The title and the filter line of one player's post."""
    season = ranked_season(queue, target.server)
    return f"Win Rate — {target.riot_id}", filter_line(
        queue, champion, role, f"{season[0]} ranked year" if season else None)


async def _scan_for_switch(interaction, target, settings):
    """Load the chosen account's history, under the cooldown of whoever clicked.

    An account that the post has already shown is drawn from its saved result.
    """
    if target.puuid in settings["loaded"]:
        return settings
    loop, found = asyncio.get_running_loop(), []

    async def tell(text):
        """Answer privately; a click can no longer be answered after 15 minutes."""
        try:
            await interaction.followup.send(text, ephemeral=True)
        except discord.HTTPException:
            LOGGER.debug("Could not answer a winrate account switch", exc_info=True)

    def announce_wait(_games, _wins, missing):
        """Say from the scan's thread that the post will change later."""
        asyncio.run_coroutine_threadsafe(tell(
            f"Adding {missing} games from Riot for {target.riot_id}. The post will change when they are in."
        ), loop)

    async def scan():
        """Return True once there is a result, which starts the cooldown."""
        try:
            found.append(await run_background(
                load_record, target, settings["champion"], settings["queue"], settings["role"],
                None, None, None, graphs=True, on_saved=announce_wait))
        except Exception:
            LOGGER.exception("Winrate history scan failed")
            await tell("History scan failed. Please try again.")
        return bool(found)

    await run_limited_scan(interaction.user.id, tell, scan)
    if not found:
        return None
    # Another reader may have changed the graph or loaded an account during the scan.
    state = await asyncio.to_thread(load_embed_button_state, interaction.message.id)
    switch = ((state or {}).get("payload") or {}).get("account_switch")
    settings = switch["settings"] if switch else settings
    return {**settings, "loaded": {**settings["loaded"], target.puuid: found[0]}}


@renders("winrate", prepare=_scan_for_switch)
async def _graph_reply(target, *, champion, queue, role, selected, side, loaded):
    """Draw one account's scanned history; ``loaded`` holds each account's by PUUID."""
    view = WinrateView(loaded[target.puuid], *_heading(target, champion, queue, role), selected, side)
    embed, file = await asyncio.to_thread(view.render)
    reply = {"embed": embed, "view": view}
    if file is not None:
        reply["file"] = file
    return reply


@limit_history_scan
async def _player_winrate(_cog, ctx, username, champion, queue, role, server):
    """Acknowledge before lookup and retain admission through the final edit.

    Returns True once the result is shown, for ``limit_history_scan``.
    """
    await ctx.defer()
    target = await target_or_reply(ctx, server, username, include_icon=False)
    if target is None:
        return
    if champion and (champion := await _champion_name(ctx, champion)) is None:
        return
    title, filters = _heading(target, champion, queue, role)
    reply = await ctx.respond(embed=make_embed("Scanning match history…", title=title))
    message = reply.channel.get_partial_message(reply.id)
    loop, interim = asyncio.get_running_loop(), []

    def show_saved(games, wins, missing):
        """Post the saved record from the scan's thread while the rest is fetched."""
        note = f"Adding {missing} more games from Riot…"
        embed = (record_embed(title, filters, games, wins, note) if games
                 else make_embed(f"{filters}\n{note}", title=title))
        interim.append(asyncio.run_coroutine_threadsafe(message.edit(embed=embed), loop))

    try:
        report = await run_background(load_record, target, champion, queue, role, None, None, None,
                                      graphs=True, on_saved=show_saved)
        # An interim edit must not land after the final one, and its failure does not matter.
        await asyncio.gather(*map(asyncio.wrap_future, interim), return_exceptions=True)
        settings = {"champion": champion, "queue": queue, "role": role, "selected": "duration",
                    "side": "All Sides", "loaded": {target.puuid: report}}
        result = await _graph_reply(target, **settings)
        # PartialMessage.edit cannot upload files in the installed Pycord.
        message = await reply.channel.fetch_message(reply.id)
        await send_player_reply(ctx, "winrate", target, result, settings, message=message)
        return True
    except Exception:
        LOGGER.exception("Winrate history scan failed")
        await message.edit(embed=make_embed("History scan failed. Please try again.", title=title))


def setup(bot):
    """Register the public winrate command."""
    bot.add_cog(WinrateCommands())
