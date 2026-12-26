"""Pure player target value object shared by the commands."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Target:
    """The player a command should act on."""

    puuid: str
    server: str
    riot_id: str = "Unknown player"
    icon_url: str | None = None
