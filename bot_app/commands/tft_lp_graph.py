"""Graph stored Ranked TFT standings for a linked account."""

from __future__ import annotations

import asyncio

import discord
from discord.ext import commands

from ..charts import LP_CHART_FILENAME, render_lp_chart
from ..history import format_lp_change
from ..lp_history import days_label, recent_standings, tft_rank_history
from ..riot import RiotAPIError
from .shared import (
    GUILD_IDS, SERVERS, log_command, make_embed, tft_not_found_embed, tft_target_for,
)


_DAYS = 30


class TftLpGraphCommands(commands.Cog):
    @discord.slash_command(name="tft-lp-graph", guild_ids=GUILD_IDS, description="Graph a tracked player's Ranked TFT LP history")
    @discord.option("server", description="Server", choices=SERVERS, required=False)
    @discord.option("username", description="TFT Riot ID or Discord username (defaults to you)", required=False)
    async def tft_lp_graph(self, ctx, server, username):
        """Show the last 30 days' chart and LP movement between its first and last standings."""
        log_command(ctx, server=server, username=username)
        await ctx.defer()
        try:
            target = await tft_target_for(ctx, server, username)
        except RiotAPIError as error:
            await ctx.respond(embed=make_embed(f"Could not resolve TFT account: {error}"))
            return
        if target is None:
            await ctx.respond(embed=tft_not_found_embed(username, server, ctx=ctx))
            return

        history = await asyncio.to_thread(tft_rank_history, target.puuid)
        if history is None:
            await ctx.respond(embed=make_embed("TFT LP history is only available for tracked accounts."))
            return
        points = recent_standings(history, _DAYS)
        title = f"Ranked TFT LP — {target.riot_id}"
        period = days_label(_DAYS)
        if not points:
            await ctx.respond(embed=make_embed(f"{period} · No recorded standings.", title=title))
            return

        count = len(points)
        summary = f"{period} · {count} recorded standing{'s' if count != 1 else ''}"
        if count > 1:
            change = points[-1]["v"] - points[0]["v"]
            summary += f" · {format_lp_change(change)} LP"
        embed = make_embed(summary, title=title)
        chart = await asyncio.to_thread(render_lp_chart, points, show_scale=True)
        if chart is None:
            embed.set_footer(text="Chart unavailable.")
            await ctx.respond(embed=embed)
            return
        embed.set_image(url=f"attachment://{LP_CHART_FILENAME}")
        await ctx.respond(embed=embed, file=chart)


def setup(bot: discord.Bot) -> None:
    """Register the Ranked TFT LP graph."""
    bot.add_cog(TftLpGraphCommands())
