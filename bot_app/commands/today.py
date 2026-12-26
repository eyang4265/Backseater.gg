"""The public ``/today`` LP summary."""

from __future__ import annotations

import asyncio
import logging
import discord
from discord.ext import commands

from ..lp_history import league_summary_text, recent_standings
from ..render import make_embed
from .account_switch import renders, send_player_reply
from .shared import GUILD_IDS, SERVERS, log_command
from .ranked_history import NOT_TRACKED_TEXT, history_target, ranked_queue_id, target_state

LOGGER = logging.getLogger(__name__)


@renders("today")
async def _today_reply(target, *, queue, state=None):
    """Build the summary for one account, or a brief status when it has no LP."""
    state = state or await asyncio.to_thread(target_state, target)
    if state is None:
        return {"embed": make_embed(NOT_TRACKED_TEXT)}
    entries = recent_standings(
        state.history.get(ranked_queue_id(queue), []), 1,
        server=target.server,
    )
    LOGGER.debug(
        "/today: %d entries for %s (queue=%s)", len(entries), target.riot_id, queue,
    )
    if not entries:
        return {"embed": make_embed("No LP history recorded today.")}
    text = await asyncio.to_thread(league_summary_text, target.puuid, entries)
    return {"embed": make_embed(text, title=f"Today — {target.riot_id}")}


class TodayCommands(commands.Cog):
    """Register the recent LP summary."""

    def __init__(self, bot: discord.Bot) -> None:
        """Initialize the instance."""
        self.bot = bot

    @discord.slash_command(
        guild_ids=GUILD_IDS, description="Show today's stored LP changes"
    )
    @discord.option("server", description="Server", choices=SERVERS, required=False)
    @discord.option("username", description="League or Discord username (defaults to you)", required=False)
    @discord.option(
        "queue", description="Ranked queue", choices=["solo", "flex"], required=False
    )
    async def today(self, ctx, server, username, queue="solo"):
        """Summarize today's saved LP movement in Pacific time, with a brief status when empty."""
        log_command(ctx, server=server, username=username, queue=queue)
        await ctx.defer()
        target, state = await history_target(ctx, server, username)
        if target is None:
            return
        settings = {"queue": queue}
        reply = await _today_reply(target, state=state, **settings)
        await send_player_reply(ctx, "today", target, reply, settings)


def setup(bot: discord.Bot) -> None:
    """Register this command module with the bot."""
    bot.add_cog(TodayCommands(bot))
