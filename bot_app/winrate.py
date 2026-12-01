"""Personal filtered win rates from available completed matches."""
from datetime import datetime
from zoneinfo import ZoneInfo
from .ddragon import normalize
from .queues import QUEUE_NAMES
from .champstats import _is_boot_item, _is_completed_item, positions_for_role, queue_ids_for_scope


# Riot patch 26.1: update this opening at the next annual ranked reset.
_SERVER_TIMEZONES = {
    "NA1": "America/Los_Angeles", "EUW1": "Europe/London",
    "EUN1": "Europe/Warsaw", "KR": "Asia/Seoul", "JP1": "Asia/Tokyo",
    "BR1": "America/Sao_Paulo", "LA1": "America/Mexico_City",
    "LA2": "America/Santiago", "OC1": "Australia/Sydney",
    "RU": "Europe/Moscow", "TR1": "Europe/Istanbul", "ME1": "Asia/Riyadh",
    "PH2": "Asia/Manila", "SG2": "Asia/Singapore", "TH2": "Asia/Bangkok",
    "TW2": "Asia/Taipei", "VN2": "Asia/Ho_Chi_Minh", "PBE1": "America/Los_Angeles",
}


def ranked_season_start(queue, server):
    """Return the 2026 ranked-year opening in epoch seconds, or no cutoff."""
    if queue not in ("Ranked", "Ranked Solo/Duo", "Ranked Flex"):
        return None
    return int(datetime(2026, 1, 8, 12, tzinfo=ZoneInfo(_SERVER_TIMEZONES[server.upper()])).timestamp())


def record(payloads, puuid, champion=None, queue="All Games", role="All Roles", time=None, items=None, side=None, metadata=None, start_time=None):
    """Count distinct games matching filters and an optional inclusive start time."""
    games = wins = 0
    seen = set()
    queues = queue_ids_for_scope(queue) if queue in ("All Games", "Ranked", "Ranked Solo/Duo", "Ranked Flex") else frozenset(q for q, name in QUEUE_NAMES.items() if name == queue)
    positions = positions_for_role(role)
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
        if not player or not isinstance(player.get("win"), bool):
            continue
        if player.get("gameEndedInEarlySurrender") or info.get("gameDuration", 0) < 300:
            continue
        if champion and normalize(str(player.get("championName", "")).replace("MonkeyKing", "Wukong")) != normalize(champion.replace("MonkeyKing", "Wukong")):
            continue
        if queues is not None and info.get("queueId") not in queues:
            continue
        if positions is not None and str(player.get("teamPosition") or player.get("individualPosition") or "").upper() not in positions:
            continue
        if time is not None and info.get("gameDuration", 0) < time * 60:
            continue
        if side and player.get("teamId") != {"Blue": 100, "Red": 200}[side]:
            continue
        if items is not None:
            completed = 0
            for slot in range(6):
                identifier = int(player.get(f"item{slot}") or 0)
                item = (metadata or {}).get(identifier)
                if not _is_boot_item(identifier, item) and _is_completed_item(item):
                    completed += 1
            if completed < items:
                continue
        games += 1
        wins += int(player["win"])
    return games, wins


def graph_report(payloads, puuid, champion, queue, role, side, metadata, start_time, partial):
    """Aggregate cumulative records for all sides and each team from one scan."""
    def count(minutes=None, items=None):
        games, wins = record(payloads, puuid, champion, queue, role, minutes,
                             items, side, metadata, start_time=start_time)
        return {"games": games, "wins": wins}
    report = {
        "total": count(), "partial": partial,
        "duration": [dict(threshold=n, **count(minutes=n)) for n in range(0, 61, 5)],
        "items": [dict(threshold=n, **count(items=n)) for n in range(7)],
    }
    if side is None:
        report["sides"] = {
            team: graph_report(payloads, puuid, champion, queue, role, team,
                               metadata, start_time, partial)
            for team in ("Blue", "Red")
        }
    return report
