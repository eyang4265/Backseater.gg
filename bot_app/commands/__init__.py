"""Slash-command registration.

Each module exposes a cog and a ``setup(bot)``; :func:`register_all` installs
them. Registration is an explicit call rather than an import side effect, so
nothing depends on modules being imported in a particular order.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from . import (
    add,
    admin,
    ai,
    champ,
    bestplayer,
    championrecord,
    buildstats,
    coachless,
    matchups,
    duo,
    emoji,
    dailyrecap,
    flake,
    flakerank,
    setchannel,
    unsetchannel,
    info,
    leaguecommands,
    mastery,
    msg,
    patchnotes,
    party,
    synergy,
    winrate,
    player,
    purge,
    rankings,
    registry,
    tftadd,
    tftcommands,
    tftlpgraph,
    tftmatch,
    tftmatchhistory,
    tftupdate,
    trends,
    updatepartymate,
    worlds,
    stats,
    bracket,
    setworldschannel,
)
from .match import setup_jungleproximity, setup_laning, setup_match, setup_timeline

if TYPE_CHECKING:
    import discord

LOGGER = logging.getLogger(__name__)

# Worlds command modules remain imported above for re-enabling; their setup
# functions are intentionally omitted while Worlds slash commands are disabled.
_SETUPS = (
    player.setup,
    registry.setup,
    add.setup,
    rankings.setup,
    setchannel.setup,
    unsetchannel.setup,
    champ.setup,
    bestplayer.setup,
    championrecord.setup,
    buildstats.setup,
    matchups.setup,
    coachless.setup,
    duo.setup,
    emoji.setup,
    party.setup,
    synergy.setup,
    winrate.setup,
    dailyrecap.setup,
    flake.setup,
    flakerank.setup,
    mastery.setup,
    setup_timeline,
    setup_jungleproximity,
    setup_laning,
    setup_match,
    leaguecommands.setup,
    tftadd.setup,
    tftcommands.setup,
    tftlpgraph.setup,
    tftmatch.setup,
    tftmatchhistory.setup,
    tftupdate.setup,
    trends.setup,
    info.setup,
    patchnotes.setup,
    admin.setup,
    ai.setup,
    msg.setup,
    purge.setup,
    updatepartymate.setup,
)


def register_all(bot: "discord.Bot") -> None:
    """Install enabled command cogs on the client; retain disabled Worlds modules."""
    for setup in _SETUPS:
        setup(bot)
    LOGGER.info(
        "Registered %d command modules",
        len(_SETUPS),
        extra={"category": "STARTUP"},
    )


__all__ = ["register_all"]
