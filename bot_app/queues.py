"""Shared League and TFT queue labels and queue eligibility rules."""

from __future__ import annotations

import logging

from .queue_labels import LEAGUE_QUEUE_LABELS, TFT_QUEUE_LABELS

LOGGER = logging.getLogger(__name__)

NORMAL_DRAFT_QUEUE_ID = 400
SOLO_QUEUE_ID = 420
FLEX_QUEUE_ID = 440
SWIFTPLAY_QUEUE_ID = 480
RANKED_5S_QUEUE_ID = 710
ARAM_MAYHEM_QUEUE_ID = 2400
CLASH_QUEUE_IDS = frozenset({700, 720})
# These queues share saved-lobby finished notices and Mayhem-style rendering.
LIMITED_RESULT_QUEUE_IDS = CLASH_QUEUE_IDS | frozenset({ARAM_MAYHEM_QUEUE_ID})
ARENA_QUEUE_IDS = frozenset({1700, 1710, 1740, 1750})
ARENA_TEAM_SIZES: dict[int, int] = {1700: 2, 1710: 2, 1740: 3, 1750: 3}
RANKED_QUEUE_IDS = frozenset({SOLO_QUEUE_ID, FLEX_QUEUE_ID})
# Matchmade team games nobody can leave for another game before they end. Arena,
# Swarm, custom, bot, and unknown queues are left out: a player can still be listed there
# after moving on.
STAY_TO_END_QUEUE_IDS = (
    RANKED_QUEUE_IDS
    | LIMITED_RESULT_QUEUE_IDS
    | frozenset(
        {
            NORMAL_DRAFT_QUEUE_ID, 430, 450, SWIFTPLAY_QUEUE_ID, 490,
            RANKED_5S_QUEUE_ID, 900, 1020, 1300, 1400, 1900, 2300,
        }
    )
)

# Standard Ranked TFT. Its own Match-V1 queue id, unrelated to League ranked.
TFT_RANKED_QUEUE_ID = 1100


QUEUE_TYPES: dict[int, str] = {
    SOLO_QUEUE_ID: "RANKED_SOLO_5x5",
    FLEX_QUEUE_ID: "RANKED_FLEX_SR",
}

# These queues also feed the existing League stats filters and eligibility rules.
QUEUE_NAMES: dict[int, str] = {
    400: "Normal (Draft)",
    420: "Ranked Solo/Duo",
    430: "Normal (Blind)",
    440: "Ranked Flex",
    450: "ARAM",
    SWIFTPLAY_QUEUE_ID: "Swiftplay",
    490: "Normal (Quickplay)",
    600: "Blood Hunt Assassin",
    610: "Dark Star: Singularity",
    700: "Clash",
    710: "Ranked 5s",
    720: "ARAM Clash",
    830: "Co-op vs AI (Intro)",
    840: "Co-op vs AI (Beginner)",
    850: "Co-op vs AI (Intermediate)",
    870: "Co-op vs AI (Intro)",
    880: "Co-op vs AI (Beginner)",
    890: "Co-op vs AI (Intermediate)",
    900: "ARURF",
    1020: "One for All",
    1300: "Nexus Blitz",
    1400: "Ultimate Spellbook",
    1700: "Arena",
    1710: "Arena",
    1740: "Bravery Arena",
    1750: "Arena (3v3)",
    1810: "Swarm (1 Player)",
    1820: "Swarm (2 Players)",
    1830: "Swarm (3 Players)",
    1840: "Swarm (4 Players)",
    1900: "URF",
    2300: "Brawl",
    2400: "ARAM: Mayhem",
}


_LEAGUE_QUEUE_NAMES = {**LEAGUE_QUEUE_LABELS, **QUEUE_NAMES}

_TFT_CORE_QUEUE_NAMES = {
    1090: "TFT Normal",
    TFT_RANKED_QUEUE_ID: "TFT Ranked",
    1110: "TFT Tutorial",
    1130: "TFT Hyper Roll",
    1150: "TFT Double Up",
    1160: "TFT Double Up (Ranked)",
}
_TFT_QUEUE_NAMES = {**TFT_QUEUE_LABELS, **_TFT_CORE_QUEUE_NAMES}
_TFT_QUEUE_CHOICES = tuple(sorted(set(_TFT_QUEUE_NAMES.values())))


def queue_name(queue_id: int | None) -> str:
    """Label a completed League match, with a numeric fallback for new queues."""
    if queue_id is None:
        return "Unknown Queue"
    return _LEAGUE_QUEUE_NAMES.get(queue_id, f"Queue {queue_id}")


def queue_ids_named(text: str) -> frozenset[int]:
    """Every League queue with ``text`` in its name, so ARAM includes ARAM: Mayhem."""
    return frozenset(
        queue_id for queue_id, name in _LEAGUE_QUEUE_NAMES.items() if text.casefold() in name.casefold()
    )


def lobby_queue_name(queue_id: int | None) -> str:
    """Label a League lobby, with a custom/other fallback for unmapped ids."""
    if queue_id is None:
        return "Unknown Queue"
    return _LEAGUE_QUEUE_NAMES.get(queue_id, f"Custom/Other Game (Queue {queue_id})")


def tft_queue_name(queue_id: int | None, game_type: str | None = None) -> str:
    """Label TFT queues, falling back to Riot's game type when available."""
    if queue_id in _TFT_QUEUE_NAMES:
        return _TFT_QUEUE_NAMES[queue_id]
    if game_type:
        cleaned = game_type.removeprefix("TFT_").replace("_", " ").title()
        return f"TFT {cleaned}" if not cleaned.startswith("Tft") else cleaned
    return "Teamfight Tactics"


def tft_queue_choices(search: str) -> list[str]:
    """Return up to 25 matching TFT labels for Discord autocomplete."""
    query = search.strip().casefold()
    if not query:
        return sorted(set(_TFT_CORE_QUEUE_NAMES.values()))
    return [name for name in _TFT_QUEUE_CHOICES if query in name.casefold()][:25]


def is_ranked(queue_id: int | None) -> bool:
    """Handle ranked."""
    return queue_id in RANKED_QUEUE_IDS


# Queue ids offered by the /match-history and /winrate game_mode filters. Keep this
# intentionally limited to the supported modes shown to users; bot startup
# still validates the ids against QUEUE_NAMES.
CURRENT_QUEUE_IDS: frozenset[int] = frozenset(
    {
        400,  # Normal (Draft)
        420,  # Ranked Solo/Duo
        440,  # Ranked Flex
        450,  # ARAM
        1700,  # Arena
        1710,  # Arena
    }
)


def current_queue_names() -> tuple[str, ...]:
    """Game mode names for the queue ids in CURRENT_QUEUE_IDS."""
    return tuple(
        sorted({QUEUE_NAMES[queue_id] for queue_id in CURRENT_QUEUE_IDS if queue_id in QUEUE_NAMES})
    )


def validate_current_queue_ids() -> tuple[int, ...]:
    """Return any CURRENT_QUEUE_IDS entries with no matching QUEUE_NAMES entry.

    Meant to be checked once at bot startup, so an edit that leaves a stale or
    mistyped id in the allowlist logs a warning instead of the mode it was
    meant to add just silently never showing up.
    """
    stale = tuple(sorted(queue_id for queue_id in CURRENT_QUEUE_IDS if queue_id not in QUEUE_NAMES))
    if stale:
        LOGGER.warning(
            "CURRENT_QUEUE_IDS has unmapped queue ids: %s",
            stale,
            extra={"category": "STARTUP"},
        )
    else:
        LOGGER.debug(
            "CURRENT_QUEUE_IDS validated: %d queue ids all mapped",
            len(CURRENT_QUEUE_IDS),
            extra={"category": "STARTUP"},
        )
    return stale
