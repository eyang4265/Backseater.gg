"""The public ``/commands`` command: ``/help`` under another name, through ``help_menu``."""

from __future__ import annotations

import discord
from discord.ext import commands

from .help_menu import help_command, send_help
from .shared import log_command


class CommandsCommands(commands.Cog):
    """Offer ``/help`` as ``/commands``."""

    def __init__(self, bot: discord.Bot) -> None:
        """Initialize the instance."""
        self.bot = bot

    @help_command("commands")
    async def list_commands(self, ctx: discord.ApplicationContext, command: str | None) -> None:
        """Run the shared help command."""
        log_command(ctx)
        await send_help(self.bot, ctx, command)


def setup(bot: discord.Bot) -> None:
    """Register this command module with the bot."""
    bot.add_cog(CommandsCommands(bot))
