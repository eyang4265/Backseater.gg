"""Public information command group."""

import discord

from .rotation import RiotInfoCommands, setup as setup_rotation
from .server_status import setup as setup_server_status


__all__ = ["RiotInfoCommands", "setup"]


def setup(bot: discord.Bot) -> None:
    """Register this command module with the bot."""
    setup_rotation(bot)
    setup_server_status(bot)
