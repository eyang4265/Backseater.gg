"""Public ``/channel set`` and ``/channel remove`` for per-server announcement routes."""

import asyncio
import logging

import discord
from discord.ext import commands

from ..channel_settings import (
    configure_channel, disable_channels, TYPE_LABELS, worlds_permissions_available,
    WORLDS_PERMISSION_ERROR,
)
from ..render import make_embed
from .disabled import DISABLED_COMMANDS
from .shared import GUILD_IDS, log_command

LOGGER = logging.getLogger(__name__)

# Worlds is offered only while the Worlds commands are on, so that with them off
# neither subcommand touches a saved Worlds channel.
WORLDS_OFFERED = "worlds" not in DISABLED_COMMANDS

CHANNEL_TYPES = [discord.OptionChoice(name="Tracked Players", value="players")]
if WORLDS_OFFERED:
    CHANNEL_TYPES += [discord.OptionChoice(name="Worlds", value="worlds"),
                      discord.OptionChoice(name="Both", value="both")]

REMOVE_DEFAULT = "both" if WORLDS_OFFERED else "players"
SET_DESCRIPTION = ("Set the channel for tracked players, Worlds, or both" if WORLDS_OFFERED
                   else "Set the channel for tracked players")
REMOVE_DESCRIPTION = ("Disable tracked-player announcements, Worlds, or both" if WORLDS_OFFERED
                      else "Disable tracked-player announcements")


_has_manage_server = commands.has_permissions(manage_guild=True).predicate


async def manage_server_or_bot_owner(ctx) -> bool:
    """Allow Manage Server, or the bot's owner whatever their permissions in the server."""
    try:
        return await _has_manage_server(ctx)
    except commands.MissingPermissions:
        if await ctx.bot.is_owner(ctx.author):
            return True
        raise


class ChannelCommands(commands.Cog):
    """Set or disable tracked-player posts, Worlds posts, or both (Manage Server or bot owner)."""

    channel = discord.SlashCommandGroup(
        "channel", "Set or remove this server's announcement channel", guild_ids=GUILD_IDS
    )

    @channel.command(name="set", description=SET_DESCRIPTION)
    @commands.check(manage_server_or_bot_owner)
    @discord.option("channel", discord.TextChannel, description="Announcement channel", required=False)
    @discord.option("type", str, choices=CHANNEL_TYPES, default="players", description="Which announcements to configure")
    async def set_channel(self, ctx, channel=None, type="players"):
        """Defer before saving the selected type; an omitted channel means this channel."""
        await ctx.defer(ephemeral=True)
        log_command(ctx, channel=channel, type=type)
        if ctx.guild is None:
            await ctx.respond(embed=make_embed("Use `/channel set` in a server."), ephemeral=True)
            return
        selected = channel or ctx.channel
        if type in ("worlds", "both") and not worlds_permissions_available(selected, ctx.guild.me):
            await ctx.respond(embed=make_embed(WORLDS_PERMISSION_ERROR), ephemeral=True)
            return
        await asyncio.to_thread(configure_channel, ctx.guild.id, selected.id, type)
        LOGGER.info("Guild %s announcement type=%s channel=%s", ctx.guild.id, type, selected.id)
        await ctx.respond(embed=make_embed(f"{TYPE_LABELS[type]} will be posted in {selected.mention}."), ephemeral=True)

    @channel.command(name="remove", description=REMOVE_DESCRIPTION)
    @commands.check(manage_server_or_bot_owner)
    @discord.option("type", str, choices=CHANNEL_TYPES, default=REMOVE_DEFAULT, description="Which announcements to disable")
    async def remove_channel(self, ctx, type=REMOVE_DEFAULT):
        """Defer before disabling only the selected routes and their fallbacks."""
        await ctx.defer(ephemeral=True)
        log_command(ctx, type=type)
        if ctx.guild is None:
            await ctx.respond(embed=make_embed("Use `/channel remove` in a server."), ephemeral=True)
            return
        await asyncio.to_thread(disable_channels, ctx.guild.id, type)
        LOGGER.info("Disabled announcements guild=%s type=%s", ctx.guild.id, type)
        await ctx.respond(embed=make_embed(f"{TYPE_LABELS[type]} disabled."), ephemeral=True)


def setup(bot):
    """Register the public announcement channel commands."""
    bot.add_cog(ChannelCommands())
