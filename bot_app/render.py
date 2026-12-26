"""Embed construction and the shared team-column layout.

One column builder serves live lobbies and ranked-match announcements.

The lookups a column needs (riot id, ranked standing) are per-player HTTP
calls. The match builders used to make them one after another — twenty
sequential round trips per announcement. Here all ten players are resolved
concurrently, and both ranked queues come from a single cached request.
"""

from __future__ import annotations

import logging
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

import discord

from . import ddragon, emoji as emoji_lookup
from .arena_teams import arena_team_label
from .positions import ROLE_ORDER, role_sort_key
from .queues import ARENA_QUEUE_IDS, ARENA_TEAM_SIZES
from .ranks import average_value, rank_queue_for_match, rank_queue_label
from .riot import get_client
from .store import teammate_puuids, tracked_puuids
from .render_text import (
    _fit_player_label,
    average_rank_text,
    fit_summary_labels,
    format_duration,
    kda_text,
    make_embed,
    outcome_color,
    rank_text,
    relative_time,
    winrate_text,
)
from .render_details import (
    BLUE_TEAM_ID,
    RED_TEAM_ID,
    RatingColumns,
    _final_items_text,
    add_inventory_columns,
    add_rating_columns,
    build_inventory_columns,
    build_rating_columns,
)
from .render_lookups import (
    _PlayerLookup,
    _five_stack_puuids,
    _game_name_counts,
    _hugging_puuids,
    _lonely_puuids,
    _lookup_mastery,
    _lookup_player,
    _partymate_puuids,
    _positions_by_index,
    _registry_marker,
    _repeat_encounter_markers,
    _resolve_concurrently,
    _summoner_label,
    completed_match_roles,
    live_player_order,
    lobby_positions,
    predict_ranked_lobby_positions,
)

LOGGER = logging.getLogger(__name__)

@dataclass(frozen=True)
class TeamColumns:
    blue_names: list[str] = field(default_factory=list)
    blue_ranks: list[str] = field(default_factory=list)
    red_names: list[str] = field(default_factory=list)
    red_ranks: list[str] = field(default_factory=list)
    blue_average: str = "Unranked"
    red_average: str = "Unranked"
    arena_teams: list[tuple[str, list[str], list[str], str]] = field(default_factory=list)

    rank_header: str = "Rank:"
    debug_lines: list[str] = field(default_factory=list)


@dataclass
class _Row:
    team_id: int
    position: str
    name: str
    rank: str
    value: int | None
    debug: str = ""
    placement: int | None = None


def _ltr_player_row(row: str, label: str) -> str:
    """Keep an RTL player name between the icon and any Latin suffix.

    A left-to-right isolate around the full row is not sufficient: the bidi
    algorithm can still attach neutral spaces and parenthesized K/D/A to the
    RTL run, displaying the stats before the name.  Isolating the name as its
    own RTL run gives Discord explicit boundaries for all three pieces.
    """
    if any(unicodedata.bidirectional(char) in {"R", "AL"} for char in label):
        isolated_label = f"\u2067{label}\u2069"
        return f"\u2066{row.replace(label, isolated_label, 1)}\u2069"
    return row


def add_team_columns(
    embed: discord.Embed, columns: TeamColumns, *, include_rank_rows: bool = True
) -> None:
    """Add blue/red player and rank columns as two aligned inline rows.

    Discord packs inline fields three to a row. Ordering blue players, red
    players, spacer, then blue ranks, red ranks, spacer gives the live-game
    embed the requested two-column team layout while preventing field flow. A
    A full-width rule separates the player and rank rows. The zero-width line
    after each blue value gives stacked mobile fields breathing room before
    the corresponding red field.

    Arena adds one inline field per team, headed ``Team N`` in live lobbies and
    by circle and placement (``🔵 1st``) in completed matches. The average rank is
    always the value's first line, so long headings cannot wrap and push player
    rows out of line.

    ``include_rank_rows`` is set to false when the name column already shows
    each player's rank, so the bottom rank block isn't shown twice.
    """
    spacer = "​"
    if columns.arena_teams:
        for label, names, _ranks, average in columns.arena_teams:
            players = "\n".join(names) or "—"
            embed.add_field(name=label, value=f"{average}\n{players}", inline=True)
        if not include_rank_rows:
            return
        embed.add_field(name=spacer, value="━━━━━━━━━━━━━━━━━━━━━━━━", inline=False)
        for label, _names, ranks, _average in columns.arena_teams:
            embed.add_field(
                name=f"{label} Rank",
                value=("\n".join(ranks) or "—"),
                inline=True,
            )
        return
    embed.add_field(
        name=f"Blue | {columns.blue_average}",
        value=("\n".join(columns.blue_names) or "—") + f"\n{spacer}",
        inline=True,
    )
    embed.add_field(
        name=f"Red | {columns.red_average}",
        value="\n".join(columns.red_names) or "—",
        inline=True,
    )
    embed.add_field(name=spacer, value=spacer, inline=True)
    if not include_rank_rows:
        return
    embed.add_field(name=spacer, value="━━━━━━━━━━━━━━━━━━━━━━━━", inline=False)
    embed.add_field(
        name=f"Blue {columns.rank_header.rstrip(':')}",
        value=("\n".join(columns.blue_ranks) or "—") + f"\n{spacer}",
        inline=True,
    )
    embed.add_field(
        name=f"Red {columns.rank_header.rstrip(':')}",
        value="\n".join(columns.red_ranks) or "—",
        inline=True,
    )
    embed.add_field(name=spacer, value=spacer, inline=True)


def _columns_from_rows(
    rows: Sequence[_Row],
    *,
    rank_header: str = "Rank:",
    arena: bool = False,
    arena_team_size: int | None = None,
    colored_arena_headings: bool = False,
) -> TeamColumns:
    """Build standard sides or Arena subteams from normalized player rows.

    Arena rows normally carry ``playerSubteamId`` as their team id. Spectator
    payloads can omit it and collapse the lobby into one or two shared ids; in
    that case, recover the subteams from Riot's team-contiguous player order.
    Completed-match callers can request placement-ordered color-plus-ordinal
    headings; live-game callers retain stable, uncolored ``Team N`` headings.
    Both show each average rank above the players.
    """

    def team(team_id: int) -> tuple[list[str], list[str], float | None]:
        """Build the team rows for one side."""
        entries = sorted(
            (row for row in rows if row.team_id == team_id),
            key=lambda row: role_sort_key(row.position),
        )
        values = [row.value for row in entries if row.value is not None]
        return (
            [row.name for row in entries],
            [row.rank for row in entries],
            average_value(values),
        )

    if arena:
        team_groups: list[list[_Row]] = []
        distinct_team_ids = {row.team_id for row in rows}
        expected_teams = (
            (len(rows) + arena_team_size - 1) // arena_team_size
            if arena_team_size
            else len(distinct_team_ids)
        )
        # Spectator data for some Arena lobbies reports one or two shared
        # teamIds. Riot's participant order is team-contiguous in that payload,
        # so recover the Arena subteams from that order.
        if (
            arena_team_size
            and len(rows) >= arena_team_size
            and len(distinct_team_ids) < expected_teams
        ):
            team_groups = [
                list(rows[index : index + arena_team_size])
                for index in range(0, len(rows), arena_team_size)
            ]
        else:
            # Match-V5's participant order is not result order. Completed rows
            # carry placement, so show 1st, 2nd, etc.; live rows fall back to
            # stable playerSubteamId order because placement is unavailable.
            groups = {
                team_id: [row for row in rows if row.team_id == team_id]
                for team_id in distinct_team_ids
            }
            team_groups.extend(
                group
                for _team_id, group in sorted(
                    groups.items(),
                    key=lambda item: (
                        next(
                            (row.placement for row in item[1] if row.placement),
                            10_000,
                        ),
                        item[0],
                    ),
                )
            )

        arena_teams = []
        for number, group in enumerate(team_groups, start=1):
            names = [row.name for row in group]
            ranks = [row.rank for row in group]
            average = average_value([row.value for row in group if row.value is not None])
            label = (
                arena_team_label(
                    number,
                    next((row.placement for row in group if row.placement), None),
                )
                if colored_arena_headings
                else f"Team {number}"
            )
            arena_teams.append(
                (label, names, ranks, average_rank_text(average, dotted=True))
            )
        return TeamColumns(arena_teams=arena_teams, rank_header=rank_header,
                           debug_lines=[row.debug for row in rows if row.debug])

    blue_names, blue_ranks, blue_average = team(BLUE_TEAM_ID)
    red_names, red_ranks, red_average = team(RED_TEAM_ID)
    return TeamColumns(
        blue_names=blue_names,
        blue_ranks=blue_ranks,
        red_names=red_names,
        red_ranks=red_ranks,
        blue_average=average_rank_text(blue_average),
        red_average=average_rank_text(red_average),
        rank_header=rank_header,
        debug_lines=[row.debug for row in rows if row.debug],
    )


def build_match_columns(
    participants: Sequence[dict[str, Any]],
    *,
    server: str | None,
    queue_id: int | None = None,
    highlight_puuids: Iterable[str] = (),
    game_start_ms: int | None = None,
    show_rank_names: bool = False,
    show_mastery: bool = False,
) -> TeamColumns:
    """Columns for a finished match, ordered Top/Jungle/Mid/Bottom/Support.

    Names are bolded for any player in the tracked-account registry — not just the ones
    this announcement is about — so a tracked player who happened to be in the
    lobby still stands out. ``queue_id`` selects which ranked queue's standing
    is shown: a Flex match shows Flex rank. Saved inferred partymates are also
    bolded and marked with 👥. Tracked accounts use ⭐ and linked teammates
    use ⭐; tracked players without known same-team companions use 😢 instead.
    These inferred lonely markers remain in rank and mastery display modes.
    Unregistered repeat allies append 👤 and repeat enemies append 😈 relative to highlighted
    or tracked players; changed ally/enemy relationships append 🔄. Only
    the immediately previous observed game before ``game_start_ms`` counts;
    Full known teams, Flex teams with four known players, or inferred five-player
    rosters use 🤡 over ⭐ in every mode.
    Exactly two remaining starred players in the game use 🫂 instead of ⭐.
    🤡/🫂/⭐/👥 override all three cues.

    Arena matches use Riot's ``playerSubteamId`` rather than the broad
    blue/red ``teamId`` so each Arena party gets its own color-coded column.

    ``show_rank_names`` swaps the name column's label for each player's rank
    text, for a compact toggle between "who's playing" and "what rank are
    they" views. Player rows append parenthesized K/D/A without a separator
    to reduce wrapping in Discord's narrow team columns. Outside Arena, a name
    too long for its row is shortened with ``…``; markers and K/D/A never are.
    Arena rows put K/D/A without parentheses, then any markers, on a second line
    for every player, so rows line up across teams whatever the name length.
    ``show_mastery`` replaces the label with end-of-game champion mastery
    points, using the shared live-game cache before making any new lookup.
    """
    if not participants:
        return TeamColumns()

    LOGGER.debug(
        "Building match columns for %d participants (queue_id=%s, show_mastery=%s)",
        len(participants), queue_id, show_mastery,
    )
    rank_queue = rank_queue_for_match(queue_id)
    arena = queue_id in ARENA_QUEUE_IDS
    tracked = set(tracked_puuids())
    teammates = set(teammate_puuids())
    highlighted = set(highlight_puuids) | tracked
    # A /teammate puuid is bolded like a tracked player, but only when this
    # lobby also holds a real tracked account — teammates never surface a
    # match on their own, so an all-teammate lobby stays unhighlighted.
    if highlighted & {participant.get("puuid") for participant in participants}:
        highlighted |= teammates
    partymates = _partymate_puuids()
    highlighted |= partymates
    five_stack = _five_stack_puuids(participants, queue_id, game_start_ms, tracked | teammates | partymates)
    lonely = _lonely_puuids(participants, queue_id, tracked, teammates, partymates)
    hugging = _hugging_puuids(participants, tracked, teammates, five_stack, lonely)
    encounters = _repeat_encounter_markers(
        participants, queue_id, game_start_ms, set(highlight_puuids) | tracked,
        tracked | teammates | partymates | five_stack,
    )
    catalog = ddragon.catalog()

    champion_ids = [p.get("championName", "Unknown champion") for p in participants]
    positions = _positions_by_index(
        participants, champion_ids, use_reported_positions=True
    )

    lookups = _resolve_concurrently(
        [(p.get("puuid"), server) for p in participants],
        lambda pair: _lookup_player(pair[0], pair[1], rank_queue),
    )
    all_riot_ids = [lookup.riot_id or "-" for lookup in lookups]
    game_name_counts = _game_name_counts(all_riot_ids)
    masteries = (
        _resolve_concurrently(
            [(p.get("puuid"), server, p.get("championId")) for p in participants],
            lambda item: _lookup_mastery(item[0], item[1], item[2]),
        )
        if show_mastery
        else [None] * len(participants)
    )

    rows: list[_Row] = []
    for index, participant in enumerate(participants):
        champion = catalog.by_key(participant.get("championId")) if catalog else None
        icon = emoji_lookup.champion_emoji(champion, name=champion_ids[index])
        lookup = lookups[index]

        rank_label = rank_text(lookup.rank, with_winrate=True) or "Unranked"

        if show_mastery:
            points = masteries[index]
            label = f"{points:,} pts" if points is not None else "-"
        elif show_rank_names:
            label = rank_label
        else:
            label = _summoner_label(lookup.riot_id or "-", game_name_counts)

        bold = participant.get("puuid") in highlighted
        markers = (" 🤡" if participant.get("puuid") in five_stack else
                   " 😢" if participant.get("puuid") in lonely else
                   " 🫂" if participant.get("puuid") in hugging else
                   _registry_marker(participant.get("puuid"), tracked, teammates, partymates))
        markers += encounters.get(participant.get("puuid"), "")
        # Omitting the old separator saves width in Discord's narrow
        # side-by-side team fields while retaining parenthesized K/D/A.
        kda = "" if show_rank_names else f"({kda_text(participant)})"
        if not (arena or show_rank_names or show_mastery):
            label = _fit_player_label(
                label, kda, emoji_count=bool(icon) + len(markers.split()), bold=bold
            )
        name = emoji_lookup.prefixed(icon, label)
        if arena and kda:
            lines = [_ltr_player_row(name, label), f"{kda_text(participant)}{markers}"]
        else:
            lines = [_ltr_player_row(f"{name}{markers}{f' {kda}' if kda else ''}", label)]
        entry = "\n".join(f"**{line}**" if bold else line for line in lines)

        rows.append(
            _Row(
                team_id=(
                    (participant.get("playerSubteamId") if arena else None)
                    or participant.get("teamId")
                    or BLUE_TEAM_ID
                ),
                position=positions[index],
                name=entry,
                rank=rank_label,
                value=lookup.rank.value if lookup.rank else None,
                placement=(
                    int(participant.get("placement") or 0) or None
                    if arena
                    else None
                ),
            )
        )

    return _columns_from_rows(
        rows,
        arena=arena,
        arena_team_size=ARENA_TEAM_SIZES.get(queue_id),
        colored_arena_headings=True,
    )


def build_lobby_columns(
    game: dict[str, Any],
    server: str,
    *,
    queue_id: int | None = None,
    highlight_puuids: Iterable[str] = (),
    show_rank_names: bool = False,
    show_mastery: bool = False,
    predicted_positions: Sequence[str] = (),
) -> TeamColumns:
    """Columns for a live game from the Spectator API.

    Keep the original ranked role prediction when switching display modes.

    Linked teammates and tracked accounts are bolded in every queue. Saved
    inferred partymates are bolded with 👥. Tracked accounts use ⭐ and linked
    teammates use ⭐; tracked players without known same-team companions use
    the inferred lonely marker 😢 instead in name, rank, and mastery modes.
    Unregistered repeat allies append 👤 and repeat enemies append 😈 relative to highlighted
    or tracked players; changed ally/enemy relationships append 🔄. Only the
    immediately previous observed game before the lobby began counts;
    Full known teams, Flex teams with four known players, Flex teams with one
    tracked player and three or four 👤 teammates or two tracked players and
    three 👤 teammates, or inferred five-player rosters use 🤡 over ⭐ in every mode.
    Exactly two remaining starred players in the game use 🫂 instead of ⭐.
    🤡/🫂/⭐/👥 override all three cues.
    Arena lobbies use ``playerSubteamId`` when Spectator supplies it and fall
    back to the shared Arena team-size recovery when it does not. Live headings
    remain plain ``Team N`` labels with the team's average rank on the line below;
    color markers are reserved for completed matches.

    The lobby's own queue picks which ranked standing is shown — a Flex game
    shows Flex rank — and the column header names that queue, so a Flex rank
    isn't misread as the player's Solo/Duo one.

    A player's rank reads ``"-"`` when the request failed outright and
    ``"Unranked"`` when it succeeded but they have no entry, so a Riot outage
    doesn't look like a lobby full of unranked players. Ranked players also
    get their win rate.

    ``show_rank_names`` swaps the name column's label for each player's rank
    text instead of their summoner name, for a compact toggle
    between "who's playing" and "what rank are they" views. ``show_mastery``
    takes priority over both, replacing whichever label would otherwise show
    with the player's mastery points on their live-game champion.
    """
    participants = game.get("participants", []) or []
    if not participants:
        return TeamColumns()

    LOGGER.debug(
        "Building lobby columns for %d participants (queue=%s, show_mastery=%s)",
        len(participants), game.get("gameQueueConfigId"), show_mastery,
    )
    lobby_queue_id = game.get("gameQueueConfigId")
    rank_queue = queue_id or rank_queue_for_match(lobby_queue_id)
    arena = lobby_queue_id in ARENA_QUEUE_IDS

    catalog = ddragon.catalog()
    champions = [
        catalog.by_key(p.get("championId")) if catalog else None for p in participants
    ]
    champion_ids = [
        champion.internal_id if champion else f"Champion {p.get('championId')}"
        for champion, p in zip(champions, participants)
    ]
    positions = lobby_positions(game, predicted_positions)

    lookups = _resolve_concurrently(
        [p.get("puuid") for p in participants],
        lambda puuid: _lookup_player(puuid, server, rank_queue),
    )
    all_riot_ids = [lookup.riot_id or "-" for lookup in lookups]
    game_name_counts = _game_name_counts(all_riot_ids)
    masteries = (
        _resolve_concurrently(
            [(p.get("puuid"), p.get("championId")) for p in participants],
            lambda pair: _lookup_mastery(pair[0], server, pair[1]),
        )
        if show_mastery
        else [None] * len(participants)
    )

    partymates = _partymate_puuids()
    tracked = set(tracked_puuids())
    teammates = set(teammate_puuids())
    highlighted = tracked | teammates | partymates
    five_stack = _five_stack_puuids(participants, lobby_queue_id, game.get("gameStartTime"),
                                    tracked | teammates | partymates, tracked)
    lonely = _lonely_puuids(participants, lobby_queue_id, tracked, teammates, partymates)
    hugging = _hugging_puuids(participants, tracked, teammates, five_stack, lonely)
    encounters = _repeat_encounter_markers(
        participants, lobby_queue_id, game.get("gameStartTime"),
        set(highlight_puuids) | tracked, tracked | teammates | partymates | five_stack,
    )
    tags = ddragon.champion_tags_by_internal_id()
    rows: list[_Row] = []

    for index, participant in enumerate(participants):
        champion = champions[index]
        champion_name = champion.name if champion else champion_ids[index]
        icon = emoji_lookup.champion_emoji(champion, name=champion_name)
        lookup = lookups[index]

        if lookup.rank_unavailable:
            rank_label = "-"
        else:
            rank_label = rank_text(lookup.rank, with_winrate=True) or "Unranked"

        if show_mastery:
            points = masteries[index]
            label = f"{points:,} pts" if points is not None else "-"
        elif show_rank_names:
            label = rank_label
        else:
            label = _summoner_label(lookup.riot_id or "-", game_name_counts)
        player_label = label
        label = emoji_lookup.prefixed(icon, player_label)
        label += (" 🤡" if participant.get("puuid") in five_stack else
                  " 😢" if participant.get("puuid") in lonely else
                  " 🫂" if participant.get("puuid") in hugging else
                  _registry_marker(participant.get("puuid"), tracked, teammates, partymates))
        label += encounters.get(participant.get("puuid"), "")
        label = _ltr_player_row(label, player_label)
        if participant.get("puuid") in highlighted:
            label = f"**{label}**"

        rows.append(
            _Row(
                team_id=(
                    (participant.get("playerSubteamId") if arena else None)
                    or participant.get("teamId")
                    or BLUE_TEAM_ID
                ),
                position=positions[index],
                name=label,
                rank=rank_label,
                value=lookup.rank.value if lookup.rank else None,
                debug=(
                    f"{champion_name}: spells="
                    f"{(participant.get('spell1Id'), participant.get('spell2Id'))} "
                    f"tags={tags.get(champion_ids[index])} -> {positions[index]}"
                ),
            )
        )

    return _columns_from_rows(
        rows,
        rank_header=rank_queue_label(rank_queue),
        arena=arena,
        arena_team_size=ARENA_TEAM_SIZES.get(lobby_queue_id),
    )


def profile_author_icon(puuid: str, server: str) -> str | None:
    """Data Dragon URL for a player's current profile icon."""
    return ddragon.profile_icon_url(get_client().profile_icon_id(puuid, server))


# Moved definitions stay importable from here.
__all__ = [
    "ROLE_ORDER",
    "RatingColumns",
    "TeamColumns",
    "_PlayerLookup",
    "_final_items_text",
    "add_inventory_columns",
    "add_rating_columns",
    "add_team_columns",
    "average_rank_text",
    "build_inventory_columns",
    "build_lobby_columns",
    "build_match_columns",
    "build_rating_columns",
    "completed_match_roles",
    "fit_summary_labels",
    "format_duration",
    "kda_text",
    "live_player_order",
    "make_embed",
    "outcome_color",
    "predict_ranked_lobby_positions",
    "profile_author_icon",
    "rank_text",
    "relative_time",
    "winrate_text",
]
