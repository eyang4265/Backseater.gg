# `/player matchups`

Show a selected champion's win rate against every enemy champion in the
invoking player's completed match history.

Usage: `/player matchups champion:<name> role:<role>`

Optional options: `queue`, `filter`, `server`, and `username`. Set `filter:true` to show only matchups above 1% usage. Results are
sorted by highest win rate.
For 15-minute gold leads instead of final results, use
[`/player laning`](champ-laning.md).
The required `role` selects the selected champion's role. The initial table
compares against enemies in every role. After the result appears, use the five buttons
for Top, Jungle, Mid, ADC, and Support to switch the enemy role. Large matchup lists include
Previous/Next buttons so every result stays within Discord's embed limits.
The first table uses cached matches, then refreshes after the Riot history scan
finishes if the message is still present. If Riot history is unavailable, the
refresh uses the games already gathered.
The role and pagination controls remain usable after a bot restart; restored
controls rebuild their inputs from saved games without scanning Riot. For a player who is not
tracked, the first click after a restart fetches the games again.
Anyone who can see the result can use these controls.

Results use concise embeds; usage and counting details remain in this help.
