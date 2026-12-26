"""The ``/tft-match`` completed-match announcement command."""

from __future__ import annotations

import logging

import discord
from discord.ext import commands

from ..announce import (
    MatchAnnouncementView,
    TrackedPlayer,
    build_announcement_embed,
    format_match,
    remember_match_view_state,
)
from ..ranks import fetch_tft_rank
from ..riot import RiotAPIError, get_client
from .shared import (
    GUILD_IDS,
    SERVERS,
    latest_match_id_or_reply,
    log_command,
    riot_to_thread,
    make_embed,
    tft_not_found_embed,
    tft_target_for,
)

LOGGER = logging.getLogger(__name__)


class TftMatchCommands(commands.Cog):
    """Expose completed TFT matches through the shared announcement renderer."""

    def __init__(self, bot: discord.Bot) -> None:
        """Initialize the cog."""
        self.bot = bot

    @discord.slash_command(
        name="tft-match",
        guild_ids=GUILD_IDS,
        description="Show a completed TFT match like an automatic announcement",
    )
    @discord.option("server", description="Server", choices=SERVERS, required=False)
    @discord.option(
        "username",
        description="TFT Riot ID or Discord username (defaults to you)",
        required=False,
    )
    async def tft_match(self, ctx, server, username):
        """Render a player's latest TFT match through the announcement pipeline."""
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
        try:
            selected = await latest_match_id_or_reply(
                ctx, target, tft=True, missing="No matching TFT game found."
            )
            if selected is None:
                return
            match_data = await riot_to_thread(
                get_client().tft_match, selected, target.server
            )
        except RiotAPIError as error:
            LOGGER.info("TFT match fetch failed for %s: %s", target.riot_id, error)
            await ctx.respond(embed=make_embed(f"Could not fetch TFT match data: {error}"))
            return

        rank = await riot_to_thread(fetch_tft_rank, target.puuid, target.server)
        announcement = format_match(
            match_data,
            [TrackedPlayer(target.puuid, target.riot_id, target.server, rank=rank)],
            require_finished=False,
            require_ranked_queue=False,
            game_type="tft",
        )
        if announcement is None:
            await ctx.respond(embed=make_embed("That player was not in this TFT match."))
            return
        embed, chart = await build_announcement_embed(announcement)
        # TFT announcements never carry a stat chart, and a deferred
        # interaction's followup.send raises AttributeError on file=None
        # (unlike channel.send), so only pass the attachment when there is one.
        respond_kwargs = {"embed": embed, "view": MatchAnnouncementView(announcement)}
        if chart is not None:
            respond_kwargs["file"] = chart
        message = await ctx.respond(**respond_kwargs)
        if message is not None:
            await remember_match_view_state(message, message.channel.id, announcement)
        LOGGER.info("Sent /tft-match announcement for %s (%s)", selected, target.riot_id)


def setup(bot: discord.Bot) -> None:
    """Register the TFT match command."""
    bot.add_cog(TftMatchCommands(bot))
