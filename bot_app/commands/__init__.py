"""Slash-command registration.

Each module exposes a cog and a ``setup(bot)``; :func:`register_all` installs
them. Registration is an explicit call rather than an import side effect, so
nothing depends on modules being imported in a particular order.
"""

from __future__ import annotations

import copy
import logging
from types import SimpleNamespace

import discord

from . import (
    account,
    champ_ranking,
    champ_roles,
    champ_builds,
    champ_matchups,
    champ_laning,
    commands as commands_command,
    emoji,
    daily_recap,
    channel,
    help as help_command,
    info,
    mastery,
    patch_notes,
    group_champs,
    winrate,
    owner,
    owner_debug,
    player,
    today,
    lp_graph,
    leaderboard,
    tft_add,
    tft_lp_graph,
    tft_match,
    tft_match_history,
    tft_update,
    trends,
    worlds,
    stats,
    bracket,
    set_worlds_channel,
)
from .disabled import DISABLED_COMMANDS, DISABLED_GROUPS, PLAYER_GROUP
from .shared import GUILD_IDS
from .match import setup_jungle_lanes, setup_lane_compare, setup_match, setup_match_stats

LOGGER = logging.getLogger(__name__)

# Command name (or module name, where one module holds several commands) to its
# setup function. Names listed in ``disabled.py`` stay here but are not installed.
_SETUPS = {
    "player": player.setup,
    "account": account.setup,
    "today": today.setup,
    "lp-graph": lp_graph.setup,
    "leaderboard": leaderboard.setup,
    "channel": channel.setup,
    f"{PLAYER_GROUP} roles": champ_roles.setup,
    f"{PLAYER_GROUP} builds": champ_builds.setup,
    f"{PLAYER_GROUP} matchups": champ_matchups.setup,
    f"{PLAYER_GROUP} laning": champ_laning.setup,
    f"{PLAYER_GROUP} ranking": champ_ranking.setup,
    "emoji": emoji.setup,
    "group-champs": group_champs.setup,
    "winrate": winrate.setup,
    "daily-recap": daily_recap.setup,
    "mastery": mastery.setup,
    "match-stats": setup_match_stats,
    "jungle-lanes": setup_jungle_lanes,
    "lane-compare": setup_lane_compare,
    "match": setup_match,
    "tft-add": tft_add.setup,
    "tft-lp-graph": tft_lp_graph.setup,
    "tft-match": tft_match.setup,
    "tft-match-history": tft_match_history.setup,
    "tft-update": tft_update.setup,
    "trends": trends.setup,
    "help": help_command.setup,
    "commands": commands_command.setup,
    "info": info.setup,
    "patch-notes": patch_notes.setup,
    "owner": owner.setup,
    "owner-debug": owner_debug.setup,
    "worlds": worlds.setup,
    "stats": stats.setup,
    "bracket": bracket.setup,
    "set-worlds-channel": set_worlds_channel.setup,
}


# These setups add one subcommand each to /player instead of a command of their own.
_PLAYER_SETUPS = frozenset(name for name in _SETUPS if name.startswith(f"{PLAYER_GROUP} "))


def _collect(setup) -> list:
    """Return a setup's commands, bound to their cog, without installing anything."""
    found: list = []

    def add_cog(cog) -> None:
        for command in cog.get_commands():
            # A copy, because Pycord shares these objects between cog instances and
            # one that has been given a parent is no longer listed by get_commands.
            command = copy.copy(command)
            command.cog = cog
            found.append(command)

    setup(SimpleNamespace(add_cog=add_cog))
    return found


def _player_group(subcommands) -> "discord.SlashCommandGroup":
    """Put the champion reports under one command."""
    group = discord.SlashCommandGroup(
        PLAYER_GROUP, "Champion stats from saved games", guild_ids=GUILD_IDS
    )
    for command in subcommands:
        command.parent = group
        group.add_command(command)
    return group


def register_all(bot: "discord.Bot") -> None:
    """Install enabled command cogs on the client, leaving out DISABLED_COMMANDS."""
    enabled = [setup for name, setup in _SETUPS.items() if name not in DISABLED_COMMANDS]
    player_setups = {_SETUPS[name] for name in _PLAYER_SETUPS}
    for setup in enabled:
        if setup not in player_setups:
            setup(bot)
    subcommands = [
        command for name, setup in _SETUPS.items()
        if name in _PLAYER_SETUPS and name not in DISABLED_COMMANDS
        for command in _collect(setup)
    ]
    if subcommands:
        bot.add_application_command(_player_group(subcommands))
    LOGGER.info(
        "Registered %d command modules (%d disabled)",
        len(enabled),
        len(_SETUPS) - len(enabled),
        extra={"category": "STARTUP"},
    )



def disabled_commands(setups=_SETUPS.keys()) -> tuple["discord.ApplicationCommand", ...]:
    """Return the commands register_all leaves out, all or from these ``setups``, sorted by name.

    Their setups run against a stand-in that only collects commands, so names and
    descriptions come from the commands themselves and nothing is installed.
    """
    found: list["discord.ApplicationCommand"] = []
    subcommands: list = []
    for name, setup in _SETUPS.items():
        if name in DISABLED_COMMANDS and name in setups:
            (subcommands if name in _PLAYER_SETUPS else found).extend(_collect(setup))
    if subcommands:
        found.extend(_player_group(subcommands).subcommands)
    return tuple(sorted(found, key=lambda command: command.qualified_name))


def disabled_command_groups() -> dict[str, tuple["discord.ApplicationCommand", ...]]:
    """Return the switched-off commands as Worlds and Other, leaving out an empty group."""
    worlds = DISABLED_GROUPS["Worlds"]
    groups = {"Worlds": disabled_commands(worlds), "Other": disabled_commands(_SETUPS.keys() - worlds)}
    return {heading: found for heading, found in groups.items() if found}


__all__ = ["disabled_command_groups", "disabled_commands", "register_all"]
