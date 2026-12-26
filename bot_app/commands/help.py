"""The public ``/help`` command; ``/commands`` does the same through ``help_menu``."""

from __future__ import annotations

import discord
from discord.ext import commands

from .help_menu import help_command, send_help
from .shared import log_command


class HelpCommands(commands.Cog):
    """List the public commands of one game, or explain a single command."""

    def __init__(self, bot: discord.Bot) -> None:
        """Initialize the instance."""
        self.bot = bot

    @help_command("help")
    async def help(self, ctx: discord.ApplicationContext, command: str | None) -> None:
        """Run the shared help command."""
        log_command(ctx)
        await send_help(self.bot, ctx, command)


def setup(bot: discord.Bot) -> None:
    """Register this command module with the bot."""
    bot.add_cog(HelpCommands(bot))
