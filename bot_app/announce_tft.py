"""Teamfight Tactics columns for announcement embeds."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any, Sequence

import discord

from .announcement_models import LiveGameAnnouncement, MatchAnnouncement
from .ranks import fetch_tft_rank
from .render import rank_text
from .request_priority import carry_priority
from .riot import get_client
from .store import load_tft_accounts
from .announce_formatting import _tft_stat

# Completed TFT announcements pick a trailing embed column: nothing (Players),
# every player's Ranked TFT standing (Ranks), or the synergies each ended on
# (Traits).
_TFT_MATCH_DISPLAY_PLAYERS = "players"

_TFT_MATCH_DISPLAY_RANKS = "ranks"

_TFT_MATCH_DISPLAY_TRAITS = "traits"


def _tft_known_riot_ids() -> dict[str, str]:
    """Map every registered TFT PUUID to its stored ``Name#Tag``."""
    return {
        account.puuid: account.riot_id
        for account in load_tft_accounts().values()
        if account.puuid
    }


def _tft_server_from_match(match: dict[str, Any]) -> str:
    """Recover the hosting platform from the ``PLATFORM_gameid`` match id.

    TFT Match-V1's ``info`` carries no ``platformId``, so a bare ``"NA1"``
    default routed every non-NA account-v1 name lookup to the wrong region.
    """
    match_id = str(match.get("metadata", {}).get("match_id") or "")
    prefix = match_id.split("_", 1)[0].upper()
    return prefix or "NA1"


def _tft_display_name(
    participant: dict[str, Any],
    server: str,
    known: dict[str, str] | None = None,
) -> str:
    """Resolve a TFT participant's ``Name#Tag``.

    Registered players resolve from ``known`` without a network call; everyone
    else uses whatever Riot ID fields the payload carries (Match-V1 supplies
    none, Spectator-TFT-v5 supplies ``riotId``) before falling back to a
    regionally-correct account-v1 lookup.
    """
    puuid = participant.get("puuid")
    if known and puuid and known.get(puuid):
        return known[puuid]
    riot_id = participant.get("riotId")
    if isinstance(riot_id, str) and "#" in riot_id:
        return riot_id
    game_name = participant.get("riotIdGameName") or participant.get("gameName")
    tag = participant.get("riotIdTagline") or participant.get("tagLine")
    if game_name:
        return f"{game_name}#{tag}" if tag else str(game_name)
    resolved = get_client().tft_riot_id(puuid, server) if puuid else None
    return resolved or "Unknown player"


def _tft_short_name(value: Any) -> str:
    """Turn a TFT API content id into a compact readable label."""
    text = str(value or "Unknown")
    text = text.rsplit("_", 1)[-1]
    return text.replace("TFT", "").replace("Character", "").strip() or "Unknown"


def _trait_style(trait: dict[str, Any]) -> int:
    """Activation tier of a trait across the field names Riot has shipped."""
    for key in ("style", "style_tier", "tier_current", "current_tier"):
        value = trait.get(key)
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                return 0
    return 0


def _active_traits(participant: dict[str, Any]) -> str:
    """Compact list of a TFT participant's active traits."""
    active = [
        trait
        for trait in participant.get("traits", []) or []
        if _trait_style(trait) > 0
    ]
    active.sort(
        key=lambda trait: (
            _trait_style(trait),
            int(trait.get("num_units") or trait.get("tier_total") or 0),
        ),
        reverse=True,
    )
    text = ", ".join(
        f"{_tft_short_name(trait.get('name'))} {trait.get('num_units', '')}".rstrip()
        for trait in active[:4]
    ) or "—"
    return text if len(text) <= 120 else f"{text[:119]}…"


def _add_tft_match_fields(
    embed: discord.Embed,
    announcement: MatchAnnouncement,
    *,
    mode: str = _TFT_MATCH_DISPLAY_PLAYERS,
) -> None:
    """Add Discord-safe placement/stat columns for a completed TFT game.

    The layout is always three columns — Place, a middle column, then Level.
    ``mode`` chooses the middle column, replacing it in place rather than
    appending: ``_TFT_MATCH_DISPLAY_PLAYERS`` shows the player name,
    ``_TFT_MATCH_DISPLAY_RANKS`` shows every player's Ranked TFT standing (an
    on-demand lookup, so that branch only runs when the Display dropdown asks
    for it), and ``_TFT_MATCH_DISPLAY_TRAITS`` shows each player's active
    synergies.
    """
    info = announcement.match.get("info", {})
    server = _tft_server_from_match(announcement.match)
    known = _tft_known_riot_ids()
    participants = sorted(
        info.get("participants", []) or [],
        key=lambda participant: int(participant.get("placement") or 99),
    )
    if not participants:
        return
    tracked = [
        participant.get("puuid") in announcement.highlight_puuids
        for participant in participants
    ]

    def highlight(values: list[str]) -> list[str]:
        """Bold a tracked player's Place, Player, and Level cells.

        The LP delta lives on the announcement line, not in a column. When
        Ranks or Traits replaces the middle column, that cell is left
        unbolded — only the Place/Player/Level triple is highlighted.
        """
        return [
            f"**{value}**" if is_tracked and value else value
            for value, is_tracked in zip(values, tracked)
        ]

    names = [_tft_display_name(participant, server, known) for participant in participants]
    placements = [
        f"#{_tft_stat(participant, 'placement')}"
        if _tft_stat(participant, "placement")
        else "—"
        for participant in participants
    ]
    levels = [str(_tft_stat(participant, "level") or "—") for participant in participants]
    traits = [_active_traits(participant) for participant in participants]
    # The middle column is Player by default; Ranks/Traits replace it in place
    # rather than trailing after Level, matching League match announcements
    # where a rank option swaps out the summoner-name column.
    middle: tuple[str, list[str]] = ("Player", highlight(names))
    if mode == _TFT_MATCH_DISPLAY_RANKS:
        ranks = _tft_live_ranks(
            [participant.get("puuid") for participant in participants], server
        )
        middle = (
            "Rank",
            [
                ranks.get(participant.get("puuid"), "—")
                for participant in participants
            ],
        )
    elif mode == _TFT_MATCH_DISPLAY_TRAITS:
        middle = ("Top Traits", traits)
    columns = [
        ("Place", highlight(placements)),
        middle,
        ("Level", highlight(levels)),
    ]
    for label, values in columns:
        embed.add_field(name=label, value="\n".join(values), inline=True)


def _tft_live_ranks(puuids: Sequence[str], server: str) -> dict[str, str]:
    """Ranked TFT standing text for every lobby member, fetched concurrently.

    ``"Unranked"`` when the account has no Ranked TFT standing and ``"—"`` when
    the lookup failed, so a transient error is visibly distinct from no rank.
    """
    unique = [puuid for puuid in dict.fromkeys(puuids) if puuid]
    if not unique:
        return {}

    def fetch(puuid: str) -> tuple[str, str]:
        snapshot = fetch_tft_rank(puuid, server)
        if snapshot is None:
            return puuid, "—"
        return puuid, rank_text(snapshot) or "Unranked"

    with ThreadPoolExecutor(max_workers=min(8, len(unique))) as pool:
        return dict(pool.map(carry_priority(fetch), unique))


def _add_tft_live_fields(
    embed: discord.Embed, announcement: LiveGameAnnouncement
) -> None:
    """Add player/rank columns for every member of a live TFT lobby."""
    game = announcement.game
    server = game.get("platformId") or game.get("platform_id") or "NA1"
    known = _tft_known_riot_ids()
    participants = game.get("participants", []) or []
    if not participants:
        return
    ranks = _tft_live_ranks(
        [participant.get("puuid") for participant in participants], server
    )
    names, rank_cells, tracked = [], [], []
    for participant in participants:
        name = _tft_display_name(participant, server, known)
        is_tracked = participant.get("puuid") in announcement.highlight_puuids
        names.append(f"**{name}**" if is_tracked else name)
        rank_cells.append(ranks.get(participant.get("puuid"), "—"))
        tracked.append("Tracked" if is_tracked else "—")
    embed.add_field(name="Player", value="\n".join(names), inline=True)
    embed.add_field(name="Rank", value="\n".join(rank_cells), inline=True)
    embed.add_field(name="Status", value="\n".join(tracked), inline=True)
