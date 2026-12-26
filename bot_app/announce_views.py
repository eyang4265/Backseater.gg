"""Buttons and dropdowns on announcements, including after a restart."""

from __future__ import annotations

import logging
import asyncio
from dataclasses import replace
from typing import Any

import discord

from .account_labels import account_options
from .announcement_models import (
    LiveGameAnnouncement,
    MatchAnnouncement,
    live_game_announcement_from_payload,
    match_announcement_from_payload,
)
from .queues import FLEX_QUEUE_ID, CLASH_QUEUE_IDS, SOLO_QUEUE_ID
from .rating import rate_match
from .render import make_embed
from .riot import RiotAPIError
from .post_records import PostView
from .store import StateFileError, load_accounts, load_embed_button_state
from .announce_tft import (
    _TFT_MATCH_DISPLAY_PLAYERS,
    _TFT_MATCH_DISPLAY_RANKS,
    _TFT_MATCH_DISPLAY_TRAITS,
)
from .announce_embeds import (
    _CHART_LABELS,
    _DEFAULT_CHART_FIELD,
    _build_match_chart,
    _chart_filename,
    _existing_chart_url,
    _fetch_match_timeline,
    _match_embed_color,
    build_announcement_embed,
    build_inventory_embed,
    build_live_game_embed,
    build_rating_embed,
)

LOGGER = logging.getLogger(__name__)

_MATCH_CHART_FIELDS: tuple[tuple[str, str, str, str], ...] = (
    ("totalDamageDealtToChampions", "Damage Done", "⚔️", "Damage dealt to champions, per player"),
    ("goldEarned", "Gold Graph", "🪙", "Gold earned, per player"),
    ("teamGoldDifference", "Gold Difference Graph", "📊", "Team gold difference over the game"),
    ("jungleProximity", "Jungle Proximity", "🌳", "Both junglers' lane scores at 5/10/15 minutes"),
    ("totalDamageTaken", "Damage Taken", "🛡️", "Damage taken, per player"),
    ("healingAndShielding", "Healing and Shielding", "💚", "Healing and shielding provided, per player"),
    ("visionScore", "Vision Score", "👁️", "Vision score, per player"),
)

_MATCH_DISPLAY_PLAYERS = "players"

_MATCH_DISPLAY_RANKS = "ranks"

_MATCH_DISPLAY_RANKINGS = "rankings"

_MATCH_DISPLAY_RATINGS = "ratings"

_MATCH_DISPLAY_INVENTORY = "inventory"

_MATCH_DISPLAY_MASTERY = "mastery"


class _AnnouncementSelect(discord.ui.Select):
    """A dropdown acknowledged before any Riot, chart, or database work."""

    async def callback(self, interaction: discord.Interaction) -> None:
        """Acknowledge within Discord's deadline, then render the choice."""
        choice = self.values[0]
        await interaction.response.defer()
        await _redraw(self, interaction, choice)

    async def apply(self, interaction: discord.Interaction, choice: str) -> None:
        """Render ``choice``; each dropdown supplies its own."""
        raise NotImplementedError


def _with_current_main(
    announcement: MatchAnnouncement | LiveGameAnnouncement,
) -> MatchAnnouncement | LiveGameAnnouncement:
    """Mark the person's current main, which may have changed since the post was made."""
    switch = announcement.account_switch
    listed = {puuid for puuid, _name, _main in switch.accounts}
    try:
        main = next((a.puuid for a in load_accounts().values() if a.main and a.puuid in listed), None)
    except StateFileError:
        LOGGER.warning("Could not read the accounts; keeping the post's labels")
        return announcement
    if main is None:
        return announcement
    rows = sorted(
        ((puuid, name, puuid == main) for puuid, name, _main in switch.accounts),
        key=lambda row: not row[2],
    )
    return replace(announcement, account_switch=replace(switch, accounts=tuple(rows)))


async def _redraw(select: _AnnouncementSelect, interaction: discord.Interaction, choice: str) -> None:
    """Render a choice, with the post's account labels brought up to date."""
    announcement = getattr(select, "_announcement", None)
    if getattr(announcement, "account_switch", None) is not None:
        select._announcement = await asyncio.to_thread(_with_current_main, announcement)
    await select.apply(interaction, choice)


class _ChartSelect(_AnnouncementSelect):
    """Choose which match statistic chart is shown."""

    def __init__(
        self,
        match: dict[str, Any],
        *,
        highlight_puuids: set[str] | None = None,
        active_field: str | None = None,
        announcement: MatchAnnouncement | None = None,
    ) -> None:
        """Initialize the chart select."""
        options = [
            discord.SelectOption(
                label=label,
                value=field,
                emoji=emoji,
                description=description,
                default=field == active_field,
            )
            for field, label, emoji, description in _MATCH_CHART_FIELDS
        ]
        super().__init__(
            placeholder="Chart",
            options=options,
            custom_id="embed:chart:select",
        )
        self._match = match
        self._highlight_puuids = highlight_puuids or set()
        self._announcement = announcement

    async def apply(self, interaction: discord.Interaction, choice: str) -> None:
        """Render the selected statistic chart."""
        field = choice
        label = next(label for value, label, _, _desc in _MATCH_CHART_FIELDS if value == field)
        chart = await _build_match_chart(self._match, field, self._highlight_puuids)
        embed = interaction.message.embeds[0].copy() if interaction.message.embeds else make_embed(
            label, color=discord.Color.gold()
        )
        if chart is not None:
            embed.set_image(url=f"attachment://{chart.filename}")
        await interaction.edit_original_response(
            embed=embed,
            file=chart,
            view=GoldView(
                self._match,
                highlight_puuids=self._highlight_puuids,
                active_field=field,
                announcement=self._announcement,
            ),
        )


class _MatchDisplaySelect(_AnnouncementSelect):
    """Choose the match embed's mode, including end-of-game champion mastery."""

    def __init__(
        self,
        announcement: MatchAnnouncement,
        *,
        rank_queue_id: int | None = None,
        show_rank_names: bool = False,
        active_field: str = _DEFAULT_CHART_FIELD,
        mode: str = "match",
        show_mastery: bool = False,
        reuse_chart: bool = True,
    ) -> None:
        """Initialize the display select; a different match cannot reuse the shown chart."""
        if mode == "ratings":
            current = _MATCH_DISPLAY_RATINGS
        elif mode == "inventory":
            current = _MATCH_DISPLAY_INVENTORY
        elif mode == "mastery":
            current = _MATCH_DISPLAY_MASTERY
        elif show_mastery:
            current = _MATCH_DISPLAY_MASTERY
        else:
            is_solo_rankings = rank_queue_id == SOLO_QUEUE_ID and show_rank_names
            current = (
                _MATCH_DISPLAY_RANKINGS
                if is_solo_rankings
                else _MATCH_DISPLAY_RANKS
                if show_rank_names
                else _MATCH_DISPLAY_PLAYERS
            )
        options: list[discord.SelectOption] = [
            discord.SelectOption(
                label="Players",
                value=_MATCH_DISPLAY_PLAYERS,
                emoji="🧑",
                description="Summoner names and KDA",
                default=current == _MATCH_DISPLAY_PLAYERS,
            )
        ]
        is_flex_match = announcement.match.get("info", {}).get("queueId") in CLASH_QUEUE_IDS | {FLEX_QUEUE_ID}
        options.append(
            discord.SelectOption(
                label="Ranked Flex" if is_flex_match else "Ranked Solo",
                value=_MATCH_DISPLAY_RANKS,
                emoji="🏅",
                description="Replace names with rank standing",
                default=current == _MATCH_DISPLAY_RANKS,
            )
        )
        if is_flex_match:
            options.append(
                discord.SelectOption(
                    label="Solo Rank",
                    value=_MATCH_DISPLAY_RANKINGS,
                    emoji="🏆",
                    description="Show Solo/Duo standings instead",
                    default=current == _MATCH_DISPLAY_RANKINGS,
                )
            )
        options.append(
            discord.SelectOption(
                label="Ratings",
                value=_MATCH_DISPLAY_RATINGS,
                emoji="📈",
                description="Score each player's individual performance",
                default=current == _MATCH_DISPLAY_RATINGS,
            )
        )
        options.append(
            discord.SelectOption(
                label="Items",
                value=_MATCH_DISPLAY_INVENTORY,
                emoji="🎒",
                description="End-of-game item builds",
                default=current == _MATCH_DISPLAY_INVENTORY,
            )
        )
        options.append(
            discord.SelectOption(
                label="Mastery",
                value=_MATCH_DISPLAY_MASTERY,
                emoji="⭐",
                description="Champion mastery points",
                default=current == _MATCH_DISPLAY_MASTERY,
            )
        )
        super().__init__(placeholder="Display", options=options, custom_id="embed:match:display")
        self._announcement = announcement
        self._active_field = active_field
        self._reuse_chart = reuse_chart

    async def apply(self, interaction: discord.Interaction, choice: str) -> None:
        """Render the match in the selected mode, keeping the active chart.

        A missing timeline degrades the rating rather than failing it — see
        :func:`_fetch_match_timeline` — so Ratings always has something to
        show.
        """
        existing_chart_url = (
            _existing_chart_url(interaction.message, self._active_field)
            if self._reuse_chart else None
        )
        if choice == _MATCH_DISPLAY_RATINGS:
            timeline = await _fetch_match_timeline(self._announcement.match)
            ratings = await asyncio.to_thread(rate_match, self._announcement.match, timeline)
            embed = build_rating_embed(
                self._announcement.match, ratings,
                summary=self._announcement.text,
                color=_match_embed_color(self._announcement),
            )
            chart = None
            if existing_chart_url:
                embed.set_image(url=existing_chart_url)
            else:
                chart = await _build_match_chart(
                    self._announcement.match,
                    self._active_field,
                    self._announcement.highlight_puuids,
                )
            if chart is not None:
                embed.set_image(url=f"attachment://{chart.filename}")
            edit_kwargs = dict(
                embed=embed,
                view=_MatchRatingView(self._announcement, active_field=self._active_field),
            )
            if chart is not None:
                edit_kwargs.update(file=chart, attachments=[])
            elif not existing_chart_url:
                edit_kwargs["attachments"] = []
            await interaction.edit_original_response(**edit_kwargs)
            return
        if choice == _MATCH_DISPLAY_INVENTORY:
            timeline = await _fetch_match_timeline(self._announcement.match)
            embed = build_inventory_embed(
                self._announcement.match,
                color=_match_embed_color(self._announcement),
                timeline=timeline,
                summary=self._announcement.text,
            )
            chart = None
            if existing_chart_url:
                embed.set_image(url=existing_chart_url)
            else:
                chart = await _build_match_chart(
                    self._announcement.match,
                    self._active_field,
                    self._announcement.highlight_puuids,
                )
            if chart is not None:
                embed.set_image(url=f"attachment://{chart.filename}")
            edit_kwargs = dict(
                embed=embed,
                view=_MatchInventoryView(self._announcement, active_field=self._active_field),
            )
            if chart is not None:
                edit_kwargs.update(file=chart, attachments=[])
            elif not existing_chart_url:
                edit_kwargs["attachments"] = []
            await interaction.edit_original_response(**edit_kwargs)
            return
        show_mastery = choice == _MATCH_DISPLAY_MASTERY
        show_rank_names = choice not in (_MATCH_DISPLAY_PLAYERS, _MATCH_DISPLAY_MASTERY)
        rank_queue_id = (SOLO_QUEUE_ID if choice == _MATCH_DISPLAY_RANKINGS else
                         FLEX_QUEUE_ID if choice == _MATCH_DISPLAY_RANKS and
                         self._announcement.match.get("info", {}).get("queueId") in CLASH_QUEUE_IDS | {FLEX_QUEUE_ID}
                         else None)
        embed, chart = await build_announcement_embed(
            self._announcement,
            rank_queue_id=rank_queue_id,
            show_rank_names=show_rank_names,
            show_mastery=show_mastery,
            active_field=self._active_field,
            existing_chart_url=existing_chart_url,
        )
        edit_kwargs = dict(
            embed=embed,
            view=GoldView(
                self._announcement.match,
                highlight_puuids=self._announcement.highlight_puuids,
                active_field=self._active_field,
                announcement=self._announcement,
                rank_queue_id=rank_queue_id,
                show_rank_names=show_rank_names,
                show_mastery=show_mastery,
            ),
        )
        if chart is not None:
            edit_kwargs.update(file=chart, attachments=[])
        elif not existing_chart_url:
            edit_kwargs["attachments"] = []
        await interaction.edit_original_response(**edit_kwargs)


class _AccountSelect(_AnnouncementSelect):
    """Show the same recent game of another account of the same person.

    Any completed-match post whose announcement names those accounts has it.
    """

    def __init__(self, announcement: MatchAnnouncement) -> None:
        """Offer every account, with the shown one selected."""
        switch = announcement.account_switch
        super().__init__(
            placeholder="Account",
            options=account_options(switch.accounts, switch.puuid),
            custom_id="embed:match:account",
        )
        self._recent_game = switch.recent_game

    async def apply(self, interaction: discord.Interaction, choice: str) -> None:
        """Load that account's game and draw it in the display and chart now shown."""
        from .announce import remember_match_view_state
        from .commands.match.match import MatchRequestError, recent_match_announcement

        try:
            announcement = await recent_match_announcement(choice, self._recent_game)
        except MatchRequestError as error:
            await interaction.followup.send(embed=make_embed(str(error)), ephemeral=True)
            return
        except RiotAPIError as error:
            LOGGER.info("Could not switch a /match post: %s", error)
            await interaction.followup.send(
                embed=make_embed(f"Could not fetch match data: {error}"), ephemeral=True
            )
            return
        display = _MatchDisplaySelect(
            announcement, active_field=_shown_chart_field(interaction.message), reuse_chart=False
        )
        offered = {option.value for option in display.options}
        shown = _shown_display(interaction.message)
        # Only Flex games offer Solo ranks separately; elsewhere Ranks already means Solo.
        await display.apply(interaction, shown if shown in offered else _MATCH_DISPLAY_RANKS)
        await remember_match_view_state(
            interaction.message, interaction.message.channel.id, announcement
        )


def _add_account_select(view: discord.ui.View, announcement: MatchAnnouncement | None) -> None:
    """Add the account dropdown when the announcement names other accounts."""
    if announcement is not None and announcement.account_switch is not None:
        view.add_item(_AccountSelect(announcement))


class GoldView(PostView):
    """The gold detail control attached to a completed-match post."""

    def __init__(
        self,
        match: dict[str, Any],
        *,
        highlight_puuids: set[str] | None = None,
        active_field: str | None = "totalDamageDealtToChampions",
        announcement: MatchAnnouncement | None = None,
        rank_queue_id: int | None = None,
        show_rank_names: bool = False,
        show_mastery: bool = False,
    ) -> None:
        """Initialize the instance."""
        super().__init__(timeout=None)
        highlight_puuids = highlight_puuids or set()
        self._highlight_puuids = highlight_puuids
        if announcement is not None:
            self.add_item(
                _MatchDisplaySelect(
                    announcement,
                    rank_queue_id=rank_queue_id,
                    show_rank_names=show_rank_names,
                    show_mastery=show_mastery,
                    active_field=active_field,
                )
            )
        self.add_item(
            _ChartSelect(
                match,
                highlight_puuids=highlight_puuids,
                active_field=active_field,
                announcement=announcement,
            )
        )
        _add_account_select(self, announcement)


class _TftMatchDisplaySelect(_AnnouncementSelect):
    """Pick a completed TFT announcement's trailing column: players, ranks, or traits.

    Mirrors League's Display dropdown so ``/tft-match`` and the automatic
    completed-match announcement share the one control.
    """

    def __init__(
        self,
        announcement: MatchAnnouncement,
        *,
        active_mode: str = _TFT_MATCH_DISPLAY_PLAYERS,
    ) -> None:
        """Initialize the display select."""
        if active_mode not in (
            _TFT_MATCH_DISPLAY_PLAYERS,
            _TFT_MATCH_DISPLAY_RANKS,
            _TFT_MATCH_DISPLAY_TRAITS,
        ):
            active_mode = _TFT_MATCH_DISPLAY_PLAYERS
        options = [
            discord.SelectOption(
                label="Players",
                value=_TFT_MATCH_DISPLAY_PLAYERS,
                emoji="🧑",
                description="Placement, player, and level only",
                default=active_mode == _TFT_MATCH_DISPLAY_PLAYERS,
            ),
            discord.SelectOption(
                label="Ranks",
                value=_TFT_MATCH_DISPLAY_RANKS,
                emoji="🏅",
                description="Ranked TFT standing of every player",
                default=active_mode == _TFT_MATCH_DISPLAY_RANKS,
            ),
            discord.SelectOption(
                label="Traits",
                value=_TFT_MATCH_DISPLAY_TRAITS,
                emoji="✨",
                description="Active synergies each player ended on",
                default=active_mode == _TFT_MATCH_DISPLAY_TRAITS,
            ),
        ]
        super().__init__(
            placeholder="Display",
            options=options,
            custom_id="embed:tft:match:display",
        )
        self._announcement = announcement

    async def apply(self, interaction: discord.Interaction, choice: str) -> None:
        """Re-render the announcement with the selected trailing column."""
        mode = choice
        embed, _ = await build_announcement_embed(
            self._announcement, tft_display_mode=mode
        )
        await interaction.edit_original_response(
            embed=embed,
            view=MatchAnnouncementView(self._announcement, tft_display_mode=mode),
        )


class MatchAnnouncementView(GoldView):
    """Completed-match controls, including the Flex-to-Solo rank toggle."""

    def __init__(
        self,
        announcement: MatchAnnouncement,
        *,
        tft_display_mode: str = _TFT_MATCH_DISPLAY_PLAYERS,
    ) -> None:
        """Initialize controls for one match announcement."""
        if announcement.game_type == "tft":
            discord.ui.View.__init__(self, timeout=None)
            self.add_item(
                _TftMatchDisplaySelect(announcement, active_mode=tft_display_mode)
            )
            return
        if announcement.result_unavailable:
            discord.ui.View.__init__(self, timeout=None)
            if announcement.match.get("info", {}).get("queueId") in CLASH_QUEUE_IDS:
                self.add_item(_FinishedClashDisplaySelect(announcement))
            return
        super().__init__(
            announcement.match,
            highlight_puuids=announcement.highlight_puuids,
            announcement=announcement,
        )


class _DetailChartSelect(_AnnouncementSelect):
    """Choose the chart shown behind the rating or item columns."""

    control_id: str

    def __init__(
        self,
        announcement: MatchAnnouncement,
        *,
        active_field: str = _DEFAULT_CHART_FIELD,
    ) -> None:
        """Initialize the chart select."""
        super().__init__(
            placeholder="Chart",
            options=[
                discord.SelectOption(
                    label=label,
                    value=field,
                    emoji=emoji,
                    description=description,
                    default=field == active_field,
                )
                for field, label, emoji, description in _MATCH_CHART_FIELDS
            ],
            custom_id=self.control_id,
        )
        self._announcement = announcement

    def _empty_embed(self) -> discord.Embed:
        """Rebuild the columns when Discord sends no current embed."""
        raise NotImplementedError

    def _next_view(self, field: str) -> discord.ui.View:
        """Return the same controls with the new chart selected."""
        raise NotImplementedError

    async def apply(self, interaction: discord.Interaction, choice: str) -> None:
        """Swap the chart image, keeping the columns already on screen."""
        chart = await _build_match_chart(
            self._announcement.match, choice, self._announcement.highlight_puuids
        )
        embed = (
            interaction.message.embeds[0].copy()
            if interaction.message.embeds
            else self._empty_embed()
        )
        if chart is not None:
            embed.set_image(url=f"attachment://{chart.filename}")
        await interaction.edit_original_response(
            embed=embed,
            file=chart,
            attachments=[],
            view=self._next_view(choice),
        )


class _RatingChartSelect(_DetailChartSelect):
    """Choose which match statistic chart is shown behind the rating columns."""

    control_id = "embed:rating:chart:select"

    def _empty_embed(self) -> discord.Embed:
        """Rebuild the rating columns without timeline details."""
        return build_rating_embed(
            self._announcement.match, {},
            summary=self._announcement.text,
            color=_match_embed_color(self._announcement),
        )

    def _next_view(self, field: str) -> discord.ui.View:
        """Stay in the rating view."""
        return _MatchRatingView(self._announcement, active_field=field)


class _MatchRatingView(PostView):
    """The controls shown while a match embed is in its rating view."""

    def __init__(
        self, announcement: MatchAnnouncement, *, active_field: str = _DEFAULT_CHART_FIELD
    ) -> None:
        """Initialize the instance."""
        super().__init__(timeout=None)
        self.add_item(_MatchDisplaySelect(announcement, active_field=active_field, mode="ratings"))
        self.add_item(_RatingChartSelect(announcement, active_field=active_field))
        _add_account_select(self, announcement)


class _InventoryChartSelect(_DetailChartSelect):
    """Choose which match statistic chart is shown behind the item columns."""

    control_id = "embed:inventory:chart:select"

    def _empty_embed(self) -> discord.Embed:
        """Rebuild the final-item columns."""
        return build_inventory_embed(
            self._announcement.match,
            color=_match_embed_color(self._announcement),
            summary=self._announcement.text,
        )

    def _next_view(self, field: str) -> discord.ui.View:
        """Stay in the final-items view."""
        return _MatchInventoryView(self._announcement, active_field=field)


class _MatchInventoryView(PostView):
    """The controls shown while a match embed is in its final-items view."""

    def __init__(
        self, announcement: MatchAnnouncement, *, active_field: str = _DEFAULT_CHART_FIELD
    ) -> None:
        """Initialize the instance."""
        super().__init__(timeout=None)
        self.add_item(_MatchDisplaySelect(announcement, mode="inventory", active_field=active_field))
        self.add_item(_InventoryChartSelect(announcement, active_field=active_field))
        _add_account_select(self, announcement)


_LIVE_DISPLAY_PLAYERS = "players"

_LIVE_DISPLAY_RANKS = "ranks"

_LIVE_DISPLAY_FLEX_RANK = "flex_rank"

_LIVE_DISPLAY_SOLO_RANK = "solo_rank"

_LIVE_DISPLAY_MASTERY = "mastery"

_LIVE_RANK_DISPLAYS = (_LIVE_DISPLAY_RANKS, _LIVE_DISPLAY_FLEX_RANK, _LIVE_DISPLAY_SOLO_RANK)

_LIVE_DISPLAY_LABELS: dict[str, str] = {
    _LIVE_DISPLAY_PLAYERS: "Players",
    _LIVE_DISPLAY_RANKS: "Ranks",
    _LIVE_DISPLAY_FLEX_RANK: "Flex Rank",
    _LIVE_DISPLAY_SOLO_RANK: "Solo Rank",
    _LIVE_DISPLAY_MASTERY: "Mastery",
}

_LIVE_DISPLAY_EMOJIS: dict[str, str] = {
    _LIVE_DISPLAY_PLAYERS: "🧑",
    _LIVE_DISPLAY_RANKS: "🏅",
    _LIVE_DISPLAY_FLEX_RANK: "🏅",
    _LIVE_DISPLAY_SOLO_RANK: "🏆",
    _LIVE_DISPLAY_MASTERY: "⭐",
}

_LIVE_DISPLAY_DESCRIPTIONS: dict[str, str] = {
    _LIVE_DISPLAY_PLAYERS: "Summoner names",
    _LIVE_DISPLAY_RANKS: "Replace names with rank standing",
    _LIVE_DISPLAY_FLEX_RANK: "Show this lobby's Flex standings",
    _LIVE_DISPLAY_SOLO_RANK: "Show Solo/Duo standings instead",
    _LIVE_DISPLAY_MASTERY: "Mastery on their current champion",
}


class _LiveDisplaySelect(_AnnouncementSelect):
    """Pick what the live lobby's name column shows: players, ranks, or mastery.

    Flex and Clash lobbies offer separate Flex Rank and Solo Rank options instead of a
    single Ranks entry, since either queue's standings can be shown.
    """

    def __init__(
        self,
        announcement: LiveGameAnnouncement,
        *,
        active_mode: str,
        is_flex_lobby: bool,
    ) -> None:
        """Initialize the display dropdown."""
        modes = (
            (_LIVE_DISPLAY_PLAYERS, _LIVE_DISPLAY_FLEX_RANK, _LIVE_DISPLAY_SOLO_RANK, _LIVE_DISPLAY_MASTERY)
            if is_flex_lobby
            else (_LIVE_DISPLAY_PLAYERS, _LIVE_DISPLAY_RANKS, _LIVE_DISPLAY_MASTERY)
        )
        options = [
            discord.SelectOption(
                label=_LIVE_DISPLAY_LABELS[mode],
                value=mode,
                emoji=_LIVE_DISPLAY_EMOJIS[mode],
                description=_LIVE_DISPLAY_DESCRIPTIONS[mode],
                default=mode == active_mode,
            )
            for mode in modes
        ]
        super().__init__(
            placeholder="Display",
            options=options,
            custom_id="embed:live:display",
        )
        self._announcement = announcement
        self._is_flex_lobby = is_flex_lobby

    async def apply(self, interaction: discord.Interaction, choice: str) -> None:
        """Render the live lobby with the selected display column."""
        await interaction.edit_original_response(**await _live_reply(self._announcement, choice))


async def _live_reply(announcement: LiveGameAnnouncement, mode: str) -> dict[str, Any]:
    """Build a live lobby's embed and controls in one display mode."""
    rank_queue_id = {
        _LIVE_DISPLAY_FLEX_RANK: FLEX_QUEUE_ID,
        _LIVE_DISPLAY_SOLO_RANK: SOLO_QUEUE_ID,
    }.get(mode)
    embed = await build_live_game_embed(
        announcement,
        rank_queue_id=rank_queue_id,
        show_rank_names=mode in _LIVE_RANK_DISPLAYS,
        show_mastery=mode == _LIVE_DISPLAY_MASTERY,
    )
    return {"embed": embed, "view": LiveGameAnnouncementView(
        announcement, rank_queue_id=rank_queue_id, display_mode=mode)}


class _LiveAccountSelect(_AnnouncementSelect):
    """Show the live lobby of another account of the same person.

    Any live-game post whose announcement names those accounts has it.
    """

    def __init__(self, announcement: LiveGameAnnouncement) -> None:
        """Offer every account, with the shown one selected."""
        switch = announcement.account_switch
        super().__init__(
            placeholder="Account",
            options=account_options(switch.accounts, switch.puuid),
            custom_id="embed:live:account",
        )

    async def apply(self, interaction: discord.Interaction, choice: str) -> None:
        """Load that account's lobby in the display now shown, or leave the post alone."""
        from .announce import remember_live_game_view_state
        from .commands.account_switch import switch_target
        from .commands.player.profile import live_lobby, name_lobby, not_in_game_embed

        target = await asyncio.to_thread(switch_target, choice)
        if target is None:
            await interaction.followup.send("That account is no longer linked.", ephemeral=True)
            return
        try:
            announcement = await live_lobby(target)
            if announcement is None:
                await interaction.followup.send(embed=not_in_game_embed(target), ephemeral=True)
                return
            shown = _shown_display(interaction.message, "embed:live:display")
            if shown in _LIVE_RANK_DISPLAYS:
                # Only Flex and Clash lobbies offer Flex and Solo ranks separately.
                flex = _is_flex_lobby(announcement)
                if flex != (shown != _LIVE_DISPLAY_RANKS):
                    shown = _LIVE_DISPLAY_FLEX_RANK if flex else _LIVE_DISPLAY_RANKS
            reply = await _live_reply(announcement, shown)
        except RiotAPIError as error:
            await interaction.followup.send(embed=make_embed(str(error)), ephemeral=True)
            return
        name_lobby(reply["embed"], target)
        await interaction.edit_original_response(**reply)
        await remember_live_game_view_state(
            interaction.message, interaction.message.channel.id, announcement
        )


def _is_flex_lobby(announcement: LiveGameAnnouncement) -> bool:
    """Tell whether a lobby offers Flex and Solo ranks separately."""
    return announcement.game.get("gameQueueConfigId") in CLASH_QUEUE_IDS | {FLEX_QUEUE_ID}


class _FinishedClashDisplaySelect(_LiveDisplaySelect):
    """Show saved Clash players, Flex/Solo ranks, or mastery after game end."""

    def __init__(self, announcement, active_mode="players"):
        super().__init__(announcement, active_mode=active_mode, is_flex_lobby=True)

    async def apply(self, interaction, choice):
        mode = choice
        rank_queue_id = {"flex_rank": FLEX_QUEUE_ID, "solo_rank": SOLO_QUEUE_ID}.get(mode)
        embed, _chart = await build_announcement_embed(
            self._announcement,
            rank_queue_id=rank_queue_id,
            show_rank_names=mode in ("flex_rank", "solo_rank"),
            show_mastery=mode == "mastery",
        )
        view = discord.ui.View(timeout=None)
        view.add_item(_FinishedClashDisplaySelect(self._announcement, mode))
        await interaction.edit_original_response(embed=embed, view=view)


class LiveGameAnnouncementView(PostView):
    """Controls attached to live-game announcements."""

    def __init__(
        self,
        announcement: LiveGameAnnouncement,
        *,
        rank_queue_id: int | None = None,
        display_mode: str = _LIVE_DISPLAY_PLAYERS,
    ) -> None:
        """Initialize the display dropdown."""
        super().__init__(timeout=None)
        if announcement.game_type == "tft":
            return
        self.add_item(
            _LiveDisplaySelect(
                announcement,
                active_mode=display_mode,
                is_flex_lobby=_is_flex_lobby(announcement),
            )
        )
        if announcement.account_switch is not None:
            self.add_item(_LiveAccountSelect(announcement))


# Every control ID an announcement can show. Old posts depend on these values.
_SAVED_CONTROL_IDS = (
    "embed:match:display",
    "embed:match:account",
    "embed:chart:select",
    "embed:rating:chart:select",
    "embed:inventory:chart:select",
    "embed:tft:match:display",
    "embed:live:display",
    "embed:live:account",
)


def _shown_chart_field(message: Any) -> str:
    """Work out which chart a post currently shows from its attachment name."""
    names = {getattr(item, "filename", None) for item in getattr(message, "attachments", ()) or ()}
    return next(
        (field for field in _CHART_LABELS if _chart_filename(field) in names),
        _DEFAULT_CHART_FIELD,
    )


def _shown_display(message: Any, custom_id: str = "embed:match:display") -> str:
    """Read which display a post currently shows from its own dropdown."""
    for row in getattr(message, "components", ()) or ():
        for item in getattr(row, "children", ()):
            if getattr(item, "custom_id", None) == custom_id:
                return next(
                    (option.value for option in item.options if option.default),
                    _MATCH_DISPLAY_PLAYERS,
                )
    return _MATCH_DISPLAY_PLAYERS


def _saved_select(
    state: dict[str, Any] | None, custom_id: str, message: Any
) -> _AnnouncementSelect | None:
    """Rebuild the one dropdown that was used, through the normal shared views."""
    if state is None:
        return None
    views: list[discord.ui.View] = []
    if state["kind"] == "live_game":
        views.append(LiveGameAnnouncementView(live_game_announcement_from_payload(state["payload"])))
    elif state["kind"] == "match":
        announcement = match_announcement_from_payload(state["payload"])
        if announcement.game_type == "tft" or announcement.result_unavailable:
            views.append(MatchAnnouncementView(announcement))
        else:
            shown = _shown_chart_field(message)
            views += [
                GoldView(announcement.match, highlight_puuids=announcement.highlight_puuids,
                         active_field=shown, announcement=announcement),
                _MatchRatingView(announcement, active_field=shown),
                _MatchInventoryView(announcement, active_field=shown),
            ]
    return next(
        (item for view in views for item in view.children if item.custom_id == custom_id), None
    )


class _SavedSelect(discord.ui.Select):
    """Answer one control ID on every older post by loading that post's record."""

    def __init__(self, custom_id: str) -> None:
        """Discord shows the options stored on the post, so these are unused."""
        super().__init__(custom_id=custom_id, options=[discord.SelectOption(label="Display")])

    async def callback(self, interaction: discord.Interaction) -> None:
        """Acknowledge first, then load, rebuild, and render."""
        # This object is shared by all posts, so another click may replace self.values.
        choice = interaction.data["values"][0]
        await interaction.response.defer()
        state = await asyncio.to_thread(load_embed_button_state, interaction.message.id)
        try:
            select = _saved_select(state, self.custom_id, interaction.message)
        except (AttributeError, KeyError, TypeError, ValueError):
            LOGGER.warning("Malformed saved view for message %s", interaction.message.id)
            select = None
        if select is None:
            await interaction.followup.send("This post's saved data is unavailable.", ephemeral=True)
            return
        await _redraw(select, interaction, choice)


def register_persistent_embed_views(bot: Any) -> int:
    """Register one handler per control ID; records load only when used.

    Pycord falls back to a view added without a message ID when no view is
    registered for the clicked message, so posts made since startup keep using
    the view they were sent with.
    """
    for custom_id in _SAVED_CONTROL_IDS:
        view = PostView(timeout=None)
        view.add_item(_SavedSelect(custom_id))
        bot.add_view(view)
    LOGGER.info("Registered %d saved announcement controls", len(_SAVED_CONTROL_IDS))
    return len(_SAVED_CONTROL_IDS)
