# `/champ-ranking`

Currently disabled: this command is not registered. Implementation and usage are retained for re-enabling.

Rank all tracked League players' champion records since **patch 26.1** by highest win rate.

Usage: `/champ-ranking [min_games] [queue]`

Example: `/champ-ranking min_games:20 queue:Ranked Solo/Duo` includes champions
with at least 20 Ranked Solo/Duo games since patch 26.1.

- Each row is a player–champion pair meeting the inclusive `min_games` threshold.
- `min_games` must be a positive integer; omitted, it defaults to **10 or more games**.
- `queue` defaults to `All Games`; select `Ranked` for Solo/Duo and Flex combined,
  or a named queue such as Ranked Solo/Duo, Ranked Flex, ARAM, or Arena.
  ARURF (900) and pick-your-champion URF (1900) are separate choices.
  Older URF matches recorded by Riot under 900 appear under ARURF.
- Games and win rates count only the selected queue scope, combining roles.
- Includes all qualifying champions for every tracked account. Ties in win rate use games played, then champion name and account ID.
- Shows aligned player, champion, win rate, W/L, and games columns with plain
  `#1` rank labels; anyone can use the page buttons.
- Fetches every Riot history page since January 1, 2026 for all tracked
  players, reusing cached matches and fetching missing details, without a game-count cap.
- Both cached and fetched matches must start within that window; undated matches
  are excluded. The window stays fixed for the duration of a scan.
- Riot may not provide every lifetime game. Partial histories and unavailable
  matches are disclosed; cached games still contribute if a request fails.
- Shows scan progress and updates the same message when finished, even for long
  scans. Only one `/champ-ranking` history scan runs at a time.
- Shared cache storage is indefinite; this report counts games from patch 26.1 on.
- Remakes count only when they changed your LP: a gain is a win, a drop is a loss.
- Duplicate matches, missing outcomes, and unavailable results are excluded.
- MonkeyKing is displayed and grouped as Wukong.
- Linked teammates and inferred partymates are included only if also tracked.

Results use concise embeds; usage and counting details remain in this help.
