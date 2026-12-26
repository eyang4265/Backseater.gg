"""Concurrent player lookups, role order, and player markers for team columns."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from . import ddragon
from .live_roles import live_role_model
from .match_cache import get_match_cache
from .positions import POSITION_LABELS, assign_team_positions, role_sort_key
from .queues import (
    ARAM_MAYHEM_QUEUE_ID,
    ARENA_QUEUE_IDS,
    CLASH_QUEUE_IDS,
    FLEX_QUEUE_ID,
    RANKED_5S_QUEUE_ID,
    RANKED_QUEUE_IDS,
)
from .request_priority import carry_priority
from .ranks import RankSnapshot, fetch_ranks
from .riot import RiotAPIError, TTLCache, get_client
from .store import StateFileError, load_partymates
from .render_details import BLUE_TEAM_ID, RED_TEAM_ID

LOGGER = logging.getLogger(__name__)

TEAM_IDS = (BLUE_TEAM_ID, RED_TEAM_ID)

SUMMONERS_RIFT_MAP_ID = 11
# Riot reports roles for finished games in these modes only; URF shares the map without them.
_ROLE_GAME_MODES = frozenset({"CLASSIC", "SWIFTPLAY"})

_LOOKUP_WORKERS = 10

_MASTERY_CACHE = TTLCache(ttl_seconds=6 * 3600, max_entries=4096)


def _partymate_puuids() -> set[str]:
    """Inferred partymates, or none if their file is damaged; they only add markers."""
    try:
        return set(load_partymates())
    except StateFileError as error:
        LOGGER.warning("Rendering without inferred partymates: %s", error)
        return set()


def _game_name_counts(all_riot_ids: Sequence[str]) -> dict[str, int]:
    """Count how many players share each bare game name, computed once per lobby."""
    counts: dict[str, int] = {}
    for other in all_riot_ids:
        game_name = other.split("#", 1)[0]
        counts[game_name] = counts.get(game_name, 0) + 1
    return counts


def _summoner_label(riot_id: str, game_name_counts: dict[str, int]) -> str:
    """Game name alone, unless another player in this game shares it — then Name#Tag."""
    game_name = riot_id.split("#", 1)[0]
    return riot_id if game_name_counts.get(game_name, 0) > 1 else game_name


def _registry_marker(
    puuid: str | None, tracked: set[str], teammates: set[str], partymates: set[str]
) -> str:
    """One identity marker, preferring tracked accounts over other registries."""
    if puuid in tracked or puuid in teammates:
        return " ⭐"
    if puuid in partymates:
        return " 👥"
    return ""


def _hugging_puuids(participants, tracked, teammates, five_stack, lonely) -> set[str]:
    """Replace exactly two visible registry stars with people hugging per game.

    Count unique participating tracked/teammate accounts after solo and
    five-stack overrides. Saved partymates keep their own marker.
    """
    starred = {p.get("puuid") for p in participants
               if p.get("puuid") in tracked | teammates
               and p.get("puuid") not in five_stack | lonely}
    return starred if len(starred) == 2 else set()


def _repeat_encounter_markers(participants, queue_id, start_ms, anchors, excluded=()):
    """Mark players repeated from each anchor's immediately previous observed game.

    A prior ally must currently be an ally; a prior enemy must currently be
    an enemy. A prior opposite relationship adds 🔄. Registered identities
    suppress all encounter markers. Missing timing/evidence skips
    the marker; no API requests or partymate admission are involved.
    """
    if (not isinstance(queue_id, int) or queue_id <= 0 or queue_id in ARENA_QUEUE_IDS
            or not isinstance(start_ms, (int, float)) or start_ms <= 0):
        return {}
    eligible = {p["puuid"]: p["teamId"] for p in participants
                if p.get("puuid") and p.get("teamId") in TEAM_IDS and not p.get("bot")}
    cache = get_match_cache()
    markers = {}
    for anchor in sorted(set(anchors) & eligible.keys()):
        history = cache.prior_encounters(anchor, int(start_ms))
        for puuid, team in eligible.items():
            if puuid in anchors or puuid in excluded:
                continue
            ally = team == eligible[anchor]
            if ally in history.get(puuid, set()):
                markers.setdefault(puuid, set()).add("👤" if ally else "😈")
            if (not ally) in history.get(puuid, set()):
                markers.setdefault(puuid, set()).add("🔄")
    return {puuid: " " + " ".join(m for m in ("👤", "😈", "🔄") if m in values)
            for puuid, values in markers.items()}


def _has_returning_flex_team(puuids, start_ms, known, tracked) -> bool:
    """Whether three or more teammates are 👤 from one or two tracked players' previous games.

    Uses the same evidence as 👤 and, like it, counts only unregistered players
    and accepts a previous game with either tracked player. With two tracked
    players, all three teammates must qualify.
    """
    anchors = puuids & tracked
    if len(anchors) not in (1, 2) or not isinstance(start_ms, (int, float)) or start_ms <= 0:
        return False
    cache = get_match_cache()
    histories = [cache.prior_encounters(anchor, int(start_ms)) for anchor in anchors]
    return sum(any(True in history.get(puuid, ()) for history in histories)
               for puuid in puuids - known - anchors) >= 3


def _five_stack_puuids(participants, queue_id, start_ms, known=(), tracked=()) -> set[str]:
    """Mark a full known team or a five-player roster inferred from shared games.

    Five tracked/teammate/partymate identities on one team qualify immediately.
    Ranked Flex also qualifies with four known identities and one unknown.
    Live games pass ``tracked`` so a Flex team with exactly one tracked player
    also qualifies when three or four teammates are 👤 from that player's
    previous game, as does one with exactly two tracked players when the other
    three are 👤 from either one's. This guess is never saved.
    Otherwise require two prior completed games (three observed live lobbies
    for Mayhem) and half of every member's last ten games in seven days. Skip
    bots, unknown teams/queues, Arena, Ranked 5s, and Clash. Reads only cached
    evidence, so completed views cannot admit partymates or record live games.
    """
    if not isinstance(queue_id, int) or queue_id <= 0 or queue_id in ARENA_QUEUE_IDS:
        return set()
    if queue_id == RANKED_5S_QUEUE_ID or queue_id in CLASH_QUEUE_IDS:
        return set()
    known = set(known)
    tracked = set(tracked)
    detected = set()
    for team in TEAM_IDS:
        roster = [p for p in participants if p.get("teamId") == team]
        if len(roster) != 5 or any(not p.get("puuid") or p.get("bot") for p in roster):
            continue
        puuids = {p["puuid"] for p in roster}
        if len(puuids) != 5:
            continue
        if puuids <= known or (queue_id == FLEX_QUEUE_ID and (
                len(puuids & known) == 4
                or _has_returning_flex_team(puuids, start_ms, known, tracked))):
            detected.update(puuids)
            continue
        if not isinstance(start_ms, (int, float)) or start_ms <= 0:
            continue
        cache = get_match_cache()
        mayhem = queue_id == ARAM_MAYHEM_QUEUE_ID
        lookup = cache.recent_live_team_games if mayhem else cache.recent_team_matches
        histories = [lookup(puuid, queue_id, int(start_ms)) for puuid in sorted(puuids)]
        shared = set.intersection(*(set(history) for history in histories))
        shared = {mid for mid in shared
                  if len({history[mid] for history in histories}) == 1
                  and histories[0][mid] in TEAM_IDS}
        if len(shared) >= (3 if mayhem else 2) and all(
                len(shared) * 2 >= len(history) for history in histories):
            detected.update(puuids)
    return detected


def _lonely_puuids(participants, queue_id, tracked, teammates, partymates) -> set[str]:
    """Tracked players with no known same-team companion, not confirmed solos.

    Skip unknown queues/teams, bots, and Arena's different team model. Opposing
    registered players do not count as companions.
    """
    if not isinstance(queue_id, int) or queue_id <= 0 or queue_id in ARENA_QUEUE_IDS:
        return set()
    known = tracked | teammates | partymates
    eligible = [p for p in participants if p.get("teamId") in (100, 200) and not p.get("bot")]
    return {
        p["puuid"] for p in eligible if p.get("puuid") in tracked
        and not any(other.get("puuid") in known and other.get("puuid") != p["puuid"]
                    and other["teamId"] == p["teamId"] for other in eligible)
    }


def _positions_by_index(
    participants: Sequence[dict[str, Any]],
    champion_ids: Sequence[str],
    *,
    use_reported_positions: bool,
    role_counts: Mapping[int, Mapping[str, float]] | None = None,
) -> list[str]:
    """Assign a role to every participant, resolving each team as a unit."""
    tags = ddragon.champion_tags_by_internal_id()
    positions: list[str] = ["Top"] * len(participants)

    for team_id in TEAM_IDS:
        indices = [
            index
            for index, participant in enumerate(participants)
            if participant.get("teamId", BLUE_TEAM_ID) == team_id
        ]
        if not indices:
            continue
        known = (
            [
                POSITION_LABELS.get(
                    str(
                        participants[index].get("teamPosition")
                        or participants[index].get("individualPosition")
                        or ""
                    )
                )
                for index in indices
            ]
            if use_reported_positions
            else None
        )
        assigned = assign_team_positions(
            [participants[index] for index in indices],
            [champion_ids[index] for index in indices],
            tags,
            known,
            role_counts=role_counts,
        )
        for index, role in zip(indices, assigned):
            positions[index] = role

    return positions


def completed_match_roles(participants: Sequence[dict[str, Any]]) -> dict[str, str]:
    """Each player's role by PUUID, as the completed-match team columns order them.

    Empty when Riot reports no roles at all, as in ARAM, Mayhem, and Arena, so
    callers can keep their own order rather than sort by guessed roles.
    """
    if not any(p.get("teamPosition") in POSITION_LABELS for p in participants):
        return {}
    positions = _positions_by_index(
        participants,
        [p.get("championName", "Unknown champion") for p in participants],
        use_reported_positions=True,
    )
    return {p["puuid"]: role for p, role in zip(participants, positions) if p.get("puuid")}


def predict_ranked_lobby_positions(game: dict[str, Any]) -> tuple[str, ...]:
    """Assign one role per teammate in a complete Ranked Solo/Duo or Flex lobby."""
    participants = game.get("participants") or []
    if game.get("gameQueueConfigId") not in RANKED_QUEUE_IDS or len(participants) != 10:
        return ()
    if any(sum(p.get("teamId") == team_id for p in participants) != 5 for team_id in TEAM_IDS):
        return ()
    return _estimate_lobby_positions(participants, role_counts=live_role_model.counts())


def _estimate_lobby_positions(
    participants: Sequence[dict[str, Any]],
    *,
    role_counts: Mapping[int, Mapping[str, float]] | None = None,
) -> tuple[str, ...]:
    """Estimate every live player's role from Smite, champion tags, and any learned counts."""
    catalog = ddragon.catalog()
    champions = [
        catalog.by_key(p.get("championId")) if catalog else None for p in participants
    ]
    names = [champion.internal_id if champion else "" for champion in champions]
    return tuple(_positions_by_index(
        participants,
        names,
        use_reported_positions=False,
        role_counts=role_counts,
    ))


def lobby_positions(
    game: dict[str, Any], predicted_positions: Sequence[str] = ()
) -> Sequence[str]:
    """Roles that order a live lobby: the saved ranked prediction, or an estimate without one."""
    participants = game.get("participants") or []
    if len(predicted_positions) == len(participants):
        return predicted_positions
    return _estimate_lobby_positions(participants)


def live_player_order(
    game: dict[str, Any], predicted_positions: Sequence[str] = ()
) -> dict[str, tuple[int, int]]:
    """Sort keys by PUUID matching the live team columns: blue then red, Top to Support.

    Empty for modes without roles (ARAM, Mayhem, Arena, URF), so callers can
    keep their own order rather than sort by guessed roles.
    """
    if not predicted_positions and (
        game.get("mapId") != SUMMONERS_RIFT_MAP_ID or game.get("gameMode") not in _ROLE_GAME_MODES
    ):
        return {}
    participants = game.get("participants") or []
    return {
        p["puuid"]: (p.get("teamId") or BLUE_TEAM_ID, role_sort_key(role))
        for p, role in zip(participants, lobby_positions(game, predicted_positions))
        if p.get("puuid")
    }


def _resolve_concurrently(
    items: Sequence[Any], resolve: Callable[[Any], Any]
) -> list[Any]:
    """Run a blocking per-player lookup across all players at once.

    These are independent, network-bound, and rate-limited centrally, so
    fanning them out turns ten serial round trips into roughly one.
    """
    if not items:
        return []
    LOGGER.debug("Resolving %d player lookups concurrently", len(items))
    with ThreadPoolExecutor(max_workers=min(_LOOKUP_WORKERS, len(items))) as pool:
        return list(pool.map(carry_priority(resolve), items))


@dataclass(frozen=True)
class _PlayerLookup:
    riot_id: str | None
    rank: RankSnapshot | None

    rank_unavailable: bool


def _lookup_player(
    puuid: str | None, server: str | None, queue_id: int
) -> _PlayerLookup:
    """Handle player."""
    if not puuid or not server:
        return _PlayerLookup(None, None, True)
    client = get_client()
    riot_id = client.riot_id(puuid, server)
    ranks = fetch_ranks(puuid, server)
    if ranks is None:
        return _PlayerLookup(riot_id, None, True)
    return _PlayerLookup(riot_id, ranks.get(queue_id, RankSnapshot()), False)


def _lookup_mastery(
    puuid: str | None, server: str | None, champion_id: int | None
) -> int | None:
    """Points the player has on the champion they're currently playing, if known."""
    if not puuid or not server or champion_id is None:
        return None
    cache_key = (puuid, server, champion_id)

    def fetch() -> int | None:
        LOGGER.debug(
            "Fetching mastery for puuid=%s server=%s champion_id=%s",
            puuid, server, champion_id,
        )
        try:
            mastery = get_client().champion_mastery(puuid, server, champion_id)
        except RiotAPIError:
            return None
        return mastery.get("championPoints", 0) if mastery else 0

    return _MASTERY_CACHE.get_or_set(cache_key, fetch)
