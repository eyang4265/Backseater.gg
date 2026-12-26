"""Turn finished matches and live lobbies into announcement models."""

from __future__ import annotations

import logging
import time
from dataclasses import replace
from typing import Any, Sequence

from . import ddragon, emoji as emoji_lookup
from .announcement_models import LiveGameAnnouncement, MatchAnnouncement, TrackedPlayer
from .positions import role_sort_key
from .premades import remember_game_partymates
from .queues import (
    ARENA_QUEUE_IDS,
    LIMITED_RESULT_QUEUE_IDS,
    RANKED_QUEUE_IDS,
    SOLO_QUEUE_ID,
    lobby_queue_name,
    queue_name,
    tft_queue_name,
)
from .ranks import (
    APEX_THRESHOLD,
    RankSnapshot,
    fetch_rank,
    is_demotion,
    is_promotion,
    value_to_rank,
)
from .render import (
    completed_match_roles,
    fit_summary_labels,
    format_duration,
    live_player_order,
    predict_ranked_lobby_positions,
    rank_text,
)
from .routing import opgg_url
from .history import format_lp_change, is_remake
from .streaks import streak_marker
from .store import load_accounts, load_tracker_state

LOGGER = logging.getLogger(__name__)

REMAKE = "Remake"

VICTORY = "Victory"

DEFEAT = "Defeat"


def _live_game_key(game: dict[str, Any]) -> str | None:
    """The ``platform:gameId`` key a live lobby is tracked and deduplicated by.

    Built the same way the poller builds its live-game state key
    (``f"{server}:{game_id}"``) so a completed match id can be matched back to
    the live announcement posted for it.
    """
    game_id = game.get("gameId")
    platform = game.get("platformId") or game.get("platform")
    if game_id is None or not platform:
        return None
    try:
        return f"{platform}:{int(game_id)}"
    except (TypeError, ValueError):
        return None


def live_game_key_from_match_id(match_id: str) -> str | None:
    """Turn a finished ``PLATFORM_gameId`` match id into its live-lobby key."""
    if not isinstance(match_id, str) or "_" not in match_id:
        return None
    platform, _, game_id = match_id.partition("_")
    if not platform or not game_id.isdigit():
        return None
    return f"{platform}:{int(game_id)}"


def _relative_timestamp(epoch_ms: int | None) -> str:
    """Discord's live-updating relative-time markdown, or "" if unknown."""
    if not epoch_ms:
        return ""
    return f"<t:{int(epoch_ms / 1000)}:R>"


def _elapsed_suffix(game_length: int) -> str:
    """`` (M:SS)`` for a live header, or "" until Riot's game clock has started.

    Spectator reports a zero or negative ``gameLength`` while a lobby is loading.
    """
    return f" ({format_duration(game_length)})" if game_length > 0 else ""


def _result_for(info: dict[str, Any], participant: dict[str, Any]) -> str:
    """Name the game's own result; announcements call every remake a Remake."""
    if is_remake(info):
        return REMAKE
    return VICTORY if participant.get("win") else DEFEAT


def _saved_record(entry: dict[str, Any]) -> tuple[int, int]:
    """Season wins and losses saved with a rank point, or zeros when absent."""
    wins, games = entry.get("wins"), entry.get("games")
    if type(wins) is not int or type(games) is not int or not 0 <= wins <= games:
        return 0, 0
    return wins, games - wins


def _with_saved_standings(
    match: dict[str, Any], players: Sequence[TrackedPlayer]
) -> list[TrackedPlayer]:
    """Fill in rank and LP saved for this match when the caller has neither.

    ``/match`` does not look up standings, so it shows what the poller recorded
    when the game ended, never today's rank. Entries saved before win rates were
    recorded show one only while they are the player's latest ranked game.
    """
    queue_id = match.get("info", {}).get("queueId")
    match_id = match.get("metadata", {}).get("matchId")
    if (queue_id not in RANKED_QUEUE_IDS or not match_id
            or all(player.rank or player.lp_change for player in players)):
        return list(players)
    accounts = {a.puuid: a.discord_id for a in load_accounts().values()}
    states = load_tracker_state()
    wins = {p.get("puuid"): p.get("win") for p in match["info"].get("participants") or ()}

    def fill(player: TrackedPlayer) -> TrackedPlayer:
        if player.rank or player.lp_change:
            return player
        for key in (accounts.get(player.puuid), f"teammate:{player.puuid}"):
            state = states.get(key)
            history = state.history.get(queue_id, []) if state else []
            entry = next((e for e in history if (e.get("s") or e.get("m")) == match_id), None)
            if entry is None:
                continue
            value, delta = entry.get("v"), entry.get("d")
            rank = state.ranks.get(queue_id)
            if entry is not history[-1] or rank is None or rank.value != value:
                # Saved values do not tell Master, Grandmaster, and Challenger apart.
                known = isinstance(value, int) and value < APEX_THRESHOLD
                rank = RankSnapshot(*value_to_rank(value), *_saved_record(entry)) if known else None
            return replace(
                player, rank=rank, lp_change=(
                    f"{format_lp_change(delta, wins.get(player.puuid))} LP" if isinstance(delta, int) else None
                )
            )
        return player

    return [fill(player) for player in players]


def _rank_change_markers(match: dict[str, Any], players: Sequence[TrackedPlayer]) -> dict[str, str]:
    """Use attributable snapshots or stored match evidence, never today's rank."""
    queue_id = match.get("info", {}).get("queueId")
    if queue_id not in RANKED_QUEUE_IDS:
        return {}
    markers = {}
    for player in players:
        if is_promotion(player.previous_rank, player.rank):
            markers[player.puuid] = " 🎉"
        elif is_demotion(player.previous_rank, player.rank):
            markers[player.puuid] = " 📉"
    match_id = match.get("metadata", {}).get("matchId")
    if not match_id:
        return markers
    accounts = {a.puuid: a.discord_id for a in load_accounts().values()}
    states = load_tracker_state()
    for player in players:
        state = states.get(accounts.get(player.puuid)) or states.get(f"teammate:{player.puuid}")
        if not state or player.puuid in markers:
            continue
        for entry in state.history.get(queue_id, []):
            if entry.get("m") != match_id:
                continue
            if entry.get("promotion") is True:
                markers[player.puuid] = " 🎉"
            elif entry.get("demotion") is True:
                markers[player.puuid] = " 📉"
    return markers


def format_match(
    match: dict[str, Any],
    players: Sequence[TrackedPlayer],
    *,
    require_finished: bool = True,
    require_ranked_queue: bool = False,
    game_type: str = "lol",
) -> MatchAnnouncement | None:
    """One announcement covering every tracked player in a match.

    ``require_finished`` gates incomplete games. Queue ids are deliberately not
    filtered: every completed game containing a tracked player is eligible,
    including rotating, custom, and as-yet unmapped queues. The legacy
    ``require_ranked_queue`` argument remains for call compatibility but is
    ignored so no caller can accidentally restore an announcement filter.

    The full lobby isn't part of this text — callers add it as embed fields
    via :func:`build_match_columns`, so the rows line up in real columns.

    ``outcome`` is set when every tracked player had the same result, and None
    when they were on opposing teams; callers colour the embed by it.
    Mayhem/Clash notices with unavailable results retain stored live player/champion
    details and label their 403-to-start elapsed time as ``(~Nmin)``.
    Header scores list blue-team kills before red-team kills. Arena omits the
    score: each side there is three or four separate teams added together.
    Saved partymates retain bold 👥 markers in the shared team columns.
    Repeat allies/enemies carry 👤/😈 only from the immediately previous observed game. No separate
    premade summary section is added. Top player lines show 🔥/🥶 for three
    consecutive verified wins/losses, including this completed result, except in
    ARAM: Mayhem and Clash. Their stored live summaries also omit streaks. Ranked
    promotions use 🎉 and demotions 📉 instead, using attributable snapshots
    or saved evidence. These lines follow the team columns' role order when Riot
    reports roles, otherwise ``players`` order, and leave K/D/A to the columns.
    Players passed without a rank use the standing saved for this ranked match.
    Names never show their ``#tag`` and are shortened if the line would wrap;
    links keep the full Riot ID.
    Verified pentakills append 🖐️ after the player name in every queue, alongside
    any streak or rank-change marker. Unavailable-result notices include a
    relative timestamp from the saved completion detection.
    """
    info = match.get("info", {})
    if game_type == "tft":
        return _format_tft_match(match, players, require_finished=require_finished)

    if require_finished and not info.get("gameEndTimestamp"):
        LOGGER.debug("Skipping format_match: game not yet finished")
        return None

    queue_id = info.get("queueId")

    participants = info.get("participants", []) or []
    duration = format_duration(info.get("gameDuration", 0))
    catalog = ddragon.catalog()
    participants_by_puuid = {
        p.get("puuid"): p for p in participants if p.get("puuid") is not None
    }

    if info.get("resultUnavailable"):
        available_players = [
            player for player in players if player.puuid in participants_by_puuid
        ]
        if not available_players:
            LOGGER.debug("Skipping unavailable-result notice: no tracked players found")
            return None
        snapshot = match.get("liveGameSnapshot", {})
        live_text = snapshot.get("text") if isinstance(snapshot, dict) else None
        ago = _relative_timestamp(info.get("gameEndTimestamp"))
        ago_suffix = f" • {ago}" if ago else ""
        estimated_duration = info.get("estimatedGameDuration")
        duration_suffix = (
            f" (~{max(0, int(estimated_duration)) // 60}min)"
            if isinstance(estimated_duration, (int, float))
            else ""
        )
        if isinstance(live_text, str) and live_text:
            _live_header, *live_details = live_text.splitlines()
            if queue_id in LIMITED_RESULT_QUEUE_IDS:
                # Older saved lobbies may predate this queue's streak suppression.
                live_details = [
                    line[:-2] if line.endswith((" 🔥", " 🥶")) else line
                    for line in live_details
                ]
            summary = (
                f"**{queue_name(queue_id)} — Game Finished**{duration_suffix}{ago_suffix}"
            )
            if live_details:
                summary += "\n" + "\n".join(live_details)
        else:
            body = "\n".join(player.riot_id for player in available_players)
            summary = (
                f"**{queue_name(queue_id)} — Game Finished**{duration_suffix}{ago_suffix}\n{body}"
            )
        return MatchAnnouncement(
            text=(
                f"{summary}\n*Detailed results are unavailable from Riot.*"
            ),
            outcome=None,
            match=match,
            highlight_puuids={player.puuid for player in available_players},
            game_type="lol",
            result_unavailable=True,
        )

    players = _with_saved_standings(match, players)
    rank_markers = _rank_change_markers(match, players)
    entries: list[tuple[str, TrackedPlayer, Any, str]] = []
    results: set[str] = set()
    roles = completed_match_roles(participants)
    for player in sorted(players, key=lambda p: role_sort_key(roles.get(p.puuid))):
        participant = participants_by_puuid.get(player.puuid)
        if participant is None:
            continue

        result = _result_for(info, participant)
        results.add(result)

        champion_id = participant.get("championName", "Unknown champion")
        champion = catalog.by_key(participant.get("championId")) if catalog else None
        icon = emoji_lookup.champion_emoji(champion, name=champion_id)

        details = " 🖐️" if (participant.get("pentaKills") or 0) > 0 else ""
        details += ("" if queue_id in LIMITED_RESULT_QUEUE_IDS else
                 rank_markers[player.puuid] if player.puuid in rank_markers and result != REMAKE else streak_marker(
            player.puuid, player.server,
            info.get("gameStartTimestamp") or info.get("gameCreation"), match,
        ))

        if result != REMAKE:
            standing = rank_text(player.rank, with_winrate=True)
            if standing:
                details += f" | {standing}"
            if player.lp_change:
                details += f" | {player.lp_change}"

        entries.append((result, player, icon, details))

    if not entries:
        LOGGER.debug("Skipping format_match: no tracked players found in match")
        return None

    lines: list[str] = []
    prefixes = [f"**{result}** — " if len(results) > 1 else "" for result, *_ in entries]
    labels = fit_summary_labels([
        (player.riot_id, prefix + emoji_lookup.prefixed(icon, "") + details)
        for prefix, (_, player, icon, details) in zip(prefixes, entries)
    ])
    for prefix, label, (_, player, icon, details) in zip(prefixes, labels, entries):
        link = opgg_url(player.server, player.riot_id)
        name = f"[{label}]({link})" if link else label
        lines.append(f"{prefix}{emoji_lookup.prefixed(icon, name)}{details}")

    ago = _relative_timestamp(info.get("gameEndTimestamp"))
    ago_suffix = f" • {ago}" if ago else ""

    team_kills: dict[int, int] = {}
    for participant in participants:
        team_id = participant.get("teamId")
        if team_id is None:
            continue
        team_kills[team_id] = team_kills.get(team_id, 0) + (participant.get("kills") or 0)

    scoreline = ""
    if len(team_kills) == 2 and queue_id not in ARENA_QUEUE_IDS:
        team_ids = sorted(team_kills)
        scoreline = f" • {team_kills[team_ids[0]]}-{team_kills[team_ids[1]]}"

    if len(results) == 1:
        outcome: str | None = next(iter(results))
        header = f"**{queue_name(queue_id)} - {outcome}** ({duration}){ago_suffix}{scoreline}"
    else:
        outcome = None
        header = f"**{queue_name(queue_id)}** ({duration}){ago_suffix}{scoreline}"
    body = "\n".join(lines)

    LOGGER.debug("Formatted match announcement: players=%d outcome=%s", len(lines), outcome)
    remember_game_partymates(match)
    return MatchAnnouncement(
        text=f"{header}\n{body}",
        outcome=outcome,
        match=match,
        highlight_puuids={player.puuid for player in players},
        game_type="lol",
        lp_changes={
            player.puuid: player.lp_change
            for player in players
            if player.lp_change
        },
    )


def format_live_game(
    game: dict[str, Any], players: Sequence[TrackedPlayer], *, game_type: str = "lol"
) -> LiveGameAnnouncement | None:
    """Summarize featured champions and streaks, adding rank and LP in Solo/Duo.

    List players in the team columns' order: blue then red, each Top to Support
    by the same estimated roles. Modes without roles keep the given order.
    Save ranked role predictions with the lobby and record inferred partymates.
    Omit Mayhem/Clash timers and streak markers, and any timer whose game clock
    has not started.
    """
    if game_type == "tft":
        return _format_tft_live_game(game, players)
    queue_id = game.get("gameQueueConfigId")
    participants = game.get("participants", []) or []
    catalog = ddragon.catalog()
    lines = []
    highlighted = set()
    participants_by_puuid = {
        entry.get("puuid"): entry for entry in participants if entry.get("puuid") is not None
    }
    predicted_positions = predict_ranked_lobby_positions(game)
    order = live_player_order(game, predicted_positions)

    for player in sorted(players, key=lambda p: order.get(p.puuid, (0, 0))):
        participant = participants_by_puuid.get(player.puuid)
        if participant is None:
            continue
        champion = catalog.by_key(participant.get("championId")) if catalog else None
        champion_name = (
            champion.name
            if champion
            else f"Champion {participant.get('championId', '?')}"
        )
        icon = emoji_lookup.champion_emoji(champion, name=champion_name)
        link = opgg_url(player.server, player.riot_id)
        name = f"[{player.riot_id}]({link})" if link else player.riot_id
        marker = (
            "" if queue_id in LIMITED_RESULT_QUEUE_IDS
            else streak_marker(player.puuid, player.server, game.get("gameStartTime"))
        )
        line = f"{emoji_lookup.prefixed(icon, name)} — {champion_name}{marker}"
        if queue_id == SOLO_QUEUE_ID:
            snapshot = player.rank
            server = player.server or game.get("platformId")
            if snapshot is None and server:
                snapshot = fetch_rank(player.puuid, server, SOLO_QUEUE_ID)
            if snapshot is not None:
                line += f" | {rank_text(snapshot) or 'Unranked'}"
        lines.append(line)
        highlighted.add(player.puuid)

    if not lines:
        LOGGER.debug("Skipping format_live_game: no tracked players found in lobby")
        return None

    game_length = max(int(game.get("gameLength") or 0), 0)
    start_ms = game.get("gameStartTime") or int(time.time() * 1000) - game_length * 1000
    ago = _relative_timestamp(start_ms)
    ago_suffix = f" • started {ago}" if ago else ""
    duration_suffix = (
        "" if queue_id in LIMITED_RESULT_QUEUE_IDS
        else _elapsed_suffix(game_length)
    )

    remember_game_partymates(game, live=True)
    return LiveGameAnnouncement(
        text=(
            f"**{lobby_queue_name(queue_id)} — Live Game**"
            f"{duration_suffix}{ago_suffix}\n" + "\n".join(lines)
        ),
        game=game,
        highlight_puuids=highlighted,
        game_type="lol",
        predicted_positions=predicted_positions,
    )


def _format_tft_match(
    match: dict[str, Any],
    players: Sequence[TrackedPlayer],
    *,
    require_finished: bool,
) -> MatchAnnouncement | None:
    """Format TFT placements with rank, total LP, and the tracked LP result."""
    info = match.get("info", {})
    participants = info.get("participants", []) or []
    if require_finished and not participants:
        return None
    participants_by_puuid = {
        participant.get("puuid"): participant
        for participant in participants
        if participant.get("puuid")
    }
    lines: list[tuple[str, str]] = []
    outcomes: set[str] = set()
    present: list[TrackedPlayer] = []
    for player in players:
        participant = participants_by_puuid.get(player.puuid)
        if participant is None:
            continue
        present.append(player)
        placement = int(participant.get("placement") or 0)
        outcome = VICTORY if 0 < placement <= 4 else DEFEAT
        outcomes.add(outcome)
        place = f"#{placement}" if placement else "Unplaced"
        level = _tft_stat(participant, "level")
        standing = rank_text(player.rank)
        rank_suffix = f" | {standing}" if standing else ""
        lp_result = player.lp_change
        if lp_result is None and player.show_lp_unavailable:
            lp_result = "LP change unavailable"
        lp_suffix = f" | {lp_result}" if lp_result else ""
        lines.append(
            (
                outcome,
                f"**{player.riot_id}** — {place} · Level {level or '?'}{rank_suffix}{lp_suffix}",
            )
        )
    if not lines:
        LOGGER.debug("Skipping TFT format_match: no tracked players found")
        return None
    game_length = float(info.get("game_length") or info.get("gameLength") or 0)
    duration = format_duration(round(game_length))
    # Match-V1 `game_datetime` is already the moment the game ended, and a match
    # only enters the id history once it is over, so this is never in the future.
    # Adding `game_length` on top of it pushed the "ended X" stamp a whole game
    # ahead of the current time.
    ended_ms = int(info.get("game_datetime") or info.get("gameDatetime") or 0)
    ago = _relative_timestamp(ended_ms)
    suffix = f" • {ago}" if ago else ""
    mode = tft_queue_name(
        info.get("queue_id") or info.get("queueId"),
        info.get("tft_game_type") or info.get("tftGameType"),
    )
    if len(outcomes) == 1:
        outcome: str | None = next(iter(outcomes))
        body = "\n".join(line for _, line in lines)
        header = f"**{mode} - {outcome}** ({duration}){suffix}"
    else:
        outcome = None
        body = "\n".join(f"**{result}** — {line}" for result, line in lines)
        header = f"**{mode}** ({duration}){suffix}"
    return MatchAnnouncement(
        f"{header}\n{body}",
        outcome,
        match,
        {player.puuid for player in present},
        "tft",
        lp_changes={
            player.puuid: player.lp_change
            for player in present
            if player.lp_change
        },
    )


def _format_tft_live_game(
    game: dict[str, Any], players: Sequence[TrackedPlayer]
) -> LiveGameAnnouncement | None:
    """Format tracked TFT players in a live lobby without League-only fields."""
    participant_puuids = {
        participant.get("puuid")
        for participant in game.get("participants", []) or []
        if participant.get("puuid")
    }
    present = [player for player in players if player.puuid in participant_puuids]
    if not present:
        LOGGER.debug("Skipping TFT format_live_game: no tracked players found")
        return None
    length = max(int(game.get("gameLength") or 0), 0)
    start_ms = game.get("gameStartTime") or int(time.time() * 1000) - length * 1000
    ago = _relative_timestamp(start_ms)
    suffix = f" • started {ago}" if ago else ""
    mode = tft_queue_name(game.get("gameQueueConfigId"), game.get("gameType"))
    text = (
        f"**{mode} — Live Game**{_elapsed_suffix(length)}{suffix}\n"
        + "\n".join(f"**{player.riot_id}**" for player in present)
    )
    return LiveGameAnnouncement(text, game, {player.puuid for player in present}, "tft")


def _tft_stat(participant: dict[str, Any], *keys: str) -> Any:
    """First present value among ``keys``, tolerating snake_case/camelCase."""
    for key in keys:
        if key in participant and participant[key] is not None:
            return participant[key]
    return None
