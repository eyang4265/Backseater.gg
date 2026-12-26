"""The public ``/player laning`` champion lane-lead command."""

from __future__ import annotations

import discord
from discord.ext import commands

from .history_scan_limit import queue_player_scan
from .matchup_report import MatchupScans, matchup_options
from .shared import GUILD_IDS


class ChampLaningCommands(MatchupScans, commands.Cog):
    """Register the /player laning command."""

    @discord.slash_command(name="laning", guild_ids=GUILD_IDS, description="Show how often you lead in gold at 15 minutes against each enemy champion")
    @matchup_options
    @queue_player_scan()
    async def champ_laning(self, ctx, champion, role, queue, filter: bool, server, username):
        """Show 15-minute gold leads and hold shared scan admission until the report is ready.

        Returns True once the scan has finished, for ``queue_player_scan``.
        """
        task = await self._start(ctx, champion, role, queue, filter, server, username, laning=True)
        return task is not None and await task


def setup(bot: discord.Bot) -> None:
    """Register this command module with the bot."""
    bot.add_cog(ChampLaningCommands(bot))
