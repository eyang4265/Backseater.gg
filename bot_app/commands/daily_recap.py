"""Public /daily-recap command displaying the latest saved automatic recap."""

import asyncio

import discord
from discord.ext import commands

from .shared import GUILD_IDS, log_command
from ..config import get_settings
from ..daily_summary import RecapPaginator, latest_recap, remember_recap_view
from ..render import make_embed
from ..store import load_guild_channels


class DailyRecapCommands(commands.Cog):
    """Replay saved recap pages from this channel or this server's announcement route."""

    def __init__(self, bot):
        self.bot = bot

    @discord.slash_command(name="daily-recap", guild_ids=GUILD_IDS, description="Show the last published daily recap for this server")
    async def daily_recap(self, ctx):
        """Defer before state reads; replay the recap with the automatic post's buttons, or say none exists."""
        log_command(ctx)
        await ctx.defer()
        if ctx.guild is None:
            await ctx.respond(embed=make_embed("Use `/daily-recap` in a server."), ephemeral=True)
            return
        embeds = await asyncio.to_thread(latest_recap, ctx.channel.id)
        if not embeds:
            routes = await asyncio.to_thread(load_guild_channels)
            channel_id = routes.get(str(ctx.guild.id))
            if channel_id is None:
                fallback = self.bot.get_channel(get_settings().announcement_channel_id)
                if getattr(getattr(fallback, "guild", None), "id", None) == ctx.guild.id:
                    channel_id = fallback.id
            if channel_id is not None and channel_id != ctx.channel.id:
                embeds = await asyncio.to_thread(latest_recap, channel_id)
        if not embeds:
            await ctx.respond(embed=make_embed(
                "No daily recap published yet.",
                title="Daily Recap",
            ))
            return
        view = RecapPaginator(embeds) if len(embeds) > 1 else None
        options = {"view": view} if view is not None else {}
        message = await ctx.respond(embed=embeds[0], allowed_mentions=discord.AllowedMentions.none(), **options)
        if view is not None:
            await remember_recap_view(message, ctx.channel.id, view)


def setup(bot):
    """Register the public daily recap command."""
    bot.add_cog(DailyRecapCommands(bot))
