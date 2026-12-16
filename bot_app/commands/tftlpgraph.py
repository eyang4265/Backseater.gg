"""Graph stored Ranked TFT standings for a linked account."""

from __future__ import annotations

import asyncio

import discord
from discord.ext import commands

from ..charts import LP_CHART_FILENAME, recent_lp_points, render_lp_chart
from ..lp_history import tft_rank_history
from ..services.riot_api import RiotAPIError
from .shared import (
    GUILD_IDS, SERVERS, log_command, make_embed, tft_not_found_embed, tft_target_for,
)


class TftLpGraphCommands(commands.Cog):
    @discord.slash_command(guild_ids=GUILD_IDS, description="Graph a tracked player's Ranked TFT LP history")
    @discord.option("server", description="Server", choices=SERVERS, required=False)
    @discord.option("username", description="TFT Riot ID or Discord username (defaults to you)", required=False)
    @discord.option("days", int, description="Days to show (default 30)", min_value=1, max_value=365, default=30)
    async def tftlpgraph(self, ctx, server, username, days=30):
        """Show the chart and LP movement between the first and last visible standings."""
        log_command(ctx, server=server, username=username, days=days)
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
        points = recent_lp_points(history, days)
        title = f"Ranked TFT LP — {target.riot_id}"
        period = f"Last {days} day{'s' if days != 1 else ''}"
        if not points:
            await ctx.respond(embed=make_embed(f"{period} · No recorded standings.", title=title))
            return

        count = len(points)
        summary = f"{period} · {count} recorded standing{'s' if count != 1 else ''}"
        if count > 1:
            change = points[-1]["v"] - points[0]["v"]
            summary += f" · {change:+d} LP"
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
