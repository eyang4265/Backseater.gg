"""Group pages for ``/winrate group:``, with buttons that work for 24 hours."""

import discord

from .account_switch import refresh_switch
from .command_directory import _chunks
from .shared import remember_view_state
from ..paginator import Paginator
from ..queues import queue_name
from ..winrate_view import record_embed

VIEW_KIND = "winrate_groups"
GROUP_SIZES = {"Any size": None, "3 players": 3, "4 players": 4, "5 players": 5}
ROLE_NAMES = {"TOP": "Top", "JUNGLE": "Jungle", "MIDDLE": "Mid", "BOTTOM": "ADC", "UTILITY": "Support"}


def group_records(rows, names):
    """Reduce party records to the few values a page shows, ready to be saved as JSON."""
    groups = []
    for row in rows:
        lineup, lineup_games = row.lineups.most_common(1)[0]
        champions = dict(lineup)
        roles = {player: counts.most_common(1)[0][0] for player, counts in row.roles.items()}
        groups.append({
            "queue": queue_name(row.queue_id), "games": row.games, "wins": row.wins,
            "lineup_games": lineup_games,
            "players": [[names.get(player, "Unknown player")[:100],
                         "" if roles[player] == "Unknown" else ROLE_NAMES.get(roles[player], roles[player]),
                         champions[player][:100]] for player in row.roster],
        })
    return groups


def group_embed(groups, title, note="", page=0, pages=1, filters=""):
    """Show one group, keeping each player's name, role, and champion on one line for phones."""
    if not groups:
        embed = record_embed(title, filters, 0, 0)
        if note:
            embed.set_footer(text=note)
        return embed
    group = groups[0]
    games, wins, players = group["games"], group["wins"], group["players"]
    line = " · ".join(filter(None, (f"{len(players)} players", group["queue"], filters)))
    embed = record_embed(title, line, games, wins)
    count = group["lineup_games"]
    heading = f"Most-used lineup ({count} game{'' if count == 1 else 's'})"
    if any(role for _, role, _ in players):
        heading = f"Most-played role · {heading}"
    escape = discord.utils.escape_markdown
    lines = [f"**{escape(name)}** — " + " · ".join(escape(part) for part in (role, champion) if part)
             for name, role, champion in players]
    for index, chunk in enumerate(_chunks(lines)):
        embed.add_field(name=heading if index == 0 else "\u200b", value=chunk, inline=False)
    embed.set_footer(text=" · ".join(filter(None, (f"Group {page + 1}/{pages}", note))))
    return embed


class WinrateGroupsView(Paginator):
    """Page through saved group records; any reader may use the buttons, also after a restart."""

    saved_kind = VIEW_KIND

    def __init__(self, groups, title, note="", page=0, account_switch=None, filters=""):
        super().__init__(groups, author_id=0, page_size=1, timeout=None,
                         render_page=lambda items, number, pages: group_embed(items, title, note, number, pages, filters))
        self.title, self.note, self.account_switch, self.filters = title, note, account_switch, filters
        self._use_fixed_ids("winrate:groups")
        self.page = min(max(page, 0), self.max_page)
        self._sync_buttons()

    def state(self):
        """Return the saved groups and the page on screen."""
        return {"groups": self.items, "title": self.title, "note": self.note, "page": self.page,
                "filters": self.filters,
                **({"account_switch": self.account_switch} if self.account_switch else {})}

    async def _go_to(self, page, interaction):
        """Acknowledge first, then show and save the page."""
        await interaction.response.defer()
        self.page = min(max(page, 0), self.max_page)
        self._sync_buttons()
        await refresh_switch(self)
        await interaction.edit_original_response(embed=self.render(), view=self)
        await remember_view_state(interaction.message, VIEW_KIND, self.state())
