"""The public ``/trends`` OP.GG role leaderboard."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Any

import discord
from discord.ext import commands

from ..champstats import ALL_ROLES, ROLE_VALUES
from ..emoji import champion_emoji, prefixed
from ..opgg import (
    ChampionTrend, OPGGError, fetch_champion_trends, opgg_trends_url, preload_champion_trends,
    trends_ready,
)
from ..paginator import Paginator
from ..render import make_embed
from .shared import GUILD_IDS, log_command, remember_view_state

LOGGER = logging.getLogger(__name__)
# OP.GG's role names and their labels, in dropdown order; a new post opens on the first.
ROLES = {label.lower(): label for label in ROLE_VALUES if label != ALL_ROLES}
FIELD_LIMIT = 1024
PAGE_SIZE = 10
_BUTTONS_PER_ROW = 5
# The newest click on each post that is still being answered; older ones give way to it.
_latest_click: dict[int, object] = {}


def game_length_label(game_length: int, game_lengths: tuple[int, ...]) -> str:
    """Format OP.GG's start timestamps as the ranges of minutes they represent."""
    index = game_lengths.index(game_length)
    if index == len(game_lengths) - 1:
        return f"{game_length}+"
    upper = game_lengths[index + 1]
    return f"Under {upper}" if game_length == 0 else f"{game_length}–{upper}"


def _champion_rows(
    trends: Sequence[ChampionTrend], role: str, first: int = 1, *, links: bool = True
) -> str:
    """One page of champions ranked from ``first``: icons and names linked to OP.GG.

    The icon is matched on the display name, then OP.GG's id (Renata Glasc is
    ``renata``). It stays outside the link so a missing icon leaves the link intact.
    OP.GG redirects this short address to ``/lol/champions/<id>/trends/<role>``; the
    full one would put ten rows past Discord's field limit. If they still do not
    fit, no name is linked, so the page always stays whole and even.
    """
    lines = []
    for index, row in enumerate(trends, first):
        icon = champion_emoji(None, name=row.name) or champion_emoji(None, name=row.internal_id)
        name = row.name
        if links:
            name = f"[{name}](https://op.gg/champions/{row.internal_id}/trends/{role})"
        lines.append(f"**{index}.** {prefixed(icon, name)}")
    value = "\n".join(lines)
    if links and len(value) > FIELD_LIMIT:
        return _champion_rows(trends, role, first, links=False)
    return value


def _title(role: str, label: str) -> str:
    """A post's title for one role and game length."""
    return f"OP.GG Game-Time Trends — {ROLES[role]} · {label}"


def trends_embed(
    role: str,
    game_length: int,
    game_lengths: tuple[int, ...],
    trends: Sequence[ChampionTrend],
    page: int = 0,
    pages: int = 1,
) -> discord.Embed:
    """Render one page of win rates with icons, as one aligned pair of columns.

    The title links to the source.
    """
    url = opgg_trends_url(role)
    label = game_length_label(game_length, game_lengths)
    embed = make_embed(
        "",
        title=_title(role, label),
    )
    embed.url = url
    embed.add_field(
        name="Champion",
        value=_champion_rows(trends, role, page * PAGE_SIZE + 1),
        inline=True,
    )
    embed.add_field(
        name="Win rate",
        value="\n".join(f"**{row.win_rate:.2f}%**" for row in trends),
        inline=True,
    )
    if pages > 1:
        embed.set_footer(text=f"Page {page + 1}/{pages}")
    return embed


async def _remember(message: Any, view: TrendsGameLengthView) -> None:
    """Save what a post shows, so its controls work after a restart."""
    await remember_view_state(
        message,
        "trends",
        {
            "role": view.role, "game_lengths": view.game_lengths, "selected": view.selected,
            "page": view.page, "pages": view.max_page + 1,
        },
    )


async def _redraw(
    interaction: discord.Interaction, clicked: TrendsGameLengthView,
    role: str, game_length: int, *, page: int = 0,
) -> None:
    """Answer a click by showing a role, game length, and page in the same post.

    The click is acknowledged first: silently if the champions are at hand, otherwise
    with a loading message. A failure answers privately and puts the post back. If
    someone clicks again meanwhile, only the newest click changes the post.
    """
    message = interaction.message
    click = _latest_click[message.id] = object()
    trends_by_time = clicked.trends_by_time if role == clicked.role else None
    loading = trends_by_time is None and not trends_ready(role)
    # A click while loading must go back to the list from before, not to the loading message.
    before = clicked.before or (message.embeds[0] if message.embeds else None, clicked)
    problem = None
    try:
        if loading:
            view = TrendsGameLengthView(role, clicked.game_lengths, game_length)
            view.before = before
            label = game_length_label(game_length, clicked.game_lengths)
            await interaction.response.edit_message(
                embed=make_embed("Loading…", title=_title(role, label)), view=view
            )
        else:
            await interaction.response.defer()
        try:
            trends_by_time = trends_by_time or await asyncio.to_thread(
                fetch_champion_trends, role
            )
        except OPGGError as error:
            problem = f"Could not fetch OP.GG trends: {error}"
        available = {length: rows for length, rows in (trends_by_time or {}).items() if rows}
        if role != clicked.role and available and game_length not in available:
            game_length = min(available)
        if game_length not in available:
            problem = problem or "OP.GG has no results for that choice."
        if _latest_click.get(message.id) is not click:
            return
        if problem:
            if before[0] is not None and (loading or clicked.before):
                await message.edit(embed=before[0], view=before[1])
            await interaction.followup.send(embed=make_embed(problem), ephemeral=True)
            return
        view = TrendsGameLengthView(role, tuple(available), game_length, available, page=page)
        # Older posts hold an invisible image, which only a message edit can remove: Pycord
        # drops an empty ``attachments`` list from an interaction's edit.
        await message.edit(embed=view.render(), view=view, attachments=[])
        if _latest_click.get(message.id) is click:
            await _remember(message, view)
    finally:
        if _latest_click.get(message.id) is click:
            del _latest_click[message.id]


class _RoleSelect(discord.ui.Select):
    """Choose which role a post ranks."""

    def __init__(self, role: str) -> None:
        """List every role, with the one shown selected."""
        super().__init__(
            placeholder="Role",
            custom_id="embed:trends:role",
            row=0,
            options=[
                discord.SelectOption(label=label, value=value, default=value == role)
                for value, label in ROLES.items()
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        """Show the role at the game length already chosen, or its first if it lacks that one."""
        await _redraw(interaction, self.view, self.values[0], self.view.selected)


class TrendsGameLengthView(Paginator):
    """Persistent role dropdown, game-length buttons, and page buttons.

    A restored view has no champions, so its first click fetches them again.
    ``pages`` is how many the post had, for its Last button.
    """

    def __init__(
        self,
        role: str,
        game_lengths: tuple[int, ...] = (0, 25, 30, 35, 40),
        selected: int = 0,
        trends_by_time: dict[int, tuple[ChampionTrend, ...]] | None = None,
        *,
        page: int = 0,
        pages: int = 1,
    ) -> None:
        self.role = role
        self.selected = selected
        self.game_lengths = tuple(sorted(game_lengths))
        self.trends_by_time = trends_by_time
        # On a loading message, the embed and view that a failed fetch puts back.
        self.before: tuple[discord.Embed | None, TrendsGameLengthView] | None = None
        super().__init__(
            (trends_by_time or {}).get(selected, ()),
            author_id=0,
            page_size=PAGE_SIZE,
            timeout=None,
            render_page=lambda rows, number, count: trends_embed(
                role, selected, self.game_lengths, rows, number, count
            ),
        )
        if not trends_by_time:
            self.max_page = max(pages - 1, 0)
        self.page = min(max(page, 0), self.max_page)
        if self.max_page:
            last_length_row = 1 + (len(self.game_lengths) - 1) // _BUTTONS_PER_ROW
            self._use_fixed_ids("embed:trends:page", row=last_length_row + 1)
            self._sync_buttons()
        else:
            self.clear_items()
        self.add_item(_RoleSelect(role))
        for index, game_length in enumerate(self.game_lengths):
            button = discord.ui.Button(
                label=game_length_label(game_length, self.game_lengths),
                style=(
                    discord.ButtonStyle.primary
                    if game_length == selected
                    else discord.ButtonStyle.secondary
                ),
                custom_id=f"embed:trends:{game_length}",
                row=1 + index // _BUTTONS_PER_ROW,
            )

            async def switch(
                interaction: discord.Interaction, chosen: int = game_length
            ) -> None:
                """Display the chosen game length from its first page."""
                await _redraw(interaction, self, self.role, chosen)

            button.callback = switch
            self.add_item(button)

    async def _go_to(self, page: int, interaction: discord.Interaction) -> None:
        """Show another page of the same list."""
        await _redraw(interaction, self, self.role, self.selected, page=page)


class TrendsCommands(commands.Cog):
    """Provide OP.GG's highest-win-rate champions by role and time period."""

    def __init__(self, bot: discord.Bot) -> None:
        """Initialize the command cog."""
        self.bot = bot

    @discord.slash_command(
        guild_ids=GUILD_IDS, description="Show OP.GG's highest win rates by role"
    )
    async def trends(self, ctx):
        """Open on the first role, with a role dropdown, game-length buttons, and pages."""
        try:
            await ctx.defer()
        except discord.NotFound:
            LOGGER.warning("/trends interaction expired before acknowledgement")
            return
        log_command(ctx)
        role = next(iter(ROLES))
        try:
            trends_by_time = await asyncio.to_thread(fetch_champion_trends, role)
        except OPGGError as error:
            await ctx.respond(embed=make_embed(f"Could not fetch OP.GG trends: {error}"))
            return
        view = TrendsGameLengthView(
            role, tuple(trends_by_time), min(trends_by_time), trends_by_time
        )
        message = await ctx.respond(embed=view.render(), view=view)
        await _remember(message, view)
        preload_champion_trends(ROLES)


def setup(bot: discord.Bot) -> None:
    """Register the OP.GG trends command cog."""
    bot.add_cog(TrendsCommands(bot))
