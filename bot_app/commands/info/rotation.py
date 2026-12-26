"""The public ``/rotation`` champion list."""

from __future__ import annotations

import asyncio
import logging

import discord
from discord.ext import commands

from ... import ddragon
from ...emoji import champion_emoji, prefixed
from ...render import make_embed
from ...riot import RiotAPIError, get_client
from ..shared import GUILD_IDS, log_command, riot_to_thread

LOGGER = logging.getLogger(__name__)


class RiotInfoCommands(commands.Cog):
    def __init__(self, bot: discord.Bot) -> None:
        """Initialize the instance."""
        self.bot = bot

    @discord.slash_command(guild_ids=GUILD_IDS, description="Current Champion Rotation")
    async def rotation(self, ctx):
        """This week's free champion rotation, alphabetically, with champion icons."""
        log_command(ctx)
        await ctx.defer()

        try:
            champion_ids = await riot_to_thread(get_client().champion_rotation)
        except RiotAPIError as error:
            LOGGER.info("Champion rotation fetch failed: %s", error)
            await ctx.respond(
                embed=make_embed(f"Could not fetch the rotation: {error}")
            )
            return
        LOGGER.debug("Fetched %d rotation champion ids", len(champion_ids))

        catalog = await asyncio.to_thread(ddragon.catalog)
        if catalog is None:
            await ctx.respond(
                embed=make_embed(
                    "Champion data unavailable."
                )
            )
            return

        champions = {
            champion
            for champion_id in champion_ids
            if (champion := catalog.by_key(champion_id)) is not None
        }
        lines = [
            prefixed(champion_emoji(champion), champion.name)
            for champion in sorted(champions, key=lambda champion: champion.name)
        ]
        LOGGER.info("Sent champion rotation (%d champions)", len(lines))
        await ctx.respond(
            embed=make_embed("\n".join(lines) or "—", title="Current Champion Rotation")
        )


def setup(bot: discord.Bot) -> None:
    """Register this command module with the bot."""
    bot.add_cog(RiotInfoCommands(bot))
