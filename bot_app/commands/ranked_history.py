"""Player and queue lookup shared by the stored-rank commands."""

from __future__ import annotations

import logging
import asyncio

from ..queues import FLEX_QUEUE_ID, SOLO_QUEUE_ID
from ..render import make_embed
from ..store import load_accounts, load_tracker_state
from .shared import target_or_reply

LOGGER = logging.getLogger(__name__)
NOT_TRACKED_TEXT = "LP history is only available for tracked accounts."


def ranked_queue_id(queue: str | None) -> int:
    """Return the Riot queue ID for the ``solo`` or ``flex`` choice."""
    return FLEX_QUEUE_ID if (queue or "").lower() == "flex" else SOLO_QUEUE_ID


def target_state(target):
    """Return a tracked player's saved rank state, if there is one."""
    account = next(
        (item for item in load_accounts().values() if item.puuid == target.puuid), None
    )
    return load_tracker_state().get(account.discord_id) if account else None


async def history_target(ctx, server, username):
    """Resolve a player and their saved LP state, or reply that there is no such player.

    The state is None for an untracked player, which the caller's reply explains.
    """
    target = await target_or_reply(ctx, server, username, include_icon=False)
    if target is None:
        return None, None
    state = await asyncio.to_thread(target_state, target)
    return target, state
