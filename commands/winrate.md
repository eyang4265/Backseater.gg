# /winrate

Usage: /winrate [username] [champion] [queue] [role] [server]

Defaults to your linked account, all champions, All Games and All Roles.
All filters combine; remakes and unavailable outcomes are excluded.

Game Duration and Completed Items buttons switch between win-rate graphs.
All Sides (default), Blue and Red buttons update the record and both graphs
from the same scanned history. Side is no longer a slash-command option.
Duration shows games lasting at least 0, 5, 10, ... 60 minutes. Items shows
games ending with at least 0 through 6 completed items, excluding boots,
components, consumables and trinkets. Game counts appear above each graph point and win rates (two decimals) below;
empty samples are gaps. Items use final inventories, not inventory at a
particular minute. Unknown metadata does not establish completion.
The selected side record stays above the graph. Anyone can use the buttons.
Saved reports and graph selections survive restarts without another scan.

Ranked, Ranked Solo/Duo and Ranked Flex include only the 2026 ranked year,
from January 8 at noon server time. All Games uses all available history.
Riot history and retained cache are merged and deduplicated; failures mark
partial history. Long scans update a normal channel message.

One scan per user at a time and a shared 60-second cooldown apply across
/winrate, /buildstats and /championrecord. The owner bypasses the cooldown,
but must still wait for an active scan to finish.
