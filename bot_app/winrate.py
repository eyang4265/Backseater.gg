"""Personal filtered win rates from available completed matches."""
import time as clock
from datetime import datetime
from zoneinfo import ZoneInfo
from .ddragon import normalize
from .history import player_result
from .item_rules import is_boot_item, is_completed_item
from .queues import ARENA_QUEUE_IDS
from .champstats import positions_for_role, queue_ids_for_scope


# Ranked-year opening dates, each at noon server time. Add the next one at each
# annual ranked reset; /winrate switches over by itself when it passes.
_RANKED_YEAR_OPENINGS = ((2026, 1, 8), (2027, 1, 6))
_SERVER_TIMEZONES = {
    "NA1": "America/Los_Angeles", "EUW1": "Europe/London",
    "EUN1": "Europe/Warsaw", "KR": "Asia/Seoul", "JP1": "Asia/Tokyo",
    "BR1": "America/Sao_Paulo", "LA1": "America/Mexico_City",
    "LA2": "America/Santiago", "OC1": "Australia/Sydney",
    "RU": "Europe/Moscow", "TR1": "Europe/Istanbul", "ME1": "Asia/Riyadh",
    "PH2": "Asia/Manila", "SG2": "Asia/Singapore", "TH2": "Asia/Bangkok",
    "TW2": "Asia/Taipei", "VN2": "Asia/Ho_Chi_Minh", "PBE1": "America/Los_Angeles",
}


def ranked_season(queue, server, *, now=None):
    """Return the current ranked year and its opening in epoch seconds, or None.

    The year is the latest one already open on ``server`` at ``now`` (epoch
    seconds, defaulting to the current time). Unranked scopes have no season.
    """
    if queue not in ("Ranked", "Ranked Solo/Duo", "Ranked Flex"):
        return None
    now = clock.time() if now is None else now
    zone = ZoneInfo(_SERVER_TIMEZONES[server.upper()])
    openings = [(year, int(datetime(year, month, day, 12, tzinfo=zone).timestamp()))
                for year, month, day in _RANKED_YEAR_OPENINGS]
    return next((season for season in reversed(openings) if season[1] <= now), openings[0])


def season_year(server, moment):
    """The ranked year a game on ``server`` starting at ``moment`` (epoch seconds) belongs to."""
    server = server.upper()
    return ranked_season("Ranked", server if server in _SERVER_TIMEZONES else "NA1", now=moment)[0]


def opened_ranked_years(*, now=None):
    """The ranked years that have opened on at least one server."""
    now = clock.time() if now is None else now
    return [year for year, month, day in _RANKED_YEAR_OPENINGS
            if any(datetime(year, month, day, 12, tzinfo=ZoneInfo(zone)).timestamp() <= now
                   for zone in _SERVER_TIMEZONES.values())]


def ranked_season_start(queue, server, *, now=None):
    """Return the current ranked-year opening in epoch seconds, or no cutoff."""
    season = ranked_season(queue, server, now=now)
    return season[1] if season else None


def played(participant, champion=None, role="All Roles"):
    """Whether a player's saved game was on this champion and in this role."""
    if champion:
        saved, wanted = (normalize(str(name).replace("MonkeyKing", "Wukong"))
                         for name in (participant.get("championName", ""), champion))
        if saved != wanted:
            return False
    positions = positions_for_role(role)
    return positions is None or str(
        participant.get("teamPosition") or participant.get("individualPosition") or "").upper() in positions


def record(payloads, puuid, champion=None, queue="All Games", role="All Roles", time=None, items=None, side=None, metadata=None, start_time=None, remake_lp=None):
    """Count distinct games matching filters and an optional inclusive start time.

    ``remake_lp`` holds the player's recorded LP by match ID, which decides remakes.
    Zero-length games were aborted before a result.
    """
    games = wins = 0
    seen = set()
    queues = queue_ids_for_scope(queue)
    for payload in payloads:
        info = payload.get("info", {})
        if start_time is not None:
            timestamp = info.get("gameStartTimestamp") or info.get("gameCreation")
            if not isinstance(timestamp, (int, float)) or timestamp < start_time * 1000:
                continue
        match_id = payload.get("metadata", {}).get("matchId")
        if not match_id or match_id in seen:
            continue
        seen.add(match_id)
        player = next((p for p in info.get("participants", []) if p.get("puuid") == puuid), None)
        if not player or not info.get("gameDuration"):
            continue
        result = player_result(info, player, (remake_lp or {}).get(match_id))
        if result is None:
            continue
        if not played(player, champion, role):
            continue
        if queues is not None and info.get("queueId") not in queues:
            continue
        if time is not None and info.get("gameDuration", 0) < time * 60:
            continue
        if side and info.get("queueId") in ARENA_QUEUE_IDS:
            continue  # Arena has no blue or red side; its teamId follows the result.
        if side and player.get("teamId") != {"Blue": 100, "Red": 200}[side]:
            continue
        if items is not None:
            completed = 0
            for slot in range(6):
                identifier = int(player.get(f"item{slot}") or 0)
                item = (metadata or {}).get(identifier)
                if not is_boot_item(identifier, item) and is_completed_item(item):
                    completed += 1
            if completed < items:
                continue
        games += 1
        wins += int(result)
    return games, wins


def graph_report(payloads, puuid, champion, queue, role, side, metadata, start_time, partial, remake_lp=None):
    """Aggregate cumulative records for all sides and each team from one scan."""
    def count(minutes=None, items=None):
        games, wins = record(payloads, puuid, champion, queue, role, minutes,
                             items, side, metadata, start_time=start_time, remake_lp=remake_lp)
        return {"games": games, "wins": wins}
    report = {
        "total": count(), "partial": partial,
        "duration": [dict(threshold=n, **count(minutes=n)) for n in range(0, 61, 5)],
        "items": [dict(threshold=n, **count(items=n)) for n in range(7)],
    }
    if side is None:
        report["sides"] = {
            team: graph_report(payloads, puuid, champion, queue, role, team,
                               metadata, start_time, partial, remake_lp)
            for team in ("Blue", "Red")
        }
    return report
