"""Champion mastery: /mastery for one account or all of a person's, plus its paginated view."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

import discord
from discord.ext import commands

from .. import ddragon
from ..account_labels import combined_name
from ..emoji import champion_emoji, prefixed
from ..paginator import Paginator
from ..render import make_embed, relative_time
from ..riot import RiotAPIError, get_client
from .account_switch import draw_reply, renders, send_player_reply, targets_to_show
from .shared import (
    target_or_reply,
    GUILD_IDS,
    SERVERS,
    Target,
    log_command,
    riot_to_thread,
    set_player_author,
)

LOGGER = logging.getLogger(__name__)

PAGE_SIZE = 10
_VIEW_TIMEOUT_SECONDS = 120


@dataclass(frozen=True)
class MasteryEntry:
    """One champion's mastery, joined against the Data Dragon catalog."""

    name: str
    champion: ddragon.Champion | None
    level: int
    points: int
    last_played_ms: int

    @classmethod
    def from_api(
        cls, entry: dict[str, Any], catalog: ddragon.ChampionCatalog | None
    ) -> "MasteryEntry":
        """Handle api."""
        champion_id = entry.get("championId")
        champion = catalog.by_key(champion_id) if catalog else None
        return cls(
            name=champion.name if champion else f"Champion {champion_id}",
            champion=champion,
            level=entry.get("championLevel", 0),
            points=entry.get("championPoints", 0),
            last_played_ms=entry.get("lastPlayTime", 0),
        )


def _combined_entries(entries: Sequence[MasteryEntry]) -> list[MasteryEntry]:
    """Add each champion's points across accounts, most points first.

    Levels cannot be added, so the level is the highest any account has. Last played
    is the latest.
    """
    champions: dict[str, list[MasteryEntry]] = {}
    for entry in entries:
        champions.setdefault(entry.name, []).append(entry)
    return sorted(
        (
            replace(
                same[0],
                level=max(entry.level for entry in same),
                points=sum(entry.points for entry in same),
                last_played_ms=max(entry.last_played_ms for entry in same),
            )
            for same in champions.values()
        ),
        key=lambda entry: entry.points,
        reverse=True,
    )


class MasteryPaginator(Paginator):
    """A player's full mastery list, ten champions per page."""

    def __init__(
        self,
        riot_id: str,
        entries: list[MasteryEntry],
        author_id: int,
        profile_icon_url: str | None = None,
        server: str = "Unknown",
        *,
        combined: int = 0,
    ) -> None:
        """Initialize the instance.

        ``combined`` is how many accounts were added together. It replaces the level total.
        """
        self.combined = combined
        self.riot_id = riot_id
        self.entries = entries
        self.profile_icon_url = profile_icon_url
        self.server = server
        super().__init__(
            entries,
            author_id=author_id,
            render_page=self._render_page,
            page_size=PAGE_SIZE,
            timeout=_VIEW_TIMEOUT_SECONDS,
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Allow anyone to page through mastery results, not just the invoker."""
        return True

    @property
    def _totals_text(self) -> str:
        """Handle text."""
        champions = len(self.entries)
        points = f"Mastery Points: {sum(entry.points for entry in self.entries):,}"
        if self.combined:
            return f"Champions: {champions} · {points} · Accounts Added: {self.combined}"
        levels = sum(entry.level for entry in self.entries)
        return f"Champions: {champions} · Mastery Levels: {levels} · {points}"

    def _render_page(self, page_entries, page: int, pages: int) -> discord.Embed:
        """Render one short line per champion in each column, so the rows stay level."""
        champion_lines = [
            prefixed(champion_emoji(entry.champion, name=entry.name), entry.name)
            for entry in page_entries
        ]
        played_lines = [relative_time(entry.last_played_ms) for entry in page_entries]
        point_lines = [f"{entry.points:,}" for entry in page_entries]

        embed = make_embed("")
        embed.set_author(
            name=f"Champion Mastery: {self.riot_id}", icon_url=self.profile_icon_url
        )
        embed.add_field(
            name="Champion", value="\n".join(champion_lines) or "—", inline=True
        )
        embed.add_field(
            name="Points", value="\n".join(point_lines) or "—", inline=True
        )
        embed.add_field(
            name="Last Played", value="\n".join(played_lines) or "—", inline=True
        )
        embed.add_field(name="\u200b", value=self._totals_text, inline=False)
        embed.set_footer(text=f"Page {page + 1}/{pages}")
        return embed


async def _full_list_reply(target: Target, author_id: int) -> dict[str, Any]:
    """Build one account's paged mastery list."""
    try:
        masteries = await riot_to_thread(
            get_client().champion_masteries, target.puuid, target.server
        )
    except RiotAPIError as error:
        LOGGER.warning("Could not fetch masteries for %s: %s", target.puuid, error)
        return {"embed": make_embed(
            f"Could not fetch champion mastery for {target.riot_id}."
        )}

    if not masteries:
        LOGGER.info("/mastery: %s has no champion mastery data", target.riot_id)
        return {"embed": make_embed(f"{target.riot_id} has no champion mastery data!")}
    LOGGER.debug("/mastery: %d champion entries for %s", len(masteries), target.riot_id)

    catalog = await asyncio.to_thread(ddragon.catalog)
    entries = [
        MasteryEntry.from_api(entry, catalog)
        for entry in sorted(
            masteries, key=lambda m: m.get("championPoints", 0), reverse=True
        )
    ]

    paginator = MasteryPaginator(
        target.riot_id,
        entries,
        author_id,
        target.icon_url,
        target.server,
    )
    return {"embed": paginator.render(), "view": paginator}


async def _single_champion_reply(target: Target, champion_query: str) -> dict[str, Any]:
    """Build one account's mastery of one champion."""
    catalog = await asyncio.to_thread(ddragon.catalog)
    found = catalog.by_query(champion_query) if catalog else None
    if found is None:
        LOGGER.info("/mastery could not resolve champion query %r", champion_query)
        return {"embed": make_embed(f"{champion_query} is not a champion or is misspelled!")}

    try:
        entry = await riot_to_thread(
            get_client().champion_mastery, target.puuid, target.server, found.key
        )
    except RiotAPIError as error:
        LOGGER.warning(
            "Could not fetch mastery for %s on %s: %s",
            target.puuid,
            found.name,
            error,
        )
        return {"embed": make_embed(f"No mastery found for {found.name} for {target.riot_id}.")}

    if entry is None:
        LOGGER.info("/mastery: %s has never played %s", target.riot_id, found.name)
        return {"embed": make_embed(f"{target.riot_id} has never played {found.name}!")}

    display = prefixed(champion_emoji(found), found.name)
    description = "\n".join(
        [
            f"Champion: {display}",
            f"Champion Level: {entry.get('championLevel', 0)}",
            f"Champion Points: {entry.get('championPoints', 0):,}",
            f"Last Played: <t:{int(entry.get('lastPlayTime', 0) / 1000)}:R>",
            f"Champion Points Since Last Level: {entry.get('championPointsSinceLastLevel', 0)}",
            f"Champion Points Until Next Level: {entry.get('championPointsUntilNextLevel', 0)}",
            f"Mark Required For Next Level: {entry.get('markRequiredForNextLevel', 0)}",
            f"Tokens Earned: {entry.get('tokensEarned', 0)}",
            f"Champion Season Milestone: {entry.get('championSeasonMilestone', 0)}",
        ]
    )

    embed = make_embed(description)
    set_player_author(embed, target, name=f"Champion Mastery: {target.riot_id}")
    return {"embed": embed}


async def _from_each(
    targets: list[Target], fetch: Callable[..., Any], *args: Any
) -> tuple[list[Any], list[str]]:
    """Ask Riot about every account at once; also name the accounts that failed."""
    results = await asyncio.gather(
        *(riot_to_thread(fetch, target.puuid, target.server, *args) for target in targets),
        return_exceptions=True,
    )
    failed = []
    for target, result in zip(targets, results):
        if isinstance(result, RiotAPIError):
            LOGGER.warning("Could not fetch mastery for %s: %s", target.puuid, result)
            failed.append(target.riot_id)
        elif isinstance(result, BaseException):
            raise result
    return results, failed


def _missing_reply(failed: list[str]) -> dict[str, Any]:
    """Say which accounts are missing instead of showing a total without them."""
    return {"embed": make_embed(
        f"Could not fetch champion mastery for {', '.join(failed)}, so there is no combined total."
    )}


async def _combined_list_reply(targets: list[Target], author_id: int) -> dict[str, Any]:
    """Build the paged list of points added across accounts."""
    results, failed = await _from_each(targets, get_client().champion_masteries)
    if failed:
        return _missing_reply(failed)
    name = combined_name(targets[0].riot_id)
    if not any(results):
        return {"embed": make_embed(f"{name} has no champion mastery data!")}
    catalog = await asyncio.to_thread(ddragon.catalog)
    entries = _combined_entries(
        [MasteryEntry.from_api(entry, catalog) for masteries in results for entry in masteries]
    )
    paginator = MasteryPaginator(
        name, entries, author_id, targets[0].icon_url, targets[0].server, combined=len(targets)
    )
    return {"embed": paginator.render(), "view": paginator}


async def _combined_champion_reply(targets: list[Target], champion_query: str) -> dict[str, Any]:
    """Build one champion's added points, with each account's own level and points."""
    catalog = await asyncio.to_thread(ddragon.catalog)
    found = catalog.by_query(champion_query) if catalog else None
    if found is None:
        LOGGER.info("/mastery could not resolve champion query %r", champion_query)
        return {"embed": make_embed(f"{champion_query} is not a champion or is misspelled!")}
    results, failed = await _from_each(targets, get_client().champion_mastery, found.key)
    if failed:
        return _missing_reply(failed)
    name = combined_name(targets[0].riot_id)
    played = [MasteryEntry.from_api(entry, catalog) for entry in results if entry]
    if not played:
        return {"embed": make_embed(f"{name} has never played {found.name}!")}
    [total] = _combined_entries(played)
    lines = [
        f"Champion: {prefixed(champion_emoji(found), found.name)}",
        f"Champion Points: {total.points:,}",
        f"Last Played: {relative_time(total.last_played_ms)}",
        "",
    ]
    for target, entry in zip(targets, results):
        lines.append(f"**{target.riot_id}**: " + (
            f"Level {entry.get('championLevel', 0)} · {entry.get('championPoints', 0):,} points"
            if entry else "never played"
        ))
    embed = make_embed("\n".join(lines))
    embed.set_author(name=f"Champion Mastery: {name}", icon_url=targets[0].icon_url)
    return {"embed": embed}


async def _combined_reply(
    targets: list[Target], *, champion: str | None, author_id: int
) -> dict[str, Any]:
    """Build one person's accounts added together: the full list, or one champion."""
    if champion:
        return await _combined_champion_reply(targets, champion)
    return await _combined_list_reply(targets, author_id)


@renders("mastery", combined=_combined_reply)
async def _mastery_reply(target: Target, *, champion: str | None, author_id: int) -> dict[str, Any]:
    """Build one account's full list, or its mastery of one champion."""
    if champion:
        return await _single_champion_reply(target, champion)
    return await _full_list_reply(target, author_id)


class MasteryCommands(commands.Cog):
    def __init__(self, bot: discord.Bot) -> None:
        """Initialize the instance."""
        self.bot = bot

    @discord.slash_command(guild_ids=GUILD_IDS, description="Player's Champion Mastery")
    @discord.option("server", description="Server", choices=SERVERS, required=False)
    @discord.option("username", description="League or Discord username (defaults to you)", required=False)
    @discord.option("champion", description="Champion", required=False)
    async def mastery(self, ctx, server, username, champion):
        """Show a player's champion mastery.

        Someone with several accounts gets them added together, unless a Riot ID
        picked one.
        """
        log_command(ctx, server=server, username=username, champion=champion)
        await ctx.defer()

        target = await target_or_reply(ctx, server, username)
        if target is None:
            return

        settings = {"champion": champion, "author_id": ctx.author.id}
        targets = await targets_to_show(target, username=username)
        reply = await draw_reply("mastery", targets, settings)
        await send_player_reply(
            ctx, "mastery", target, reply, settings, combined=len(targets) > 1
        )


def setup(bot: discord.Bot) -> None:
    """Register this command module with the bot."""
    bot.add_cog(MasteryCommands(bot))
