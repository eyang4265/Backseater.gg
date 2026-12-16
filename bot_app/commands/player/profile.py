"""Player lookup commands and the shared player cog."""

from __future__ import annotations

import asyncio
import logging

import discord
from discord.ext import commands

from ... import ddragon
from ...announce import (
    LiveGameAnnouncementView,
    build_live_game_embed,
    format_live_game,
    remember_live_game_view_state,
)
from ...emoji import champion_emoji, prefixed
from ...queues import FLEX_QUEUE_ID, SOLO_QUEUE_ID
from ...ranks import RankSnapshot, fetch_ranks
from ...store import load_accounts, load_tft_accounts
from ...render import (
    make_embed,
    rank_text,
)
from ...services.riot_api import RiotAPIError, get_client
from ..shared import (
    GUILD_IDS,
    MATCH_POSITION_DESCRIPTION,
    SERVERS,
    log_command,
    not_found_embed,
    set_player_author,
    target_at_latest_match_position,
    target_for,
    tracked_players_in_lobby,
)
from .matchhistory import MatchHistoryCommands

LOGGER = logging.getLogger(__name__)

_TOP_MASTERY_COUNT = 3


def _tft_rank_line(target) -> str | None:
    """A ``**TFT:** …`` line, only when the account has a TFT ranked standing.

    Needs the separately resolved TFT PUUID, so it applies only to accounts
    linked through the TFT registry. Returns ``None`` — and the caller adds
    nothing — when the player has no TFT account, is unranked in TFT, or the
    lookup failed.
    """
    discord_id = next(
        (
            account.discord_id
            for account in load_accounts().values()
            if account.puuid == target.puuid
        ),
        None,
    )
    if discord_id is None:
        return None
    tft_account = load_tft_accounts().get(str(discord_id))
    if tft_account is None:
        return None
    entries = get_client().tft_league_entries(tft_account.puuid, tft_account.server)
    if not entries:
        return None
    entry = next(
        (item for item in entries if item.get("queueType") == "RANKED_TFT"),
        None,
    )
    if entry is None:
        return None
    text = rank_text(RankSnapshot.from_entry(entry), with_winrate=True)
    return f"**TFT:** {text}" if text else None


def _record_text(snapshot: RankSnapshot | None) -> str | None:
    """Handle text."""
    if snapshot is None or snapshot.winrate is None:
        return None
    return f"{snapshot.wins}W {snapshot.losses}L ({snapshot.winrate * 100:.2f}%)"


class PlayerCommands(MatchHistoryCommands):
    def __init__(self, bot: discord.Bot) -> None:
        """Initialize the instance."""
        self.bot = bot

    @discord.slash_command(
        guild_ids=GUILD_IDS, description="Link to a player's OP.GG profile"
    )
    @discord.option("server", description="Server", choices=SERVERS, required=False)
    @discord.option("username", description="League or Discord username (defaults to you)", required=False)
    async def opgg(self, ctx, server, username):
        """Link the embed title to the selected player’s OP.GG profile."""
        log_command(ctx, server=server, username=username)
        target = await target_for(ctx, server, username)
        if target is None:
            await ctx.respond(embed=not_found_embed(username, server, ctx=ctx))
            return

        url = target.opgg_url
        if url is None:
            LOGGER.debug("No OP.GG profile available for %s on %s", target.riot_id, target.server)
            await ctx.respond(
                embed=make_embed(
                    f"No OP.GG profile is available for {target.riot_id} on {target.server}."
                )
            )
            return
        LOGGER.info("Sent OP.GG link for %s", target.riot_id)
        embed = discord.Embed(
            title=f"OP.GG — {target.riot_id}",
            url=url,
            color=discord.Color.blurple(),
        )
        set_player_author(embed, target)
        await ctx.respond(embed=embed)

    @discord.slash_command(guild_ids=GUILD_IDS, description="Player Profile")
    @discord.option("server", description="Server", choices=SERVERS, required=False)
    @discord.option("username", description="League or Discord username (defaults to you)", required=False)
    async def profile(self, ctx, server, username):
        """Level, ranked standing in both queues, and top champion masteries."""
        log_command(ctx, server=server, username=username)
        await ctx.defer()

        target = await target_for(ctx, server, username)
        if target is None:
            await ctx.respond(embed=not_found_embed(username, server, ctx=ctx))
            return

        client = get_client()
        level, ranks = await asyncio.gather(
            asyncio.to_thread(client.summoner_level, target.puuid, target.server),
            asyncio.to_thread(fetch_ranks, target.puuid, target.server),
        )
        lines = [
            f"**Level:** {level}",
        ]

        ranks = ranks or {}
        for queue_id, label in (
            (SOLO_QUEUE_ID, "Ranked Solo"),
            (FLEX_QUEUE_ID, "Ranked Flex"),
        ):
            snapshot = ranks.get(queue_id)
            lines.append(
                f"**{label}:** {rank_text(snapshot, with_winrate=True) or 'Unranked'}"
            )
            record = _record_text(snapshot)
            if record:
                lines.append(f"**Record:** {record}")

        tft_line = await asyncio.to_thread(_tft_rank_line, target)
        if tft_line:
            lines.append(tft_line)

        mastery_lines = await asyncio.to_thread(self._top_mastery_lines, target)
        if mastery_lines:
            lines.append("\n**Top Champions:**\n" + "\n".join(mastery_lines))

        embed = make_embed("\n".join(lines))
        set_player_author(embed, target)
        LOGGER.info("Sent profile for %s (level %s)", target.riot_id, level)
        await ctx.respond(embed=embed)

    @staticmethod
    def _top_mastery_lines(target) -> list[str]:
        """Handle mastery lines."""
        try:
            masteries = get_client().top_champion_masteries(
                target.puuid, target.server, count=_TOP_MASTERY_COUNT
            )
        except RiotAPIError as error:
            LOGGER.warning(
                "Could not fetch top masteries for %s: %s", target.puuid, error
            )
            return []

        catalog = ddragon.catalog()
        lines = []
        for entry in masteries:
            champion = catalog.by_key(entry.get("championId")) if catalog else None
            name = champion.name if champion else f"Champion {entry.get('championId')}"
            lines.append(
                f"{prefixed(champion_emoji(champion), name)} — {entry.get('championPoints', 0):,} pts"
            )
        return lines

    @discord.slash_command(
        guild_ids=GUILD_IDS,
        description="Show a live League lobby",
    )
    @discord.option("server", description="Server", choices=SERVERS, required=False)
    @discord.option("username", description="League or Discord username (defaults to you)", required=False)
    async def livegame(self, ctx, server, username):
        """The target's current League lobby through the shared renderer.

        Renders with the same embed and buttons as automatic live-game
        announcements, and persists its button state the same way so the
        buttons survive a bot restart.
        """
        log_command(ctx, server=server, username=username)
        await ctx.defer()

        target = await target_for(ctx, server, username)
        if target is None:
            await ctx.respond(embed=not_found_embed(username, server, ctx=ctx))
            return

        try:
            game = await asyncio.to_thread(
                get_client().active_game, target.puuid, target.server
            )
        except RiotAPIError as error:
            LOGGER.info("Live game lookup failed for %s: %s", target.riot_id, error)
            await ctx.respond(
                embed=make_embed(f"Could not check live game status: {error}")
            )
            return

        in_game = game is not None and any(
            p.get("puuid") == target.puuid for p in game.get("participants", []) or []
        )
        if not in_game:
            LOGGER.debug("%s is not currently in a game", target.riot_id)
            await ctx.respond(
                embed=make_embed(f"**{target.riot_id}** is not currently in a game.")
            )
            return

        try:
            lobby_players = await asyncio.to_thread(
                tracked_players_in_lobby, game, target
            )
            announcement = await asyncio.to_thread(
                format_live_game,
                game,
                lobby_players,
            )
            if announcement is None:
                raise RiotAPIError("Could not find the target in the live game")
            embed = await build_live_game_embed(announcement)
        except RiotAPIError as error:
            LOGGER.info("Could not build live game embed for %s: %s", target.riot_id, error)
            await ctx.respond(
                embed=make_embed(f"Could not fetch lobby details: {error}")
            )
            return

        set_player_author(embed, target, name=f"{target.riot_id}'s Lobby")
        message = await ctx.respond(embed=embed, view=LiveGameAnnouncementView(announcement))
        if message is not None:
            await remember_live_game_view_state(message, message.channel.id, announcement)
        LOGGER.info("Sent /livegame lobby for %s (%d tracked players)", target.riot_id, len(lobby_players))

    @discord.slash_command(
        guild_ids=GUILD_IDS, description="Recent match IDs for a tracked player"
    )
    @discord.option("server", description="Server", choices=SERVERS, required=False)
    @discord.option("username", description="League or Discord username (defaults to you)", required=False)
    @discord.option("position", int, description=MATCH_POSITION_DESCRIPTION, min_value=1, max_value=10, required=False)
    async def matchlist(self, ctx, server, username, position):
        """List matches for a direct target or a player in their latest match."""
        log_command(ctx, server=server, username=username, position=position)
        await ctx.defer()

        target = await target_for(ctx, server, username)
        if target is None:
            await ctx.respond(embed=not_found_embed(username, server, ctx=ctx))
            return
        if position is not None:
            try:
                target = await target_at_latest_match_position(target, position)
            except RiotAPIError as error:
                await ctx.respond(embed=make_embed(f"Could not fetch the latest match: {error}"))
                return
            if target is None:
                await ctx.respond(embed=make_embed(f"The latest match has no player in position {position}."))
                return

        try:
            match_ids = await asyncio.to_thread(
                get_client().match_ids, target.puuid, target.server
            )
        except RiotAPIError as error:
            LOGGER.info("Match list fetch failed for %s: %s", target.riot_id, error)
            await ctx.respond(embed=make_embed(f"Could not fetch match list: {error}"))
            return

        if not match_ids:
            await ctx.respond(embed=make_embed("No matches found."))
            return

        embed = make_embed("\n".join(match_ids), title=f"Recent Matches — {target.riot_id}")
        set_player_author(embed, target)
        LOGGER.info("/matchlist | Sent %d match ids for %s", len(match_ids), target.riot_id)
        await ctx.respond(embed=embed)

    @discord.slash_command(
        guild_ids=GUILD_IDS, description="Look up a player's PUUID (owner only)"
    )
    @commands.is_owner()
    @discord.option("server", description="Server", choices=SERVERS, required=False)
    @discord.option("username", description="League or Discord username (defaults to you)", required=False)
    async def puuid(self, ctx, server, username):
        """Resolve a player's PUUID.

        Owner-only and ephemeral: a PUUID can be used to look someone up
        through the Riot API directly, without going through this bot.
        """
        log_command(ctx, server=server, username=username)

        target = await target_for(ctx, server, username)
        if target is None:
            await ctx.respond(
                embed=not_found_embed(username, server, ctx=ctx), ephemeral=True
            )
            return

        embed = make_embed(f"`{target.puuid}`", title=f"PUUID — {target.riot_id}")
        set_player_author(embed, target)
        LOGGER.info("Sent PUUID for %s", target.riot_id)
        await ctx.respond(embed=embed, ephemeral=True)


def setup(bot: discord.Bot) -> None:
    """Register this command module with the bot."""
    bot.add_cog(PlayerCommands(bot))
