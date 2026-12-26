# `/champ-roles`

Currently disabled: this command is not registered. Implementation and usage are retained for re-enabling.

Show the champions you have played by role, with champion icons, each champion's
record, and win rate. Champions with the most games appear first; the report
shows up to five per role. Names remain visible when an icon is unavailable.
Riot’s MonkeyKing appears as Wukong, with records combined under that name.
The player name and the report title link to their OP.GG profile.

You can start one report per 60 seconds across `/champ-roles` and `/champ-builds`.
Wait for your current scan to finish before starting another. Repeated calls
receive a private reply and do not start extra scans.

Usage: `/champ-roles [queue:<All SR|Ranked Solo/Duo|Ranked Flex>] [server:<platform>] [username:<League or Discord username>]`

The command defaults to your linked account and all standard Summoner's Rift
queues. It checks every game since patch 26.1, using saved matches where possible.
If Riot cannot be reached, it uses your saved games and says "Partial history".
Only games longer than 15 minutes with a recorded role count. The sample size is
shown in the report so short streaks are easy to interpret.

The shared 60-second scan cooldown applies only after a scan that gave a result.
The configured bot owner bypasses it.
The one-running-scan-per-user guard still applies to the owner.
