"""Owner-only ``/owner``: maintenance, diagnostics, and speaking or cleaning up as the bot.

Every subcommand carries its own owner check as well as the group's, so nothing
runs for anyone else.
"""

from __future__ import annotations

import logging

import discord
from discord.ext import commands

from ..accounts import refresh_riot_ids
from ..owner_debug import owner_reply_private
from ..render import make_embed
from ..request_priority import run_background
from .command_directory import _chunks, build_owner_command_directory
from .shared import GUILD_IDS, log_command

LOGGER = logging.getLogger(__name__)

_EMBED_DESCRIPTION_LIMIT = 4096


class OwnerCommand(commands.Cog):
    """The owner's tools, grouped so they take one place in the command list."""

    owner = discord.SlashCommandGroup(
        "owner", "Bot maintenance and diagnostics (owner only)",
        guild_ids=GUILD_IDS, checks=[commands.is_owner().predicate],
    )

    def __init__(self, bot: discord.Bot) -> None:
        """Initialize the command cog."""
        self.bot = bot

    @owner.command(name="help", description="List owner-only commands (owner only)")
    @commands.is_owner()
    async def help(self, ctx):
        """List every registered owner-only command, including those outside this group."""
        private = owner_reply_private(ctx)
        log_command(ctx)
        await ctx.respond(embed=build_owner_command_directory(self.bot), ephemeral=private)
        LOGGER.info("Sent owner-command directory")

    @owner.command(name="disabled", description="List commands that are switched off (owner only)")
    @commands.is_owner()
    async def disabled(self, ctx):
        """List each command registration leaves out, Worlds first, with its own description."""
        # The registry imports this module, so it can only be imported back here.
        from . import disabled_command_groups

        private = owner_reply_private(ctx)
        log_command(ctx)
        await ctx.defer(ephemeral=private)
        groups = disabled_command_groups()
        count = sum(map(len, groups.values()))
        embed = make_embed(f"{count} switched off" if count else "No commands are switched off.",
                           title="Disabled Commands")
        for heading, switched_off in groups.items():
            lines = [f"**`/{command.qualified_name}`** — {command.description}" for command in switched_off]
            for index, chunk in enumerate(_chunks(lines)):
                embed.add_field(name=heading if index == 0 else f"{heading} (continued)", value=chunk, inline=False)
        await ctx.respond(embed=embed, ephemeral=private)
        LOGGER.info("Sent disabled-command list (%d commands)", count)

    async def _refresh_riot_ids(self, ctx) -> None:
        """Re-resolve every tracked account's Riot ID and report what moved."""
        private = owner_reply_private(ctx)
        log_command(ctx)
        await ctx.defer(ephemeral=private)

        LOGGER.info("Refreshing Riot IDs for all tracked accounts")
        result = await run_background(refresh_riot_ids)
        lines = [*result.changed, f"Unchanged: {result.unchanged}"]
        if result.failed:
            lines += ["Failed:", *result.failed]
        report = "\n".join(lines)

        LOGGER.info("Riot ID refresh: %s", report.replace("\n", "; "))
        await ctx.respond(
            embed=make_embed(
                report[:_EMBED_DESCRIPTION_LIMIT], title="Update Complete"
            ),
            ephemeral=private,
        )

    @owner.command(name="reload", description="Update every saved Riot ID (owner only)")
    @commands.is_owner()
    async def reload(self, ctx):
        """Refresh every saved Riot ID."""
        await self._refresh_riot_ids(ctx)

    @owner.command(name="msg", description="Send a message as the bot (owner only)")
    @commands.is_owner()
    @discord.option("message", str, description="What should the bot say?", max_length=2000)
    @discord.option(
        "channel",
        discord.TextChannel,
        description="Channel to send in (defaults to this channel)",
        required=False,
    )
    async def msg(self, ctx: discord.ApplicationContext, message: str, channel=None):
        """Send ``message`` to ``channel`` (or the invoking channel) as the bot."""
        private = owner_reply_private(ctx)
        log_command(ctx, channel=channel, message_length=len(message))
        await ctx.defer(ephemeral=private)
        target = channel or ctx.channel
        try:
            await target.send(message)
        except discord.Forbidden:
            LOGGER.warning("/owner msg denied permission to send in channel %s", target.id)
            await ctx.respond(
                f"I don't have permission to send messages in {target.mention}.",
                ephemeral=private,
            )
            return
        except discord.HTTPException as error:
            LOGGER.warning("/owner msg rejected by Discord for channel %s: %s", target.id, error)
            await ctx.respond(
                "Discord rejected that message. Check the bot logs.", ephemeral=private
            )
            return

        LOGGER.info("Sent owner message to channel %s", target.id)
        await ctx.respond(f"Sent to {target.mention}.", ephemeral=private)

    @owner.command(name="purge", description="Delete recent messages sent by the bot (owner only)")
    @commands.is_owner()
    @discord.option(
        "number",
        int,
        description="Number of recent bot messages to delete",
        min_value=1,
        max_value=1000,
    )
    async def purge(self, ctx: discord.ApplicationContext, number: int) -> None:
        """Delete the latest ``number`` bot-authored messages in this channel."""
        private = owner_reply_private(ctx)
        await ctx.defer(ephemeral=private)
        log_command(ctx, number=number)

        bot_user = self.bot.user
        if bot_user is None:
            await ctx.edit(content="The bot user is not available yet.")
            return

        deleted = 0
        try:
            async for message in ctx.channel.history(limit=None, oldest_first=False):
                if message.author.id != bot_user.id:
                    continue
                source = getattr(message, "interaction_metadata", None)
                if getattr(source, "id", None) == ctx.interaction.id:
                    continue  # This command's own reply, when a debug session makes it public.
                try:
                    await message.delete()
                except discord.NotFound:
                    continue
                deleted += 1
                if deleted >= number:
                    break
        except discord.Forbidden:
            LOGGER.warning("/owner purge lacks message permissions in channel %s", ctx.channel.id)
            await ctx.edit(
                content=(
                    f"Deleted {deleted} bot message(s), then lost permission to "
                    "read or delete messages in this channel."
                )
            )
            return
        except discord.HTTPException as error:
            LOGGER.warning("/owner purge failed in channel %s: %s", ctx.channel.id, error)
            await ctx.edit(
                content=f"Deleted {deleted} bot message(s) before Discord rejected the request."
            )
            return

        LOGGER.info(
            "Purged %d/%d bot messages from channel %s",
            deleted,
            number,
            ctx.channel.id,
        )
        if deleted == number:
            content = f"Deleted the latest {deleted} bot message(s)."
        else:
            content = f"Deleted {deleted} bot message(s); only {deleted} were found."
        await ctx.edit(content=content)


def setup(bot: discord.Bot) -> None:
    """Register the /owner command group."""
    bot.add_cog(OwnerCommand(bot))
