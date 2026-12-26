# Bot Patch Notes

The newest bot changes appear first. `/patch-notes` shows the five newest entries.

## 2026-12-25

- 05:06 PST — Commands have fewer options: `match_id`, `position`, `round_sessions`, `account` and `days` are gone. Switch accounts from the dropdown on the post, and pick the `/lp-graph` time range, from 1 day to this season, from its Range dropdown.
- 05:06 PST — `/winrate` now has one `queue` option, which includes Normal (Draft), ARAM and Arena. `champion` and `role` now also work with `teammate` or `group`.
- 05:06 PST — Ranks that change without a game, such as from LP decay, are now corrected when the bot starts.

## 2026-12-24

- 19:09 PST — `/winrate` is back. It shows one player's win rate, two players together with `teammate`, or groups of three to five with `group`.
- 13:30 PST — `/help` now covers League and TFT, with buttons to switch. `/channel set` and `/channel remove` choose or turn off the announcement channel. Existing channels stay set.

## 2026-10-12

- 17:38 PDT — Added `/daily-recap` to show the last fully posted daily recap for this channel or server’s announcement channel, with pages for longer recaps.
- 17:32 PDT — Added records for exact groups of three to five tracked players, linked teammates, and saved partymates, with win rates, roles, and champion lineups. They are now in `/winrate` with `group`.
- 17:32 PDT — Added daily recaps in announcement channels at 4 a.m. Pacific, covering the previous 4 a.m.–4 a.m. gaming day with player records and recorded LP changes. Recap collection starts when enabled; unavailable results stay out of win/loss totals.
- 17:18 PDT — Updated champion icons across commands and announcements: Ryze uses :ceg:, Yone :yikes:, Aatrox :bruhh:, and Viego :unlucky:.
- 17:09 PDT — Arena charts use team colors again, matching the team heading markers while retaining placement labels and gold tracked-player outlines.

## 2026-10-06

- 01:25 PDT — Added party tracking: repeated teammates can be saved as inferred partymates on their third live game together, after two qualifying same-team games in the same queue within seven days. Partymates have bold names with 👥 in `/match`, `/live-game`, and automatic announcements, and remain saved beyond the seven-day window. Tracked players and linked teammates share the ⭐ marker.

## 2026-10-05

- 13:40 PDT — Fixed teammate tracking, including linked teammates missing from ARAM: Mayhem summaries.

## 2026-09-20

- 01:00 PDT — Moved the bot to Oracle Cloud for continuous 24/7 hosting.

## 2026-09-18

- 04:57 PDT — Added champion records by role, now in `/player roles`.
- Added `/patch-notes` to show recent bot changes from this maintained list.
