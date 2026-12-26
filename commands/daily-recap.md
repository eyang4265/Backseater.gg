# `/daily-recap`

Show the last fully published automatic daily recap. Run `/daily-recap` with no options.

- Three buttons switch pages; every recap opens on Solo:
  - **Solo**: League Ranked Solo/Duo.
  - **Flex**: League Ranked Flex, in the same layout.
  - **Other Games**: every other League mode, such as ARAM, ARAM: Mayhem, normals, Arena, and Clash.
- TFT is not counted. Players are listed only on pages where they have games.
  Recaps posted before the buttons keep their original pages and numbers.
- Uses the current channel's saved recap when available; otherwise uses this
  server's `/channel set` announcement route, or the fallback announcement channel
  if it belongs to this server. Available only in servers.
- Solo and Flex start with the day's total games and net LP; a match with several tracked
  players counts once. The side is green when net LP is up, red when it is
  down, and gold when it is 0 or unknown or there were no games.
- There, players are sorted by LP change, highest first; those without recorded LP go last.
- A square before the LP change shows the direction: 🟦 gained LP, 🟥 lost LP, such as
  `🟦 +38 LP`. A change of 0 or unknown LP has no square.
- They show one block per player, readable on phones: name and LP change, then the rank
  before their first game and after their last, such as `Plat III 47 LP → Plat II 9 LP`,
  then record and games, such as `5W 3L · 8 games`.
- When the saved ranks do not add up to the LP shown, only the final rank appears; an unknown
  final rank is left out. `Master+` covers Master, Grandmaster, and Challenger.
- On every page, the icon before a name is the champion that player played most in that page's
  games, or the latest one on a tie. It is left out when unknown.
- Games includes unavailable results; the record counts known outcomes. Unknown LP or
  records are left out.
- Other Games starts with the total games, then lists each player's games and how many
  were in each mode, such as `5 ARAM · 2 Normal (Draft) · 1 Arena`, most games first.
- Player blocks show summoner names without Riot tags.
- A remake counts as a win if it gained LP and a loss if it lost LP; otherwise it is left out.
  A single 0 LP game shows `+0` for a win and `-0` for a loss; a total of 0 over several games shows `+0`.
- Pages with more than eight players add First/Prev/Next/Last buttons for that page.
  Anyone can use the buttons on automatic recaps and command replies. They work
  for 24 hours, including across bot restarts.
- Recaps post at 4 a.m. Pacific and count whole play sessions of every League mode, including ARAM:
  - A break of 1 hour or more between games ends a session.
  - A session is never split. One that starts before 3 a.m. counts in full for the day that is ending, even past 4 a.m.;
    one that starts at 3 a.m. or later counts for the next day. Players of one match can be in different recaps.
  - While someone is still in a session of that day, the recap waits until they have stopped for an hour, until 4 p.m. at the latest.
  - A game whose result arrives after the recap is counted in the next one.
- If no recap has posted yet, the command explains that the first is pending.
- The latest recap survives restarts; journal events and receipts are retained indefinitely. A partially posted
  newer recap does not replace the last complete one.

Results use concise embeds; usage and counting details remain in this help.
