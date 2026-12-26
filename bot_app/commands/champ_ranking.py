"""Public /player ranking leaderboard of tracked players' champion records."""

import asyncio
import time
import logging

import discord
from discord.ext import commands

from .disabled import PLAYER_GROUP
from .history_scan_limit import queue_player_scan
from .shared import GUILD_IDS, log_command
from ..fetch_share import keeping
from ..best_player import QUEUE_CHOICES
from ..best_player_history import fetch_best_players
from ..history import HISTORY_LABEL
from ..paginator import Paginator
from ..render import make_embed
from ..request_priority import run_background

LOGGER = logging.getLogger(__name__)


def bestplayer_embed(rows, names, page=0, pages=1, min_games=10, queue="All Games", coverage=None):
    """Render concise filters and ten pairs with plain rank labels."""
    embed = make_embed(
        f"{HISTORY_LABEL} · {queue} · **{min_games}+ games per champion**",
        title="Best Player — Champion Win Rates",
    )
    if coverage is not None:
        if coverage.incomplete_accounts or coverage.unavailable_matches:
            embed.description += (f"\n**Partial history:** {coverage.incomplete_accounts} incomplete accounts; "
                                  f"{coverage.unavailable_matches} unavailable matches.")
    if not rows:
        embed.description += f"\nNo tracked player has at least {min_games} valid games on a champion yet."
        return embed
    embed.add_field(name="Player", value="\n".join(
        f"#{page * 10 + index + 1} {discord.utils.escape_markdown(names.get(row.puuid, 'Unknown player'))[:80]}"
        for index, row in enumerate(rows)), inline=True)
    embed.add_field(name="Champion", value="\n".join(
        discord.utils.escape_markdown(row.champion)[:80] for row in rows), inline=True)
    embed.add_field(name="Win rate · Record", value="\n".join(
        f"{row.win_rate:.1%} · {row.wins}W–{row.games-row.wins}L ({row.games} games)"
        for row in rows), inline=True)
    embed.set_footer(text=f"Page {page+1}/{pages}")
    return embed


class BestPlayerCommands(commands.Cog):
    """Fetch every counted game of tracked players and show qualifying records."""

    def __init__(self):
        """Run one roster-wide scan at a time; later ones wait and reuse its fetches."""
        self._turn = asyncio.Lock()
        self._pending = 0
        self._window_end: int | None = None
        self._answers: dict = {}

    async def _scan(self, message, min_games, queue):
        """Refresh a normal channel message so long scans survive webhook expiry."""
        status = None

        def record(done, total, matches):
            nonlocal status
            status = (done, total, matches)

        task = asyncio.create_task(run_background(
            fetch_best_players, min_games, queue, progress=record, end_time=self._window_end))
        shown = None
        while not task.done():
            finished, _ = await asyncio.wait({task}, timeout=5)
            if finished or status is None or shown == status:
                continue
            shown = status
            done, total, matches = status
            try:
                await message.edit(embed=make_embed(
                    f"Fetching match history… {done}/{total} accounts, {matches} unique matches.\n"
                    f"{queue} · Minimum {min_games} games", title="Best Player — Scanning"))
            except discord.DiscordException:
                LOGGER.debug("Could not edit bestplayer scan progress", exc_info=True)
        return await task

    @discord.slash_command(name="ranking", guild_ids=GUILD_IDS, description="Rank tracked players' champion win rates since patch 26.1")
    @discord.option("min_games", int, description="Minimum games per champion (default 10)", min_value=1, required=False)
    @discord.option("queue", str, description="Queue filter (default All Games)", choices=QUEUE_CHOICES, required=False)
    @queue_player_scan(cooldown=False, shared_turn=lambda cog: cog._turn)
    async def champ_ranking(self, ctx, min_games=10, queue="All Games"):
        """Acknowledge, show scan progress, then publish a paginated history ranking."""
        log_command(ctx, min_games=min_games, queue=queue)
        if not self._pending:  # Scans queued together cover the same games.
            self._window_end, self._answers = int(time.time()), {}
        self._pending += 1
        message = None
        try:
            await ctx.defer()
            reply = await ctx.respond(embed=make_embed(
                "Fetching tracked-player history…",
                title="Best Player — Scanning"))
            message = reply.channel.get_partial_message(reply.id)
            with keeping(self._answers):
                result = await self._scan(message, min_games, queue)
            paginator = Paginator(result.rows, author_id=ctx.author.id, page_size=10,
                render_page=lambda items, page, pages: bestplayer_embed(
                    items, result.names, page, pages, min_games, queue, result))
            paginator.message = message
            await message.edit(embed=paginator.render(), view=paginator if paginator.max_page else None,
                               allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            LOGGER.exception("Could not finish bestplayer history scan")
            if message is not None:
                await message.edit(embed=make_embed("The history scan failed. Please try again.", title="Best Player"))
        finally:
            self._pending -= 1
        return True


def setup(bot):
    """Register the public bestplayer command."""
    bot.add_cog(BestPlayerCommands())
