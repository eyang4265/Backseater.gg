# `/matchhistory`

Shows your latest 10 League games, with results, a W/L record, and recorded
Ranked Solo/Duo LP changes.

Run `/matchhistory role:Jungle` for your latest Jungle games. Choose Top,
Jungle, Mid, ADC, or Support. The filter uses the player's recorded role on
Summoner's Rift and can be combined with `game_mode` and `champion`.

The command defaults to your linked account. Use `username` and optionally
`server` to choose another player, or `position:1-10` to select a player from a
slot in the latest match. To find up to 10 games in a role, the command checks
older pages of available Riot history as needed. A time limit or unavailable
match data can result in partial history.
