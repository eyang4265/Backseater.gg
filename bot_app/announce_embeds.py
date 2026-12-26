"""Announcement embeds and the charts attached to them."""

from __future__ import annotations

import logging
import asyncio
import io
from typing import Any

import discord

from .announcement_models import LiveGameAnnouncement, MatchAnnouncement
from .charts import (
    DAMAGE_CHART_FILENAME,
    build_damage_chart,
    build_jungle_proximity_comparison_chart,
    build_team_gold_difference_chart,
)
from .jungle_proximity_render import jungle_chart_checkpoints
from .queues import LIMITED_RESULT_QUEUE_IDS, queue_name
from .rating import PlayerRating
from .render import (
    add_inventory_columns,
    add_rating_columns,
    add_team_columns,
    build_inventory_columns,
    build_match_columns,
    build_lobby_columns,
    build_rating_columns,
    make_embed,
    outcome_color,
)
from .riot import RiotAPIError, TTLCache, get_client
from .announce_tft import _TFT_MATCH_DISPLAY_PLAYERS, _add_tft_live_fields, _add_tft_match_fields

LOGGER = logging.getLogger(__name__)

_DEFAULT_CHART_FIELD = "totalDamageDealtToChampions"

# Mirrors GoldView's six chart buttons: (field, label). Shared so any control
# that rebuilds the embed can render whichever chart was already on screen
# instead of always resetting to the default damage chart.
_CHART_LABELS: dict[str, str] = {
    "totalDamageDealtToChampions": "Damage Done",
    "goldEarned": "Gold Graph",
    "teamGoldDifference": "Gold Difference Graph",
    "totalDamageTaken": "Damage Taken",
    "healingAndShielding": "Healing and Shielding",
    "visionScore": "Vision Score",
    "jungleProximity": "Jungle Proximity",
}

_CHART_CACHE = TTLCache(ttl_seconds=15 * 60, max_entries=256)


def _chart_filename(field: str) -> str:
    """Stable attachment filename for one chart metric."""
    return DAMAGE_CHART_FILENAME if field == _DEFAULT_CHART_FIELD else f"{field}.png"


def _render_match_chart_bytes(
    match: dict[str, Any], field: str, highlight_puuids: set[str]
) -> tuple[bytes, str] | discord.File | None:
    """Render one chart into reusable bytes on a worker thread."""
    filename = _chart_filename(field)
    if field == "teamGoldDifference":
        info = match.get("info", {})
        match_id = match.get("metadata", {}).get("matchId")
        timeline = get_client().match_timeline(
            match_id, info.get("platformId") or "NA1"
        )
        chart = build_team_gold_difference_chart(timeline, filename=filename)
    elif field == "jungleProximity":
        info = match.get("info", {})
        match_id = match.get("metadata", {}).get("matchId")
        timeline = get_client().match_timeline(
            match_id, info.get("platformId") or "NA1"
        )
        checkpoints = jungle_chart_checkpoints(match, timeline)
        chart = (
            build_jungle_proximity_comparison_chart(checkpoints, filename=filename)
            if checkpoints
            else None
        )
    else:
        chart = build_damage_chart(
            match,
            highlight_puuids,
            metric_field=field,
            chart_title=_CHART_LABELS.get(field, field),
            filename=filename,
        )
    if chart is None:
        return None
    # Several network-free tests replace the renderer with an opaque sentinel;
    # only real Discord files can be converted into reusable bytes.
    if not isinstance(chart, discord.File):
        return chart
    try:
        file_pointer = chart.fp
    except AttributeError:
        return chart
    try:
        file_pointer.seek(0)
        return file_pointer.read(), chart.filename
    finally:
        chart.close()


async def _build_match_chart(
    match: dict[str, Any], field: str, highlight_puuids: set[str]
) -> discord.File | None:
    """Return a fresh Discord file backed by bounded cached chart bytes."""
    match_id = match.get("metadata", {}).get("matchId") or id(match)
    cache_key = (match_id, field, tuple(sorted(highlight_puuids)))
    LOGGER.debug("Chart request: match_id=%s field=%s", match_id, field)
    rendered = await asyncio.to_thread(
        _CHART_CACHE.get_or_set,
        cache_key,
        lambda: _render_match_chart_bytes(match, field, highlight_puuids),
        cache_none=True,
    )
    if rendered is None:
        return None
    if not isinstance(rendered, tuple):
        return rendered
    data, filename = rendered
    return discord.File(io.BytesIO(data), filename=filename)


def _existing_chart_url(message: Any, field: str) -> str | None:
    """Return the current unchanged stat-chart URL when its attachment remains."""
    expected = _chart_filename(field)
    attachments = getattr(message, "attachments", ()) or ()
    if not isinstance(attachments, (list, tuple)):
        return None
    if not any(getattr(item, "filename", None) == expected for item in attachments):
        return None
    embeds = getattr(message, "embeds", ()) or ()
    image = getattr(embeds[0], "image", None) if embeds else None
    url = getattr(image, "url", None)
    return str(url) if url else None


def _match_embed_color(announcement: MatchAnnouncement) -> discord.Color:
    """Use purple for finished Mayhem/Clash games in every shared display mode."""
    info = announcement.match.get("info", {})
    snapshot = announcement.match.get("liveGameSnapshot", {})
    game = snapshot.get("game", {}) if isinstance(snapshot, dict) else {}
    queue = info.get("queueId") or game.get("gameQueueConfigId")
    if announcement.game_type == "lol" and queue in LIMITED_RESULT_QUEUE_IDS:
        return discord.Color.purple()
    if announcement.result_unavailable:
        return discord.Color.gold()
    return outcome_color(announcement.outcome)


async def build_announcement_embed(
    announcement: MatchAnnouncement,
    *,
    rank_queue_id: int | None = None,
    show_rank_names: bool = False,
    show_mastery: bool = False,
    active_field: str = _DEFAULT_CHART_FIELD,
    existing_chart_url: str | None = None,
    tft_display_mode: str = _TFT_MATCH_DISPLAY_PLAYERS,
) -> tuple[discord.Embed, discord.File | None]:
    """Render an announcement into an embed plus its optional chart attachment.

    ``active_field`` picks which of GoldView's charts to render — defaulting
    to the damage chart for a fresh announcement, but callers that already
    have a different chart on screen (e.g. the rank-toggle buttons) pass the
    field currently shown so toggling ranks doesn't reset it. ``show_mastery``
    switches the player label to end-of-game champion mastery points and
    reuses values fetched by live-game views.

    Finished Mayhem/Clash embeds use purple, including unavailable-result notices.
    Both the column lookups and the chart render are blocking, so each runs on
    a worker thread rather than on the event loop.
    """
    if announcement.game_type == "tft":
        embed = make_embed(
            announcement.text, color=_match_embed_color(announcement)
        )
        await asyncio.to_thread(
            _add_tft_match_fields, embed, announcement, mode=tft_display_mode
        )
        return embed, None

    if announcement.result_unavailable:
        embed = make_embed(announcement.text, color=_match_embed_color(announcement))
        snapshot = announcement.match.get("liveGameSnapshot", {})
        game = snapshot.get("game", {}) if isinstance(snapshot, dict) else {}
        if game:
            columns = await asyncio.to_thread(
                build_lobby_columns,
                game,
                game.get("platformId") or "NA1",
                highlight_puuids=announcement.highlight_puuids,
                queue_id=rank_queue_id,
                show_rank_names=show_rank_names,
                show_mastery=show_mastery,
            )
            add_team_columns(embed, columns, include_rank_rows=False)
        return embed, None

    LOGGER.debug(
        "Building match announcement embed: active_field=%s show_mastery=%s show_rank_names=%s",
        active_field, show_mastery, show_rank_names,
    )
    embed = make_embed(announcement.text, color=_match_embed_color(announcement))
    info = announcement.match.get("info", {})

    columns_task = asyncio.to_thread(
        build_match_columns,
        info.get("participants", []) or [],
        server=info.get("platformId"),
        queue_id=rank_queue_id or info.get("queueId"),
        highlight_puuids=announcement.highlight_puuids,
        game_start_ms=info.get("gameStartTimestamp"),
        show_rank_names=show_rank_names,
        show_mastery=show_mastery,
    )
    chart_task = (
        None
        if existing_chart_url
        else _build_match_chart(
            announcement.match, active_field, announcement.highlight_puuids
        )
    )
    if chart_task is None:
        columns = await columns_task
        chart = None
    else:
        columns, chart = await asyncio.gather(columns_task, chart_task)
    add_team_columns(embed, columns, include_rank_rows=False)
    if existing_chart_url:
        embed.set_image(url=existing_chart_url)
    elif chart is not None:
        embed.set_image(url=f"attachment://{chart.filename}")
    return embed, chart


async def build_live_game_embed(
    announcement: LiveGameAnnouncement,
    *,
    rank_queue_id: int | None = None,
    show_rank_names: bool = False,
    show_mastery: bool = False,
) -> discord.Embed:
    """Render a live-game announcement with selectable name-column displays.

    Live games never render a separate rank block underneath the player rows.
    The Display dropdown's Ranks mode replaces each summoner name with that
    player's rank, matching the completed-match display behavior.
    """
    game = announcement.game
    if announcement.game_type == "tft":
        embed = make_embed(announcement.text, color=discord.Color.gold())
        await asyncio.to_thread(_add_tft_live_fields, embed, announcement)
        return embed
    LOGGER.debug("Building live-game announcement embed: show_mastery=%s show_rank_names=%s", show_mastery, show_rank_names)
    embed = make_embed(announcement.text, color=discord.Color.gold())
    columns = await asyncio.to_thread(
        build_lobby_columns,
        game,
        game.get("platformId") or "NA1",
        queue_id=rank_queue_id,
        highlight_puuids=announcement.highlight_puuids,
        show_rank_names=show_rank_names,
        show_mastery=show_mastery,
        predicted_positions=announcement.predicted_positions,
    )
    add_team_columns(embed, columns, include_rank_rows=False)
    return embed


def gold_embed(match: dict[str, Any]) -> discord.Embed:
    """Private, side-by-side gold-earned breakdown for a finished match."""
    info = match.get("info", {})
    participants = info.get("participants", []) or []

    def team_gold(team_id: int) -> list[int]:
        """Handle gold."""
        members = sorted(
            (
                participant
                for participant in participants
                if participant.get("teamId") == team_id
            ),
            key=lambda participant: participant.get("participantId", 0),
        )
        return [participant.get("goldEarned", 0) for participant in members]

    blue_gold = team_gold(100)
    red_gold = team_gold(200)
    if not blue_gold and not red_gold:
        return make_embed(
            "Gold data was unavailable for this match.",
            title="Gold Earned",
            color=discord.Color.gold(),
        )

    row_count = max(len(blue_gold), len(red_gold))
    blue_lines = []
    red_lines = []
    diff_lines = []
    for index in range(row_count):
        blue = blue_gold[index] if index < len(blue_gold) else None
        red = red_gold[index] if index < len(red_gold) else None
        blue_lines.append(f"{blue:,} gold" if blue is not None else "—")
        red_lines.append(f"{red:,} gold" if red is not None else "—")
        diff_lines.append(
            f"{blue - red:+,} gold" if blue is not None and red is not None else "—"
        )

    embed = discord.Embed(title="Gold Earned", color=discord.Color.gold())
    embed.add_field(name="Blue", value="\n".join(blue_lines), inline=True)
    embed.add_field(name="Red", value="\n".join(red_lines), inline=True)
    embed.add_field(name="Diff", value="\n".join(diff_lines), inline=True)
    return embed


async def _fetch_match_timeline(match: dict[str, Any]) -> dict[str, Any] | None:
    """The timeline for one match, or None if it can't be fetched.

    Rating without a timeline still works — it just loses the bounty ledger,
    lane diffs, and objective-presence metrics, per :func:`rate_match`'s
    documented degradation — so a failed fetch here is a quality loss, not a
    reason to refuse the button.
    """
    info = match.get("info", {})
    match_id = match.get("metadata", {}).get("matchId")
    if not match_id:
        return None
    try:
        return await asyncio.to_thread(
            get_client().match_timeline, match_id, info.get("platformId") or "NA1"
        )
    except RiotAPIError:
        LOGGER.info("No timeline available for %s; rating from box score alone", match_id)
        return None


def build_rating_embed(
    match: dict[str, Any], ratings: dict[str, PlayerRating], *,
    summary: str | None = None, color: discord.Color | None = None,
) -> discord.Embed:
    """Render ratings beneath the shared match summary with brief confidence status."""
    info = match.get("info", {})
    embed = make_embed(
        summary if summary is not None else queue_name(info.get('queueId')),
        title="Match Ratings",
        color=color if color is not None else discord.Color.blue(),
    )
    if not ratings:
        embed.description = (
            embed.description or ""
        ) + (
            "\n\nRatings unavailable for this match."
        )
        return embed
    add_rating_columns(embed, build_rating_columns(match, ratings))
    if any(rating.confidence == "Limited" for rating in ratings.values()):
        embed.set_footer(text="Limited ratings · Timeline unavailable")
    return embed


def build_inventory_embed(
    match: dict[str, Any], *, color: discord.Color | None = None,
    timeline: dict[str, Any] | None = None,
    summary: str | None = None,
) -> discord.Embed:
    """Render every player's end-of-game item slots as blue/red name/items columns.

    ``color`` keeps the embed's side stripe matching the base match embed
    (win/loss or finished Mayhem/Clash purple) when Items is selected.
    ``timeline`` supplies the shared renderer's ADC boot fallback when the
    final Match-V5 participant slots no longer contain a purchased boot.
    ``summary`` preserves the completed-match header and tracked-player lines.
    """
    info = match.get("info", {})
    embed = make_embed(
        summary if summary is not None else queue_name(info.get('queueId')),
        title="Items",
        color=color or discord.Color.dark_gold(),
    )
    add_inventory_columns(embed, build_inventory_columns(match, timeline))
    return embed
