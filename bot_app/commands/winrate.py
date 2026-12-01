"""Public /winrate personal filtered win rates."""
import asyncio
import logging
import time as clock
import discord
from discord.ext import commands
from .shared import GUILD_IDS, SERVERS, log_command, not_found_embed, target_for, remember_view_state
from .history_scan_limit import limit_history_scan
from .. import ddragon
from ..champstats import QUEUE_SCOPES, ROLE_VALUES
from ..match_cache import get_match_cache
from ..riot import RiotAPIError, get_client
from ..render import make_embed
from ..winrate import record, ranked_season_start, graph_report
from ..winrate_view import WinrateView

LOGGER = logging.getLogger(__name__)


def load_record(target, champion, queue, role, time, items, side, *, graphs=False):
    """Merge history within the ranked year for ranked scopes; disclose gaps."""
    payloads = list(get_match_cache().player_match_payloads(target.puuid))
    client = get_client()
    seen = {p.get("metadata", {}).get("matchId") for p in payloads}
    listed = set()
    end_time = int(clock.time())
    start_time = ranked_season_start(queue, target.server)
    start = 0
    partial = False
    try:
        while True:
            page = client.match_ids(target.puuid, target.server, start=start, count=100, start_time=start_time, end_time=end_time)
            if not page:
                break
            if not set(page) - listed:
                partial = True
                break
            listed.update(page)
            for match_id in page:
                if match_id in seen:
                    continue
                seen.add(match_id)
                try:
                    payloads.append(client.match(match_id, target.server))
                except RiotAPIError:
                    partial = True
            start += len(page)
            if len(page) < 100:
                break
    except RiotAPIError:
        partial = True
    metadata = ddragon.item_metadata() if items is not None or graphs else {}
    if graphs:
        return graph_report(payloads, target.puuid, champion, queue, role, side, metadata, start_time, partial)
    return (*record(payloads, target.puuid, champion, queue, role, time, items, side, metadata, start_time=start_time), partial)


class WinrateCommands(commands.Cog):
    """Combine filters and upload graphs through full channel messages."""

    @discord.slash_command(guild_ids=GUILD_IDS, description="Player win rate with duration and completed-item graph buttons")
    @discord.option("username", description="League or Discord username (defaults to you)", required=False)
    @discord.option("champion", description="Champion name (default all champions)", required=False)
    @discord.option("queue", description="Queue filter", choices=QUEUE_SCOPES, required=False)
    @discord.option("role", description="Role filter", choices=ROLE_VALUES, required=False)
    @discord.option("server", description="Player server", choices=SERVERS, required=False)
    @limit_history_scan
    async def winrate(self, ctx, username=None, champion=None, queue="All Games", role="All Roles", server=None):
        """Acknowledge before lookup and retain admission through the final edit."""
        log_command(ctx, username=username, champion=champion, queue=queue, role=role, server=server)
        await ctx.defer()
        target = await target_for(ctx, server, username, include_icon=False)
        if target is None:
            await ctx.respond(embed=not_found_embed(username, server, ctx=ctx))
            return
        if champion:
            found = await asyncio.to_thread(lambda: ddragon.catalog().by_query(champion) if ddragon.catalog() else None)
            if found is None:
                await ctx.respond(embed=make_embed("Unknown champion."))
                return
            champion = found.name
        filters = [champion or "All champions", queue, role]
        if ranked_season_start(queue, target.server) is not None:
            filters.append("2026 ranked year")
        title = f"Win Rate — {target.riot_id}"
        reply = await ctx.respond(embed=make_embed("Scanning match history…", title=title))
        message = reply.channel.get_partial_message(reply.id)
        try:
            report = await asyncio.to_thread(load_record, target, champion, queue, role, None, None, None, graphs=True)
            view = WinrateView(report, title, " · ".join(filters))
            embed, file = await asyncio.to_thread(view.render)
            kwargs = {"embed": embed, "view": view}
            if file is not None:
                kwargs["file"] = file
            # PartialMessage.edit cannot upload files in the installed Pycord.
            message = await reply.channel.fetch_message(reply.id)
            await message.edit(**kwargs)
            await remember_view_state(message, "winrate", view.state())
        except Exception:
            LOGGER.exception("Winrate history scan failed")
            await message.edit(embed=make_embed("History scan failed. Please try again.", title=title))


def setup(bot):
    """Register the public winrate command."""
    bot.add_cog(WinrateCommands())
