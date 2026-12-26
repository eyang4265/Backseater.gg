"""Match charts rendered as image attachments.

matplotlib is optional: if it isn't installed the announcement still goes out,
just without the graph.
"""

from __future__ import annotations

import logging
import io
from typing import Any, Sequence

import discord

from . import ddragon
from .arena_teams import ARENA_TEAM_COLORS, arena_ordinal
from .queues import ARENA_QUEUE_IDS
from .timeline import KillEvent, MatchTimeline
from .chart_style import (
    MATPLOTLIB_AVAILABLE,
    _chart_lock,
    _draw_map_background,
    matplotlib,
    path_effects,
    plt,
)
from .charts_jungle import (
    _BACKGROUND,
    _BOT_SCUTTLE_SPAWN,
    _BOT_SIDE_BOUNDARY,
    _DEFAULT_MAP_ID,
    _FIGURE_DPI,
    _FIGURE_SIZE,
    _GRID,
    _MAP_BOUNDS,
    _MUTED,
    _TEAM_BLUE,
    _TEAM_RED,
    _TEXT,
    _TOP_SCUTTLE_SPAWN,
    _TOP_SIDE_BOUNDARY,
    _in_base,
    _in_mid_corridor,
    _lane_weights,
    build_jungle_heatmap,
    build_jungle_proximity_comparison_chart,
    jungle_checkpoint_minutes,
    jungle_heatmap_density_points,
    jungle_heatmap_takedowns,
    jungle_kda_at,
    jungle_kill_positions,
    jungle_lane_involvement,
    jungle_path_points,
    jungle_position_sample_timestamps,
    jungle_position_samples,
    jungle_proximity_breakdown,
    jungle_proximity_percentages,
)
from .charts_lp import (
    LP_CHART_FILENAME,
    _lp_point_labels,
    render_lp_chart,
)

LOGGER = logging.getLogger(__name__)

_HIGHLIGHT = "#F5C542"

DAMAGE_CHART_FILENAME = "damage.png"

KILL_MAP_FILENAME = "killmap.png"

_KILL_MAP_FIGURE_SIZE = (6.4, 6.4)

_KILL_COLOR = "#3BA55D"

_DEATH_COLOR = _TEAM_RED


def build_worlds_damage_share_chart(stats, series) -> discord.File | None:
    """Chart own-team damage shares with team-prefix-free player labels."""
    from .worlds_player_names import player_name
    if not MATPLOTLIB_AVAILABLE:
        return None
    with _chart_lock:
        figure, axes = plt.subplots(figsize=(10, 6.8), dpi=_FIGURE_DPI)
        try:
            figure.patch.set_facecolor(_BACKGROUND)
            axes.set_facecolor(_BACKGROUND)
            names, values, colors = [], [], []
            team_names = dict(zip(series["teams"], series.get("team_names", series["names"])))
            legend = []
            for team in stats["teams"]:
                color = _TEAM_BLUE if team["side"] == "blue" else _TEAM_RED
                legend.append((plt.Rectangle((0, 0), 1, 1, facecolor=color), team_names[team["id"]]))
                for player in team["players"]:
                    name = player_name(player["name"], series, team["id"])
                    names.append(f"{name[:40]} ({player['champion'][:25]})")
                    values.append(player["damage_share"] * 100)
                    colors.append(color)
            bars = axes.barh(range(len(values)), values, color=colors, height=.72, zorder=3)
            axes.set_yticks(range(len(names)), labels=names)
            axes.invert_yaxis()
            axes.set_xlim(0, min(100, max(50, max(values, default=0) * 1.18)))
            axes.set_title(f"Game {stats['game_number']} · Champion Damage Share", color=_TEXT, fontsize=15, pad=20)
            axes.set_xlabel("% of own team's damage to champions", color=_TEXT, labelpad=10)
            axes.tick_params(axis="both", colors=_TEXT, length=0)
            axes.axhline(4.5, color=_GRID, linewidth=1)
            axes.grid(axis="x", color=_GRID, alpha=.6, zorder=0)
            for spine in axes.spines.values():
                spine.set_visible(False)
            for bar, value in zip(bars, values):
                axes.text(value + .6, bar.get_y() + bar.get_height()/2, f"{value:.1f}%",
                          va="center", color=_TEXT, fontsize=10)
            axes.legend([item[0] for item in legend], [item[1] for item in legend],
                        loc="lower right", frameon=False, labelcolor=_TEXT, fontsize=9)
            figure.tight_layout(pad=1.5)
            buffer = io.BytesIO()
            figure.savefig(buffer, format="png", facecolor=figure.get_facecolor())
        finally:
            plt.close(figure)
    buffer.seek(0)
    return discord.File(buffer, filename=f"worlds-{stats['game_id']}-damage-share.png")


def _build_damage_chart(
    match: dict[str, Any],
    highlight_puuids: Sequence[str] | set[str] = (),
    *,
    metric_field: str = "totalDamageDealtToChampions",
    chart_title: str = "Damage Dealt to Champions",
    filename: str = DAMAGE_CHART_FILENAME,
) -> discord.File | None:
    """Horizontal bar chart of damage to champions, one bar per participant.

    Bars are coloured by team; Arena bars match the shared team markers and
    center the ordinal inside each bar. Highlighted players get a gold outline,
    a ★ in the label, and a gold axis label. Returns None when matplotlib is
    missing or the match carries no participants.
    """
    if not MATPLOTLIB_AVAILABLE:
        LOGGER.warning("matplotlib is not installed; skipping the damage chart")
        return None

    participants = match.get("info", {}).get("participants", []) or []
    if not participants:
        return None

    if metric_field == "teamGoldDifference":
        blue_total = sum(
            int(p.get("goldEarned", 0) or 0)
            for p in participants
            if p.get("teamId") == 100
        )
        red_total = sum(
            int(p.get("goldEarned", 0) or 0)
            for p in participants
            if p.get("teamId") == 200
        )
        participants = [
            {"participantId": 100, "teamId": 100, "championName": "Blue", "_stat": blue_total - red_total},
            {"participantId": 200, "teamId": 200, "championName": "Red", "_stat": red_total - blue_total},
        ]

    catalog = ddragon.catalog()
    highlighted = set(highlight_puuids)
    arena = match.get("info", {}).get("queueId") in ARENA_QUEUE_IDS
    arena_team_numbers: dict[int, int] = {}
    if arena:
        subteam_placements: dict[int, int | None] = {}
        for participant in participants:
            subteam_id = participant.get("playerSubteamId")
            if subteam_id is None:
                continue
            try:
                placement = int(participant.get("placement") or 0) or None
            except (TypeError, ValueError):
                placement = None
            if subteam_id not in subteam_placements or placement is not None:
                subteam_placements[subteam_id] = placement
        ordered_subteams = sorted(
            subteam_placements,
            key=lambda subteam_id: (
                subteam_placements[subteam_id]
                if subteam_placements[subteam_id] is not None
                else 10_000,
                subteam_id,
            ),
        )
        arena_team_numbers = {
            subteam_id: number
            for number, subteam_id in enumerate(ordered_subteams, start=1)
        }

    gold_differences: dict[int, int] = {}
    if metric_field == "goldDifference":
        teams = {
            team_id: sorted(
                (p for p in participants if p.get("teamId") == team_id),
                key=lambda p: p.get("participantId", 0),
            )
            for team_id in (100, 200)
        }
        for index in range(max(len(teams[100]), len(teams[200]))):
            blue = teams[100][index] if index < len(teams[100]) else None
            red = teams[200][index] if index < len(teams[200]) else None
            if blue is not None and red is not None:
                difference = int(blue.get("goldEarned", 0) or 0) - int(
                    red.get("goldEarned", 0) or 0
                )
                gold_differences[blue.get("participantId", index)] = difference
                gold_differences[red.get("participantId", index)] = -difference

    def metric_value(participant: dict[str, Any]) -> int:
        """Return the selected statistic for one participant."""
        if metric_field == "healingAndShielding":
            return int(participant.get("totalHeal", 0) or 0) + int(
                participant.get("totalDamageShieldedOnTeammates", 0) or 0
            )
        if metric_field == "goldDifference":
            return gold_differences.get(participant.get("participantId", -1), 0)
        if metric_field == "teamGoldDifference":
            return int(participant.get("_stat", 0))
        return int(participant.get(metric_field, 0) or 0)

    rows = sorted(participants, key=metric_value)
    labels: list[str] = []
    values: list[int] = []
    colors: list[str] = []
    edge_colors: list[str] = []
    edge_widths: list[float] = []
    placement_labels: list[str | None] = []
    placement_text_colors: list[str] = []
    is_highlighted: list[bool] = []

    for participant in rows:
        champion = catalog.by_key(participant.get("championId")) if catalog else None
        name = champion.name if champion else participant.get("championName", "Unknown")
        highlight = participant.get("puuid") in highlighted
        if arena and participant.get("playerSubteamId") in arena_team_numbers:
            team_number = arena_team_numbers[participant["playerSubteamId"]]
            team_color = ARENA_TEAM_COLORS[(team_number - 1) % len(ARENA_TEAM_COLORS)]
            placement_label = arena_ordinal(team_number)
            red, green, blue = (
                int(team_color[index:index + 2], 16) for index in (1, 3, 5)
            )
            brightness = 0.299 * red + 0.587 * green + 0.114 * blue
            placement_text_color = "#111111" if brightness >= 140 else "#FFFFFF"
        else:
            team_color = _TEAM_BLUE if participant.get("teamId") == 100 else _TEAM_RED
            placement_label = None
            placement_text_color = _TEXT

        labels.append(f"★  {name}" if highlight else name)
        values.append(metric_value(participant))
        colors.append(team_color)
        edge_colors.append(_HIGHLIGHT if highlight else team_color)
        edge_widths.append(1.8 if highlight else 0.0)
        placement_labels.append(placement_label)
        placement_text_colors.append(placement_text_color)
        is_highlighted.append(highlight)

    figure, axes = plt.subplots(figsize=_FIGURE_SIZE, dpi=_FIGURE_DPI)
    try:
        figure.patch.set_facecolor(_BACKGROUND)
        axes.set_facecolor(_BACKGROUND)

        # Plot against numeric positions rather than the label strings: two
        # players on the same champion share a label, and passing duplicate
        # category strings to barh collapses both bars onto one row.
        positions = list(range(len(labels)))
        bars = axes.barh(
            positions,
            values,
            color=colors,
            edgecolor=edge_colors,
            linewidth=edge_widths,
            height=0.68,
            zorder=3,
        )
        axes.set_yticks(positions)
        axes.set_yticklabels(labels)

        axes.set_title(
            chart_title,
            color=_TEXT,
            fontsize=15,
            fontweight="bold",
            pad=14,
        )
        axes.set_xlabel("")
        axes.bar_label(
            bars,
            labels=[f"{value:,.0f}" for value in values],
            padding=6,
            color=_TEXT,
            fontsize=10,
            fontweight="medium",
        )
        for bar, placement_label, text_color in zip(
            bars, placement_labels, placement_text_colors
        ):
            if placement_label is None:
                continue
            axes.text(
                bar.get_width() / 2,
                bar.get_y() + bar.get_height() / 2,
                placement_label,
                ha="center",
                va="center",
                color=text_color,
                fontsize=9,
                fontweight="bold",
                zorder=4,
            )

        axes.set_xlim(right=max(values, default=0) * 1.16 or 1)

        axes.tick_params(axis="y", colors=_TEXT, labelsize=11, length=0)
        axes.tick_params(axis="x", colors=_MUTED, labelsize=9, length=0)
        for tick_label, highlight in zip(axes.get_yticklabels(), is_highlighted):
            if highlight:
                tick_label.set_color(_HIGHLIGHT)
                tick_label.set_fontweight("bold")

        axes.grid(axis="x", color=_GRID, linewidth=0.8, alpha=0.6, zorder=0)
        axes.set_axisbelow(True)
        for side in ("top", "right", "left"):
            axes.spines[side].set_visible(False)
        axes.spines["bottom"].set_color(_GRID)

        if arena_team_numbers:
            legend_entries = [
                (
                    plt.Rectangle(
                        (0, 0), 1, 1,
                        facecolor=ARENA_TEAM_COLORS[(number - 1) % len(ARENA_TEAM_COLORS)],
                        edgecolor="none",
                    ),
                    f"{arena_ordinal(number)} place",
                )
                for number in arena_team_numbers.values()
            ]
        else:
            legend_entries = [
                (plt.Rectangle((0, 0), 1, 1, facecolor=_TEAM_BLUE, edgecolor="none"), "Blue"),
                (plt.Rectangle((0, 0), 1, 1, facecolor=_TEAM_RED, edgecolor="none"), "Red"),
            ]
        axes.legend(
            [entry[0] for entry in legend_entries],
            [entry[1] for entry in legend_entries],
            loc="lower right",
            frameon=False,
            fontsize=9,
            labelcolor=_TEXT,
            handlelength=1.2,
            handleheight=1.2,
        )

        figure.tight_layout(pad=1.4)

        buffer = io.BytesIO()
        figure.savefig(buffer, format="png", facecolor=figure.get_facecolor())
    finally:
        plt.close(figure)

    buffer.seek(0)
    return discord.File(buffer, filename=filename)


def _plot_event(axes, event: KillEvent, order: int, is_kill: bool) -> None:
    """One numbered marker. Kills are green circles, deaths red diamonds.

    Kills cluster hard around objectives, so the number sits inside the marker
    rather than beside it: two adjacent labels would otherwise run together
    and read as a single number.
    """
    axes.scatter(
        event.x,
        event.y,
        marker="o" if is_kill else "D",
        s=260 if is_kill else 250,
        color=_KILL_COLOR if is_kill else _DEATH_COLOR,
        edgecolors="#F2F3F5",
        linewidths=1.2,
        alpha=0.94,
        zorder=3,
    )
    label = axes.annotate(
        str(order),
        (event.x, event.y),
        ha="center",
        va="center",
        color="#FFFFFF",
        fontsize=8,
        fontweight="bold",
        zorder=4,
    )
    label.set_path_effects(
        [path_effects.withStroke(linewidth=1.6, foreground="#111214")]
    )


def _build_kill_map(
    match: dict[str, Any], timeline: MatchTimeline, participant: dict[str, Any]
) -> discord.File | None:
    """One player's kills and deaths plotted on the minimap, numbered in game order.

    Returns None when matplotlib is missing or the player neither killed nor
    died — an empty map is worse than no map.
    """
    if not MATPLOTLIB_AVAILABLE:
        LOGGER.warning("matplotlib is not installed; skipping the kill map")
        return None

    kills, deaths = timeline.kills_and_deaths(participant.get("participantId"))
    if not kills and not deaths:
        return None

    map_id = match.get("info", {}).get("mapId") or _DEFAULT_MAP_ID
    bounds = _MAP_BOUNDS.get(map_id)
    if bounds is None:
        LOGGER.info("No map bounds for mapId %s; skipping the kill map", map_id)
        return None

    catalog = ddragon.catalog()
    champion = catalog.by_key(participant.get("championId")) if catalog else None
    champion_name = (
        champion.name if champion else participant.get("championName", "Unknown")
    )

    left, bottom, right, top = bounds
    figure, axes = plt.subplots(figsize=_KILL_MAP_FIGURE_SIZE, dpi=_FIGURE_DPI)
    try:
        figure.patch.set_facecolor(_BACKGROUND)
        axes.set_facecolor(_BACKGROUND)

        _draw_map_background(axes, map_id, bounds)

        ordered = sorted(
            [(event, True) for event in kills] + [(event, False) for event in deaths],
            key=lambda pair: pair[0].timestamp,
        )
        for order, (event, is_kill) in enumerate(ordered, start=1):
            _plot_event(axes, event, order, is_kill=is_kill)

        axes.set_xlim(left, right)
        axes.set_ylim(bottom, top)
        axes.set_aspect("equal")
        axes.set_xticks([])
        axes.set_yticks([])
        for spine in axes.spines.values():
            spine.set_color(_GRID)

        axes.set_title(
            f"Kills & Deaths — {champion_name}",
            color=_TEXT,
            fontsize=14,
            fontweight="bold",
            pad=12,
        )
        legend = axes.legend(
            [
                plt.Line2D(
                    [],
                    [],
                    marker="o",
                    linestyle="none",
                    color=_KILL_COLOR,
                    markersize=9,
                ),
                plt.Line2D(
                    [],
                    [],
                    marker="D",
                    linestyle="none",
                    color=_DEATH_COLOR,
                    markersize=8,
                ),
            ],
            [f"Kills ({len(kills)})", f"Deaths ({len(deaths)})"],
            loc="upper left",
            fontsize=9,
            labelcolor=_TEXT,
            facecolor=_BACKGROUND,
            edgecolor=_GRID,
            framealpha=0.85,
        )
        legend.set_zorder(5)

        figure.text(
            0.5,
            0.025,
            "Numbered in the order they happened",
            color=_MUTED,
            fontsize=8,
            ha="center",
        )
        figure.tight_layout(rect=(0, 0.04, 1, 1))

        buffer = io.BytesIO()
        figure.savefig(buffer, format="png", facecolor=figure.get_facecolor())
    finally:
        plt.close(figure)

    buffer.seek(0)
    return discord.File(buffer, filename=KILL_MAP_FILENAME)


def build_damage_chart(
    match: dict[str, Any],
    highlight_puuids: Sequence[str] | set[str] = (),
    *,
    metric_field: str = "totalDamageDealtToChampions",
    chart_title: str = "Damage Dealt to Champions",
    filename: str = DAMAGE_CHART_FILENAME,
) -> discord.File | None:
    """Thread-safe wrapper around matplotlib's process-global pyplot state."""
    LOGGER.debug("Building damage chart: metric_field=%s title=%s", metric_field, chart_title)
    with _chart_lock:
        return _build_damage_chart(
            match,
            highlight_puuids,
            metric_field=metric_field,
            chart_title=chart_title,
            filename=filename,
        )


def _build_team_gold_difference_chart(
    timeline: dict[str, Any], *, filename: str = "team-gold-difference.png"
) -> discord.File | None:
    """Render team gold difference over the course of a match."""
    if not MATPLOTLIB_AVAILABLE:
        return None
    frames = timeline.get("info", {}).get("frames", []) or []
    if not frames:
        return None
    minutes: list[float] = []
    differences: list[int] = []
    for frame in frames:
        totals = {100: 0, 200: 0}
        for participant in (frame.get("participantFrames", {}) or {}).values():
            team_id = 100 if int(participant.get("participantId", 0)) <= 5 else 200
            totals[team_id] += int(participant.get("totalGold", 0) or 0)
        minutes.append(float(frame.get("timestamp", 0)) / 60000)
        differences.append(totals[100] - totals[200])

    figure, axes = plt.subplots(figsize=_FIGURE_SIZE, dpi=_FIGURE_DPI)
    try:
        figure.patch.set_facecolor(_BACKGROUND)
        axes.set_facecolor(_BACKGROUND)
        positive = [value if value >= 0 else 0 for value in differences]
        negative = [value if value < 0 else 0 for value in differences]
        axes.axhline(0, color=_TEXT, linewidth=0.8)
        for index in range(len(minutes) - 1):
            x1, x2 = minutes[index], minutes[index + 1]
            y1, y2 = differences[index], differences[index + 1]
            if y1 == 0 or y2 == 0 or (y1 > 0) == (y2 > 0):
                axes.plot([x1, x2], [y1, y2], color=_TEAM_BLUE if y1 >= 0 and y2 >= 0 else _TEAM_RED, linewidth=2.2)
                continue
            crossing = x1 + (0 - y1) * (x2 - x1) / (y2 - y1)
            axes.plot([x1, crossing], [y1, 0], color=_TEAM_BLUE if y1 > 0 else _TEAM_RED, linewidth=2.2)
            axes.plot([crossing, x2], [0, y2], color=_TEAM_BLUE if y2 > 0 else _TEAM_RED, linewidth=2.2)
        axes.scatter(
            minutes,
            differences,
            color=[_TEAM_BLUE if value >= 0 else _TEAM_RED for value in differences],
            edgecolors=_TEXT,
            linewidths=0.7,
            s=22,
            zorder=3,
        )
        axes.fill_between(minutes, positive, 0, color=_TEAM_BLUE, alpha=0.35)
        axes.fill_between(minutes, negative, 0, color=_TEAM_RED, alpha=0.45)
        axes.set_title("Team Gold Difference", color=_TEXT, fontsize=15, fontweight="bold")
        axes.set_xlabel("Game Time", color=_MUTED)
        axes.set_ylabel("Blue − Red Gold", color=_MUTED)
        axes.tick_params(colors=_TEXT)
        axes.grid(axis="y", color=_GRID, alpha=0.6)
        for spine in axes.spines.values():
            spine.set_color(_GRID)
        figure.tight_layout(pad=1.4)
        buffer = io.BytesIO()
        figure.savefig(buffer, format="png", facecolor=figure.get_facecolor())
    finally:
        plt.close(figure)
    buffer.seek(0)
    return discord.File(buffer, filename=filename)


def build_team_gold_difference_chart(
    timeline: dict[str, Any], *, filename: str = "team-gold-difference.png"
) -> discord.File | None:
    """Thread-safe wrapper for the timeline gold-difference chart."""
    LOGGER.debug("Building team gold-difference chart")
    with _chart_lock:
        return _build_team_gold_difference_chart(timeline, filename=filename)


_LANING_SIDES = ("you", "opponent")

_LANING_SIDE_LABELS = {"you": "You", "opponent": "Opponent"}


def build_laning_comparison_chart(
    checkpoints: Sequence[tuple[int | str, dict[str, dict[str, float] | None]]],
    *, filename: str = "laning.png",
) -> discord.File | None:
    """Grouped bar chart comparing a player's Gold/XP against their lane opponent by checkpoint.

    `checkpoints` is a sequence of (label, stats) pairs, where stats maps
    "you"/"opponent" to that side's raw ``MatchTimeline.stats_at`` result
    (``{"Gold": ..., "XP": ...}``), or None if that minute never happened.
    Checkpoints sit side by side on one axes, each with a Gold/XP bar pair
    colored by side (you vs opponent) only — the same shape as
    :func:`build_jungle_proximity_comparison_chart`, with metrics standing
    in for lanes and sides standing in for teams.
    """
    if not MATPLOTLIB_AVAILABLE or not checkpoints:
        LOGGER.debug("Skipping laning comparison chart: matplotlib=%s checkpoints=%d", MATPLOTLIB_AVAILABLE, len(checkpoints))
        return None
    LOGGER.debug("Building laning comparison chart: checkpoints=%d", len(checkpoints))

    metrics = ("Gold", "XP")
    side_colors = {"you": _TEAM_BLUE, "opponent": _TEAM_RED}
    bar_width = 0.34
    metric_gap = 0.18
    slots = [metric_index * (2 * bar_width + metric_gap) for metric_index in range(len(metrics))]
    group_span = slots[-1] + 2 * bar_width
    group_centers = [
        group_index * (group_span + 0.5)
        for group_index in range(len(checkpoints))
    ]

    all_values = [
        stats[metric]
        for _, sides in checkpoints
        for stats in sides.values() if stats is not None
        for metric in metrics
    ]
    ceiling = max(all_values, default=0) or 1

    with _chart_lock:
        figure, axes = plt.subplots(figsize=_FIGURE_SIZE, dpi=_FIGURE_DPI)
        try:
            figure.patch.set_facecolor(_BACKGROUND)
            axes.set_facecolor(_BACKGROUND)

            for group_center, (label, sides) in zip(group_centers, checkpoints):
                for metric_index, metric in enumerate(metrics):
                    for side_index, side in enumerate(_LANING_SIDES):
                        stats = sides.get(side)
                        value = stats[metric] if stats else 0.0
                        x = group_center - group_span / 2 + slots[metric_index] + side_index * bar_width + bar_width / 2
                        bars = axes.bar(
                            [x], [value], width=bar_width * 0.94,
                            color=side_colors[side],
                            edgecolor=_BACKGROUND, linewidth=0.8, zorder=3,
                        )
                        axes.bar_label(
                            bars, labels=[f"{value:,.0f}"], padding=2,
                            color=_TEXT, fontsize=8, fontweight="medium",
                        )
                    metric_center = group_center - group_span / 2 + slots[metric_index] + bar_width
                    axes.text(
                        metric_center, -ceiling * 0.05, metric, ha="center", va="top",
                        color=_TEXT, fontsize=9.5,
                    )
                axes.text(
                    group_center, -ceiling * 0.14, f"{label}m" if isinstance(label, int) else label, ha="center", va="top",
                    color=_TEXT, fontsize=12, fontweight="bold",
                )

            axes.set_xlim(group_centers[0] - group_span / 2 - 0.25, group_centers[-1] + group_span / 2 + 0.25)
            axes.set_xticks([])
            axes.set_ylim(0, ceiling * 1.15)
            axes.tick_params(axis="y", colors=_MUTED, labelsize=9, length=0)
            axes.grid(axis="y", color=_GRID, linewidth=0.8, alpha=0.5, zorder=0)
            axes.set_axisbelow(True)
            for side in ("top", "right", "left"):
                axes.spines[side].set_visible(False)
            axes.spines["bottom"].set_visible(False)
            for group_center in group_centers[:-1]:
                axes.axvline(
                    group_center + group_span / 2 + 0.25, color=_GRID,
                    linewidth=0.8, alpha=0.5, zorder=1,
                )

            figure.suptitle(
                "Laning Comparison by Checkpoint",
                color=_TEXT, fontsize=15, fontweight="bold", y=0.99,
            )
            legend_handles = [
                plt.Rectangle((0, 0), 1, 1, facecolor=side_colors[side], edgecolor="none", label=_LANING_SIDE_LABELS[side])
                for side in _LANING_SIDES
            ]
            figure.legend(
                handles=legend_handles, loc="upper center", ncol=2,
                bbox_to_anchor=(0.5, 0.93), frameon=False,
                fontsize=9.5, labelcolor=_TEXT, handlelength=1.3, handleheight=1.3,
                columnspacing=1.6,
            )
            figure.tight_layout(pad=1.4, rect=(0, 0.05, 1, 0.86))

            buffer = io.BytesIO()
            figure.savefig(buffer, format="png", facecolor=figure.get_facecolor())
        finally:
            plt.close(figure)
        buffer.seek(0)
        return discord.File(buffer, filename=filename)


def build_kill_map(
    match: dict[str, Any], timeline: MatchTimeline, participant: dict[str, Any]
) -> discord.File | None:
    """Build kill map."""
    LOGGER.debug("Building kill map")
    with _chart_lock:
        return _build_kill_map(match, timeline, participant)


# Moved definitions stay importable from here.
__all__ = [
    "LP_CHART_FILENAME",
    "_BOT_SCUTTLE_SPAWN",
    "_BOT_SIDE_BOUNDARY",
    "_TOP_SCUTTLE_SPAWN",
    "_TOP_SIDE_BOUNDARY",
    "_in_base",
    "_in_mid_corridor",
    "_lane_weights",
    "_lp_point_labels",
    "build_damage_chart",
    "build_jungle_heatmap",
    "build_jungle_proximity_comparison_chart",
    "build_kill_map",
    "build_laning_comparison_chart",
    "build_team_gold_difference_chart",
    "build_worlds_damage_share_chart",
    "jungle_checkpoint_minutes",
    "jungle_heatmap_density_points",
    "jungle_heatmap_takedowns",
    "jungle_kda_at",
    "jungle_kill_positions",
    "jungle_lane_involvement",
    "jungle_path_points",
    "jungle_position_sample_timestamps",
    "jungle_position_samples",
    "jungle_proximity_breakdown",
    "jungle_proximity_percentages",
    "matplotlib",
    "render_lp_chart",
]
