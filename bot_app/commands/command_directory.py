"""Registered-command discovery for the League and TFT pages of ``/help``."""

from __future__ import annotations

from collections.abc import Iterable

import discord

from ..render import make_embed
from .disabled import PLAYER_GROUP


# Categories determine presentation only; the registered tree remains the source
# of membership and descriptions. Unknown commands appear under Other.
_LEAGUE_GROUPS = (
    ("Players & Accounts", ("profile", "live-game")),
    (
        "Matches & Analysis",
        ("match", "match-history", "match-stats", "lane-compare", "jungle-lanes"),
    ),
    (
        "Champions & Builds",
        ("mastery", PLAYER_GROUP, "trends"),
    ),
    ("Ranks & Records", ("today", "lp-graph", "leaderboard", "winrate", "group-champs", "daily-recap")),
    ("Community & Setup", ("channel", "set-worlds-channel")),
    (
        "Guides & Riot Info",
        ("help", "commands", "emoji", "patch-notes", "worlds", "stats", "bracket", "rotation", "server-status"),
    ),
)
_TFT_GROUPS = (
    ("Accounts", ("tft-add", "tft-update")),
    ("Matches", ("tft-match", "tft-match-history")),
    ("Ranks", ("tft-lp-graph",)),
)


_OWNER_GROUPS = (
    ("Accounts", ("account add", "account list", "account remove", "account set-main",
                  "tft-add", "tft-update", "owner reload")),
    ("Messages", ("owner msg", "owner purge")),
    ("Debug", ("owner-debug start", "owner-debug end")),
    ("Bot", ("owner disabled", "owner help")),
)


def is_owner_only(command: discord.ApplicationCommand) -> bool:
    """Return whether a command carries the owner-only check."""
    return any(
        getattr(check, "__qualname__", "").startswith("is_owner")
        for check in getattr(command, "checks", [])
    )


def owner_only_commands(
    bot: discord.Bot,
) -> tuple[discord.SlashCommand | discord.SlashCommandGroup, ...]:
    """List each owner command or subcommand once across guild-specific registrations."""
    unique: dict[str, discord.SlashCommand | discord.SlashCommandGroup] = {}
    for command in bot.application_commands:
        if isinstance(
            command, (discord.SlashCommand, discord.SlashCommandGroup)
        ) and is_owner_only(command):
            for entry in getattr(command, "subcommands", ()) or (command,):
                unique.setdefault(entry.qualified_name, entry)
    return tuple(command for _, command in sorted(unique.items()))


def public_commands(
    bot: discord.Bot, *, tft: bool
) -> tuple[discord.ApplicationCommand, ...]:
    """Read one game's public commands directly from the registered tree.

    ``bot.application_commands`` yields a separate object per guild when a
    command is registered with more than one ``guild_ids`` entry, so collapse
    by qualified name to keep each command listed exactly once.
    """
    unique: dict[str, discord.ApplicationCommand] = {}
    for command in bot.application_commands:
        if is_owner_only(command):
            continue
        if command.qualified_name.startswith("tft") is not tft:
            continue
        unique.setdefault(command.qualified_name, command)
    return tuple(
        command for _, command in sorted(unique.items(), key=lambda item: item[0])
    )


def _chunks(lines: Iterable[str], limit: int = 1024) -> tuple[str, ...]:
    """Split command lines at boundaries before Discord's field limit."""
    chunks: list[str] = []
    current = ""
    for line in lines:
        candidate = f"{current}\n{line}" if current else line
        if current and len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return tuple(chunks)


def _add_grouped(embed, groups, commands, describe) -> None:
    """Add one field per topic, in order; names in no topic go under Other."""
    by_name = {command.qualified_name: command for command in commands}

    def add_group(name: str, selected: Iterable[discord.ApplicationCommand]) -> None:
        """Split a topic only between commands to respect field-value limits."""
        lines = (f"**`/{command.qualified_name}`** — {describe(command)}" for command in selected)
        for index, chunk in enumerate(_chunks(lines)):
            embed.add_field(
                name=name if index == 0 else f"{name} (continued)",
                value=chunk,
                inline=False,
            )

    seen: set[str] = set()
    for category, names in groups:
        selected = [by_name[name] for name in names if name in by_name]
        seen.update(command.qualified_name for command in selected)
        add_group(category, selected)
    add_group("Other", (command for command in commands if command.qualified_name not in seen))


def build_owner_command_directory(bot: discord.Bot) -> discord.Embed:
    """Group every owner-only command by what it does, laid out like /help."""
    embed = make_embed("", title="Owner Commands")
    commands = owner_only_commands(bot)
    if not commands:
        embed.add_field(name="Commands", value="No owner-only commands are registered.", inline=False)
    _add_grouped(embed, _OWNER_GROUPS, commands,
                 lambda command: command.description.removesuffix(" (owner only)"))
    return embed


def build_game_command_directory(bot: discord.Bot, *, tft: bool) -> discord.Embed:
    """Group public commands by topic without introductory prose; new names use Other."""
    game = "TFT" if tft else "League"
    commands = public_commands(bot, tft=tft)
    embed = make_embed(
        "",
        title=f"{game} Commands",
    )
    if not commands:
        embed.add_field(name="Commands", value="No commands are registered.", inline=False)
        return embed

    _add_grouped(embed, _TFT_GROUPS if tft else _LEAGUE_GROUPS, commands,
                 lambda command: command.description)
    return embed
