"""Owner-only ``/owner-debug``: try commands out, then remove the bot's replies to them."""

from __future__ import annotations

import logging

import discord
from discord.ext import commands

from ..owner_debug import OwnerDebug
from ..render import make_embed
from ..state_files import StateFileError
from .shared import GUILD_IDS, log_command

LOGGER = logging.getLogger(__name__)

_UNREADABLE = "The saved debug session is unreadable, so nothing was changed. Check the bot logs."


class OwnerDebugCommand(commands.Cog):
    """Start and end a debug session, and pass Discord's events to its recorder."""

    owner_debug = discord.SlashCommandGroup(
        "owner-debug", "Clean up after testing commands (owner only)",
        guild_ids=GUILD_IDS, checks=[commands.is_owner().predicate],
    )

    def __init__(self, bot: discord.Bot) -> None:
        """Initialize the command cog."""
        self.sessions = OwnerDebug(bot)

    @owner_debug.command(name="start", description="Start a debug session (owner only)")
    @commands.is_owner()
    async def start(self, ctx):
        """Open a session, unless one is open, and save it so that it survives a restart."""
        log_command(ctx)
        try:
            session = self.sessions.open(ctx.interaction.id, ctx.author.id, ctx.interaction.channel_id)
        except StateFileError:
            LOGGER.exception("Could not start an owner debug session")
            await ctx.respond(embed=make_embed(_UNREADABLE), ephemeral=True)
            return
        if session is None:
            await ctx.respond(
                embed=make_embed("A debug session is already running."),
                ephemeral=not self.sessions.covers(ctx.interaction),
            )
            return
        try:
            await ctx.defer()
        except Exception:
            self.sessions.discard(session)
            raise
        if not await self.sessions.save():
            self.sessions.discard(session)
            await ctx.respond(embed=make_embed("Could not save the debug session, so it did not start."))
            return
        self.sessions.watch(session)
        await ctx.respond(embed=make_embed("Debug session started in this channel. It ends by itself after 1 hour."))

    @owner_debug.command(name="end", description="Delete your command replies in the debug channel (owner only)")
    @commands.is_owner()
    async def end(self, ctx):
        """Close the open session and report what was deleted.

        Always private: the session is over, so nothing would delete a public report.
        """
        log_command(ctx)
        await ctx.defer(ephemeral=True)
        try:
            result = await self.sessions.end(ctx.interaction.id)
        except StateFileError:
            LOGGER.exception("Could not end the owner debug session")
            await ctx.respond(embed=make_embed(_UNREADABLE), ephemeral=True)
            return
        text = "No debug session is running." if result is None else result.summary()
        LOGGER.info("Owner debug end | %s", text.replace("\n", " | "))
        await ctx.respond(embed=make_embed(text), ephemeral=True)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Continue or finish a session saved before a restart."""
        self.sessions.resume()

    @commands.Cog.listener()
    async def on_application_command(self, ctx) -> None:
        """Note each command as it arrives, before it can reply."""
        await self.sessions.command_started(ctx.interaction)

    @commands.Cog.listener()
    async def on_application_command_completion(self, ctx) -> None:
        """Note that a command finished."""
        await self.sessions.command_finished(ctx.interaction)

    @commands.Cog.listener()
    async def on_application_command_error(self, ctx, _error) -> None:
        """Note that a command failed; ``main`` still handles the error itself."""
        await self.sessions.command_finished(ctx.interaction)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Offer every new message to the recorder, which ignores all but covered replies."""
        await self.sessions.message_created(message)


def setup(bot: discord.Bot) -> None:
    """Register the /owner-debug command group."""
    bot.add_cog(OwnerDebugCommand(bot))
