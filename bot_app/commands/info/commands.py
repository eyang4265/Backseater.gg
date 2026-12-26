"""Usage text behind ``/help command:<name>``."""

from __future__ import annotations

import re

from ..disabled import DISABLED_COMMANDS, PLAYER_GROUP


# One line per /player subcommand; the /player guide lists the ones switched on.
_PLAYER_USAGE = {
    "roles": "Show champion records and win rates by role, from every game since patch 26.1 (MonkeyKing appears as Wukong). Optionally choose `queue`, `server`, or `username`; defaults to your linked account. Shares a 60-second per-user cooldown with `/winrate` and the other champion scans, skipped if no result was given; another `/player` command sent meanwhile waits its turn.",
    "builds": "Show your record on one champion since patch 26.1 with rune, final-item, and boot breakdowns. `champion`; optionally choose `queue`, `role`, `patch`, `since_patch`, `server`, `username`, or `filter`. Shares a 60-second per-user cooldown with `/winrate` and the other champion scans, skipped if no result was given; another `/player` command sent meanwhile waits its turn.",
    "matchups": "Show a champion's win rate against every enemy champion since patch 26.1. `champion` and `role`; optionally choose `queue`, `filter`, `server`, or `username`, then use the five role buttons.",
    "laning": "Show how often you have more gold than your lane opponent at 15 minutes, by enemy champion, since patch 26.1. `champion` and `role`; optionally choose `queue`, `filter`, `server`, or `username`, then use the five role buttons. Ties and games without timeline data are left out. The first run for a champion can be slow. Shares a 60-second per-user cooldown with `/winrate` and the other champion scans, skipped if no result was given; another `/player` command sent meanwhile waits its turn.",
    "ranking": "Rank tracked players by champion win rate since patch 26.1. Optionally set `min_games` (default 10, inclusive) and `queue` (default All Games); roles combined; fetches missing games from Riot with scan progress, then use the page buttons. A scan already running makes yours wait its turn.",
}


def _player_entry(disabled: frozenset[str]) -> str | None:
    """Return the /player guide for its switched-on subcommands, or nothing."""
    lines = [
        f"`/{PLAYER_GROUP} {name}` — {usage}" for name, usage in _PLAYER_USAGE.items()
        if f"{PLAYER_GROUP} {name}" not in disabled
    ]
    if not lines:
        return None
    return (f"**`/{PLAYER_GROUP}`** — Champion stats from saved games.\n"
            "Usage: " + "\n".join(lines))


_ALL_COMMANDS = (
    (
        "Command Guides",
        "**`/emoji`** — Explain the bot's emojis and player markers.\n"
        "Usage: run with no options to see player, streak, pentakill, rank, chart, custom-icon, Worlds team-logo, and numbered-reaction meanings.\n\n"
        "**`/help`** — List the bot's commands, or explain one.\n"
        "Usage: run with no options and use the League and TFT buttons, which work for 24 hours. Set `command` for one command's usage and options.\n\n"
        "**`/commands`** — The same as `/help`.\n"
        "Usage: run with no options and use the League and TFT buttons, which work for 24 hours. Set `command` for one command's usage and options.",
    ),
    (
        "Players",
        "**`/profile`** — Show level, ranks, and top champions.\n"
        "Usage: defaults to your main account; add `server` and `username` (accepts `Name#Tag`; without a tag it finds a tracked account, then tries `#NA1`). Use the Account dropdown for another linked account.\n\n"
        "**`/live-game`** — Show the current League lobby, champions, ranks, and win rates, including linked teammates and possible premades inferred from cached history.\n"
        "Usage: defaults to your main account; add `username` or `server`, or use the Account dropdown for another linked one. Solo/Duo shows rank and LP beside each featured champion. Mayhem and Clash omit the elapsed timer and streak icons.\n\n"
        "**`/match-history`** — Show up to 10 recent games with results, stats, a W/L score, and recorded Ranked Solo/Duo LP changes.\n"
        "Usage: try `/match-history role:Jungle` for your latest Jungle games. Combine `role`, `game_mode`, and `champion`, or choose another player with `username` or `server`. A remake counts only if it changed your LP. Games from linked accounts are listed together; use the Account dropdown for just one.\n\n"
        "**`/tft-match-history`** — Show up to 10 recent TFT placements with level, a searchable queue filter, average placement, a top-4/bottom-4 score, and recorded Ranked TFT LP changes.\n"
        "Usage: optionally filter by `queue`, or set `username` or `server`; defaults to your tracked TFT account.",
    ),
    (
        "Matches & Champions",
        "**`/match`** — Show a completed League match like an automatic announcement, including linked teammates and possible premades inferred from cached history.\n"
        "Usage: shows the latest match; optionally set `username` or `server`; 🖐️ marks pentakills. Use the Account dropdown for another linked account. Mayhem and Clash use purple embeds without streak icons.\n\n"
        "**`/tft-match`** — Show a completed Teamfight Tactics match like an automatic announcement.\n"
        "Usage: shows your latest TFT game; optionally set `username` or `server`.\n\n"
        "**`/match-stats`** — Show timeline-derived kills, deaths, damage, and economy.\n"
        "Usage: shows the latest match; optionally set `username` or `server`.\n\n"
        "**`/jungle-lanes`** — Show both team junglers' lane proximity for a match.\n"
        "Usage: shows the latest match; optionally set `username` or `server`.\n\n"
        "**`/lane-compare`** — Show a player's Gold/XP/CS side by side with their lane opponent's.\n"
        "Usage: shows the latest match; optionally set `username` or `server`. Jungle has no lane opponent and is not supported.\n\n"
        "**`/mastery`** — Show all champion mastery or details for one champion.\n"
        "Usage: optionally provide `champion`, `username`, or `server`. Linked accounts are added together; use the Account dropdown for just one.\n\n"
        "**`/today`** — Show today's saved LP movement.\n"
        "Usage: optionally provide `username`, `server`, or `queue`. Days start at midnight Pacific; a session running past midnight is included whole, plus the game before it. Use the Account dropdown for another linked account.\n\n"
        "**`/lp-graph`** — Graph saved LP history.\n"
        "Usage: optionally provide `username`, `server`, or `queue`. Opens on the last month; use the Range dropdown for 1 day to 3 months, or this season. A session running past the first midnight is included whole, plus the game before it. Use the Account dropdown for another linked account.\n\n"
        "**`/tft-lp-graph`** — Graph a tracked player's Ranked TFT LP.\n"
        "Usage: defaults to your linked TFT account and the last 30 days. Optionally set `username` or `server`. A session running past the first midnight is included whole, plus the game before it.\n\n"
        "**`/leaderboard`** — Rank tracked accounts from saved snapshots.\n"
        "Usage: optionally choose a `queue`.\n\n"
        "**`/winrate`** — Win rate for one player, two players together, or groups of three to five.\n"
        "Usage: choose `queue`, `champion`, `role`, and a player with `username` or `server`. Add `teammate` for games two players shared, or `group` (any size, 3, 4, or 5 players) for a player's groups; use both for groups with that teammate. `champion` and `role` are what the first player played. ARAM includes ARAM: Mayhem. One player: buttons switch the side and the graph, and Ranked covers the current ranked year. Pairs and groups count every saved game. Use the Account dropdown for another linked account; one the post has not shown yet needs its own scan. One player's scan has a shared 60-second cooldown after a result (owner exempt); one scan at a time.\n\n"
        "**`/daily-recap`** — Show the last published daily recap for this server.\n"
        "Usage: run with no options; replays the current channel's last recap, or this server's announcement channel. Use the Solo, Flex, and Other Games buttons. Solo and Flex show total games and net LP, then a block per player with LP, rank before and after the day, record, and games, highest LP first. Icons show each player's most-played champion. Other Games counts each player's ARAM, normal, and other games by mode. Recaps post at 4 a.m. Pacific and never split a play session: a 1-hour break ends one, and one that starts at 3 a.m. or later counts for the next day. If someone is mid-session, the recap waits until they stop.\n\n"
        "**`/group-champs`** — Compare cached champion and role lineups for groups of two to five.\n"
        "Usage: defaults to your linked account; optionally set `server`, `username`, `teammate`, `game_mode`, `breakdown`, `min_games` (default 3), or `size:2-5`.\n\n"
        "**`/trends`** — Compare every OP.GG champion in a role by game-length win rate.\n"
        "Usage: no options; opens on Top. Use the dropdown to change role and the buttons to change the game time or page through every champion.\n\n"
        + _player_entry(frozenset()),
    ),
    (
        "Riot & Server",
        "**`/bracket`** — Show the current Worlds bracket.\n"
        "Usage: no options; view Swiss rounds or the knockout bracket without a spoiler cover. No watch links.\n\n"
        "**`/worlds`** — Live-updating schedules and past results; switch dates in the post.\n"
        "Usage: no options; choose Today, Tomorrow, Yesterday, or another available date. Use `/stats` for Worlds game stats. Automatic 4 a.m. Pacific posts offer reaction start pings.\n\n"
        "**`/stats`** — Show Worlds game stats.\n"
        "Usage: no options; opens the latest played Worlds series. Choose any played series from this year’s Worlds, then a Game button for K/D/A, champions, winners, and damage shares. Newer series is at the top; Older series at the bottom. Fetched final stats are saved. Only official LoL Esports feeds are used. Winners reuse saved metadata and received scores; results omit bans and links.\n\n"
        "**`/patch-notes`** — Show recent updates to this bot.\n"
        "Usage: run with no options; reads the maintained bot patch notes.\n\n"
        "**`/rotation`** — Show this week's free champion rotation.\n\n"
        "**`/server-status`** — Show active maintenance and incidents.\n"
        "Usage: optionally choose a `server`.\n\n"
        "**`/channel`** — Set or remove this server's announcement channel (Manage Server or bot owner).\n"
        "Usage: `/channel set` sets or re-enables a `type` (default Tracked Players) in `channel`, otherwise this channel. `/channel remove` disables a `type` (default Both) and its fallback posts. Types are Tracked Players, Worlds, and Both; Tracked Players includes daily recaps.\n\n"
        "**`/set-worlds-channel`** — Route this server's Worlds schedules and series alerts (Manage Server).\n"
        "Usage: optionally choose a `channel`; defaults to this channel. Overrides the general announcement channel for Worlds only.",
    ),
)


# The /channel guide while the Worlds commands are off.
_CHANNEL_WITHOUT_WORLDS = (
    "**`/channel`** — Set or remove this server's announcement channel (Manage Server or bot owner).\n"
    "Usage: `/channel set` sets or re-enables a `type` (Tracked Players, which includes daily recaps) in `channel`, "
    "otherwise this channel. `/channel remove` disables that `type` and its fallback posts."
)


def _guide(entry: str, disabled: frozenset[str]) -> str | None:
    """Return an entry as it reads under the current disabled list."""
    if "worlds" in disabled and entry.startswith("**`/channel`**"):
        return _CHANNEL_WITHOUT_WORLDS
    if entry.startswith(f"**`/{PLAYER_GROUP}`**"):
        return _player_entry(disabled)
    return entry


def _enabled_guides(disabled: frozenset[str]) -> tuple[tuple[str, str], ...]:
    """Hide the guides of disabled commands; ``_ALL_COMMANDS`` keeps their text."""
    return tuple(
        (category, "\n\n".join(filter(None, (
            _guide(entry, disabled) for entry in entries.split("\n\n")
            if not any(entry.startswith(f"**`/{name}`**") for name in disabled)
        ))))
        for category, entries in _ALL_COMMANDS
    )


_COMMANDS = _enabled_guides(DISABLED_COMMANDS)


_ENTRY_NAME_RE = re.compile(r"^\*\*`/([\w-]+)`\*\*")


def _build_command_lookup() -> dict[str, str]:
    """Derive a ``name -> entry text`` map from ``_COMMANDS``.

    Disabled commands are already left out of ``_COMMANDS``, so ``/help
    command:<name>`` cannot describe them.
    """
    lookup: dict[str, str] = {}
    for _category, command_list in _COMMANDS:
        for entry in command_list.split("\n\n"):
            match = _ENTRY_NAME_RE.match(entry)
            if match:
                lookup[match.group(1)] = entry
    return lookup


_COMMAND_LOOKUP = _build_command_lookup()


def _entry_details(entry: str) -> tuple[str, str | None]:
    """Return an entry's purpose and optional usage without repeating its name."""
    first_line, separator, remainder = entry.partition("\n")
    match = _ENTRY_NAME_RE.match(first_line)
    purpose = first_line[match.end() :].removeprefix(" — ") if match else first_line
    usage = remainder.removeprefix("Usage: ").rstrip(".") if separator else None
    return purpose, usage or None
