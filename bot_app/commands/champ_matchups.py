"""The public ``/player matchups`` champion matchup command."""

from __future__ import annotations

import discord
from discord.ext import commands

from .history_scan_limit import queue_player_scan
from .matchup_report import MatchupScans, matchup_options
from .shared import GUILD_IDS


class CounterStatsCommands(MatchupScans, commands.Cog):
    """Register the /player matchups command."""

    @discord.slash_command(name="matchups", guild_ids=GUILD_IDS, description="Show champion win rates against every enemy champion")
    @matchup_options
    @queue_player_scan(cooldown=False)
    async def champ_matchups(self, ctx, champion, role, queue, filter: bool, server, username):
        """Show matchup history by final result; never loads timelines."""
        task = await self._start(ctx, champion, role, queue, filter, server, username, laning=False)
        return task is not None and await task


def setup(bot: discord.Bot) -> None:
    """Register this command module with the bot."""
    bot.add_cog(CounterStatsCommands(bot))
