# `/match-history`

Shows your latest 10 League games, with results, a W/L record, and recorded
Ranked Solo/Duo LP changes.

A 0 LP change shows as `+0` on a win and `-0` on a loss. A remake counts as a win if it
gained LP and a loss if it lost LP; otherwise it is listed as a remake and left out of the
record.

Run `/match-history role:Jungle` for your latest Jungle games. Choose Top,
Jungle, Mid, ADC, or Support. The filter uses the player's recorded role on
Summoner's Rift and can be combined with `game_mode` and `champion`.

The command defaults to your linked account. Use `username` and optionally
`server` to choose another player. If the player has several linked accounts, the list and
record cover all of them, newest first, and each game names its account. A
Riot ID opens on one account, and the Account dropdown switches between
them with the same filters. To find up to 10 games in a role, the command checks
older pages of available Riot history as needed. A time limit or unavailable
match data can result in partial history. If Riot cannot be reached, your saved
games are shown and marked "Partial history".
