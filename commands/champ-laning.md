# `/player laning`

Show how often the player has more total gold than their direct role opponent at
15:00 on a selected champion, for every enemy champion faced.

Usage: `/player laning champion:<name> role:<role>`

Optional options: `queue`, `filter`, `server`, and `username`, as in
[`/player matchups`](champ-matchups.md). The table, role buttons, and pages work the
same way. Tied games and games without a usable 15-minute timeline are excluded.

The first table uses saved games. The scan then downloads the timelines still missing
for that champion, role, and queue, showing how many games are done, so a first run can
be slow. Later runs reuse them.

You can start one scan per 60 seconds across `/player laning`, `/player builds`,
`/player roles`, and `/winrate`, and only one at a time. The cooldown applies only after
a scan that gave a result.

To compare one match with the lane opponent, see [`/lane-compare`](lane-compare.md).
