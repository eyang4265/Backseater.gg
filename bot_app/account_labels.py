"""How one person's linked accounts are named in dropdowns and suggestions."""

from __future__ import annotations

from collections.abc import Sequence

import discord

COMBINED_LABEL = "All Accounts"


def combined_name(main_riot_id: str) -> str:
    """Name all of one person's accounts in a post that adds them together."""
    return f"{main_riot_id} ({COMBINED_LABEL})"

def account_labels(accounts: Sequence[tuple[str, bool]]) -> list[str]:
    """Label ``(riot_id, is_main)`` rows as "Main: Name#Tag" or "Alt: Name#Tag"."""
    return [f"{'Main' if main else 'Alt'}: {riot_id}"[:100] for riot_id, main in accounts]


def account_options(
    accounts: Sequence[tuple[str, str, bool]], shown: str
) -> list[discord.SelectOption]:
    """Dropdown entries for ``(puuid, riot_id, is_main)`` rows, with ``shown`` selected."""
    labels = account_labels([(riot_id, main) for _puuid, riot_id, main in accounts])
    return [
        discord.SelectOption(label=label, value=puuid, default=puuid == shown)
        for label, (puuid, _riot_id, _main) in zip(labels, accounts)
    ]
