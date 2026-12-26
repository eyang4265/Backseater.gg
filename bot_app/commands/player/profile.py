"""The public ``/profile`` and ``/live-game`` commands."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace

import discord
from discord.ext import commands

from ... import ddragon
from ...announce import (
    LiveGameAnnouncementView,
    build_live_game_embed,
    format_live_game,
    remember_live_game_view_state,
)
from ...announcement_models import LiveGameAnnouncement
from ...emoji import champion_emoji, prefixed
from ...queues import FLEX_QUEUE_ID, SOLO_QUEUE_ID
from ...ranks import RankSnapshot, fetch_ranks
from ...store import load_accounts, load_tft_accounts
from ...render import (
    make_embed,
    rank_text,
    winrate_text,
)
from ...riot import RiotAPIError, get_client
from ..account_switch import announcement_switch, renders, send_player_reply
from ..shared import (
    target_or_reply,
    GUILD_IDS,
    SERVERS,
    log_command,
    set_player_author,
    tracked_players_in_lobby,
    riot_to_thread,
)
from .match_history import MatchHistoryCommands

LOGGER = logging.getLogger(__name__)

_TOP_MASTERY_COUNT = 3


def _tft_rank_value(target) -> str | None:
    """The TFT field's value, only when the account has a TFT ranked standing.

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
    return _rank_value(RankSnapshot.from_entry(entry))


def _rank_value(snapshot: RankSnapshot | None) -> str | None:
    """Rank and LP, then the record and win rate below. None when unranked."""
    standing = rank_text(snapshot, bold=True)
    if standing is None:
        return None
    winrate = winrate_text(snapshot)
    if winrate is None:
        return standing
    return f"{standing}\n{snapshot.wins}W {snapshot.losses}L · {winrate}"


def _top_mastery_lines(target) -> list[str]:
    """One line per top champion, or an empty list when the lookup fails."""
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
            f"{prefixed(champion_emoji(champion), f'**{name}**')} · {entry.get('championPoints', 0):,} pts"
        )
    return lines


@renders("profile")
async def _profile_reply(target):
    """Build one account's profile: level, ranked columns, then top champions.

    Phones stack the ranked columns, so a blank line after Solo separates it from Flex.
    """
    client = get_client()
    level, ranks = await asyncio.gather(
        riot_to_thread(client.summoner_level, target.puuid, target.server),
        riot_to_thread(fetch_ranks, target.puuid, target.server),
    )
    embed = make_embed(f"Level {level}")

    ranks = ranks or {}
    for queue_id, label, gap in (
        (SOLO_QUEUE_ID, "Ranked Solo", "\n\u200b"),
        (FLEX_QUEUE_ID, "Ranked Flex", ""),
    ):
        value = _rank_value(ranks.get(queue_id)) or "Unranked"
        embed.add_field(name=label, value=value + gap, inline=True)

    tft_value = await riot_to_thread(_tft_rank_value, target)
    if tft_value:
        embed.add_field(name="TFT", value=tft_value, inline=True)

    mastery_lines = await riot_to_thread(_top_mastery_lines, target)
    if mastery_lines:
        embed.add_field(name="Top Champions", value="\n".join(mastery_lines), inline=False)

    set_player_author(embed, target)
    LOGGER.info("Sent profile for %s (level %s)", target.riot_id, level)
    return {"embed": embed}


async def live_lobby(target) -> LiveGameAnnouncement | None:
    """Format an account's running game, naming the person's other accounts if any.

    Returns None when the account is not in a game.
    """
    try:
        game = await riot_to_thread(get_client().active_game, target.puuid, target.server)
    except RiotAPIError as error:
        LOGGER.info("Live game lookup failed for %s: %s", target.riot_id, error)
        raise RiotAPIError(f"Could not check live game status: {error}") from error
    if game is None or not any(
        p.get("puuid") == target.puuid for p in game.get("participants", []) or []
    ):
        LOGGER.debug("%s is not currently in a game", target.riot_id)
        return None
    try:
        players = await asyncio.to_thread(tracked_players_in_lobby, game, target)
        announcement = await riot_to_thread(format_live_game, game, players)
        if announcement is None:
            raise RiotAPIError("Could not find the target in the live game")
    except RiotAPIError as error:
        LOGGER.info("Could not build the live lobby of %s: %s", target.riot_id, error)
        raise RiotAPIError(f"Could not fetch lobby details: {error}") from error
    return replace(
        announcement, account_switch=await asyncio.to_thread(announcement_switch, target.puuid)
    )


def not_in_game_embed(target) -> discord.Embed:
    """Say that an account has no running game."""
    return make_embed(f"**{target.riot_id}** is not currently in a game.")


def name_lobby(embed: discord.Embed, target) -> None:
    """Head a live post with the account it was made for."""
    set_player_author(embed, target, name=f"{target.riot_id}'s Lobby")


@renders("live-game")
async def _live_game_reply(target):
    """Build an account's lobby like an automatic live post, or say it has no game."""
    announcement = await live_lobby(target)
    if announcement is None:
        return {"embed": not_in_game_embed(target)}
    embed = await build_live_game_embed(announcement)
    name_lobby(embed, target)

    async def remember(message):
        """Save the post the way automatic live posts are saved."""
        await remember_live_game_view_state(message, message.channel.id, announcement)
        LOGGER.info("Sent /live-game lobby for %s", target.riot_id)

    return {"embed": embed, "view": LiveGameAnnouncementView(announcement), "remember": remember}


class PlayerCommands(MatchHistoryCommands):
    def __init__(self, bot: discord.Bot) -> None:
        """Initialize the instance."""
        self.bot = bot

    @discord.slash_command(guild_ids=GUILD_IDS, description="Player Profile")
    @discord.option("server", description="Server", choices=SERVERS, required=False)
    @discord.option("username", description="League or Discord username (defaults to you)", required=False)
    async def profile(self, ctx, server, username):
        """Level, ranked standing in both queues, and top champion masteries."""
        log_command(ctx, server=server, username=username)
        await ctx.defer()

        target = await target_or_reply(ctx, server, username)
        if target is None:
            return

        await send_player_reply(ctx, "profile", target, await _profile_reply(target), {})

    @discord.slash_command(
        name="live-game",
        guild_ids=GUILD_IDS,
        description="Show a live League lobby",
    )
    @discord.option("server", description="Server", choices=SERVERS, required=False)
    @discord.option("username", description="League or Discord username (defaults to you)", required=False)
    async def live_game(self, ctx, server, username):
        """The target's current League lobby through the shared renderer.

        Renders with the same embed and buttons as automatic live-game
        announcements, and persists its button state the same way so the
        buttons survive a bot restart.
        """
        log_command(ctx, server=server, username=username)
        await ctx.defer()

        target = await target_or_reply(ctx, server, username)
        if target is None:
            return

        try:
            reply = await _live_game_reply(target)
        except RiotAPIError as error:
            await ctx.respond(embed=make_embed(str(error)))
            return
        await send_player_reply(ctx, "live-game", target, reply, {})


def setup(bot: discord.Bot) -> None:
    """Register this command module with the bot."""
    bot.add_cog(PlayerCommands(bot))
