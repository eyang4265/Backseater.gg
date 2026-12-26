"""Public ``/player roles`` report over every counted game."""

from __future__ import annotations

import asyncio
import logging

import discord
from discord.ext import commands

from .. import emoji
from ..champion_pool import ROLE_NAMES, ROLES, aggregate_pool
from ..match_cache import get_match_cache
from ..history import HISTORY_LABEL
from ..match_history import HistoryStatus, every_match
from ..render import make_embed
from ..request_priority import run_background
from ..routing import opgg_url
from ..riot import RiotAPIError, get_client
from .shared import target_or_reply, GUILD_IDS, SERVERS, log_command, set_player_author
from .history_scan_limit import queue_player_scan, with_progress

LOGGER = logging.getLogger(__name__)
MAX_ROWS_PER_ROLE = 5
QUEUE_CHOICES = ("All SR", "Ranked Solo/Duo", "Ranked Flex")


def _load_matches(puuid: str, server: str, progress=None) -> tuple[list[dict], int, int, bool]:
    """Load every counted match, saved ones first, keeping only the player's own row of each.

    Returns the matches, how many were found, how many of those could not be loaded, and
    whether Riot could not list them all. Raises Riot's error if there is nothing at all.
    """
    status = HistoryStatus()
    matches = []
    for payload in every_match(
        get_client(), puuid, server, status,
        saved=get_match_cache().recent_match_ids(puuid), progress=progress,
    ):
        info = payload.get("info") or {}
        mine = [row for row in info.get("participants") or () if row.get("puuid") == puuid]
        # A year of whole matches would take hundreds of megabytes.
        matches.append({"info": {
            "queueId": info.get("queueId"), "gameDuration": info.get("gameDuration"), "participants": mine}})
    if status.error is not None and not matches:
        raise status.error
    return matches, len(matches) + status.unavailable, status.unavailable, status.incomplete


def _pool_embed(
    matches: list[dict], puuid: str, queue: str,
    checked: int, failures: int, profile_url: str | None = None, partial: bool = False,
) -> discord.Embed:
    """Render role columns with display names and Wukong/MonkeyKing icon support."""
    rows = aggregate_pool(matches, puuid, queue)
    games = sum(row.games for row in rows)
    embed = make_embed(
        f"{HISTORY_LABEL} · {queue} · {games} eligible games from {checked} matches"
        + (f" · {failures} unavailable" if failures else "")
        + (" · Partial history" if partial else ""),
        title="Champion Pool",
    )
    if profile_url:
        embed.url = profile_url
    if not rows:
        embed.description += "\nNo eligible games with a recorded role were found."
        return embed
    for role in ROLES:
        role_rows = sorted(
            (row for row in rows if row.role == role),
            key=lambda row: (-row.games, -row.win_rate, row.champion.casefold()),
        )
        if not role_rows:
            continue
        shown = role_rows[:MAX_ROWS_PER_ROLE]
        suffix = f" (+{len(role_rows) - len(shown)} more)" if len(role_rows) > len(shown) else ""
        embed.add_field(
            name=ROLE_NAMES[role] + suffix,
            value="\n".join(
                emoji.prefixed(
                    emoji.champion_emoji(None, name=row.champion)
                    or (emoji.champion_emoji(None, name="MonkeyKing") if row.champion == "Wukong" else None),
                    row.champion,
                )
                for row in shown
            ),
            inline=True,
        )
        embed.add_field(name="Record · WR", value="\n".join(
            f"{row.wins}W–{row.games-row.wins}L · {row.win_rate:.0%}" for row in shown
        ), inline=True)
        # Keep each role on its own row in Discord's three-column embed grid.
        embed.add_field(name="\u200b", value="\u200b", inline=True)
    return embed


class ChampionPoolCommands(commands.Cog):
    """Register the public champion pool report."""

    def __init__(self, bot: discord.Bot) -> None:
        self.bot = bot

    @discord.slash_command(name="roles", guild_ids=GUILD_IDS, description="Show your champion record by role")
    @discord.option("queue", description="Summoner's Rift queue scope", choices=QUEUE_CHOICES, required=False)
    @discord.option("server", description="Player's server", choices=SERVERS, required=False)
    @discord.option("username", description="League or Discord username (defaults to you)", required=False)
    @queue_player_scan()
    async def champ_roles(self, ctx, queue="All SR", server=None, username=None):
        """Show role records with shared cooldown and in-flight scan protection.

        Returns True once the report is sent, for ``queue_player_scan``.
        """
        log_command(ctx, queue=queue, server=server, username=username)
        await ctx.defer()
        target = await target_or_reply(ctx, server, username)
        if target is None:
            return
        message = await ctx.respond(embed=make_embed("Scanning match history…", title="Champion Pool"))
        # A long scan outlasts the interaction, so the post is edited through its channel.
        post = message.channel.get_partial_message(message.id)

        async def show(done: int, total: int) -> None:
            await post.edit(embed=make_embed(
                f"Scanning match history… {done}/{total} games", title="Champion Pool"))

        try:
            matches, checked, failures, partial = await with_progress(show, lambda record: run_background(
                _load_matches, target.puuid, target.server, progress=record))
            embed = _pool_embed(
                matches, target.puuid, queue, checked, failures,
                opgg_url(target.server, target.riot_id), partial,
            )
            set_player_author(embed, target)
            await post.edit(embed=embed)
        except discord.NotFound:
            LOGGER.info("champion roles scan finished after its message was removed")
        except Exception as error:
            text = "The history scan failed. Please try again."
            if isinstance(error, RiotAPIError):
                text = f"Could not load match history: {error}"
            else:
                LOGGER.exception("Could not finish champion roles history scan")
            try:
                await post.edit(embed=make_embed(text, title="Champion Pool"))
            except discord.HTTPException:
                LOGGER.debug("Could not report a failed champion roles scan", exc_info=True)
            return
        return True


def setup(bot: discord.Bot) -> None:
    """Register the champion pool command cog."""
    bot.add_cog(ChampionPoolCommands(bot))
