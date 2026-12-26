"""The 24-hour life of the controls on Discord posts and their saved records."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import discord

from .match_cache import get_match_cache

LOGGER = logging.getLogger(__name__)

LIFETIME_MS = 24 * 60 * 60 * 1000
EXPIRED_TEXT = "The controls on this post expire after 24 hours."
REMOVED_TEXT = "This command was removed."
_REMOVED_CONTROLS = ("embed:champ:", "embed:coachless:")
_DISCORD_EPOCH_MS = 1_420_070_400_000
# Discord message IDs have at least 17 digits; anything smaller has no known age.
_SMALLEST_MESSAGE_ID = 10**16


def _sent_ms(snowflake: int) -> int:
    """Return the creation time stored in a Discord ID."""
    return (snowflake >> 22) + _DISCORD_EPOCH_MS


def post_expired(message_id: Any, now_ms: int | None = None) -> bool:
    """Tell whether a post is at least 24 hours old, going by when it was made."""
    if not isinstance(message_id, int) or message_id < _SMALLEST_MESSAGE_ID:
        return False
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    return now_ms - _sent_ms(message_id) >= LIFETIME_MS


def click_expired(interaction: Any) -> bool:
    """Judge a click by its own ID, so every handler of it reaches the same answer."""
    clicked = getattr(interaction, "id", None)
    if not isinstance(clicked, int) or clicked < _SMALLEST_MESSAGE_ID:
        return False
    return post_expired(getattr(getattr(interaction, "message", None), "id", None), _sent_ms(clicked))


class PostView(discord.ui.View):
    """Controls that leave clicks on expired posts to ``answer_expired_click``."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Allow any reader until the post expires."""
        return not click_expired(interaction)


async def answer_expired_click(interaction: discord.Interaction) -> None:
    """Acknowledge a click on any expired post or removed command's button."""
    if interaction.type != discord.InteractionType.component:
        return
    custom_id = str((interaction.data or {}).get("custom_id", ""))
    if custom_id.startswith(_REMOVED_CONTROLS):
        await interaction.response.send_message(REMOVED_TEXT, ephemeral=True)
        return
    if not click_expired(interaction):
        return
    if custom_id.startswith("worlds:"):
        return  # Worlds posts keep their own controls.
    await interaction.response.send_message(EXPIRED_TEXT, ephemeral=True)


def _drop_expired_views(bot: Any) -> int:
    """Release the in-memory controls of expired posts."""
    store = bot._connection._view_store
    now_ms = int(time.time() * 1000)
    old = {
        key: view for key, (view, _item) in list(store._views.items())
        if isinstance(view, PostView) and post_expired(key[1], now_ms)
    }
    for key in old:
        store._views.pop(key, None)
        store._synced_message_views.pop(key[1], None)
    for view in set(old.values()):
        view.stop()
    return len({key[1] for key in old})


async def clear_expired_posts(bot: Any) -> None:
    """Remove expired post records in small batches, saving their match data first."""
    cutoff = (int(time.time() * 1000) - LIFETIME_MS - _DISCORD_EPOCH_MS + 1) << 22
    after = _SMALLEST_MESSAGE_ID - 1
    removed = saved = kept = 0
    while True:
        batch = await asyncio.to_thread(
            lambda start=after: get_match_cache().expire_post_records(cutoff, after=start)
        )
        if batch is None:
            break
        after = batch.last_id
        removed, saved, kept = removed + batch.removed, saved + batch.saved, kept + batch.kept
        await asyncio.sleep(0.05)  # Let other work use the database between batches.
    released = _drop_expired_views(bot)
    if removed or kept or released:
        LOGGER.info(
            "Expired posts: %d records removed | %d matches saved first | %d unreadable kept"
            " | %d posts released", removed, saved, kept, released,
        )
