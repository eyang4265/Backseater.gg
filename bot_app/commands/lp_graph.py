"""The public ``/lp-graph`` LP history chart."""

from __future__ import annotations

import logging
import asyncio

import discord
from discord.ext import commands

from ..charts import LP_CHART_FILENAME, render_lp_chart
from ..lp_history import days_label, league_summary_text, recent_standings, season_standings
from ..render import make_embed
from .account_switch import SettingMenu, renders, send_player_reply
from .shared import GUILD_IDS, SERVERS, log_command
from .ranked_history import NOT_TRACKED_TEXT, history_target, ranked_queue_id, target_state

LOGGER = logging.getLogger(__name__)

# Posts save these values. A number counts Pacific days including today.
_SEASON = "season"
_DEFAULT_DAYS = 30
_RANGES = {
    "1 day": 1, "3 days": 3, "7 days": 7, "2 weeks": 14, "1 month": _DEFAULT_DAYS,
    "3 months": 90, "This season": _SEASON,
}


@renders("lp-graph", menus=(SettingMenu("days", "Range", _RANGES),))
async def _lp_graph_reply(target, *, queue, days, state=None):
    """Build the chart and summary for one account."""
    state = state or await asyncio.to_thread(target_state, target)
    if state is None:
        return {"embed": make_embed(NOT_TRACKED_TEXT), "menus": False}
    history = state.history.get(ranked_queue_id(queue), [])
    if days == _SEASON:
        entries, period = season_standings(history, target.server), "This season"
    else:
        entries, period = recent_standings(history, days, server=target.server), days_label(days)
    LOGGER.debug("/lp-graph: %d history entries for %s (queue=%s, days=%s)", len(entries), target.riot_id, queue, days)
    title = f"LP History — {target.riot_id}"
    if not entries:
        return {"embed": make_embed(f"{period} · No LP history recorded.", title=title)}
    summary = await asyncio.to_thread(league_summary_text, target.puuid, entries)
    embed = make_embed(f"{period}\n{summary}", title=title)
    if len(entries) == 1:
        embed.set_footer(text="One game is not enough for a graph.")
        return {"embed": embed}
    chart = await asyncio.to_thread(render_lp_chart, entries)
    if chart is None:
        embed.set_footer(text="Chart unavailable.")
        return {"embed": embed}
    embed.set_image(url=f"attachment://{LP_CHART_FILENAME}")
    return {"embed": embed, "file": chart}


class LpGraphCommands(commands.Cog):
    """Register the LP history chart."""

    def __init__(self, bot: discord.Bot) -> None:
        """Initialize the instance."""
        self.bot = bot

    @discord.slash_command(name="lp-graph", guild_ids=GUILD_IDS, description="Graph stored LP history")
    @discord.option("server", description="Server", choices=SERVERS, required=False)
    @discord.option("username", description="League or Discord username (defaults to you)", required=False)
    @discord.option(
        "queue", description="Ranked queue", choices=["solo", "flex"], required=False
    )
    async def lp_graph(self, ctx, server, username, queue="solo"):
        """Show the last month as both the LP chart and its summary; the post's menu has other ranges."""
        log_command(ctx, server=server, username=username, queue=queue)
        await ctx.defer()
        target, state = await history_target(ctx, server, username)
        if target is None:
            return
        settings = {"queue": queue, "days": _DEFAULT_DAYS}
        reply = await _lp_graph_reply(target, state=state, **settings)
        await send_player_reply(ctx, "lp-graph", target, reply, settings)


def setup(bot: discord.Bot) -> None:
    """Register this command module with the bot."""
    bot.add_cog(LpGraphCommands(bot))
