"""The public ``/leaderboard`` of stored ranks."""

from __future__ import annotations

import logging
import asyncio

import discord
from discord.ext import commands

from ..config import get_settings
from ..leaderboard import LeaderboardRow, leaderboard_rows
from ..paginator import Paginator
from ..render import make_embed, rank_text
from ..store import load_accounts, load_tracker_state
from ..tracker import fetch_all_rank_snapshots
from .shared import GUILD_IDS, log_command, riot_to_thread
from .ranked_history import ranked_queue_id

LOGGER = logging.getLogger(__name__)
LEADERBOARD_PAGE_SIZE = 10


def _leaderboard_embed(items, page: int, pages: int) -> discord.Embed:
    """Render one page of standings."""
    lines = []
    for offset, row in enumerate(items, start=page * LEADERBOARD_PAGE_SIZE + 1):
        standing = rank_text(row.rank) or "Unranked"
        record = f" · {row.rank.wins}W {row.rank.losses}L" if row.rank else ""
        alt = f" (alt of {row.main.riot_id})" if row.main else ""
        lines.append(f"**{offset}. {row.account.riot_id}**{alt} — {standing}{record}")
    embed = make_embed(
        "\n".join(lines) or "No accounts are currently tracked.",
        title="Ranked Leaderboard",
    )
    if pages > 1:
        embed.set_footer(text=f"Page {page + 1}/{pages}")
    return embed


class LeaderboardCommands(commands.Cog):
    """Register the stored-rank leaderboard."""

    def __init__(self, bot: discord.Bot) -> None:
        """Initialize the instance."""
        self.bot = bot

    @discord.slash_command(
        guild_ids=GUILD_IDS, description="Rank tracked accounts from stored snapshots"
    )
    @discord.option(
        "queue", description="Ranked queue", choices=["solo", "flex"], required=False
    )
    @discord.option(
        "refresh", bool, description="Refresh snapshots (owner only)", required=False
    )
    async def leaderboard(self, ctx, queue="solo", refresh=False):
        """Rank tracked accounts, optionally refreshed by the owner."""
        log_command(ctx, queue=queue, refresh=refresh)
        if refresh and ctx.author.id != get_settings().discord_owner_id:
            await ctx.respond(
                embed=make_embed("Only the bot owner can refresh all ranks."),
                ephemeral=True,
            )
            return
        await ctx.defer()
        overrides = None
        if refresh:
            LOGGER.info("/leaderboard: refreshing all rank snapshots (requested by %s)", ctx.author)
            overrides, _failed = await riot_to_thread(fetch_all_rank_snapshots)
            LOGGER.debug("/leaderboard: refresh returned %d overrides, %d failed", len(overrides or {}), len(_failed or []))
        accounts, state = await asyncio.gather(
            asyncio.to_thread(load_accounts), asyncio.to_thread(load_tracker_state)
        )
        rows: list[LeaderboardRow] = leaderboard_rows(
            accounts, state, ranked_queue_id(queue), rank_overrides=overrides
        )
        paginator = Paginator(
            rows,
            author_id=ctx.author.id,
            render_page=_leaderboard_embed,
            page_size=LEADERBOARD_PAGE_SIZE,
        )
        view = paginator if paginator.max_page else None
        paginator.message = await ctx.respond(embed=paginator.render(), view=view)


def setup(bot: discord.Bot) -> None:
    """Register this command module with the bot."""
    bot.add_cog(LeaderboardCommands(bot))
