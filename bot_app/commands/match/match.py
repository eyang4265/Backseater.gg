"""The ``/match`` command."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Any

import discord
from discord.ext import commands

from ...announce import (
    MatchAnnouncementView,
    build_announcement_embed,
    format_match,
    remember_match_view_state,
)
from ...announcement_models import MatchAnnouncement
from ...riot import RiotAPIError, get_client
from ..account_switch import announcement_switch, renders, send_player_reply, switch_target
from ..shared import (
    Target,
    target_or_reply,
    GUILD_IDS,
    SERVERS,
    log_command,
    make_embed,
    recent_match_id,
    riot_to_thread,
    tracked_players_in_match,
)

LOGGER = logging.getLogger(__name__)


class MatchRequestError(Exception):
    """A requested match cannot be shown; the text is the reply."""


async def _match_announcement(target: Target, match_id: str) -> MatchAnnouncement:
    """Format one match with the shared announcement formatter."""
    match = await riot_to_thread(get_client().match, match_id, target.server)
    LOGGER.debug("Formatting match %s for %s", match_id, target.riot_id)
    players = await asyncio.to_thread(tracked_players_in_match, match, target)
    announcement = await riot_to_thread(
        format_match, match, players, require_finished=False, require_ranked_queue=False
    )
    if announcement is None:
        raise MatchRequestError("That player was not in this match.")
    return announcement


async def recent_match_announcement(
    puuid: str, recent_game: int, target: Target | None = None
) -> MatchAnnouncement:
    """Format an account's recent match, naming the person's other accounts if any.

    ``target`` is the player when already resolved; the account dropdown only
    knows the PUUID of a linked account.
    """
    target = target or await asyncio.to_thread(switch_target, puuid)
    if target is None:
        raise MatchRequestError("That account is no longer linked.")
    match_id = await recent_match_id(target, recent_game)
    if match_id is None:
        raise MatchRequestError("No matching game found.")
    announcement = await _match_announcement(target, match_id)
    return replace(
        announcement,
        account_switch=await asyncio.to_thread(announcement_switch, puuid, recent_game),
    )


async def _post(announcement: MatchAnnouncement) -> dict[str, Any]:
    """Build a match post like an automatic one, for the shared sender."""
    embed, chart = await build_announcement_embed(announcement)

    async def remember(message: Any) -> None:
        """Save the post the way automatic match posts are saved."""
        await remember_match_view_state(message, message.channel.id, announcement)
        LOGGER.info("Sent /match announcement for match %s",
                    announcement.match.get("metadata", {}).get("matchId"))

    reply = {"embed": embed, "view": MatchAnnouncementView(announcement), "remember": remember}
    # Sending raises on file=None, so only attach a chart that was drawn.
    if chart is not None:
        reply["file"] = chart
    return reply


@renders("match")
async def _recent_match_reply(target: Target, *, recent_game: int) -> dict[str, Any]:
    """Build an account's recent match, or say that it has none."""
    try:
        announcement = await recent_match_announcement(target.puuid, recent_game, target)
    except MatchRequestError as error:
        return {"embed": make_embed(str(error))}
    return await _post(announcement)


class MatchStatsCommands(commands.Cog):
    def __init__(self, bot: discord.Bot) -> None:
        """Initialize the instance."""
        self.bot = bot

    @discord.slash_command(
        guild_ids=GUILD_IDS,
        description="Show a completed match like the match announcement",
    )
    @discord.option("server", description="Server", choices=SERVERS, required=False)
    @discord.option("username", description="League or Discord username (defaults to you)", required=False)
    async def match(self, ctx, server, username):
        """Render a player's latest League match through the announcement path."""
        log_command(ctx, server=server, username=username)
        await ctx.defer()
        target = await target_or_reply(ctx, server, username)
        if target is None:
            return
        try:
            reply = await _recent_match_reply(target, recent_game=0)
        except RiotAPIError as error:
            LOGGER.info("Match fetch failed for %s: %s", target.riot_id, error)
            await ctx.respond(embed=make_embed(f"Could not fetch match data: {error}"))
            return
        await send_player_reply(ctx, "match", target, reply, {"recent_game": 0})


def setup(bot: discord.Bot) -> None:
    """Register this command module with the bot."""
    bot.add_cog(MatchStatsCommands(bot))
