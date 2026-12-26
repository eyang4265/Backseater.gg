"""Reusable Discord embed pagination that anyone can navigate."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import Any

import discord

from .post_records import PostView

LOGGER = logging.getLogger(__name__)


class Paginator(PostView):
    def __init__(
        self,
        items: Sequence[Any],
        *,
        author_id: int,
        render_page: Callable[[Sequence[Any], int, int], discord.Embed],
        page_size: int = 10,
        timeout: float = 120,
    ) -> None:
        """Initialize the instance."""
        super().__init__(timeout=timeout)
        self.items = list(items)
        self.author_id = author_id
        self.render_page = render_page
        self.page_size = page_size
        self.page = 0
        self.max_page = max((len(self.items) - 1) // page_size, 0)
        self.message: Any | None = None
        self._sync_buttons()

    def _use_fixed_ids(self, prefix: str, *, row: int | None = None) -> None:
        """Rebuild the page buttons as ``<prefix>:first`` and so on, at the end of the view.

        Pycord only restores buttons after a restart if they have a fixed ID.
        """
        for action in ("first", "previous", "next", "last"):
            original = getattr(self, f"{action}_button")
            button = discord.ui.Button(
                label=original.label, style=original.style, row=row,
                custom_id=f"{prefix}:{action}",
            )
            button.callback = original.callback
            self.remove_item(original)
            self.add_item(button)
            setattr(self, f"{action}_button", button)

    def _sync_buttons(self) -> None:
        """Handle buttons."""
        at_start = self.page == 0
        at_end = self.page == self.max_page
        self.first_button.disabled = at_start
        self.previous_button.disabled = at_start
        self.next_button.disabled = at_end
        self.last_button.disabled = at_end

    def render(self) -> discord.Embed:
        """Render render."""
        start = self.page * self.page_size
        return self.render_page(
            self.items[start : start + self.page_size], self.page, self.max_page + 1
        )

    async def on_timeout(self) -> None:
        """Disable the page buttons; an account dropdown on the post keeps working."""
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                LOGGER.debug("Could not disable a timed-out paginator", exc_info=True)

    async def _go_to(self, page: int, interaction: discord.Interaction) -> None:
        """Show a page."""
        self.page = min(max(page, 0), self.max_page)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.render(), view=self)

    @discord.ui.button(label="« First", style=discord.ButtonStyle.secondary)
    async def first_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        """Handle button."""
        await self._go_to(0, interaction)

    @discord.ui.button(label="◀ Prev", style=discord.ButtonStyle.secondary)
    async def previous_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        """Handle button."""
        await self._go_to(self.page - 1, interaction)

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary)
    async def next_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        """Handle button."""
        await self._go_to(self.page + 1, interaction)

    @discord.ui.button(label="Last »", style=discord.ButtonStyle.secondary)
    async def last_button(
        self, button: discord.ui.Button, interaction: discord.Interaction
    ):
        """Handle button."""
        await self._go_to(self.max_page, interaction)
