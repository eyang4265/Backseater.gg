# /winrate

Usage: /winrate [username] [champion] [queue] [role] [server] [teammate] [group]

Every post shows the filters in use, then Win Rate, Record and Games side by side.

- `queue`: All Games (default), Ranked, Ranked Solo/Duo, Ranked Flex, Normal (Draft), ARAM or
  Arena. Ranked is Solo/Duo and Flex, without Ranked 5s. ARAM includes ARAM: Mayhem and ARAM Clash.
- `champion` and `role` are what the first player played, also with `teammate` or `group`.
- ARAM and Arena have no roles, so `role` is refused there. Arena is refused for groups.

## Two players

`/winrate teammate:<League or Discord username>` shows the games two players shared on the
same team, from saved matches.

- The first player defaults to your linked account; `username` and `server` choose another.
- In Arena, only games in the same Arena team count.
- Every saved game counts, including earlier ranked years. There is no scan or cooldown.

## Groups of three to five

`/winrate group:<Any size, 3 players, 4 players or 5 players>` lists the player's groups, most
games first, one per page. Add `teammate` to see only groups that include that player.

- Each page shows one group's record in one queue, then one line per player: name,
  most-played role, and champion in the most-used lineup. Modes without roles omit the role.
- Groups contain known players: tracked accounts, linked teammates, saved partymates, the
  selected player and the named `teammate`. A group of five never also counts as a trio or
  quartet, and playing together does not prove a premade.
- It reads every saved game, with no scan or cooldown.
- Arena, unknown queues, incomplete teams and unavailable results are excluded. Remakes count
  only by recorded LP.
- Anyone can use the page buttons for 24 hours, including across restarts.

## One player

Defaults to your linked account, all champions, All Games and All Roles.
All filters combine; unavailable outcomes are excluded. A remake counts as a win if it
gained LP, a loss if it lost LP, and otherwise not at all. Early surrenders count.

Game Duration and Completed Items buttons switch between win-rate graphs.
All Sides (default), Blue and Red buttons update the record and both graphs
from the same scanned history. Arena has no sides, so only All Sides counts it.
Duration shows games lasting at least 0, 5, 10, ... 60 minutes. Items shows
games ending with at least 0 through 6 completed items, excluding boots,
components, consumables and trinkets. Game counts appear above each graph point and win rates (two decimals) below;
empty samples are gaps. Items use final inventories, not inventory at a
particular minute. Unknown metadata does not establish completion.
The selected side record stays above the graph. Anyone can use the buttons.
Graph buttons work for 24 hours, including across restarts, without another scan.

A player with several linked accounts also gets an Account dropdown, which keeps the
filters, graph and side. An account the post has not shown yet needs a scan, under the
cooldown of whoever chose it. With `teammate` or `group` it changes only the first player
and needs no scan. Anyone can use it for 24 hours.

Ranked, Ranked Solo/Duo and Ranked Flex include only the current ranked year:
2026 from January 8, then 2027 from January 6, each at noon server time. All Games
uses all available history.
Riot history and retained cache are merged and deduplicated; failures mark
partial history. Long scans update a normal channel message, which shows the saved
record while older games are fetched.

One scan per user at a time and a shared 60-second cooldown apply across
`/winrate`, `/player roles`, `/player builds` and `/player laning`. The owner bypasses
the cooldown, but must still wait for an active scan to finish. A lookup or scan that fails
before giving a result does not start the cooldown.
