"""Rating and inventory columns for completed matches."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import discord

from . import ddragon, emoji as emoji_lookup
from .item_rules import KNOWN_BOOT_IDS, is_boot_item, last_held_boot
from .arena_teams import arena_team_label, arena_team_placement, arena_team_sort_key
from .positions import POSITION_LABELS, role_sort_key
from .queues import ARENA_QUEUE_IDS
from .render_text import kda_text

LOGGER = logging.getLogger(__name__)

BLUE_TEAM_ID = 100

RED_TEAM_ID = 200


@dataclass(frozen=True)
class RatingColumns:
    """Same blue/red (or Arena subteam) grouping as :class:`TeamColumns`.

    A rating embed needs a name column, a score column, and a K/D/A column
    per side rather than the name/rank pair :class:`TeamColumns` carries, so
    it gets its own small struct instead of overloading that one's fields.
    """

    blue_names: list[str] = field(default_factory=list)
    blue_scores: list[str] = field(default_factory=list)
    blue_kda: list[str] = field(default_factory=list)
    red_names: list[str] = field(default_factory=list)
    red_scores: list[str] = field(default_factory=list)
    red_kda: list[str] = field(default_factory=list)
    arena_teams: list[tuple[str, list[str], list[str], list[str]]] = field(
        default_factory=list
    )


def _rating_label(rating: "PlayerRating | None") -> str:
    """Score, label, and MVP/ACE tag: ``"7.4 Good · MVP"``, or "—" if unrated."""
    if rating is None:
        return "—"
    text = f"{rating.score:.1f} {rating.grade}"
    return f"{text} · {rating.label}" if rating.label else text


def build_rating_columns(
    match: dict[str, Any], ratings: dict[str, "PlayerRating"]
) -> RatingColumns:
    """Per-team name/score/KDA columns for :func:`add_rating_columns`.

    Follows the same Top/Jungle/Mid/Bottom/Support ordering, and the same
    Arena-subteam grouping by ``playerSubteamId``, as :func:`build_match_columns`
    so the two embeds read consistently. Completed Arena teams are ordered by
    placement and their headings use a distinct color marker plus ordinal.
    """
    info = match.get("info", {})
    participants = info.get("participants", []) or []
    if not participants:
        return RatingColumns()

    LOGGER.debug("Building rating columns for %d participants", len(participants))
    arena = info.get("queueId") in ARENA_QUEUE_IDS
    catalog = ddragon.catalog()

    def label_for(participant: dict[str, Any]) -> str:
        """Handle for."""
        champion_id = participant.get("championName", "Unknown champion")
        champion = catalog.by_key(participant.get("championId")) if catalog else None
        champion_name = champion.name if champion else champion_id
        icon = emoji_lookup.champion_emoji(champion, name=champion_id)
        return emoji_lookup.prefixed(icon, champion_name)

    def score_for(participant: dict[str, Any]) -> str:
        """Handle for."""
        return _rating_label(ratings.get(participant.get("puuid")))

    if arena:
        groups: dict[int, list[dict[str, Any]]] = {}
        for participant in participants:
            key = participant.get("playerSubteamId") or participant.get("teamId") or 0
            groups.setdefault(key, []).append(participant)
        arena_teams = [
            (
                arena_team_label(number, arena_team_placement(group)),
                [label_for(p) for p in group],
                [score_for(p) for p in group],
                [kda_text(p) for p in group],
            )
            for number, (_team_id, group) in enumerate(
                sorted(groups.items(), key=arena_team_sort_key), start=1
            )
        ]
        return RatingColumns(arena_teams=arena_teams)

    def team(team_id: int) -> tuple[list[str], list[str], list[str]]:
        """Build the team rows for one side."""
        entries = sorted(
            (p for p in participants if p.get("teamId") == team_id),
            key=lambda p: role_sort_key(
                POSITION_LABELS.get(str(p.get("teamPosition") or ""))
            ),
        )
        return (
            [label_for(p) for p in entries],
            [score_for(p) for p in entries],
            [kda_text(p) for p in entries],
        )

    blue_names, blue_scores, blue_kda = team(BLUE_TEAM_ID)
    red_names, red_scores, red_kda = team(RED_TEAM_ID)
    return RatingColumns(
        blue_names=blue_names,
        blue_scores=blue_scores,
        blue_kda=blue_kda,
        red_names=red_names,
        red_scores=red_scores,
        red_kda=red_kda,
    )


_ITEM_SLOTS = ("item0", "item1", "item2", "item3", "item4", "item5", "item6")

# Keep the fallback useful when Data Dragon is unavailable or an older item
# catalog does not contain a boot that appears in a historical timeline.
_KNOWN_BOOT_NAMES = {
    1001: "Boots",
    3005: "Ghostcrawlers",
    3006: "Berserker's Greaves",
    3008: "Gluttonous Greaves",
    3009: "Boots of Swiftness",
    3010: "Symbiotic Soles",
    3013: "Synchronized Souls",
    3020: "Sorcerer's Shoes",
    3047: "Plated Steelcaps",
    3111: "Mercury's Treads",
    3117: "Mobility Boots",
    3158: "Ionian Boots of Lucidity",
    3168: "Immortal Path",
    3170: "Swiftmarch",
    3171: "Crimson Lucidity",
    3172: "Gunmetal Greaves",
    3173: "Chainlaced Crushers",
    3174: "Armored Advance",
    3175: "Spellslinger's Shoes",
    3176: "Forever Forward",
}


@dataclass(frozen=True)
class InventoryColumns:
    """Same blue/red (or Arena subteam) grouping as :class:`TeamColumns`.

    Pairs each player's name with their final item-slot icons, so it gets its
    own small struct rather than overloading :class:`TeamColumns`.
    """

    blue_names: list[str] = field(default_factory=list)
    blue_items: list[str] = field(default_factory=list)
    red_names: list[str] = field(default_factory=list)
    red_items: list[str] = field(default_factory=list)
    arena_teams: list[tuple[str, list[str], list[str]]] = field(default_factory=list)


_EMPTY_ITEM_SLOT = "⬛"


def _is_boot_item(item_id: Any) -> bool:
    """Return whether an item id is a completed boot item."""
    try:
        identifier = int(item_id)
    except (TypeError, ValueError):
        return False
    return identifier in KNOWN_BOOT_IDS or is_boot_item(
        identifier, ddragon.item_metadata().get(identifier)
    )


def _item_icon(item_id: Any) -> Any | None:
    """Resolve an item emoji, retaining visible fallbacks for Stormrazor and boots."""
    name = ddragon.item_name(item_id) or _KNOWN_BOOT_NAMES.get(int(item_id)) if item_id else None
    icon = emoji_lookup.item_emoji(name, item_id=item_id)
    if icon is None and _is_boot_item(item_id):
        return "🥾"
    if icon is None and str(item_id) in {"3095", "3097"}:
        return "Stormrazor"
    return icon


def _final_items_text(
    participant: dict[str, Any], timeline: dict[str, Any] | None = None
) -> str:
    """Icon-only row of a participant's end-of-game item slots, trinket included.

    Purchased items are left-packed (an empty slot mid-inventory, from an
    unsold item or no boots, doesn't leave a gap), then padded with ⬛ to
    seven core slots for ADCs or six for other roles. The trinket follows.
    """
    core_item_ids = [participant.get(slot) for slot in _ITEM_SLOTS[:-1]]
    has_final_boot = any(_is_boot_item(item_id) for item_id in core_item_ids)
    position = str(participant.get("teamPosition") or "").upper()
    is_adc = position in {"BOTTOM", "BOT", "ADC"}
    if is_adc and not has_final_boot:
        held = last_held_boot(
            timeline, participant.get("participantId"), ddragon.item_metadata() if timeline else None
        )
        fallback_boot = int(held[1]) if held else None
        if fallback_boot:
            LOGGER.debug(
                "Using last purchased ADC boot %s for participant %s",
                fallback_boot,
                participant.get("participantId"),
            )
            core_item_ids.append(fallback_boot)

    core_icons = []
    for item_id in core_item_ids:
        if not item_id:
            continue
        icon = _item_icon(item_id)
        if icon is not None:
            core_icons.append(str(icon))
    core_slot_count = len(_ITEM_SLOTS) - 1 + int(is_adc)
    core_icons.extend(_EMPTY_ITEM_SLOT for _ in range(max(0, core_slot_count - len(core_icons))))

    trinket_id = participant.get(_ITEM_SLOTS[-1])
    trinket_icon = (
        _item_icon(trinket_id)
        if trinket_id
        else None
    )

    icons = list(core_icons)
    if trinket_icon is not None:
        icons.append(str(trinket_icon))
    return " ".join(icons)


def build_inventory_columns(
    match: dict[str, Any], timeline: dict[str, Any] | None = None
) -> InventoryColumns:
    """Per-team name/final-items columns for :func:`add_inventory_columns`.

    Follows the same Top/Jungle/Mid/Bottom/Support ordering, and the same
    Arena-subteam grouping by ``playerSubteamId``, as :func:`build_match_columns`
    so the embed reads consistently with the other Display views. Completed
    Arena teams are ordered by placement and use color-plus-ordinal headings.
    """
    info = match.get("info", {})
    participants = info.get("participants", []) or []
    if not participants:
        return InventoryColumns()

    LOGGER.debug("Building inventory columns for %d participants", len(participants))
    arena = info.get("queueId") in ARENA_QUEUE_IDS
    catalog = ddragon.catalog()

    def label_for(participant: dict[str, Any]) -> str:
        """Handle for."""
        champion_id = participant.get("championName", "Unknown champion")
        champion = catalog.by_key(participant.get("championId")) if catalog else None
        champion_name = champion.name if champion else champion_id
        icon = emoji_lookup.champion_emoji(champion, name=champion_id)
        return emoji_lookup.prefixed(icon, champion_name)

    if arena:
        groups: dict[int, list[dict[str, Any]]] = {}
        for participant in participants:
            key = participant.get("playerSubteamId") or participant.get("teamId") or 0
            groups.setdefault(key, []).append(participant)
        arena_teams = [
            (
                arena_team_label(number, arena_team_placement(group)),
                [label_for(p) for p in group],
                [_final_items_text(p, timeline) for p in group],
            )
            for number, (_team_id, group) in enumerate(
                sorted(groups.items(), key=arena_team_sort_key), start=1
            )
        ]
        return InventoryColumns(arena_teams=arena_teams)

    def team(team_id: int) -> tuple[list[str], list[str]]:
        """Build the team rows for one side."""
        entries = sorted(
            (p for p in participants if p.get("teamId") == team_id),
            key=lambda p: role_sort_key(
                POSITION_LABELS.get(str(p.get("teamPosition") or ""))
            ),
        )
        return (
            [label_for(p) for p in entries],
            [_final_items_text(p, timeline) for p in entries],
        )

    blue_names, blue_items = team(BLUE_TEAM_ID)
    red_names, red_items = team(RED_TEAM_ID)
    return InventoryColumns(
        blue_names=blue_names,
        blue_items=blue_items,
        red_names=red_names,
        red_items=red_items,
    )


def add_inventory_columns(embed: discord.Embed, columns: InventoryColumns) -> None:
    """Add a name / final-items column pair per side, two fields to a row.

    Mirrors :func:`add_rating_columns`'s inline-field convention so tabular
    data always renders the same way in this bot.
    """
    if columns.arena_teams:
        for label, names, items in columns.arena_teams:
            embed.add_field(name=label, value="\n".join(names) or "—", inline=True)
            embed.add_field(name="Items", value="\n".join(items) or "—", inline=True)
        return

    embed.add_field(
        name="Blue", value="\n".join(columns.blue_names) or "—", inline=True
    )
    embed.add_field(
        name="Items", value="\n".join(columns.blue_items) or "—", inline=True
    )
    embed.add_field(name="​", value="​", inline=True)
    embed.add_field(
        name="Red", value="\n".join(columns.red_names) or "—", inline=True
    )
    embed.add_field(
        name="Items", value="\n".join(columns.red_items) or "—", inline=True
    )
    embed.add_field(name="​", value="​", inline=True)


def add_rating_columns(embed: discord.Embed, columns: RatingColumns) -> None:
    """Add a name / score / K-D-A column triple per side, three fields to a row.

    Mirrors :func:`add_team_columns`'s inline-field convention so tabular data
    always renders the same way in this bot: one field per column, Discord
    aligning the rows automatically rather than hand-padded single-line text.
    """
    if columns.arena_teams:
        for label, names, scores, kda in columns.arena_teams:
            embed.add_field(name=label, value="\n".join(names) or "—", inline=True)
            embed.add_field(name="Score", value="\n".join(scores) or "—", inline=True)
            embed.add_field(name="K/D/A", value="\n".join(kda) or "—", inline=True)
        return

    embed.add_field(
        name="Blue", value="\n".join(columns.blue_names) or "—", inline=True
    )
    embed.add_field(
        name="Score", value="\n".join(columns.blue_scores) or "—", inline=True
    )
    embed.add_field(
        name="K/D/A", value="\n".join(columns.blue_kda) or "—", inline=True
    )
    embed.add_field(
        name="Red", value="\n".join(columns.red_names) or "—", inline=True
    )
    embed.add_field(
        name="Score", value="\n".join(columns.red_scores) or "—", inline=True
    )
    embed.add_field(
        name="K/D/A", value="\n".join(columns.red_kda) or "—", inline=True
    )
