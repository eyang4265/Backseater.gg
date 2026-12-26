"""LP history charts."""

from __future__ import annotations

import logging
import io
from datetime import datetime
from typing import Any, Sequence

import discord

from .daily_summary import PACIFIC
from .ranks import APEX_TIERS, TIER_LABELS, value_to_rank
from .chart_style import MATPLOTLIB_AVAILABLE, MaxNLocator, _chart_lock, mdates, plt
from .charts_jungle import _BACKGROUND, _FIGURE_DPI, _MUTED

LOGGER = logging.getLogger(__name__)

LP_CHART_FILENAME = "lp-history.png"


_MAX_DATE_TICKS = 9


def _date_ticks(times: Sequence[datetime]) -> list[datetime]:
    """Choose each day's first standing as its tick, skipping days too close to label."""
    gap = (times[-1] - times[0]) / _MAX_DATE_TICKS
    ticks: list[datetime] = []
    for moment in times:
        if not ticks or (
            moment.date() != ticks[-1].date() and moment - ticks[-1] >= gap
        ):
            ticks.append(moment)
    return ticks


# The room one rank and LP label needs, in points.
_LABEL_WIDTH, _LABEL_HEIGHT = 30, 26


def _labelled_points(places: Sequence[tuple[float, float]]) -> list[int]:
    """Choose the points whose labels fit without covering each other.

    ``places`` are positions in points. The first, last, highest, and lowest come first.
    """
    heights = [y for _, y in places]
    first = [0, len(places) - 1, heights.index(max(heights)), heights.index(min(heights))]
    chosen: list[int] = []
    for index in dict.fromkeys([*first, *range(len(places))]):
        x, y = places[index]
        if all(
            abs(x - places[other][0]) >= _LABEL_WIDTH or abs(y - places[other][1]) >= _LABEL_HEIGHT
            for other in chosen
        ):
            chosen.append(index)
    return sorted(chosen)


def render_lp_chart(
    points: Sequence[dict[str, Any]], *, show_scale: bool = False
) -> discord.File | None:
    """Plot time-ordered standings with a label on each point that has room, or an LP scale and endpoint labels.

    The continuous rank values are plotted, so promotions stay in scale. Labels
    pair a compact rank with its LP, such as ``G 1`` over ``29LP``. Dates are
    Pacific, with at most one tick per day and only on days with a standing.
    """
    if not points or not MATPLOTLIB_AVAILABLE:
        return None
    LOGGER.debug("Building LP chart: points=%d", len(points))
    with _chart_lock:
        figure, axes = plt.subplots(figsize=(10, 3.2), dpi=_FIGURE_DPI)
        try:
            figure.patch.set_facecolor(_BACKGROUND)
            axes.set_facecolor(_BACKGROUND)
            x_values = [datetime.fromtimestamp(entry["t"], PACIFIC) for entry in points]
            y_values = [entry["v"] for entry in points]
            line_color = "#00b8ad"
            axes.plot(x_values, y_values, color=line_color, linewidth=2.2, zorder=2)
            axes.scatter(x_values, y_values, color=line_color, s=min(42, max(8, 2500 / len(points))), zorder=3)
            axes.margins(x=0.02, y=0.28)
            axes.set_xticks(_date_ticks(x_values))
            axes.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d", tz=PACIFIC))
            if show_scale:
                axes.yaxis.set_major_locator(MaxNLocator(nbins=4, integer=True))
                axes.set_ylabel("Total LP", color=_MUTED)
                axes.tick_params(axis="y", colors=_MUTED, labelsize=9, length=0)
            else:
                axes.get_yaxis().set_visible(False)
            axes.tick_params(axis="x", colors=_MUTED, labelsize=10, length=0, pad=8)
            axes.grid(False)
            for side in ("top", "right", "left"):
                axes.spines[side].set_visible(False)
            axes.spines["bottom"].set_color("#17181d")
            axes.spines["bottom"].set_linewidth(1.2)
            figure.tight_layout(pad=0.7)
            if show_scale:
                labelled = sorted({0, len(points) - 1})
            else:
                pixels = axes.transData.transform(
                    list(zip(mdates.date2num(x_values), y_values)))
                labelled = _labelled_points([tuple(place * 72 / figure.dpi) for place in pixels])
            for i in labelled:
                x_value, y_value = x_values[i], y_values[i]
                rank_label, lp_label = _lp_point_labels(y_value, points[i].get("tier"))
                axes.annotate(
                    rank_label, (x_value, y_value), xytext=(0, 13),
                    textcoords="offset points", ha="center", va="bottom",
                    color=_MUTED, fontsize=10, fontweight="bold",
                )
                axes.annotate(
                    lp_label, (x_value, y_value), xytext=(0, 2),
                    textcoords="offset points", ha="center", va="bottom",
                    color=_MUTED, fontsize=10,
                )
            buffer = io.BytesIO()
            figure.savefig(buffer, format="png", facecolor=figure.get_facecolor())
        finally:
            plt.close(figure)
    buffer.seek(0)
    return discord.File(buffer, filename=LP_CHART_FILENAME)


_TIER_ABBREVIATIONS = {
    "Iron": "I",
    "Bronze": "B",
    "Silver": "S",
    "Gold": "G",
    "Plat": "P",
    "Em": "E",
    "Diamond": "D",
    "Master": "M",
    "Grandmaster": "GM",
    "Challenger": "C",
}

_DIVISION_NUMBERS = {"IV": "4", "III": "3", "II": "2", "I": "1"}


def _lp_point_labels(value: float, tier_hint: str | None = None) -> tuple[str, str]:
    """Return the compact rank and LP labels shown above an LP chart point."""
    rank = value_to_rank(value)
    if rank is None:
        return "", ""
    tier, division, lp = rank
    if tier in APEX_TIERS and tier_hint in APEX_TIERS:
        tier = tier_hint
    tier_label = TIER_LABELS.get(tier, tier.title())
    tier_abbreviation = _TIER_ABBREVIATIONS.get(tier_label, tier_label[:1].upper())
    division_number = _DIVISION_NUMBERS.get(division, "")
    return f"{tier_abbreviation} {division_number}".strip(), f"{lp}LP"
