"""The public ``/server-status`` report."""

from __future__ import annotations

import logging
from typing import Any, Sequence

import discord
from discord.ext import commands

from ...render import make_embed
from ...riot import RiotAPIError, get_client
from ...routing import DEFAULT_PLATFORM
from ..shared import GUILD_IDS, SERVERS, log_command, riot_to_thread

LOGGER = logging.getLogger(__name__)


def _english(items: Sequence[dict[str, Any]] | None) -> str | None:
    """Pull the en_US string out of a Riot status translations array."""
    for item in items or ():
        if item.get("locale") == "en_US":
            return item.get("content")
    return None


def _status_line(record: dict[str, Any]) -> str | None:
    """``"Title: latest update"`` for one incident or maintenance."""
    title = _english(record.get("titles"))
    updates = record.get("updates") or []
    body = _english(updates[0].get("translations")) if updates else None
    if not title:
        return None
    return f"**{title}:** {body}" if body else f"**{title}**"


class ServerStatusCommands(commands.Cog):
    """Register the Riot server status report."""

    def __init__(self, bot: discord.Bot) -> None:
        """Initialize the instance."""
        self.bot = bot

    @discord.slash_command(name="server-status", guild_ids=GUILD_IDS, description="Server Status")
    @discord.option("server", description="Server", choices=SERVERS, required=False)
    async def server_status(self, ctx, server):
        """Any active maintenance or incidents for a server."""
        server = server or DEFAULT_PLATFORM
        log_command(ctx, server=server)
        await ctx.defer()

        try:
            status = await riot_to_thread(get_client().platform_status, server)
        except RiotAPIError as error:
            LOGGER.info("Server status fetch failed for %s: %s", server, error)
            await ctx.respond(
                embed=make_embed(f"Could not fetch server status: {error}")
            )
            return

        lines = [
            line
            for record in [
                *status.get("maintenances", []),
                *status.get("incidents", []),
            ]
            if (line := _status_line(record))
        ]
        LOGGER.info("Sent server status for %s (%d events)", server, len(lines))
        await ctx.respond(
            embed=make_embed(
                "\n".join(lines)
                or "No recent server issues.",
                title=f"Server Status: {server}",
            )
        )


def setup(bot: discord.Bot) -> None:
    """Register this command module with the bot."""
    bot.add_cog(ServerStatusCommands(bot))
