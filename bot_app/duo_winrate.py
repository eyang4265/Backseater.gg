"""Saved same-team record of two players, shown by ``/winrate teammate:``."""

from __future__ import annotations

import logging

import discord

from .champstats import ALL_ROLES, winrate_queue_ids
from .lp_history import remake_lp_changes
from .match_cache import get_match_cache
from .winrate import played
from .winrate_view import SAVED_NOTE, filter_line, record_embed

LOGGER = logging.getLogger(__name__)


def duo_embed(player, teammate, *, queue: str, champion: str | None = None, role: str = ALL_ROLES) -> discord.Embed:
    """Count the pair's saved games; no Riot requests are made.

    ``champion`` and ``role`` are what ``player`` played, not the teammate.
    """
    filtered = champion or role != ALL_ROLES
    games, wins = get_match_cache().duo_record(
        player.puuid, teammate.puuid, queues=winrate_queue_ids(queue),
        remake_lp=remake_lp_changes(player.puuid),
        counts=(lambda saved: played(saved, champion, role)) if filtered else None)
    LOGGER.debug("Duo record for %s + %s (queue=%s): %d games, %d wins",
                 player.riot_id, teammate.riot_id, queue, games, wins)
    embed = record_embed(f"Win Rate — {player.riot_id} + {teammate.riot_id}",
                         filter_line(queue, champion, role), games, wins)
    embed.set_footer(text=SAVED_NOTE)
    return embed
