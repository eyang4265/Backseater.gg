"""Player-facing command group."""

import discord

from .profile import PlayerCommands, setup as setup_profile

__all__ = ["PlayerCommands", "setup"]


def setup(bot: discord.Bot) -> None:
    """Register the player command modules with the bot."""
    setup_profile(bot)
