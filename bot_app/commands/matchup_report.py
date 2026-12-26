"""The matchup table shared by ``/player matchups`` and ``/player laning``.

Both save their posts as the same view kind; its ``laning`` flag says whether a game
counts by its final result or by who led in gold at 15 minutes.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace

import discord

from .. import ddragon, emoji
from ..champstats import (
    ALL_GAMES,
    ALL_ROLES,
    QUEUE_SCOPES,
    ROLE_POSITION_IDS,
    queue_ids_for_scope,
)
from ..counterstats import CounterStatsReport, aggregate
from ..history import is_remake
from ..lp_history import remake_lp_changes
from ..match_cache import get_match_cache
from ..match_history import HistoryStatus, every_match
from ..render import make_embed
from ..riot import RiotAPIError, get_client
from ..request_priority import run_background
from ..post_records import PostView
from ..store_accounts import puuids_to_save
from .history_scan_limit import with_progress
from .shared import (
    target_or_reply,
    GUILD_IDS,
    SERVERS,
    log_command,
    remember_view_state,
)

LOGGER = logging.getLogger(__name__)
VIEW_KIND = "counterstats"
_MATCHUP_PAGE_SIZE = 15
_ROLES = ("Top", "Jungle", "Mid", "ADC", "Support")


def _counter_page_count(report: CounterStatsReport) -> int:
    """Return the number of Discord-safe matchup pages."""
    return max((len(report.counters) - 1) // _MATCHUP_PAGE_SIZE + 1, 1)


def _counter_embed(report: CounterStatsReport, player_name: str, page: int = 0) -> discord.Embed:
    """Render concise filters and one Discord-safe page of matchup columns."""
    result_label = "15m gold leads" if report.laning else "games"
    summary = (
        f"{report.queue_scope} · Player: {report.role} · Enemy: {report.enemy_role} · "
        f"{report.games} {result_label} · {report.wins}W–{report.losses}L · "
        f"{report.win_rate:.1%} WR"
        + (" · Partial history" if report.partial else "")
    )
    embed = make_embed(
        summary,
        title=f"{report.champion} Counter Stats — {player_name}",
    )
    if report.counters:
        start = page * _MATCHUP_PAGE_SIZE
        rows = report.counters[start : start + _MATCHUP_PAGE_SIZE]
        embed.add_field(
            name="Enemy Champion",
            value="\n".join(
                emoji.prefixed(emoji.champion_emoji(None, name=row.champion), row.champion)
                for row in rows
            ),
            inline=True,
        )
        embed.add_field(name="Record", value="\n".join(f"{row.wins}W–{row.losses}L ({row.games})" for row in rows), inline=True)
        embed.add_field(name="Win Rate", value="\n".join(f"{row.win_rate:.1%}" for row in rows), inline=True)
    else:
        embed.description += "\n\nNo matching enemy champions were found in the available history."
    footer = []
    if report.usage_filter:
        footer.append("Usage >1%")
    if report.counters and _counter_page_count(report) > 1:
        footer.append(f"Page {page + 1}/{_counter_page_count(report)}")
    if footer:
        embed.set_footer(text=" · ".join(footer))
    return embed


class CounterStatsView(PostView):
    """Shared role and page buttons that never expire for matchup tables."""

    def __init__(
        self, payloads, puuid: str, champion: str, queue_scope: str,
        player_role: str, usage_filter: bool, player_name: str, author_id: int,
        *, timelines=None, laning: bool = False, server: str = "NA1", remake_lp=None,
        enemy_role: str = ALL_ROLES, page: int = 0, partial: bool = False,
    ) -> None:
        super().__init__(timeout=None)
        self.payloads = payloads or []
        self._loaded = payloads is not None
        self.champion = champion
        self.queue_scope = queue_scope
        self.player_name = player_name
        self.author_id = author_id
        self.puuid = puuid
        self.player_role = player_role
        self.usage_filter = usage_filter
        self.timelines = timelines or {}
        self.laning = laning
        self.remake_lp = remake_lp or {}
        self.server = server
        self.enemy_role = enemy_role if enemy_role in {ALL_ROLES, *_ROLES} else ALL_ROLES
        self.page = max(int(page), 0)
        self.partial = partial
        self._loading: asyncio.Task | None = None
        self._buttons: dict[str, discord.ui.Button] = {}
        self._previous = discord.ui.Button(label="Previous", style=discord.ButtonStyle.secondary, custom_id="counterstats:previous")
        self._next = discord.ui.Button(label="Next", style=discord.ButtonStyle.secondary, custom_id="counterstats:next")
        self._previous.callback = self._go_previous
        self._next.callback = self._go_next

    def state_payload(self) -> dict:
        """Persist query inputs, never the potentially large match payloads."""
        return {
            "puuid": self.puuid,
            "server": self.server,
            "champion": self.champion,
            "queue_scope": self.queue_scope,
            "player_role": self.player_role,
            "usage_filter": self.usage_filter,
            "player_name": self.player_name,
            "author_id": self.author_id,
            "laning": self.laning,
            "enemy_role": self.enemy_role,
            "page": self.page,
            "partial": self.partial,
        }

    def _must_fetch(self) -> bool:
        """Whether the games went with a restart, because nobody tracked is asked about."""
        tracked = puuids_to_save()
        return tracked is not None and self.puuid not in tracked

    async def _ensure_loaded(self) -> bool:
        """Reload inputs lazily after a restart, once for simultaneous clicks.

        Saved games are enough for a tracked player; anyone else's are fetched again.
        Returns False when they could not be.
        """
        if self._loaded:
            return True
        if self._loading is None:
            self._loading = asyncio.create_task(self._load())
        loading = self._loading
        try:
            return await asyncio.shield(loading)
        finally:
            if loading.done() and self._loading is loading:
                self._loading = None

    async def _load(self) -> bool:
        """Fill in the games, timelines, and remake LP."""
        fetch = self._must_fetch()
        status = HistoryStatus()
        payloads = await run_background(
            _load_payloads, self.puuid, self.server, scan_riot=fetch, status=status
        )
        if fetch and not payloads:
            return False
        self.remake_lp = await run_background(remake_lp_changes, self.puuid)
        if self.laning:
            self.timelines = await run_background(
                _load_timelines,
                payloads,
                self.puuid,
                self.champion,
                self.queue_scope,
                self.player_role,
                self.server,
                fetch_missing=fetch,
                status=status,
            )
        if fetch:
            self.partial = status.partial
        self.payloads = payloads
        self._loaded = True
        return True

    async def _prepare(self, interaction: discord.Interaction):
        """Load the games after the acknowledgement and return how to edit the post.

        Returns None, having told the reader, when the games could not be fetched. A
        fetch can outlast the interaction, so its post is edited through the channel.
        """
        if self._loaded or not self._must_fetch():
            await self._ensure_loaded()
            return interaction.edit_original_response
        await self._tell(interaction, "Fetching these games from Riot again. The post will change when they are in.")
        if not await self._ensure_loaded():
            await self._tell(interaction, "Could not fetch these games from Riot. Please try again.")
            return None
        message = interaction.message
        return message.channel.get_partial_message(message.id).edit

    @staticmethod
    async def _tell(interaction: discord.Interaction, text: str) -> None:
        """Answer privately; a click can no longer be answered after 15 minutes."""
        try:
            await interaction.followup.send(text, ephemeral=True)
        except discord.HTTPException:
            LOGGER.debug("Could not answer a matchup table click", exc_info=True)

    async def _remember(self, interaction: discord.Interaction) -> None:
        await remember_view_state(interaction.message, VIEW_KIND, self.state_payload())

    def add_role_buttons(self) -> None:
        """Add the five role controls."""
        for role in _ROLES:
            button = discord.ui.Button(label=role, style=discord.ButtonStyle.primary, custom_id=f"counterstats:{role.casefold()}")
            button.callback = self._select_role(role)
            self._buttons[role] = button
            self.add_item(button)
        self._refresh()

    def _select_role(self, role: str):
        async def callback(interaction: discord.Interaction) -> None:
            await interaction.response.defer()
            if (edit := await self._prepare(interaction)) is None:
                return
            self.enemy_role = role
            self.page = 0
            self._refresh()
            report = self._report(enemy_role=role)
            await edit(embed=_counter_embed(report, self.player_name, self.page), view=self)
            await self._remember(interaction)
        return callback

    async def _acknowledge(self, interaction: discord.Interaction) -> None:
        """Acknowledge a reader's click before loading cached history."""
        await interaction.response.defer()

    async def _go_previous(self, interaction: discord.Interaction) -> None:
        """Show the previous matchup page."""
        await self._acknowledge(interaction)
        if (edit := await self._prepare(interaction)) is None:
            return
        self.page = max(self.page - 1, 0)
        self._refresh()
        report = self._report()
        await edit(embed=_counter_embed(report, self.player_name, self.page), view=self)
        await self._remember(interaction)

    async def _go_next(self, interaction: discord.Interaction) -> None:
        """Show the next matchup page."""
        await self._acknowledge(interaction)
        if (edit := await self._prepare(interaction)) is None:
            return
        report = self._report()
        self.page = min(self.page + 1, _counter_page_count(report) - 1)
        self._refresh()
        await edit(embed=_counter_embed(report, self.player_name, self.page), view=self)
        await self._remember(interaction)

    def _refresh(self) -> None:
        for role, button in self._buttons.items():
            button.disabled = role == self.enemy_role
        # Before a restored view loads its games the page count is unknown, and only
        # buttons present at startup are answered.
        pages = _counter_page_count(self._report()) if self._loaded else self.page + 2
        self._previous.disabled = self.page <= 0
        self._next.disabled = self.page >= pages - 1
        if pages > 1:
            if self._previous not in self.children:
                self.add_item(self._previous)
                self.add_item(self._next)
        elif self._previous in self.children:
            self.remove_item(self._previous)
            self.remove_item(self._next)

    def _report(self, *, enemy_role: str | None = None) -> CounterStatsReport:
        """Recompute the current player-role and enemy-role view."""
        report = aggregate(
            self.payloads,
            self.puuid,
            self.champion,
            self.queue_scope,
            self.player_role,
            enemy_role=self.enemy_role if enemy_role is None else enemy_role,
            min_usage_rate=0.01 if self.usage_filter else 0.0,
            timelines=self.timelines,
            laning=self.laning,
            remake_lp=self.remake_lp,
        )
        return replace(report, partial=self.partial)

    async def on_timeout(self) -> None:
        for button in self._buttons.values():
            button.disabled = True


def _load_payloads(
    puuid: str, server: str, *, scan_riot: bool, status: HistoryStatus | None = None, progress=None,
) -> list[dict]:
    """Load the player's cached matches and optionally append their Riot history.

    If a history page fails, the matches gathered so far are still returned and
    ``status`` says so. ``progress(done, total)`` is called from this worker thread.
    """
    payloads = get_match_cache().player_match_payloads(puuid)
    if scan_riot:
        payloads.extend(every_match(
            get_client(), puuid, server, status or HistoryStatus(), progress=progress))
    return payloads


def _load_timelines(
    payloads: list[dict], puuid: str, champion: str, queue_scope: str, role: str,
    server: str, *, fetch_missing: bool, progress=None, status: HistoryStatus | None = None,
) -> dict[str, dict]:
    """Load timelines needed to score the selected champion's 15-minute lane leads.

    ``progress(done, total)`` is called after each game, from this worker thread.
    Timelines Riot could not give are counted in ``status``.
    """
    cache = get_match_cache()
    wanted: dict[str, None] = {}
    allowed_queues = queue_ids_for_scope(queue_scope)
    allowed_positions = ROLE_POSITION_IDS.get(role) if role != ALL_ROLES else None
    client = get_client() if fetch_missing else None
    for payload in payloads:
        info = payload.get("info", {}) if isinstance(payload, dict) else {}
        if allowed_queues is not None and info.get("queueId") not in allowed_queues:
            continue
        player = next(
            (
                row for row in (info.get("participants", []) or [])
                if isinstance(row, dict) and row.get("puuid") == puuid
            ),
            None,
        )
        if is_remake(info):
            continue
        if player is None or ddragon.champion_key(player.get("championName")) != ddragon.champion_key(champion):
            continue
        position = str(player.get("teamPosition") or player.get("individualPosition") or "").upper()
        if allowed_positions is not None and position not in allowed_positions:
            continue
        match_id = str(payload.get("metadata", {}).get("matchId") or "")
        if match_id:
            wanted[match_id] = None
    timelines: dict[str, dict] = {}
    for done, match_id in enumerate(wanted, start=1):
        timeline = cache.get_timeline(match_id)
        if timeline is None and client is not None:
            try:
                timeline = client.match_timeline(match_id, server)
            except RiotAPIError as error:
                LOGGER.warning("Could not scan counterstats timeline %s", match_id)
                if status is not None and error.status_code != 404:  # Riot has none for some games.
                    status.unavailable += 1
        if timeline is not None:
            timelines[match_id] = timeline
        if progress is not None:
            progress(done, len(wanted))
    return timelines


def matchup_options(callback):
    """Declare the options ``/player matchups`` and ``/player laning`` share."""
    for option in (
        discord.option("champion", description="Champion name", required=True),
        discord.option("role", description="Your champion's role", choices=_ROLES, required=True),
        discord.option("queue", description="Queue scope", choices=QUEUE_SCOPES, required=False),
        discord.option("filter", bool, description="Only show matchups above 1% usage", required=False, default=False),
        discord.option("server", description="Preferred lookup platform", choices=SERVERS, required=False),
        discord.option("username", description="League or Discord username (defaults to you)", required=False),
    ):
        callback = option(callback)
    return callback


class MatchupScans:
    """Post a matchup table from saved games, then refresh it after a history scan."""

    def __init__(self, bot: discord.Bot) -> None:
        self.bot = bot
        self._scan_tasks: set[asyncio.Task] = set()

    @staticmethod
    async def _follow(message, view: CounterStatsView, label: str, function, *args, **options):
        """Run part of the scan, showing its progress under the table every few seconds."""
        async def show(done: int, total: int) -> None:
            embed = _counter_embed(view._report(), view.player_name, view.page)
            embed.description += f"\n\n{label}… {done}/{total} games"
            await message.channel.get_partial_message(message.id).edit(embed=embed)

        return await with_progress(show, lambda record: run_background(
            function, *args, progress=record, **options))

    async def _finish_scan(self, message, view: CounterStatsView, puuid: str, server: str) -> bool:
        """Refresh the channel message after scanning, even if the interaction token expires.

        Returns whether the scan finished, even if its message was removed meanwhile.
        """
        try:
            status = HistoryStatus()
            payloads = await self._follow(
                message, view, "Scanning match history", _load_payloads, puuid, server,
                scan_riot=True, status=status)
            if view.laning:
                view.timelines = await self._follow(
                    message, view, "Loading lane data", _load_timelines, payloads, puuid,
                    view.champion, view.queue_scope, view.player_role, server,
                    fetch_missing=True, status=status)
            view.payloads = payloads
            view.partial = status.partial
            report = view._report()
            view.page = min(view.page, _counter_page_count(report) - 1)
            view._refresh()
            await message.channel.get_partial_message(message.id).edit(
                embed=_counter_embed(report, view.player_name, view.page), view=view,
            )
            if view.partial:
                await remember_view_state(message, VIEW_KIND, view.state_payload())
        except discord.NotFound:
            LOGGER.info("champion matchups scan finished after its message was removed")
        except Exception:
            LOGGER.exception("Could not finish champion matchups Riot history scan")
            embed = _counter_embed(view._report(), view.player_name, view.page)
            embed.description += "\n\nThe history scan failed. Please try again."
            try:
                await message.channel.get_partial_message(message.id).edit(embed=embed)
            except discord.HTTPException:
                LOGGER.debug("Could not report a failed matchups scan", exc_info=True)
            return False
        return True

    async def _start(
        self, ctx, champion, role, queue, usage_filter: bool, server, username, *, laning: bool,
    ) -> asyncio.Task | None:
        """Post the table from saved games and return the running scan, or None without one."""
        queue = queue or ALL_GAMES
        log_command(
            ctx, champion=champion, queue=queue, role=role, filter=usage_filter,
            server=server, username=username,
        )
        await ctx.defer()
        target = await target_or_reply(ctx, server, username, include_icon=False)
        if target is None:
            return None
        found = await asyncio.to_thread(lambda: ddragon.catalog().by_query(champion) if ddragon.catalog() else None)
        if found is None:
            await ctx.respond(embed=make_embed(f"I could not resolve `{champion}` as a champion."))
            return None
        payloads = await asyncio.to_thread(_load_payloads, target.puuid, target.server, scan_riot=False)
        remake_lp = await asyncio.to_thread(remake_lp_changes, target.puuid)
        timelines = await asyncio.to_thread(
            _load_timelines, payloads, target.puuid, found.name, queue, role,
            target.server, fetch_missing=False,
        ) if laning else {}
        view = CounterStatsView(
            payloads, target.puuid, found.name, queue, role, bool(usage_filter),
            target.riot_id, ctx.author.id, timelines=timelines, laning=laning,
            server=target.server, remake_lp=remake_lp,
        )
        view.add_role_buttons()
        embed = _counter_embed(view._report(), target.riot_id, view.page)
        embed.description += "\n\nScanning match history…"
        message = await ctx.respond(embed=embed, view=view)
        if message is None:
            return None
        await remember_view_state(message, VIEW_KIND, view.state_payload())
        task = asyncio.create_task(self._finish_scan(message, view, target.puuid, target.server))
        self._scan_tasks.add(task)
        task.add_done_callback(self._scan_tasks.discard)
        return task
