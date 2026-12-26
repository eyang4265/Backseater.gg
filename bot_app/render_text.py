"""Embed defaults, short text formats, and one-line width estimates."""

from __future__ import annotations

import re
import time
import unicodedata
from typing import Any, Sequence

import discord

from . import emoji as emoji_lookup
from .ranks import APEX_TIERS, RankSnapshot, TIER_LABELS, value_to_rank

# Estimated pixel widths for one-line completed-match rows, calibrated from two
# screenshots of Discord's desktop team columns. Character widths are for bold text.
_ROW_PX = 306

_EMOJI_PX = 40  # A champion icon or marker emoji plus its space.

_SPACE_PX = 7

_PLAIN_TEXT_SCALE = 0.95

_ELLIPSIS_PX = 17

_MIN_NAME_PX = 52

# Match summary lines above the columns, calibrated the same way: a line
# estimated near 735 wrapped, and one near 700 fit.
_SUMMARY_PX = 690

_SUMMARY_TEXT_SCALE = 0.9

_CUSTOM_EMOJI = re.compile(r"<a?:\w+:\d+> ?")

_CHAR_PX = {
    **dict.fromkeys("ijlI|.,'!:;", 8),
    **dict.fromkeys("tfr1()[]/- ", 9.5),
    **dict.fromkeys("mwMW@%", 21),
}


def make_embed(
    description: str,
    *,
    title: str | None = None,
    color: discord.Color | None = None,
) -> discord.Embed:
    """Every message the bot sends goes out as an embed, for a consistent look."""
    return discord.Embed(
        title=title,
        description=description,
        color=color if color is not None else discord.Color.green(),
    )


def outcome_color(outcome: str | None) -> discord.Color:
    """Blue for a win, red for a loss, gold when there's no single outcome.

    Remakes, and matches where tracked players ended up on opposing teams,
    have nothing to colour the whole embed by.
    """
    if outcome == "Victory":
        return discord.Color.blue()
    if outcome == "Defeat":
        return discord.Color.red()
    return discord.Color.gold()


def format_duration(total_seconds: int) -> str:
    """``"M:SS"``."""
    minutes, seconds = divmod(max(int(total_seconds), 0), 60)
    return f"{minutes}:{seconds:02d}"


_RELATIVE_UNITS: tuple[tuple[float, str, float], ...] = (
    (60, "min", 60),
    (24, "hours", 3600),
    (14, "days", 86400),
    (8, "weeks", 86400 * 7),
    (12, "months", 86400 * 30),
)


def relative_time(timestamp_ms: int | None) -> str:
    """Short ``"3 days ago"`` label for a millisecond epoch timestamp."""
    if not timestamp_ms:
        return "Never"
    elapsed = max(time.time() - timestamp_ms / 1000, 0)
    for limit, label, unit_seconds in _RELATIVE_UNITS:
        amount = elapsed / unit_seconds
        if amount < limit:
            return f"{max(int(amount), 1)} {label} ago"
    return f"{int(elapsed / (86400 * 365))} years ago"


def kda_text(participant: dict[str, Any]) -> str:
    """Handle text."""
    return (
        f"{participant.get('kills', 0)}/"
        f"{participant.get('deaths', 0)}/"
        f"{participant.get('assists', 0)}"
    )


def rank_text(
    snapshot: RankSnapshot | None, *, with_winrate: bool = False, bold: bool = False
) -> str | None:
    """``"🏆 Plat II (0 LP)"``, or ``"🏆 **Plat II** · 0 LP"`` when ``bold``.

    None when there is no rank to show.
    """
    if snapshot is None or not snapshot.is_ranked:
        return None
    tier = snapshot.tier or ""
    label = TIER_LABELS.get(tier, tier.title())
    if tier not in APEX_TIERS and snapshot.division:
        label = f"{label} {snapshot.division}"
    standing = f"**{label}** · {snapshot.lp} LP" if bold else f"{label} ({snapshot.lp} LP)"
    text = emoji_lookup.prefixed(emoji_lookup.rank_emoji(tier), standing)
    if with_winrate and snapshot.winrate is not None:
        text += f" · {snapshot.winrate * 100:.0f}%"
    return text


def _value_label(value: float | None) -> tuple[str, int] | None:
    """Rank and LP of a saved value; it cannot tell Master and the tiers above apart."""
    decoded = value_to_rank(value)
    if decoded is None:
        return None
    tier, division, lp = decoded
    return f"{TIER_LABELS.get(tier, tier.title())} {division}" if division else "Master+", lp


def standing_text(value: float | None) -> str:
    """Plain label for a saved standing: ``Plat III 47 LP``, or ``Unranked``."""
    label = _value_label(value)
    return f"{label[0]} {label[1]} LP" if label else "Unranked"


def average_rank_text(value: float | None, *, dotted: bool = False) -> str:
    """Label for a team's averaged rank: ``Plat I (77 LP)``, or ``Plat I · 77 LP`` when ``dotted``."""
    decoded = value_to_rank(value)
    if decoded is None:
        return "Unranked"
    tier = decoded[0]
    label, lp = _value_label(value)
    standing = f"{label} · {lp} LP" if dotted else f"{label} ({lp} LP)"
    return emoji_lookup.prefixed(emoji_lookup.rank_emoji(tier), standing)


def winrate_text(snapshot: RankSnapshot | None) -> str | None:
    """Handle text."""
    if snapshot is None or snapshot.winrate is None:
        return None
    return f"{snapshot.winrate * 100:.0f}%"


def _char_px(char: str) -> float:
    """Estimated width of one bold character."""
    if unicodedata.category(char) in {"Mn", "Me", "Cf"}:
        return 0
    if char in _CHAR_PX:
        return _CHAR_PX[char]
    if unicodedata.east_asian_width(char) in {"W", "F"}:
        return 24
    return 16 if char.isupper() else 14 if char.isdigit() else 13


def _text_px(text: str) -> float:
    """Estimated width of bold text."""
    return sum(map(_char_px, text))


def _name_clusters(name: str) -> list[str]:
    """Split a name into pieces that must not be separated when shortening it."""
    clusters: list[str] = []
    for char in name:
        if clusters and (_char_px(char) == 0 or clusters[-1].endswith("\u200d")):
            clusters[-1] += char
        else:
            clusters.append(char)
    return clusters


def _fit_player_label(label: str, kda: str, *, emoji_count: int, bold: bool) -> str:
    """Shorten a name with ``…`` only when its completed-match row would wrap.

    ``emoji_count`` covers the champion icon and markers. A ``#tag`` shown to
    separate duplicate names is kept, and the start of the name always stays.
    """
    scale = 1 if bold else _PLAIN_TEXT_SCALE
    text_px = (_ROW_PX - _EMOJI_PX * emoji_count - _SPACE_PX) / scale
    return _shorten_label(label, text_px - _text_px(kda))


def _shorten_label(label: str, label_px: float) -> str:
    """Cut a name with ``…`` if it is wider than ``label_px``, keeping any ``#tag``."""
    name, separator, tag = label.partition("#")
    suffix = separator + tag
    available = label_px - _text_px(suffix)
    if _text_px(name) <= max(available, _MIN_NAME_PX):
        return label
    available = max(available - _ELLIPSIS_PX, _MIN_NAME_PX)
    kept, used = "", 0.0
    for cluster in _name_clusters(name):
        used += _text_px(cluster)
        if used > available:
            break
        kept += cluster
    return f"{kept.rstrip()}…{suffix}"


def summary_line_px(name: str, rest: str) -> float:
    """Estimated width of a match summary line: a player name plus everything else.

    ``rest`` is the visible text around the name, without any link target.
    """
    rest, emoji_count = _CUSTOM_EMOJI.subn("", rest.replace("**", ""))
    text, spaces, previous = "", 0, ""
    for char in rest:
        if unicodedata.category(char) == "So":
            emoji_count += 1
            spaces -= previous == " "  # The emoji's width includes its space.
        elif char == " ":
            spaces += 1
        else:
            text += char
        previous = char
    return (
        _EMOJI_PX * emoji_count + _SPACE_PX * spaces
        + _SUMMARY_TEXT_SCALE * (_text_px(name) + _text_px(text))
    )


def fit_summary_labels(lines: Sequence[tuple[str, str]]) -> list[str]:
    """Tag-free names that keep each ``(riot_id, rest of line)`` on one line.

    Only a name whose own line is still too wide is shortened with ``…``.
    """
    return [
        _shorten_label(
            riot_id.split("#", 1)[0],
            (_SUMMARY_PX - summary_line_px("", rest)) / _SUMMARY_TEXT_SCALE,
        )
        for riot_id, rest in lines
    ]
