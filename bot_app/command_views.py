"""Persistence helpers for public slash-command component views."""

from __future__ import annotations

import logging
from typing import Any

import discord

from .commands.champ_builds import VIEW_KIND as CHAMPSTATS_VIEW_KIND, ChampStatsView
from .commands.matchup_report import VIEW_KIND as COUNTERSTATS_VIEW_KIND, CounterStatsView
from .commands.trends import TrendsGameLengthView
from .commands.winrate_groups import VIEW_KIND as GROUPS_VIEW_KIND, WinrateGroupsView
from .champstats import ChampionStatsReport, ChoiceRecord
from .daily_summary import RecapPaginator
from .winrate_view import WinrateView
from .post_records import post_expired
from .store import load_embed_button_states

LOGGER = logging.getLogger(__name__)

# Announcement kinds are left out: announce.py loads those when they are used.
_COMMAND_VIEW_KINDS = (
    "winrate", GROUPS_VIEW_KIND, "daily_recap", "trends",
    CHAMPSTATS_VIEW_KIND, COUNTERSTATS_VIEW_KIND,
)


def _champstats_report(payload: dict[str, Any]) -> ChampionStatsReport:
    """Restore the nested immutable records in a champion-history report."""
    values = dict(payload)
    for field in ("keystones", "runes", "items", "boots"):
        values[field] = tuple(ChoiceRecord(**row) for row in values.get(field, ()))
    values["patches"] = tuple(values.get("patches", ()))
    return ChampionStatsReport(**values)


def register_persistent_command_views(bot: Any) -> int:
    """Restore the public command views of posts under 24 hours old after startup."""
    restored = 0
    states = load_embed_button_states(_COMMAND_VIEW_KINDS)
    LOGGER.debug("Restoring persistent command views from %d stored states", len(states))
    for state in states:
        if post_expired(state["message_id"]):
            continue
        payload = state.get("payload", {})
        try:
            if state["kind"] == "winrate":
                view = WinrateView(**payload)
            elif state["kind"] == GROUPS_VIEW_KIND:
                view = WinrateGroupsView(**payload)
            elif state["kind"] == "daily_recap":
                view = RecapPaginator(
                    [discord.Embed.from_dict(embed) for embed in payload["embeds"]],
                    page=int(payload.get("page", 0)),
                )
            elif state["kind"] == "trends":
                view = TrendsGameLengthView(
                    str(payload["role"]),
                    tuple(int(value) for value in payload.get(
                        "game_lengths", (0, 25, 30, 35, 40)
                    )),
                    int(payload.get("selected", 0)),
                    page=int(payload.get("page", 0)),
                    pages=int(payload.get("pages", 1)),
                )
            elif state["kind"] == CHAMPSTATS_VIEW_KIND:
                view = ChampStatsView(
                    _champstats_report(payload["report"]),
                    str(payload["player_name"]),
                    int(payload["author_id"]),
                    bool(payload.get("apply_filter", False)),
                    str(payload.get("selected", "Runes")),
                    int(payload.get("page", 0)),
                )
            elif state["kind"] == COUNTERSTATS_VIEW_KIND:
                view = CounterStatsView(
                    None,
                    str(payload["puuid"]),
                    str(payload["champion"]),
                    str(payload["queue_scope"]),
                    str(payload["player_role"]),
                    bool(payload.get("usage_filter", False)),
                    str(payload["player_name"]),
                    int(payload["author_id"]),
                    laning=bool(payload.get("laning", False)),
                    server=str(payload.get("server", "NA1")),
                    enemy_role=str(payload.get("enemy_role", "All Roles")),
                    page=int(payload.get("page", 0)),
                    partial=bool(payload.get("partial", False)),
                )
                view.add_role_buttons()
            else:
                continue
            bot.add_view(view, message_id=state["message_id"])
            restored += 1
        except (KeyError, TypeError, ValueError):
            LOGGER.warning("Skipping malformed persistent command view state")
    LOGGER.info("Restored %d persistent command views", restored)
    return restored
