"""Exact known-roster records from cached completed League games."""

from collections import Counter
from dataclasses import dataclass, field

from .history import player_result
from .queues import ARENA_QUEUE_IDS, QUEUE_NAMES
from .winrate import played


@dataclass
class PartyRecord:
    """One exact roster in one queue; larger rosters never count as subsets."""

    roster: tuple[str, ...]
    queue_id: int
    games: int = 0
    wins: int = 0
    roles: dict[str, Counter] = field(default_factory=dict)
    lineups: Counter = field(default_factory=Counter)


def aggregate_parties(matches, puuid, known_puuids, size=None, remake_lp=None, queues=None,
                      champion=None, role="All Roles"):
    """Group three-to-five known teammates; shared teams do not prove a premade.

    ``remake_lp`` holds the player's recorded LP by match ID, which decides remakes.
    ``queues`` limits games to exact queue IDs, and ``champion`` and ``role`` to what
    ``puuid`` played.
    """
    groups = {}
    seen = set()
    known = set(known_puuids) | {puuid}
    for match in matches:
        match_id = match.get("metadata", {}).get("matchId")
        if not match_id or match_id in seen:
            continue
        seen.add(match_id)
        info = match.get("info", {})
        queue = info.get("queueId")
        if queue not in QUEUE_NAMES or queue in ARENA_QUEUE_IDS:
            continue
        if queues is not None and queue not in queues:
            continue
        participants = info.get("participants", [])
        if info.get("resultUnavailable"):
            continue
        player = next((p for p in participants if p.get("puuid") == puuid), None)
        if player is None or player.get("teamId") not in (100, 200):
            continue
        if not played(player, champion, role):
            continue
        result = player_result(info, player, (remake_lp or {}).get(match_id))
        if result is None:
            continue
        team = [p for p in participants if p.get("teamId") == player["teamId"]]
        if len(team) != 5 or any(p.get("bot") or not p.get("puuid") for p in team):
            continue
        roster = tuple(sorted(p["puuid"] for p in team if p["puuid"] in known))
        if not 3 <= len(roster) <= 5 or (size and len(roster) != size):
            continue
        if any(not isinstance(p.get("win"), bool) for p in team):
            continue
        row = groups.setdefault((roster, queue), PartyRecord(roster, queue))
        row.games += 1
        row.wins += int(result)
        lineup = []
        for member in team:
            if member["puuid"] not in roster:
                continue
            position = member.get("teamPosition") or "Unknown"
            row.roles.setdefault(member["puuid"], Counter())[position] += 1
            pick = member.get("championName") or "Unknown"
            lineup.append((member["puuid"], "Wukong" if pick == "MonkeyKing" else pick))
        row.lineups[tuple(sorted(lineup))] += 1
    return sorted(groups.values(), key=lambda r: (-r.games, -r.wins / r.games, r.roster, r.queue_id))
