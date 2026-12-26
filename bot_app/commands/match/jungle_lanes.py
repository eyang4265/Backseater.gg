"""Jungle proximity analysis command."""

from __future__ import annotations

import logging

import discord
from discord.ext import commands

from ...jungle_proximity_render import build_jungle_proximity_embed
from ...render import make_embed
from ...riot import RiotAPIError, get_client
from ..shared import (
    GUILD_IDS, SERVERS, latest_match_id_or_reply, log_command,
    riot_to_thread, target_or_reply,
)

LOGGER = logging.getLogger(__name__)


class JungleProximityCommands(commands.Cog):
    """Register the /jungle-lanes command."""

    def __init__(self, bot: discord.Bot) -> None:
        self.bot = bot

    @discord.slash_command(name="jungle-lanes", guild_ids=GUILD_IDS, description="Show both junglers' lane proximity for a match")
    @discord.option("server", description="Server", choices=SERVERS, required=False)
    @discord.option("username", description="League or Discord username (defaults to you)", required=False)
    async def jungle_lanes(self, ctx, server, username):
        """Show both team junglers' lane-proximity scores, matching /match's Jungle Proximity display."""
        log_command(ctx, server=server, username=username)
        await ctx.defer()
        target = await target_or_reply(ctx, server, username)
        if target is None:
            return
        try:
            selected_id = await latest_match_id_or_reply(ctx, target)
            if selected_id is None:
                return
            match = await riot_to_thread(get_client().match, selected_id, target.server)
            try:
                timeline = await riot_to_thread(get_client().match_timeline, selected_id, target.server)
            except RiotAPIError:
                LOGGER.debug("No timeline available for match %s; proceeding without it", selected_id)
                timeline = None
        except RiotAPIError as error:
            LOGGER.info("Jungle proximity fetch failed for %s: %s", target.riot_id, error)
            await ctx.respond(embed=make_embed(f"Could not fetch jungle proximity data: {error}"))
            return

        LOGGER.info("Rendering jungle proximity for match %s (%s)", selected_id, target.riot_id)
        embed, heatmap = await build_jungle_proximity_embed(match, timeline)
        if heatmap is not None:
            await ctx.respond(embed=embed, file=heatmap)
        else:
            await ctx.respond(embed=embed)


def setup(bot: discord.Bot) -> None:
    """Register this command module with the bot."""
    bot.add_cog(JungleProximityCommands(bot))
