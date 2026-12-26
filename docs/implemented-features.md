# Implemented feature reference

Current behavior supporting the summaries in [AGENTS.md](../AGENTS.md) and
[CLAUDE.md](../CLAUDE.md). Read the relevant section before changing a subsystem.
Maintain this reference with behavior changes; keep historical debugging accounts
in commits. The protected hard rules remain in the root instruction files.

## League announcements and persistent controls

### Completed matches

- `/match` and automatic announcements use the shared completed-match
  pipeline in `bot_app/announce.py`. It has no queue filter: all completed games
  are eligible, including non-ranked, rotating, custom, and unknown queue ids.
  Completed matches, live lobbies, and match history use shared queue labels
  from Riot and League client data. Unknown IDs retain a numeric fallback.
  Only `queues.RANKED_QUEUE_IDS` (Solo/Duo 420, Flex 440) trigger ranked LP lookups
  and rank-history writes. Processing is chronological against one permanent
  global ledger of completed match ids, so shared games are stored once and an
  account change cannot make an old game new again. Registration seeds recent
  ids into the same ledger without backfilling announcements. Legacy per-player
  histories migrate into it before their duplicate lists are cleared.
  Spectator lobby ids supplement the by-PUUID Match-V5 history for modes with
  limited completed-match coverage, including ARAM: Mayhem (2400), Clash (700),
  and ARAM Clash (720).
  After Spectator confirms one of these lobbies ended, a Match-V5 `403 Forbidden`
  (or `404 Not Found` for Clash) produces a one-time shared completed-game notice stating that the game finished
  and detailed results are unavailable. Finished Mayhem and Clash embeds use purple,
  including unavailable-result notices and all completed display modes. The notice reuses the stored live-game
  player/champion summary and team columns. It shows the elapsed time from the
  stored game start to the 403, minus two minutes and floored at zero, as
  `(~Nmin)` to compensate for polling delay, while omitting seconds, the stale
  relative start time, and invented match statistics. Finished notices show a
  Discord relative end timestamp using the saved completion-detection time. Active lobbies never
  produce a finished notice; Mayhem `404` responses remain retryable. Successful
  Match-V5 payloads retain their real results, statistics, and controls.
  Explicit `/match` and `/live-game` lookups include every registered tracked
  participant present, so summaries, bold rows, and gold chart highlights stay
  consistent with automatic announcements; an explicitly selected unregistered
  player is included too.
- Completed-match header scores list blue-team kills before red-team kills,
  regardless of the tracked player's side or result. Arena omits the score: Riot's two
  sides there each add several separate teams together.
- Embeds show team columns, tracked-player highlights, duration, and a relative
  end timestamp. The tracked-player summary lists players Top to Support, using
  the team columns' roles, and omits K/D/A. Modes where Riot reports no roles
  (ARAM, Mayhem, Arena) keep registration order. Team rows use `name (K/D/A)`, omitting
  the former centered-dot separator to reduce wrapping in the two-column layout.
  `/match` fills each summary line's rank and LP change from the standing saved for that
  ranked game. New rank-history points also keep season `wins` and `games` for that win rate;
  older points lack them, so only a player's latest recorded ranked game shows it. Nothing is backfilled.
  Completed summary lines never show a `#tag`; a line that would still wrap shortens only
  the name. Rank, LP, win rate, LP change, and markers always stay, and OP.GG links use the
  full Riot ID. Unavailable-result notices keep the saved live text, tags included.
  Outside Arena, a name too wide for one line (estimated pixels) is shortened with `…`, keeping markers,
  K/D/A, and any `#tag` for duplicate names; Rank and Mastery views are unaffected.
  Right-to-left names are isolated from both the champion icon and Latin stats,
  keeping all three in their intended order. Arena queues 1740 (Bravery 3v3)
  and 1750 (3v3) use team-aware layouts with concise `Team 1`, `Team 2`, etc.
  headings. Completed-match
  Players, Ratings, and Items views prefix each team with a distinct color marker
  and list teams by ordinal placement (`1st`, `2nd`, etc.), best finish first;
  live-game announcements keep the headings uncolored. Live lobbies and the completed
  Players, Ranked Solo, and Mastery views show each team's average rank on the line below
  the heading (`Plat I · 77 LP`, or `Unranked`). Completed Arena players take two lines,
  the name and then `K/D/A` without parentheses followed by any marker, so player rows
  line up across teams. Ranked Solo has no K/D/A and keeps one line per player.
  Rank displays include Solo/Duo win rates and replace player names, omitting the
  K/D/A suffix while ranks occupy that column.
  Displayed Emerald standings use `Em` to keep rank labels compact.
- Top featured-player summary lines append 🔥 (`:fire:`) for three or more
  consecutive wins or 🥶 (`:cold_face:`) for three or more consecutive losses
  across League queues. Completed views include the selected match; live views
  check three completed results before the lobby started. History comes from
  Riot's consecutive match IDs, with cached match payloads and a five-minute
  marker cache. Later games never affect historical views. Remakes, missing
  results, insufficient history, and API failures omit the marker. ARAM: Mayhem,
  Clash, and ARAM Clash never show streak markers in live or completed summaries; finished notices
  also remove markers from older stored live summaries. Display/chart controls
  preserve this text.
- Ranked promotions append 🎉 and demotions 📉 to the top completed-player
  summary in place of 🔥/🥶. Moving up/down a division or tier qualifies,
  including apex tiers; LP-only
  gains/losses, placements, resets, remakes, and ambiguous multi-game rank changes do
  not. Rank snapshots must differ by exactly one completed ranked game.
  The poller supplies attributable before/after snapshots and stores a
  promotion/demotion flags on the match's rank-history point, so later `/match`
  views and persistent controls retain the cue. Missing historical evidence
  omits the rank-change emoji.
- Top featured-player summaries append 🖐️ after the player name when that participant's
  Match-V5 `pentaKills` is positive. One marker covers any number of pentakills
  in the selected match and coexists with streak/rank-change icons. It applies
  to all League queues with available results, including Mayhem and Clash;
  missing statistics and unavailable-result notices never invent a pentakill.
  Shared `/match`, automatic announcements, display/chart controls, and saved
  views retain the same summary.
- Linked teammates present in a lobby appear in shared live and completed summaries
  in every queue, including Mayhem, and in `/live-game` and `/match` selections.
  Live team rows highlight them too. They never initiate polling; missing ranked
  data does not exclude them from summaries.
- Ranked teammate LP is snapshotted when a shared live lobby is first announced.
  When that lobby later surfaces through a tracked account's completed-match poll,
  the shared match announcement includes the teammate's current rank and LP change.
  Teammates still never initiate match polling or announcements themselves.
- Display choices are Players, Ranked Solo, Ratings, Items, and Mastery; Flex
  and Clash replace Ranked Solo with Ranked Flex and add Solo Rank. Mastery reuses the
  same player/champion data from an earlier live announcement when available,
  otherwise fetching on demand. Ratings and Items retain the completed-match
  header and tracked-player summary above their columns, including after chart
  changes; Ratings retains the outcome color (purple for finished Mayhem/Clash) as well.
- Chart choices are Damage Done, Gold Graph, Gold Difference Graph, Jungle
  Proximity, Damage Taken, Healing and Shielding, and Vision Score. Display changes
  retain the selected chart, including Items and Ratings; each mode retains
  Display/Chart controls. Jungle Proximity changes only the chart, preserving the
  selected columns, and shares `jungle_proximity_render` with the standalone command.
  Arena metric charts use borderless solid colors matching the team heading
  markers (1st to 8th: 🔵 🟠 🟢 🟡 🟣 ⚪ 🟤 🔴; both come from `ARENA_TEAM_STYLES`), center each ordinal inside its bar with contrasting text, and retain
  the tracked player's gold outline and ordinal legend labels.
- Items render blue/red name/items columns with seven core icon slots for ADCs
  and six for other roles (⬛ for empty slots), followed by the trinket. They
  retain the base win/loss color (purple for finished Mayhem/Clash).
  The final inventory is authoritative. If an ADC/BOTTOM boot is absent, timeline
  purchase history supplies the latest still-held boot: sales and undo events clear
  it, while a bot-lane role-quest `ITEM_DESTROYED` preserves it because the boot moves
  into a dedicated quest slot. Detection uses Data Dragon metadata plus conservative
  IDs, including boots `3008`/`3172`; Manamune `3004` is not a boot. Missing metadata
  or emotes still allow a name or 🥾 fallback. Stormrazor (`3097`, and older
  `3095`) keeps its name when absent from Data Dragon. Older `3095` match slots
  use the configured `3097` emoji when available; the legacy `Stormrazer`
  spelling also resolves. Text is the fallback when neither emoji exists.

Automatic completed ARAM (450) and ARAM: Mayhem (2400) announcements are
deleted one hour after posting, including unavailable-result finished notices.
Clash (700) and ARAM Clash (720) finished announcements retain their duration
and are not automatically deleted. Manual `/match` responses remain. Deletion uses Discord client
timers; a bot restart cancels pending deletion timers.

### Live games and lifecycle

- `/live-game` and automatic lobby announcements share team columns, player/champion
  rows, inferred positions, ranks/win rates, duration, and a relative start timestamp.
  Ranked Solo/Duo and Flex predict one role per teammate using Smite and champion-role
  frequencies learned from the last 90 days of cached ranked results. The model gives
  games a 30-day half-life, skips remakes and incomplete role labels, and refreshes
  from the existing cache every five minutes when used. Champion tags fill gaps in
  the data. Saved live predictions stay fixed across display toggles and are
  compared with Riot's completed role labels when the same roster is available.
  The tracked-player summary uses the same estimated roles as the team columns:
  blue then red, each Top to Support. This covers every Summoner's Rift queue with
  roles; ARAM, Mayhem, Arena, and URF keep their existing order.
  Ranked Solo/Duo shows each featured player's current tier, division, and LP
  beside their champion in the summary. Players without a Solo/Duo entry show
  `Unranked`. A failed rank lookup leaves the player's champion line intact.
  Mayhem, Clash, and ARAM Clash omit elapsed timers and streak icons, showing
  `<queue> — Live Game` without a parenthesized duration; their relative start
  timestamps remain available. Every other live game, including TFT, omits the
  timer while Riot's game clock is zero or negative (the lobby is still loading).
  Right-to-left player names are isolated from their champion icons so Discord's
  bidirectional layout keeps the icon at the start of each row.
  One automatic announcement is emitted per shared lobby. The persistent Display
  dropdown replaces names with ranks or champion mastery; Flex and Clash offer separate
  Flex Rank and Solo Rank choices. Unavailable Clash results retain Players,
  Flex Rank, Solo Rank, and Mastery controls using the saved lobby. Ranks never appear in a separate bottom block.
- Automatic live posts are recorded by `platform:gameId` through
  `store.remember_live_game_message` in private runtime storage. Their shared
  announcement payloads are stored under the same key until cleanup, preserving
  the Spectator participant, champion, queue, and tracked-player data needed for
  a Mayhem/Clash completion notice when Match-V5 denies the finished result.
  `tracker.poll_and_announce` deletes the live post immediately before the completed
  announcement. `poll_live_games_and_announce` also sweeps ended or dodged lobbies
  through `announce.delete_live_game_messages`. `collect_new_live_games` retires
  stored keys when a successful `active_game` response confirms no game; a failed
  request is not evidence that a lobby ended. `/live-game` responses are never
  recorded for this cleanup or auto-deleted.
  Newly ended live posts remain recorded for one additional polling interval so
  the completed-match poller can retry their direct Match-V5 id before cleanup.
- The completed-match poller does not request a result while Spectator confirms the
  game is running. It asks for up to three polls after the lobby ends, and also
  when the live record is unconfirmed for two polling intervals, after a restart,
  or live for over an hour. Clash is always requested because its results may be
  missing from match history. Finished games listed in history are always fetched.
- Tracked players sharing a lobby are checked through one of them. The live poller
  asks for one player per known group and accepts everyone the lobby lists; players
  who are hidden, missing from it, or whose representative failed or left are asked in
  the same poll. While that lobby is confirmed running, one player's match history,
  rotating each poll, stands in for those read successfully at least five minutes after
  it was first seen. When a result appears, every tracked player in it has their history
  read before LP is attributed, and all of them join the one post; LP stays blank for a
  player added this way whose earlier games are unknown. Queues outside
  `STAY_TO_END_QUEUE_IDS` (Arena, Swarm, bots, custom, unknown) and Clash histories are
  checked player by player. A restart clears this evidence.
- Announcement channels are configured per guild with a mandatory global fallback,
  guild membership routing, cached batch lookups, and conservative treatment of
  transient Discord failures.

### Inferred partymates

- Shared `format_live_game` admits inferred partymates on their third same-team
  game: two prior completed games in the same queue within seven days plus the
  current live lobby. The prior games must be at least half of each player's
  last ten cached non-remake games before the lobby began. Completed-match
  views retain saved markers but never admit new identities.
  Mayhem (queue 2400) requires three distinct observed same-team live lobbies,
  including the current one, within seven days and at least half of each
  player's last ten observed lobbies. Finished results/notices never count.
  Platform/game IDs deduplicate repeated polls and `/live-game` calls; the
  separate SQLite history survives restarts and does not create match results
  or statistics. Missing platform, game ID, or timing skips observation.
- Detection uses the existing SQLite match cache without extra Riot requests.
  Bots, custom games, unknown teams/timing, and Arena are excluded. Missing
  cached evidence does not establish solo play. There is no separate
  **Possible premades** section or confirmed party-size claim.

- Qualifying pair members outside the tracked/teammate registries are merged into private
  `data/partymates.json`, keyed by PUUID with `server` and full `riotId`, using
  the same identity layout as `teammates.json`. Optional existing Discord IDs
  and known Riot IDs survive incomplete later payloads. Entries accumulate as
  historical inferred identities, not confirmed current party membership.
  Unknown platform skips saving rather than guessing a server. Concurrent
  writers merge atomically and unchanged lookups do not rewrite the file;
  storage failures leave the announcement usable.
- Partymates exclude tracked and teammate PUUIDs on reads, saves, and detection
  merges. Saving a League tracked account or teammate also prunes matching stored
  partymates; legacy overlaps are hidden immediately and removed on the next merge.
  `/account list` additionally excludes identities shown in either earlier section.
  Tracked accounts use ⭐, linked teammates ⭐, and saved partymates 👥
  beside their names in shared match/live rows and `/account list`. If an identity
  overlaps, tracked status takes precedence. A tracked player with no other
  tracked, teammate, or saved partymate on their team uses 😢 instead of ⭐.
  This means no known queue companions, not confirmed solo queue; opponents
  do not count. Bots, unknown queues/teams, and Arena skip the lonely marker.
  Name, rank, and mastery modes share it across commands and announcements.
  Saved partymates are bold, including
  rank and mastery modes. They retain this marker
  after detection evidence ages out. Partymates do not initiate polls or change
  player lookup; tracked and teammate identities remain excluded.

- When exactly two participating players would show ⭐ after solo/five-stack
  overrides, both use 🫂 (`:people_hugging:`) instead. Count tracked and linked
  teammate identities once per game; saved partymates retain 👥. This applies
  to shared live/completed rows in name, rank, and mastery modes.

- Ranked 5s (710), Clash (700), and ARAM Clash (720) never show 🤡.
  In other eligible queues, a full five-player team uses 🤡 instead of its registry, lonely, or repeat
  markers immediately when all five are tracked, linked teammates, or saved
  partymates on the same team. This overrides ⭐ even without cached history.
  Ranked Flex (440) also marks all five when exactly four are known and one is
  unknown, without history or adding the fifth to partymates. In a live Flex game,
  a full team with exactly one tracked player and three or four 👤 teammates (that
  player's allies in their previous game) also counts as a five-stack, whoever the
  fifth is. So does a full team with exactly two tracked players and three 👤
  teammates, each an ally in either tracked player's previous game.
  Linked teammates and saved partymates do not count toward the three.
  This guess saves no partymates and makes no Riot requests. Completed matches do not
  use it. Other queues retain
  the five-known-player rule. Otherwise all five must share the same two prior completed games in that queue
  within seven days and those games comprise at least half of each member's last
  ten cached games. Mayhem requires three shared observed live lobbies through
  the selected game's start. Overlapping qualifying pairs alone do not suffice
  for unknown identities. Missing evidence for unknown players, bots, unknown teams,
  and Arena skip detection. This is inferred, not a confirmed Riot party roster.
  Both shared surfaces and name/rank/mastery modes use the same read-only check;
  existing bolding remains unchanged.

- Shared live/completed player rows append 👤 for a prior ally currently on the
  same team again and 😈 for a prior enemy currently opposing the selected or
  tracked player again. The marker uses only each selected/tracked player's
  immediately previous cached match or observed live lobby before this game's start. Older encounters
  never contribute; cached history may be incomplete.
  Blue/red side changes do not change the relationship. 🔄 marks a previous
  ally now opposing you or a previous enemy now allied with you. Multiple
  selected/tracked players can contribute different cues from their respective
  previous games.
  ⭐/👥 registry markers override all three encounter cues in name,
  rank, and mastery modes and do not add players to any registry. Arena, bots,
  unknown teams/queues/timing, the selected game, and future games are excluded.
  Normal live lobbies now persist distinct encounter observations too; repeated
  polls/views count once. Missing evidence shows no encounter marker.

### Persistent interactions

- Match/live-game, `/player builds`, `/player matchups`, and `/player laning`
  controls and Account dropdowns survive restarts and expire 24 hours after the post was made, not after
  the last click. The same applies to `/winrate`, `/trends`, `/tft-match`, and recap
  pages. A click on an older post answers privately that its controls expired, and a
  click on a removed command's button answers that the command was removed.
  Async startup restores them from incrementally updated SQLite records even when
  slash-command sync fails. Existing JSON view state is imported on first use.
  Startup registers one handler per control; a saved message's record is read from
  SQLite when someone uses it, so startup time does not grow with old posts. A newer post
  whose record is missing answers privately that it can no longer be used.
  `/match` and `/live-game` persist through the same path as automatic announcements.
  Champion-history state stores its compact aggregate report; counter-history state
  stores only query inputs and reloads cached matches lazily after acknowledgement.
- Riot calls and chart rendering happen after acknowledgement. Immutable timelines
  and bounded chart bytes are cached, and display-only changes preserve unchanged
  chart attachments.

### Worlds esports announcements

Worlds slash commands `/worlds`, `/stats`, `/bracket`, and `/set-worlds-channel`
are disabled in command registration and hidden from help. Their modules and
usage guides are retained for re-enabling. All three automatic Worlds pollers
(results, daily schedules/start pings, and schedule-post refreshes) are disabled
at startup. Saved data and routes remain intact; shared `/channel set` and
`/channel remove` routing remains available. The descriptions below document the
retained implementation.

- Worlds schedules/results, player statistics, live records and damage
  charts display directly without spoiler formatting. `/bracket` also shows its
  image directly. Current automatic schedules and recent result posts migrate
  in place when the rendering version changes.
- `/stats` (no options) opens directly to Game 1 of the latest played Worlds
  series from the current year. Its dropdown lists matchups and Pacific dates, newest first, with
  menu pages beyond 23 series (Newer series at the top, Older series at the bottom).
  Selecting a series resets to Game 1; buttons
  include only played games. No date tabs, schedule rows, or back button appear.
  `WorldsStatsView.render_game` reuses `game_stats_embed` and the announcement
  chart renderer for initial sends and subsequent edits. Saved stats are reused;
  missing stats are requested after acknowledgement; winners use saved data. Series/game
  changes replace attachments, removing charts when unavailable. Controls expire
  after 30 minutes; no played series shows a concise empty status.
  `/worlds` keeps date schedules/results without the stats picker.
  `worlds_history` saves all played current-year Worlds series to private
  `data/worlds_history.json`. The full-year official history query refreshes at
  most hourly, splitting saturated date ranges to avoid truncated pages; fresh
  30-second schedule data merges in without regressing saved scores. Archived
  series survive restarts and refresh failures. A failed first complete history
  fetch returns unavailable rather than silently presenting a partial list.
  Final player stats (`data/worlds_stats/`) and winners
  (`data/worlds_game_details/`) persist independently and are reused on selection;
  missing stats are fetched on demand, rather than prefetching every game's stats.

- Automatic Worlds results post the cumulative score after each completed game
  and the final series score, without player stats, charts, or game tabs. Series-start
  alerts and intermediate score posts are deleted after the final result is delivered. `/stats` retains manual
  player K/D/A tables, damage-share charts, and game selection; automatic results
  are never enriched or upgraded into stats messages.
- Completed esports game IDs/numbers are retained from the schedule/live feeds.
  Timestamped `window` and `details` requests must supply a `finished` window and
  a detail frame at exactly the same timestamp, matching game/match/team IDs,
  ten unique players, synchronized K/D/A, and complete finite team damage shares.
  Default feed requests return opening frames and are never used as final stats.
  Only validated final snapshots are cached under private `data/worlds_stats/`.
- Final stats are fetched and cached on demand through `/stats`; the automatic
  announcement poller does not fetch or publish player statistics. Delivery
  receipts persist in private `data/worlds.json`; historical series stay silent.
- `/channel set [channel] [type]` and `/channel remove [type]` (Manage Server, or
  the bot's owner in any server whatever their permissions there)
  offer Tracked Players, Worlds, and Both. Set defaults to Tracked Players and
  the invoking channel; remove defaults to Both. While `worlds` is in
  `commands/disabled.py`, both offer and default to Tracked Players only, the
  `/channel` guide leaves Worlds out, and saved Worlds routes are kept. Tracked Players includes automatic
  player matches/live games and recaps; Worlds includes schedules/start/final
  alerts. Both sets or disables both families. Single-family changes preserve the
  other family; an inherited Worlds route is pinned before changing/removing a
  configured player route. Worlds/Both setting checks numbered-post permissions.
  `/set-worlds-channel` remains a Worlds-only shortcut. Selected removals clear their
  routes and persist independent player/Worlds opt-outs in private
  `data/announcement_preferences.json`, preventing fallback destinations from
  restoring unwanted posts. Shared publishing filters enabled server routes
  while collection remains active for other servers. The recap poller and both
  Worlds pollers honor the same opt-outs. Other servers and manual replies are
  unaffected. Set commands re-enable only their selected families. Guild removal clears the
  saved opt-outs. Public channel commands live in their own named modules;
  shared route updates live outside command handlers.
- Public `/set-worlds-channel [channel]` (Manage Server) saves a dedicated Worlds
  destination in private `data/worlds_channels.json`, defaulting to the invoking
  channel. Permission checks require View Channel, Send Messages, Embed Links,
  Add Reactions, and Read Message History. Both Worlds pollers share the same
  resolver: each server's override replaces its regular and fallback Worlds
  destinations while player match/recap routing stays unchanged. Unconfigured
  servers retain their existing routes. Route writes are serialized, and guild
  removal clears both general and Worlds settings.
- Changing the route after 04:00 posts today's numbered schedule in the new
  channel on its next poll; users subscribe on that new post. Old-channel
  reactions are not transferred. Existing posts remain; an ongoing series may
  get a new-channel live notice, but completed history is seeded without spam.
  Manual `/worlds` and `/bracket` replies still use the invoking channel.
- Schedule rows and series announcement footers show the entering Swiss record
  bracket (for example `Swiss · 2-2 Bracket`) or `Quarterfinal`, `Semifinal`, or `Final`.
  Series-start descriptions show the same label. Swiss records count completed
  series, never individual games, and remain the pre-series record after results.
  Recent feeds are enriched with saved current-year history or an hourly cached
  official full-year lookup; incomplete history omits the record rather than guessing.
- Worlds start and final announcements use Riot's full official
  team names with the configured custom team logo before each name. Schedules
  and Past Results keep compact team codes with the same logos. Named emoji lookup
  maps TLAW to TL, TES to TOP, and GEN to GenG; other codes use their matching
  emoji names. Missing/unavailable icons fall back to plain team text. Bracket
  images continue using the source's official names and downloaded team logos.
  `/emoji` and its docs list these team-logo meanings and aliases.
- At 04:00 America/Los_Angeles, a separate minute poller posts the shared
  `/worlds` schedule in every resolved Worlds channel, once per local
  day. After downtime or initial deployment it catches up today's post after
  04:00; it never backfills previous days. Automatic posts show only today's
  series; off days show a brief no-games-today status. Manual `/worlds` still
  includes the next game day. Existing daily posts are edited in place when
  migrating to the today-only layout, preserving their reactions/subscriptions.
  Today's series are marked 1️⃣–9️⃣/🔟 in chronological order and matching reactions
  are added to the message; next-day series have no subscription numbers.
- Reacting subscribes to that specific series' live-start alert in the same
  channel. Removing the reaction opts out. Subscribers are fetched from Discord
  when the series goes live; bots are ignored and only those user mentions are
  allowed. No roles, reaction event handlers, or privileged intents are required.
  The bot needs Add Reactions, Read Message History, View Channel, Send Messages,
  and Embed Links. Start pings follow confirmed live status, never the schedule
  time alone. Score/final announcements do not ping subscribers.
- Private `data/worlds_schedule.json` stores per-day message IDs, stable
  number-to-series IDs, and reaction setup progress for fourteen days. Daily
  delivery and partial reaction setup resume after restart without reposting;
  deleted schedule posts are not recreated and cannot supply subscriptions.
  Large subscriber groups split into mention batches with persisted progress;
  failures retry unsent batches. As with other Discord sends, a crash after
  sending but before saving its receipt can repeat a delivery. Overflow schedule
  pages use acknowledged page controls in the same message (30-minute timeout).
- Public `/bracket` (no options) renders the current Worlds stage as a PNG. Swiss:
  five rounds grouped by entering series record, team logos/names, game scores,
  winner highlights, and advancing/eliminated teams with series W/L. Undrawn
  matchups remain TBD. It uses the latest tournament with Swiss events and
  requires all eight opening matches and consistent series records; partial
  history fails with a concise status. Optional logos use cached Riot-hosted
  images with neutral-circle fallbacks. It defers before data, logo, and rendering
  work; the command refreshes on each invocation and has no watch or title links.
  After Swiss finishes or a knockout series starts (including its scheduled
  start), it switches to four quarterfinals, two semifinals, and one final in a
  connected tree. Future knockout fixtures alone do not hide active Swiss.
  Published participants/scores/logos populate cards; unassigned slots stay TBD.
  Connections between known matches require shared published participants;
  no downstream pairing or advancement is invented from chronological order.
  Both stage selection and rendering use the latest tournament in the feed.
- Public `/worlds` (no options) shows the full Pacific-date schedule for today
  and the next date with games, including completed results, live scores,
  scheduled/awaiting-start statuses, best-of formats, stages, local Discord
  start times, and future countdowns. Off days show an empty today plus the full
  next game day; earlier-day series still live get an additional schedule.
  Undrawn matchups remain TBD in schedules and stay excluded from announcements
  and bracket reconstruction. Rows split into aligned inline columns/pages before
  embed limits. Manual `/worlds` initially shows Today, with buttons ordered Past Results, Today, then the next
  game date as buttons switching the same message. Adjacent dates use Tomorrow/Yesterday; other dates retain weekday labels. Only
  the selected day is visible. Past Results shows every series from the latest
  Pacific match date strictly before today, including unfinished series and
  skipping off days; no past date shows a brief empty status. Date changes reset overflow pages; buttons defer
  before editing. Manual schedules refresh scores/status on the adaptive cadence below using direct
  channel edits, preserve the selected date/page, and retain persistent date controls
  across restarts. Message IDs and selections are retained privately indefinitely;
  deleted messages are forgotten and failed edits retry without reposting.
  Other date headings and dated buttons include abbreviated weekdays. Compact headings
  and aligned columns have no spacer fields or footer.
  Automatic daily posts stay today-only without date buttons. The schedule title links to the
  [LoL Esports league schedule](https://lolesports.com/en-US/lolesports/leagues/first_stand,lck,lpl,msi,worlds);
  Watch links include [Caedrel](https://www.twitch.tv/caedrel) and official
  [Twitch](https://www.twitch.tv/riotgames),
  [YouTube](https://www.youtube.com/@lolesports/live), and
  [Kick](https://kick.com/riotgames). Links display on two lines: Caedrel: Twitch, then Official: Twitch, YouTube,
  Kick, appearing in
  series start/score/final announcements and bracket replies. Manual schedule/
  Past Results tabs and daily posts have no broadcast-link block. Existing
  daily posts refresh scores/status on the same adaptive cadence in place while preserving reactions. No later games is noted in the message.
  The command defers before fetching. Commands and the poller share a 30-second,
  coalesced feed cache; source failures have a concise retry status.
- `bot_app/worlds.py` combines scheduled/completed Worlds page data with the
  website's persisted `homeEvents` query for live and recent completed series,
  scoped to Worlds with a two-day lookback and a next-day end bound. Both UTC
  date bounds are supplied so finished series remain visible while the page cache
  catches up. The
  server-rendered schedule omits in-progress series. Live-query failures stop
  that poll with a visible error rather than silently dropping active series;
  the public persisted operation ID may require maintenance when the site changes.
  Live requests use a wall-clock minute refresh key to avoid the CDN serving
  multi-minute stale game scores while retaining one cache key per minute;
  command/poller consumers still share the in-process 30-second cache.
  Duplicate records prefer the most advanced status at the same score. Team
  arrays are aligned to saved team IDs before comparing scores or sending alerts,
  since the live query can reverse scheduled team order. All three Worlds background jobs (announcements, daily schedules and retained
  manual schedules) run once per minute from thirty minutes before a scheduled
  start through six hours after it while awaiting a delayed start, and whenever
  a series is live. They run every fifteen minutes otherwise to discover schedule
  changes. A local minute timer wakes them as soon as the lead-in begins without
  making idle network requests. Minute polling continues for fifteen minutes
  after observed activity for final delivery and cleanup retries. Startup fetches
  immediately, daily schedules still run at 04:00 Pacific, and manual commands
  retain on-demand fetching with the shared 30-second cache. Background jobs run
  independently of tracked-player polling. Alerts follow published site status, which can lag the
  broadcast; scheduled times alone never trigger a start alert.
- Each existing announcement channel receives one series-live alert, a cumulative
  series score after each newly observed game result, and a final series result
  replacing the last game's ordinary score update. Later game starts never send
  separate live notices. The green `Worlds · Series started` alert leads with
  the bold matchup, followed by the stage and best-of format. It shows verified entering
  Swiss record when available, official team names/logos, and watch links, without
  a game number. If first observed mid-series, it still sends only one series alert.
  Series alert IDs, intermediate score IDs, legacy game notice IDs, and split subscriber-ping batches
  are saved per channel and deleted after the final series result is delivered.
  Failed deletions retry without reposting the final; missing messages count as
  cleaned up. A one-time bounded history scan recovers legacy bot-authored live
  and intermediate score posts for the same matchup within recent series, excluding schedules,
  final results, and other authors. Restart receipts preserve cleanup progress.
  Finished games never receive retroactive live notices. Numbered reactions ping
  only for the initial series alert; result posts have no pings.
- Private `data/worlds.json` stores per-channel start/score/final receipts, retaining
  them across restarts. Already completed series are seeded silently when a
  channel first joins; an ongoing series receives a live notice and its current
  score. Failed Discord sends retry without repeating previously saved deliveries.
  As with ordinary sends, a crash between Discord accepting a message and saving
  its receipt can repeat that message.
- The parser reads embedded `EventMatch` JSON without executing JavaScript and
  filters to Worlds. Two known teams, best-of format, completed-game counts, and
  published cumulative scores must agree; malformed or incomplete events are
  skipped. Regressing scores do not announce. If several games finish during an
  outage, only the latest confirmed score is announced, without inventing past
  game winners. Website schema changes fail without modifying delivery receipts
  and are reported through the existing background-error handler. This website
  feed is separate from Riot's player API and may need maintenance when the site
  changes; it does not require an esports API subscription.

## Teamfight Tactics

### Registration and polling

- TFT credentials resolve distinct PUUIDs, so accounts live in private runtime storage
  with separate tracker and deduplication state. Owner-only `/account add` resolves League
  and TFT identities with their respective keys and seeds both. A partial TFT
  failure preserves the League result and points to `/tft-add`, which can also link
  a different TFT Riot ID. If a different TFT account is already saved for that entry,
  `/account add` keeps it and its LP history and says so; only `/tft-add` replaces it.
- Owner-only `/tft-update` processes all tracked League accounts: resolve the current
  Riot ID from the League PUUID, then refresh the TFT PUUID with the TFT key. Failures
  are reported per account without stopping the sweep. Matching stored TFT PUUIDs
  reuse settled platforms and seeded history, preserving remembered match IDs.
  The deferred reply shows progress, and concurrent sweeps are refused.
- TFT Match-V1 polling seeds recent history on first use rather than replaying it.
  Every successfully fetched match is remembered even if it cannot be formatted;
  failed fetches remain pending for retry. Separate live deduplication state is
  retained for the disabled live collector.
- TFT live polling and `/tftlivegame` are disabled because Spectator-TFT-V5 returns
  403 for the configured key. `collect_new_tft_live_games` and shared live renderers
  remain available for re-enabling in `poll_live_games_and_announce` after access
  is authorized. The retained renderer supports up to eight players, highlights
  tracked participants, and shows ranks (`Unranked` for no rank, `—` on failure).

### Completed matches and commands

- `/tft-match` uses the same completed TFT renderer and persistent controls as
  automatic announcements. Columns are Place, the selected Display column, and
  Level. Players is the default; Ranks fetches Ranked TFT standings on demand;
  Traits shows active synergies. Eliminations and damage are not embed columns.
  Tracked participants present in the game have bold Place/Player/Level cells;
  replacement rank/trait cells remain unbolded.
- `/tft-lp-graph` plots a tracked account’s dated Ranked TFT standings over
  the last 30 days. It accepts the same player options as `/tft-match-history`.
  The displayed LP change is the difference between the first and last visible
  standings. The tracker saves one observed rank for the latest ranked game in
  a polling batch and retains dated baselines from older tracker state.
- TFT announcement lines include the featured player’s current rank and total LP
  when available; `/tft-match` fetches the current standing. Automatic ranked
  announcements show the fresh standing on the latest game in a polling batch.
- Ranked TFT (1100) LP changes appear on announcement lines and beside placements
  in `/tft-match-history`. The poller records a per-game delta when it finds one new
  ranked match and the account’s ranked game count advances by one. For a recent
  game with a ranked baseline, a missing or unchanged standings response can
  defer the announcement to another poll during the first four minutes after
  the match. Ranked announcements show `LP change unavailable` when the bot
  cannot attribute a signed change. Last-seen ranks live in TFT tracker state. Startup calls
  `tracker.update_all_tft_rank_snapshots` after League rank initialization to seed
  missing baselines without overwriting ranks advanced by a real game. Startup
  requests every tracked League account's ranks at background priority, but only
  TFT accounts missing a baseline.
- `game_datetime` is already the end timestamp; do not add game length. Renderers
  accept Riot's snake_case/camelCase forms for queue, game length, eliminations,
  and player damage, plus trait `style`/`tier_current`. Hosting platform comes from
  `PLATFORM_gameid`. Registered names come from the TFT registry; other names use
  spectator `riotId` then a regionally correct account-v1 lookup.
- `/tft-match-history` shows up to ten placements with level, mode,
  an optional searchable queue filter with custom and rotating modes,
  a top-four/bottom-four record, and average placement across the displayed games. `/match`, `/live-game`,
  and `/match-history` remain League-only. `/profile` adds a TFT column only
  when a target is linked and `RiotClient.tft_league_entries` returns a rank;
  absent links/ranks or lookup failures omit it.

## Accounts and player resolution

- Player-oriented commands use one optional `username` for a League name or
  Discord mention and optional `server`, resolved by `shared.resolve_username` /
  `target_for`. Omitted players default to the caller's main account, and a Discord
  mention to that person's main; a Riot ID means exactly that account. Commands
  requiring a match default to that account's latest match.
- A League name typed without a tag means the tracked account with that name
  (`shared.tracked_by_name`): the whole name must match, ignoring case, and the saved
  Riot ID and server are used without asking Riot. If several tracked accounts share it,
  one on the chosen `server` comes first, then a main over alts and accounts with no
  owner, then one tagged NA1, then the first Riot ID alphabetically. A tracked account on
  another server than a chosen `server` is not used.
  Otherwise the name is tried at Riot as `Name#NA1`, then `Name#EUW1` and `Name#KR`; a
  chosen `server`'s own tag goes first. Only mentions select a Discord user; a typed
  Discord name is read as a League name. TFT lookups do not use this.
- A failed League lookup names the full Riot IDs it tried, in order: "Couldn't find
  blytea#NA1, blytea#EUW1, or blytea#KR." With a typed tag it names that Riot ID and the
  servers searched. `routing.not_found_text` words it for every command and `/account add`,
  from the same `lookup_attempts` the lookup uses.
- Only Riot answering that an ID does not exist (HTTP 404, or 400 for a malformed ID)
  counts as not found. A timeout, connection error, 5xx, spent 429 retries, or rejected API
  key raises `RiotUnavailableError`, shown as "Riot is having trouble right now. Try again
  in a minute." by `main.handle_application_command_error` and `/account add`; it starts no
  scan cooldown. Without a typed tag, `riot.find_puuid` stops at the first such failure, so
  it never settles on a later tag's different player. A typed tag may still be found
  through another region. TFT lookups still report these failures as not found.
- A Discord user can have up to three League accounts (`MAX_ACCOUNTS_PER_PERSON`),
  exactly one of them the main; the rest are alts. An account belongs to at most one
  user, and tracked accounts may belong to nobody. Every account is polled, announced,
  recapped, and ranked on its own; LP is never added across accounts. Two accounts of one
  person in one match are two players in one post.
- `accounts.json` is keyed by a permanent ID that also keys an account's LP history,
  rank, and live game, so linking an account or changing the main never moves them.
  `owner` and `main` hold the rest. The key is the owner's Discord ID for their first
  account and an 18-digit placeholder for alts and unowned accounts. Only moving an
  account to another person changes a key, and its state moves with it. Files from
  before mains load unchanged; startup saves the new fields once, after writing
  `accounts.before-main-alts-<time>.json` beside the file. A damaged entry stops that
  step. TFT accounts are separate and have no mains or alts.
- Owner-only `/account add|remove|set-main|list` manages saved accounts. Anyone else is
  refused privately and gets no account suggestions. `remove` and `set-main` default to
  the owner's own accounts. Without a `user`, `remove` also suggests and accepts tracked
  accounts that belong to nobody; a name without a tag means the owner's own account
  first, and one shared by several others is refused until the tag is given. Adding a tracked account that nobody owns links it with its
  history, and adding one for someone who has an account makes it an alt; another
  person's account is refused. Removing the main makes the oldest remaining account
  the main. Removing any account keeps its matches, and its LP history is restored if it
  is tracked again.
- Player commands have no option for choosing a linked account: `username` accepts an alt's
  Riot ID. Only `/account remove` and `/account set-main` have a required `account`.
- Account suggestions and dropdowns read "Main: Name#Tag" or "Alt: Name#Tag", main
  first (`account_labels.py`); `/account remove` adds "Unlinked: Name#Tag". Each redraw uses the current main.
- `/today`, `/lp-graph`, `/match-history`, `/match`, `/profile`, `/mastery`, `/winrate`,
  and `/live-game` show an Account dropdown when the player has several accounts. It redraws the post
  with the same settings. `commands/account_switch.py` serves all but `/match` and
  `/live-game` posts, whose dropdown is the `account_switch` field of the shared announcement. `/match`
  always sets it; automatic posts never do. A failed or refused switch answers privately
  and leaves the post alone.
- Replies without a result, such as an account that is not in a game or has no matches, have
  the dropdown too, and switching turns them into the normal post. Riot errors do not.
- `/live-game` keeps the display column when switching; Ranks and Flex Rank stand in for each
  other between Solo and Flex lobbies. If the other account is not in a game, the post stays.
- `/winrate` keeps its filters, graph, and side. Switching to an account the post has not
  loaded is a history scan under the cooldown of whoever clicked, and a failed one starts no
  cooldown. Accounts already loaded in the post need no scan for its 24 hours. With
  `teammate` or `group`, only the first player changes, from saved matches.
- `renders(menus=…)` adds a command's own dropdown for one saved setting (`SettingMenu`). It
  keeps the account, and the account dropdown keeps the setting. Saved settings that a
  command no longer accepts are ignored.
- A command whose `renders(combined=…)` is set also has an "All Accounts" entry, first in
  the dropdown. It is shown by default when `username` is empty or a Discord user;
  a Riot ID opens on that one account. If any account cannot be
  fetched, the post names it instead of showing a total without it.
- Combined `/mastery` adds each champion's points across the full lists and ranks by the
  total. Last played is the latest. Levels cannot be added, so the number of accounts
  replaces the level total. With `champion` it shows the total, then each account's own
  level and points.
- The `/mastery` list has separate Champion, Points, and Last Played columns, so no row
  wraps. It leaves out Riot's chest and token fields: mastery chests no longer exist.
- Combined `/match-history` takes each account's ten newest matching games and shows the
  ten newest of those by end time, with one record. Each game ends its first line with
  the account's name (plus its tag if two share a name) and uses that account's LP. A game
  that two of the accounts played is listed, and counted, once for each.
- Posts with the Account dropdown take the width of their own text. Switching accounts
  replaces the post's files, so an old chart, or the invisible image that posts had until
  2026-12-24, goes away.
- Pasted Riot IDs may have whitespace around `#`, including a line break
  between the game name and tag. Spaces within the game name are preserved.
- Riot-ID resolution sweeps NA1/EUW1/KR via `routing.lookup_platforms`; `server`
  selects the first candidate. Account-v1 is regionally routed but cannot establish
  the hosting platform, so `RiotClient.home_platform` probes summoner-v4 across
  candidates. Stored tracked-account servers take precedence. `/account add` uses the same
  resolution. Region-only selectors such as `/rotation` are separate.
- Lookup failures echo supplied options through `shared.supplied_options_text`, with non-pinging
  mentions. If nothing was supplied, the message identifies the default-account
  lookup. Successful player views omit a server footnote; server-scoped champion
  statistics put the resolved platform in the title.
- Account tools support tracking, refresh, reassignment, duplicate prevention,
  roster limits, and removal cleanup. `/account list` with a `user` shows
  that person's main and alts; without one it paginates all tracked
  accounts (owner mentions, with alts marked, or `*(unlinked)*`), then Teammates and inferred
  Partymates, ephemerally. Each section is sorted by Riot ID; partymate rows show
  Riot ID, server, and an optional linked Discord user. Section headings include
  counts, and pagination includes all three registries.
- `/account add` accepts optional `summoner`, `user`, and `account_type`:
  `tracked` (default, League and TFT), `league only`, `teammate`, or `partymate`. Without a
  `user`, the account belongs to nobody. Manual partymates skip the third-game inference gate
  and never start polling. Re-adding a companion preserves a known Discord tie
  when `user` is omitted. Tracked PUUIDs must be switched using the linked user.
  A summoner without a tag defaults to `NA1`. Normal tracking without a Discord
  user uses a synthetic 18-digit sentinel key shared by League/TFT, reusing it
  when re-adding an existing PUUID. Unlinked accounts poll normally.
- Teammates live in private runtime storage, keyed by PUUID with optional `discordId`,
  and are cached through `teammate_puuids()`. They resolve through player commands,
  including caller defaults and mentions via `shared._linked_target`; Riot-ID
  lookups use their stored server. They are never polled for games and cannot
  initiate announcements. In a ranked live lobby shared with a tracked account,
  their current queue rank is saved as a pre-game baseline; the completed-match
  announcement then shows their rank and attributable LP change.
  `render.build_match_columns` highlights them only when a real tracked player is
  in the same lobby. TFT highlighting is unaffected.
- `/account add` with a `user` but no `summoner` switches the saved League identity
  to the selected account type. Teammate/partymate selection stops League/TFT
  polling through their normal unregistration paths; either companion can be
  promoted back to tracked through `account_types.track_both_accounts`. Moves between
  teammate and partymate preserve the Riot ID, platform, and Discord tie.
  Companion mutations share the League state lock and prevent tracked overlap;
  tracking or selecting teammate retires a matching partymate.
- `/match`, `/tft-match`, `/match-stats`, `/lane-compare`, and `/jungle-lanes` always show the
  player's latest match. No command takes a match ID, a game number, or a match slot.

## Commands and champion statistics

- All command responses and announcement embeds show concise results, filters, dates,
  and page numbers. Methodology, retention, and usage explanations live in
  `/help` and command docs, rather than result descriptions or footers.
  Error, empty, scan-progress, and partial-history statuses stay brief. Command
  directories omit introductory prose; explicit per-command help retains usage
  details. Source links use embed titles. Ratings omit methodology notes and show
  a brief timeline-unavailable footer when confidence is Limited.

### Results and LP changes

- `history.is_remake` reads Riot's early-surrender flag. In every League win/loss count a remake
  is a win if the player's recorded LP rose, a loss if it fell, and left out if LP is 0 or
  unknown. `lp_history.remake_lp_changes` supplies the recorded LP from Solo/Duo and Flex rank
  history. `/match-history` shows an uncounted remake as "Remake" without LP. Announcements
  label every remake "Remake" and show no LP for it. Streaks end at an uncounted remake.
- `history.format_lp_change` formats every League and TFT change: a known 0 is `-0` on a loss
  and `+0` on a win (in TFT, a top four is the win). Unknown LP stays blank. A total over
  several games that comes to 0 has no single result and stays `+0`.

### Lookups, builds, and discovery

- `/emoji` (no options) explains player markers, previous-game cues, streaks, pentakills,
  promotions/demotions, daily recap LP squares, display and chart icons, Arena colors, champion icons,
  and numbered Worlds series subscriptions. It distinguishes inferred groups from confirmed parties and resolves
  custom icons from the bot cache with readable aliases as fallbacks. Available
  in the public help and League command directories; no Riot requests or controls.

- `/player ranking` ranks every tracked League account–champion pair since patch 26.1 by win rate, then games
  played, with optional `min_games` (positive integer, default 10). The threshold
  is inclusive: `min_games:20` includes champions with at least 20 valid games. Optional `queue` defaults to `All Games`; `Ranked` combines Solo/Duo and
  Flex, and named queue choices select exact queue IDs (including Arena variants
  under their queue label). Minimum games and win rates use only the selected
  queue scope, combining roles. Each invocation paginates every tracked account's
  Riot Match-V5 history in 100-ID pages from `history.MATCH_LIST_START` (January 1, 2026),
  without a game-count cap,
  merging cached payloads and fetching missing details through RiotClient.
  Duplicate identities and shared matches are scanned once; a fixed end time
  keeps pagination stable. Both cached and fetched payloads are filtered by match
  start time (gameStartTimestamp, falling back to gameCreation); the boundaries
  are inclusive, and undated matches are excluded. Cached results survive API failures, with incomplete
  accounts and unavailable matches disclosed on every page. Riot-available history
  is not guaranteed lifetime history; the shared cache retains matches indefinitely,
  as long as they are from patch 26.1 or later. One roster scan runs at
  a time. Acknowledged scan progress and final results edit a normal channel
  message so long scans survive interaction webhook expiry. Duplicate matches, missing outcomes, and
  unavailable results are excluded, and remakes count by recorded LP; MonkeyKing is grouped as Wukong. Tracked
  accounts are deduplicated by PUUID; linked teammates and inferred partymates
  are not included unless tracked. Ten rows per page show player, champion,
  win rate, W/L, and games in bounded inline columns. Plain `#1` rank labels
  avoid Discord Markdown numbered-list spacing. The command acknowledges
  before cache work, and anyone can navigate the shared paginator.

- `/profile` shows level, then Ranked Solo and Ranked Flex side by side (rank and LP
  above record and whole-number win rate, or `Unranked`), then the top three masteries.
  A blank line after Solo separates the two when phones stack them.
  The player's name links to their OP.GG profile; there is no separate button or command.
  Commands also cover PUUID, mastery, timelines, rotation, status, and match lists.
  Profile URLs use `routing.opgg_url`
  with `hl=en_US` to stay in English.
- A post whose author line shows the player's Riot ID leaves it out of the title.
- `/patch-notes` reads the five newest dated entries in `PATCH_NOTES.md` on each
  invocation. The maintained file records user-facing bot changes as they are
  made, including before commit. Owner-only command additions and updates are
  excluded from patch notes. The command defers before reading and reports
  missing or empty notes gracefully. Full entries are shown without a character
  cutoff, separated by blank lines. Long output splits into numbered embeds
  at entry/word boundaries, each with at most 4,000 description characters.
- `/match-history` shows up to ten matching results and their W/L record.
  The optional `role` filter (Top, Jungle, Mid, ADC, or Support) uses the selected
  player's recorded Match-V5 position on Summoner's Rift and combines with
  champion and game mode. Role searches page through Riot's available history
  until ten games match, the history runs out, or the search reaches its time
  budget. Unavailable matches or interrupted searches are reported as partial.
  Ranked Solo/Duo rows show the selected player’s signed LP change when recorded.
  Both histories match tracker entries or saved announcement deltas by player and
  match ID. Games without an attributable change omit the LP label.
- `/player roles` reads every saved and listed match since patch 26.1,
  fetching only missing ones. It groups standard
  Summoner's Rift games longer than 15 minutes by recorded role and champion,
  with optional All SR, Ranked Solo/Duo, or Ranked Flex scope. Each role shows
  up to five champions ordered by sample size, with emoji-backed champion names,
  record, and win rate in aligned role rows without a footer. Missing emoji
  leave the champion name visible. Riot’s MonkeyKing is displayed and grouped as
  Wukong, with icons accepted under either name. The player title links to the resolved
  account's OP.GG profile. Unavailable
  match details and the eligible sample size are disclosed in the embed.
- `/trends` has no options. It opens on Top, and its dropdown redraws the post for any
  role at the same game length (or the role's first one if OP.GG lacks it). It scans every
  champion on OP.GG's selected global Ranked Solo/Duo role page, reading each one's Trends
  tab, and ranks them all by win rate at every game length: buttons for minutes under 25,
  25–30, 30–35, 35–40, and 40+. First/Prev/Next/Last page through ten at a time; a new role
  or game length starts at page one. Champion rows show the champion icon and link to that
  role's OP.GG Trends page through OP.GG's short address, which keeps ten rows within one
  field. If they ever do not fit, the whole page drops its links instead of splitting.
- One role's scan is 42–64 OP.GG requests and holds every game length, so only a new role
  needs one. `opgg.py` keeps it in memory for an hour, then up to twelve hours in total
  while a background scan replaces it. Simultaneous clicks share a scan. Each `/trends`
  also loads the other roles in the background; nothing is fetched when nobody uses it. A
  role that is not ready shows `Loading…` at once. If the fetch fails, the post goes back
  to its last list and the answer is private. The newest click on a post wins.
- `/trends` posts from before the dropdown and page buttons gain them, and lose their
  invisible image, on their next click.
- `/help` and `/commands` are one command under two names (`commands/help_menu.py`).\n  `/help` opens on the League/general directory, with League and TFT buttons that
  edit the post in place and highlight the current game. Both directories come from
  the registered tree, partitioning non-owner commands by TFT prefix. They group
  known commands by purpose, place newly registered names under Other, and split
  entries at command boundaries before embed field limits. The buttons use fixed IDs
  and one handler registered at startup, so they survive restarts without saved
  records, and expire 24 hours after the post was made. `command:<name>` shows
  Usage/Options for one command (options marked owner only are left out), combining `_COMMANDS` text in `info/commands.py`
  with registered option metadata.
- Owner-only `/owner` groups the bot's own tools: `help`, `disabled`,
  `reload` (updates every saved Riot ID), `msg` (send as the bot), and
  `purge number:<1-1000>`. They reply privately outside a debug session. Every subcommand carries its own owner check;
  anyone else is refused privately and gets no account suggestions. `purge`
  immediately defers ephemerally, scans newest-first, and deletes only messages
  authored by the bot in the invoking channel.
- `/owner help` introspects `@commands.is_owner()` checks and lists each owner command
  or subcommand once across guild-specific registrations, including `/account` and the
  TFT ones, in `/help`-style Accounts, Messages, Debug, and Bot fields
  (`_OWNER_GROUPS`; an ungrouped one shows under Other). Owner commands are excluded from public directories. Shared behavior includes
  pagination, mention-safe responses, deferred slow work, ephemeral permission
  errors, and bot-mention latency replies. Anyone who can see a command result
  can use its display and page controls, including the shared paginator.

### Owner debug sessions

- While a session is open, owner-only commands the owner sends in its channel reply publicly instead
  of "Only you can see this", so the cleanup deletes those replies too: every `/owner`
  subcommand, every `/account` subcommand, `/tft-add`, `/tft-update`, and
  `/owner-debug start`. They are private in every other channel, and again after `end` or the time limit. The
  `end` report (nothing would delete it), "No debug session is running",
  the unreadable-session error, and refusals to other people always stay private.
  Long IDs such as PUUIDs are blanked from public error text. `owner_reply_private`
  in `bot_app/owner_debug.py` makes the choice.
- Owner-only `/owner-debug start` and `end` remove the bot's public replies to the
  owner's slash commands sent between them in the channel where `start` was used (a
  thread is its own channel), including the start reply, follow-ups, and extra pages.
  Replies elsewhere stay. `end` works from any channel and cleans only that one. `end` reports deleted, failed, and private
  counts privately. A session ends by itself one hour after `start`, with the same
  cleanup and then one "Debug over." post in its channel, never repeated; `end` posts
  nothing. It is saved in `data/owner_debug.json`; after a restart it
  continues with the time left, or cleans up once ready if the hour has passed. A
  session saved without a channel takes its start reply's; if that is unknown, nothing
  is deleted or posted.
- `bot_app/owner_debug.py` records replies centrally from new-message events. A message
  counts only if the bot wrote it and Discord's `interaction_metadata` names a slash
  command that the session's owner sent while it was open. Channel history is never
  searched. Each message is fetched and checked again just before deletion. Automatic
  posts, button-click posts, other people's commands, ordinary messages, and anything
  without that record stay, including `/owner msg` posts.
- `end` and the time limit share one cleanup, and only the first to arrive runs it.
  Replies of a command still running go when it finishes, or 16 minutes after the session
  closes, when Discord no longer accepts replies to it. Failed deletions are tried once
  more then. Private replies cannot be deleted, nor can replies made while the bot was
  disconnected from Discord, which it never sees.

### Party records and daily recaps

- `/winrate group:` (any size, 3, 4, or 5 players) defaults through the
  shared linked-account resolver. It groups completed cached games by exact
  three-, four-, or five-player known roster and queue; known players are tracked
  accounts, linked teammates, saved partymates, the selected player, and a named
  `teammate`, which also limits the list to groups with that player. Larger
  groups never also count as smaller subsets. Each paginated report shows W/L,
  win rate, games, each player's most-played role, and the most-used champion
  lineup. Current registries define membership; shared teams do not prove a
  premade party. Cache-only coverage (retained indefinitely) is documented in command help. Remakes count
  only by recorded LP. Arena, unknown queues, incomplete teams, and unavailable results are excluded.
  The command acknowledges before lookup and database work. Each player's name, role,
  and champion share one line so they stay together on phones; field values stay within
  1,024. Any reader can use the page buttons for 24 hours, including across restarts
  (`bot_app/commands/winrate_groups.py`).
- Automatic League and TFT match posts are tracked per match and channel in private
  `data/deliveries.sqlite` before Discord is called, and queued before a poll marks
  the match handled, so a restart or a partial failure resumes only the channels
  still missing. A clear Discord failure is retried on later polls, up to five
  attempts within 24 hours; a refusal by Discord (such as missing permission) is final. A send with an
  unknown outcome is repeated once within two minutes under the same enforced nonce,
  then recorded as unknown and never resent. Finished rows are kept 30 days. Live
  lobby posts and matches finished before this tracking existed are not queued.
- Automatic completed-match publishing journals successful posts from every queue by
  channel and League/TFT match ID, with the queue ID, in private
  `data/daily_summary.json`, with the game's real start and end; LP history reads all of them. Recaps have three
  pages: Solo (Ranked Solo/Duo, 420), Flex (Ranked Flex, 440), and Other Games (every
  other League queue). TFT is not counted, and players are listed only on pages
  where they have games. All pages share one event sorter, counter, and block builder. Older events without a queue ID are looked up in the
  saved match database, then in saved live lobbies (ARAM: Mayhem has no saved results), never from Riot, and left out when not found, because LP
  cannot tell Solo/Duo from Flex. Recaps posted earlier, without these pages,
  keep their title and numbers on replay and page changes. Recap identities resolve
  from registered accounts and linked League teammates, including ARAM: Mayhem
  payloads that omit names; display only summoner names without Riot tags, retaining
  the TFT suffix. Accounts still aggregate by PUUID, including namesakes.
  Older nameless journal events recover names by PUUID
  when rendered. Manual `/match` and
  `/live-game` invocations do not enter recap totals. A background poll every
  minute posts a daily recap at the first check after **4 a.m. America/Los_Angeles**,
  or once nobody is mid-session (below). DST boundaries preserve local times.
- Recaps never split a play session (`bot_app/recap_sessions.py`). A session is one player's run of
  League games of any mode, ARAM included and TFT not, with breaks under 1 hour from one game's end to the
  next one's start; exactly 1 hour ends it. `/today` and the LP graphs keep their 2-hour gap through the same helper,
  `lp_history.session_start`. A session counts whole for one day by its start: from 3 a.m. Pacific it belongs to the
  day opening at 4 a.m., before that to the day still running. Days are per player, so
  one match can count in different recaps for two players.
- From 4 a.m. a channel's recap waits while a player it covers is mid-session in that day's session: in
  a live game, waiting up to 2 hours for a result, or under 1 hour after their last game. Sessions of the next day never hold it.
  It also waits for a live-game and a match check from the last 15 minutes, so a restart or a Riot outage cannot release it early.
  At **4 p.m. Pacific** it posts regardless; only a bot started within the last 10 minutes still waits for its first checks.
  Running and just-ended lobbies are kept in private `data/daily_recap_live.json`, written only when one starts or ends.
- Each player's game counts in exactly one recap per channel. A posted recap marks its games in the journal
  (`recap` on the player, the day in `counted_days`); a game that arrives later goes into the next one.
  Recaps posted before sessions were used counted by posting time, and their games are marked that way. A failed or held day also
  holds that channel's later days.
- The fallback announcement channel and current `/channel set` routes receive
  separate channel-specific recaps, including empty-page notices. Unavailable results never count
  as wins/losses or LP. LP totals include only recorded attributable changes.
  Solo and Flex open with that queue's distinct match count for the day and net LP (left out when
  none is recorded); the side is green above 0, red below, and gold
  for 0, no recorded LP, or no games. Players run from the highest LP change to the lowest across pages, unknown LP last and ties by
  name. Each player is one non-inline field, eight per page: name and LP (`BlyTea · 🟦 +41 LP`; 🟦 for a net gain,
  🟥 for a net loss, no square for 0 or unknown LP),
  then rank before the first and after the last game (`Plat III 47 LP → Plat II 9 LP`),
  then record and games (`5W 3L · 8 games`). Ranks come only from the tracker's saved per-game standings
  (`lp_history.match_standings`, `rank_values`), never from Riot: if they do not add up to the LP
  shown, only the final rank appears, and none when it is unknown. `Master+` covers all apex tiers, which saved
  values cannot tell apart, and `Unranked →` needs a standing marked `placed`, saved when a game
  gives an unranked player a rank. On all pages a champion icon leads the name: the page's most-played
  champion, the latest on a tie, none when unknown. New journal events save the champion; older ones use saved results,
  then the saved post's live-game champion ID (ARAM: Mayhem). Missing ranks or icons never hold back a recap. Games includes unavailable
  results; unknown LP or records are left out. Other Games is grey and
  shows distinct matches, then each player's games and count per mode by queue name
  (`5 ARAM · 2 Normal (Draft)`), most games first. The block layout is the owner's exception to the
  table-column rule, for this recap only, because phones stack inline columns into
  separate lists. The footer names the queue and the 4 a.m. reset, with page numbers
  only on multi-page recaps (older recaps end in "4 AM–4 AM Pacific"); it also marks this layout, so replay and restored buttons
  leave it untouched while older column recaps keep their three-column look.
  Recaps omit the collection explanation, date-range and
  completed-announcement count header; the title still identifies the gaming day.
- Collection starts when this feature or a destination is enabled, without
  importing old announcements. Each automatic recap uses one message that
  opens on Solo, with Solo/Flex/Other Games buttons that anyone can use. A page with more than
  eight players adds a First/Prev/Next/Last row that stays within it. Buttons acknowledge
  before editing or saving state, and pages and selection restore after restart
  until the post is 24 hours old.
  A page that cannot be built says so without holding back the post. Per-channel/day delivery receipts survive
  restarts, and failed sends retry on later polls. Delivery receipts are retained indefinitely to prevent repeat posts.
  Up to 14 closed days catch up after downtime. Events and receipt history are
  retained indefinitely. A process crash between Discord accepting a page and
  saving its receipt can cause that message to repeat; normal restart/retry paths
  skip saved deliveries. Removed routes receive no further recaps.

- Public `/daily-recap` replays the latest fully published automatic recap from
  the current channel, falling back to this server's announcement route. The
  legacy fallback channel is used only if it belongs to the invoking server;
  other servers' recaps are never used. The command defers before state reads,
  has no options, and explains when no recap has posted yet. Embed pages
  are saved when all automatic recap pages succeed, independently of the
  permanent event/receipt journal, and survive restarts. Partial newer
  recaps leave the last complete snapshot available. Replies use the
  automatic post's buttons and 24-hour restart restoration without recomputing the statistics. Legacy
  saved date-range/count headers and collection explanations are removed on replay;
  legacy three- and four-column records are upgraded to the compact layout with
  games beside names, separate W/L and LP columns, and no unavailable-game counts.

### Synergy records

- Public `/group-champs [server] [username] [teammate] [game_mode] [breakdown] [min_games] [size]`
  defaults to the invoking user's linked account via the shared resolver. Known
  group members come from current tracked, linked, and partymate registries plus
  the selected player. An explicit League/Discord teammate may be outside those
  registries and filters whole groups containing that identity.
- Reports exact known same-team groups of two through five players. `size:2-5`
  selects an exact total including the selected player. Larger groups never count
  as smaller subsets. Champions (default) groups complete champion lineups; Roles
  groups complete recognized role combinations. Records remain separate by exact
  roster, lineup, and queue; each distinct game counts once. Selected player is
  first, followed by companions in stable identity order. Wukong is normalized
  from MonkeyKing. Missing picks exclude the whole lineup for that breakdown;
  roles are never guessed for ARAM.
- Defaults to at least three games per lineup, configurable from 1 to 1,000;
  sorts by observed win rate, then games. One lineup per page shows group size,
  queue, W-L, sample count, and win rate above separate aligned Player and
  Champion/Role columns. Values remain below 1,024 characters even for five players.
  Any reader can navigate using the shared paginator. Empty and single-page
  follow-up responses omit the view keyword: Pycord rejects an explicit `view=None`.
- Uses retained player-scoped completed-match cache (retained indefinitely), without
  a history scan. Remakes count by recorded LP. Excludes unavailable results, bots, co-op AI, Arena,
  unknown/custom queues, incomplete or duplicate team rosters, and inconsistent
  outcomes. Observed records do not establish causal synergy or premade membership.
  Acknowledges before player resolution and database work.

### Champion and counter reports

- Every `/player` report covers all of the player's counted games since patch 26.1, without a
  limit on games or days. `match_history.every_match` lists Riot's match IDs, reads saved
  games first and downloads only the missing ones. Posts show `done/total` games every five
  seconds and are edited through the channel, so a scan may outlast the interaction. "Partial
  history" means Riot could not list or load some games. An untracked player's games are not
  saved, so a full year can take many minutes at Riot's limits. A restart stops a running
  scan and leaves its progress message; games of tracked players already fetched stay saved.
- `/player roles` keeps only the player's own row of each match in memory.
- `/player roles`, `/player builds`, and `/player laning` share one result per 60 seconds
  per invoking Discord user, across guilds, accounts, and options. The cooldown, counted
  from the start, stays only if a command returned True for a result; a failed lookup,
  unknown champion, or failed scan clears it. The bot owner skips it, here and on `/winrate`.
  `/player matchups` and `/player ranking` neither check nor start it.
- No `/player` command is refused because a scan is running. While a user's scan runs,
  their next ones answer "Fetching matches…", run one at a time in order, and put the
  result in that message by a channel edit, so a wait past Discord's 15 minutes still
  lands. Waiting commands are not stopped by the cooldown the running one started, make
  no Riot requests until their turn, and are skipped if their message was deleted.
  A failed or cancelled scan passes the turn on. `/player ranking` also waits for anyone
  else's ranking and covers the same games. `/winrate` is still refused while the same
  user's scan runs, and `/player` commands wait behind a running `/winrate`. The queue
  is in memory: a restart drops it and leaves waiting messages as they were.
- Riot is asked once for a match or match list that several scans want at the same
  moment (`bot_app/fetch_share.py`), and a queued command reuses the lists the scan
  ahead of it fetched. A request that failed is tried again by the next one.
- `/player builds` posts a scan status message before loading all available Riot
  history and required timeline-backed data. It edits that channel message
  with the complete report after the scan, even if the interaction token has
  expired. A removed message ends the refresh quietly. The scan merges the
  permanent local cache and falls back to cached results on Riot failure.
  Timelines are fetched only for deduplicated eligible champion games after
  queue/role/patch/duration/remake filtering.
- Filters include All Games/Ranked/Solo-Duo/Flex, Top/Jungle/Mid/ADC/Support,
  full or major/minor patch, and `since_patch` through newer patches. No patch
  means all available history. The report includes record and oldest-match time,
  selected keystone/other rune win rates, legendary items, and completed boots.
- Default `filter:true` hides choices below 1% usage or with at most two games;
  exactly 1% remains visible with at least three picks. False shows all choices.
  Games of 15 minutes or less are excluded. Breakdown state stays synchronized
  when returning to Runes, pages clamp on report changes, and anyone can use
  the controls until the post is 24 hours old.
- Every role has a `No Boots` W-L/win-rate row. ADC/BOTTOM no-boot classification
  requires timeline confirmation using the shared boot classifier and quest-slot
  handling described above. Metadata tags are case-insensitive, boot names provide
  fallback identification, and final items tolerate historical depth differences
  while excluding items with an upgrade path. Confirmed no-boot games append once
  per match to private `data/boots.log`: age, end timestamp, champion/role, K-D-A, result,
  and duration.
- Champion reports match saved games by `ddragon.champion_key`, so a display name such
  as Miss Fortune, Wukong, or Nunu & Willump finds games saved under Riot's internal name.
- `/player matchups` combines cached and paginated Riot history for a required
  champion and player role. It initially compares all enemy roles, uses champion
  emotes, and sorts by win rate. `filter:true` retains usage above 1%. It counts final
  results and never loads timelines. Five role buttons and persistent paginated rows
  retain the selected player and queue. Both statistics commands persist their
  author, selection, and page so controls survive restarts for 24 hours. The background
  history scan edits the channel message directly, so interaction-token expiry
  cannot prevent the refresh; a deleted message ends the refresh quietly. If a
  history page fails, `/player matchups` refreshes from the games it already has.
  Anyone viewing the result can use its role and page controls.
- `/player laning` is the same table with the same options, but a game counts as won when
  the player has more gold than the direct role opponent at 15:00; ties and games
  without that checkpoint are left out. Its scan also downloads the timelines missing for
  that champion, role, and queue, updating a game count on the post every five seconds, and
  holds the scan guard above until it ends. Both commands share
  `commands/matchup_report.py` and one saved view kind whose `laning` flag tells them
  apart, so posts made by the former `matchups` option `laning:true` keep working. It is
  separate from the switched-off `/lane-compare`, which compares one match.
- Startup fetches every tracked account's League ranks. It fills missing baselines, and replaces a
  saved rank only when its LP moved without a game, such as by decay: the same wins and losses in
  the same ranked year, no lobby waiting for its result, and no unprocessed game or remake among the
  newest 20, which costs one more request for that account. Otherwise the saved rank stays until the next game.
  This adds nothing to LP history (`tracker_ranks.update_all_rank_snapshots`).
- Rank history persists snapshots with LP attribution, promotion and season-reset
  handling. `/today` sums the current Pacific day, `/lp-graph` labels each point with its rank and LP unless that would cover another label, and the
  leaderboard paginates and names each alt's main. `/lp-graph` opens on the last 30 days, and
  its Range dropdown offers 1, 3, and 7 days, 2 weeks, 1 and 3 months, and This season, which
  starts at the League ranked reset in `winrate.py`. No games, or only one, gives a short
  message instead of a chart. Older posts keep a number of days the menu does not offer.
  Ranges count Pacific calendar days including today; one selection drives
  the chart, the summary, and the stated period, and the axis shows Pacific dates once each.
  A session (ranked games saved at most two hours apart) that crosses the opening midnight is
  included from its first game, plus the one saved ranked game before it in the same queue, so
  the graph shows the first session game's change. That game counts in the net LP and record. It is
  left out when there is none, or across a season or set reset (fewer season games, a new ranked
  year, or a drop of a whole tier). TFT standings saved without an attributed game are skipped. Posts do not
  mention either. Daily recaps are unaffected. The versioned
  match cache keeps remakes for the result rule, respects team membership, migrates older schemas,
  retains historical data indefinitely, and degrades safely when unavailable.

## Timeline analysis and ratings

### Timeline and lane comparisons

- Timeline utilities support kill/death positions, solo kills, lane opponents,
  gold/XP differences, role-aware level caps, five-minute series, time-weighted
  kill/death bounty ledgers, objective proximity, and minimap/chart rendering.
- `/jungle-lanes` blends dwell time and kill involvement at 5/10/15 minutes,
  displaying junglers side by side with the shared grouped bar chart. Region
  boundaries follow blue nexus → blue red buff → bot Scuttle → red blue buff →
  red nexus, and blue nexus → blue blue buff → top Scuttle → red red buff → red
  nexus. Mid lies between routes; Top/Bottom lie outside. Within 1,500 map units,
  proximity is split between the adjacent outer lane and Mid.
- `/lane-compare [server] [username]` uses
  `bot_app/laning_render.py` and `MatchTimeline.stats_at` for Gold/XP/CS comparisons
  at 5/10/15 minutes in separate inline columns. Previous/Next buttons advance
  through later five-minute marks in groups of up to three, including End using
  the last timeline frame; buttons acknowledge before chart rendering. `build_laning_comparison_chart`
  plots grouped Gold/XP bars colored by side. Jungle has no supported lane opponent.

### Lane corpus and rating baselines

- `bot_app/lane_matchups/extract.py` extracts TOP/MIDDLE/BOTTOM/UTILITY outcomes at
  14:00 from gold/XP/CS/solo-kill differences. Jungle is excluded; support uses the
  bot pair's combined gold/XP lead plus bottom-half kill participation.
- `match_cache.py` schema version 5 stores sufficient statistics per
  `(patch, position, champion, opponent)` in `lane_matchups`/`lane_ratings`, with
  both matchup directions and no per-game rows. `model.py` fits additive champion
  ratings and a shared blue/red coefficient by alternating projection, forces
  antisymmetric pair effects, and shrinks them toward rating differences using an
  empirical-Bayes constant from the corpus. Fits are reused until a manual write
  advances the in-process statistics revision. No scipy is required.
- `collect.py` is a manual snowball harvester: apex League-V4 seeds → PUUIDs →
  matches → participants, deduplicated against the match database and using the
  tracker's rate-limited `RiotClient`. It is not wired into startup. `/counters`
  is removed; stored statistics support rating-baseline collection.
- `rating_baselines.py` stores count/running sums per `(patch, position, metric)`
  in schema-v5 `rating_baselines`, without player identity or per-game rows. It
  pools the retained patch window and withholds baselines with too few samples
  or no spread. `lane_matchups.collect.harvest` uses already-fetched matches and
  timelines; `backfill_rating_baselines` replaces box-score totals from cached
  matches, is safe to rerun, and leaves timeline baselines untouched. Announcements
  read baselines without writing them. Baselines age out with lane statistics.

### Match ratings

- `bot_app/rating.py` version 1.1 rates standard five-player Summoner's Rift only;
  ARAM, Arena, remakes, and malformed role layouts remain unrated. Signals come
  only from actual Match-V5/timeline fields, with no invented ward quality,
  support quest timing, camp counts, isolated deaths, or teamfight presence.
- Gold/XP/CS use signed role-opponent differences at 10:00 and the 10:00→15:00
  swing. Metrics normalize against role-specific population mean/spread; fewer
  than 200 samples for a role/metric falls back to lobby normalization for that
  metric. This keeps mature scores comparable across games. Accumulating totals
  (healing/shielding, crowd control, bounties, steals, enemy jungle monsters) use
  per-minute rates to account for different match lengths.
- Economy is role-specific: lanes use gold/XP/CS differences and swings, GPM and
  CS/min; jungle uses jungle-CS differences/swings and enemy monsters per minute;
  support uses the bot pair's gold/XP differences/swings and support GPM.
  Solo/outnumbered kills and multikills are separate weighted combat metrics.
  Objectives require explicit killer/assist credit, not frame proximity.
  Discipline uses time-weighted bounty surrendered, fraction of time dead, and
  team death share. Win/loss is excluded from individual scores.
- Grades S+ through F use `SCORE_SPREAD` / `GRADE_THRESHOLDS` calibrated from the
  composite distribution. Missing timelines produce a renormalized box-score-only
  score marked Limited; full data is marked Full. The match Ratings display
  fetches timelines on demand, shows name/score/K-D-A columns, and retains the
  selected chart and both dropdowns even when the timeline fetch fails.

## Runtime and storage

- Development, tests, debugging, commits, and GitHub pushes run on the Oracle VM
  in `/opt/discord-bot`, reached with `ssh backseater-prod`. No laptop checkout
  or project backup is retained. Migration backups stay private on the VM and
  outside Git; production runtime data and secrets remain excluded.

- `RiotClient` centralizes platform/regional routing, bounded retries,
  sliding-window rate limits, bounded request fan-out, connection pooling,
  coalesced concurrent misses, and optional SQLite match/timeline caching.
  Data Dragon and OP.GG requests also reuse connections. Up to 32 parsed
  timelines stay in memory.
- Match, timeline, and saved-control payloads are written compressed; plain rows
  stay readable. SQLite keeps its rollback journal: production's 3.34.1 predates the fix
  for a WAL corruption bug.
- `match_history.history_pages` pages Riot history for the report commands and
  `item_rules` holds the boot and completed-item rules shared by charts, reports,
  and inventories.
- `rate_limit.RateLimiter` keeps one budget per API key and routing host, because
  Riot counts each region separately. Identical League/TFT key values share a
  budget per host. Defaults are 20 requests per second and 100 per two minutes
  (`riot_rate_limits`, written `20:1,100:120`), with windows lengthened by
  `riot_rate_limit_margin_seconds` (0.25) to absorb network delay. Lower limits in
  Riot's response headers are adopted and logged; higher ones never are. Riot's
  request counts also cover requests sent just before a restart. An application 429
  pauses that key and host, a method 429 only that endpoint there, and a service or
  untyped 429 only the request that received it.
- Commands and button/dropdown actions go ahead of background Riot work: pollers,
  startup, and long scans (`/winrate`, `/player builds`, `/player matchups`,
  `/player laning`, `/player roles`, `/player ranking`, `/tft-update`). Background
  work uses at most `riot_background_share` (0.75) of each budget and moves to the
  front after `riot_background_max_wait_seconds` (30). `request_priority` carries
  this by context, so shared announcement code never checks its caller. Pollers and
  scans have separate worker threads so they cannot use up those commands need.
  Riot limit waits of three seconds or more and command durations are logged at
  INFO without player names.
- Data Dragon provides champion metadata, aliases, emoji rendering, profile icons,
  map images, patch-aware caches, and internal-ID-to-display-name resolution.
  Shared champion-emoji lookup uses original named champion icons across commands
  and announcements, including Ryze, Yone, Aatrox, Viego, and Kayn; unavailable
  emoji fall back to plain text. `/rotation` shows an icon before each champion.
  Name-only `Renata Glasc`/`RenataGlasc` stats
  payloads resolve the `Renata` icon through the shared helper. `/emoji` documents this behavior.
- Settings are read from the environment, then systemd credentials
  (`CREDENTIALS_DIRECTORY`), then JSON. `deploy/security.conf` loads the Discord and
  Riot keys that way. Key values are
  redacted from logs. Configuration validates numeric/boolean
  settings, and supports polling intervals, cache controls, and
  clean startup/shutdown. `LOG_LEVEL` / `log_level` defaults to INFO for routine
  operations; DEBUG adds item work, cache outcomes, request/response details, and
  branch diagnostics. The terminal uses compact rows with individually color-coded
  category labels, short project logger names, grouped multiline tracebacks, and explicit
  startup/shutdown lifecycle events; `bot.log` retains those categories plus full
  dates, millisecond timestamps, full logger names, and no terminal color codes.
  It rotates by size and leaves out private text.
- Central command diagnostics record invocation, every caller-supplied slash
  argument (including nested subcommand payloads), duration, and exceptions.
  Command result logs identify the originating slash command.
  Completed-match request failures name every tracked account that surfaced the
  match and include the full resolved host and endpoint URL. Active-lobby fallback
  ids are attributed only to accounts mapped to that lobby; message-only recovery
  is labeled as saved live-announcement state rather than inventing player sources.
  Their expected pre-publication Match-V5 404s are DEBUG events; normal-history
  404s and other request failures remain warnings.
  Discord 429 debug logging includes `X-RateLimit-Limit`, `X-RateLimit-Remaining`,
  `X-RateLimit-Reset-After`, `X-RateLimit-Bucket`, and `Retry-After`.
- Unexpected command, poller, synchronization, persistent-view, and Discord-event
  failures send sanitized DMs to the configured owner. Identical source/error pairs
  are suppressed for 15 minutes, known credentials are redacted, and DM failures
  are swallowed so notification problems cannot recurse into bot failures.
- Exclusive `bot.lock` rejects duplicate processes. `run_bot.command` stops prior
  instances and starts system Python. `sync_commands_enabled` defaults true;
  false skips startup command sync while tracking and announcements continue.
  A failed enabled sync leaves the success flag unset so the next reconnect retries.
- Mutable state lives under gitignored `data/` (or `VIBECODE_DATA_DIR`). Existing
  `json/` files are copied there when newer and retained as backups, allowing an
  already-running old process to write safely until cutover.
- The match database is `data/season26matches.sqlite` (`MATCH_DB_NAME` in
  `config.py`). Startup stops with an error, instead of creating an empty database,
  when a `matches.sqlite` it was renamed from is still in `data/`, or when only the
  older `json/matches.sqlite` exists, or a later season file exists without it.
- Each ranked year after 2026 gets its own file (`season27matches.sqlite`), created
  by itself at the first server's opening of that year, using the dates in
  `winrate.py` that `/winrate` uses. A match, TFT game, timeline, post record or
  live observation is stored by the game's start against its server's opening, so
  a late 2026 game still goes to the 2026 file. Saved controls and the patch-keyed
  lane and rating tables stay in `season26matches.sqlite`. `MatchCache` attaches
  every season file to one connection, so writes commit together, and reads cover
  all of them with each match counted once. The nightly backup takes every file.
  Atomic JSON replacement, flushed to disk first, prevents partial writes, and polls
  skip files whose contents did not change. A damaged
  state file raises instead of reading as empty, so it is never overwritten; polls
  check their files before collecting, pause, and DM the owner until it is repaired.
  Rebuildable caches and inferred partymates degrade to empty instead. Independent League and TFT
  transaction locks serialize full poller read-modify-write cycles, including
  registry changes, so overlapping workers cannot commit stale snapshots. Match
  and persistent-view records use versioned SQLite storage.
- `scripts/backup.py` takes a nightly snapshot of runtime data, checks it, and keeps
  seven in `/var/lib/backseater-backups` through `deploy/backseater-backup.timer`.
  Snapshots stay on the VM and exclude keys. To restore, stop the bot and unpack
  each `*.sqlite.gz` into `data/` under its own name. Snapshots taken before the
  rename hold `matches.sqlite.gz`: unpack that one as `season26matches.sqlite`.
- Offline-capable `unittest` coverage includes domain logic, registration and option
  types/order, pollers, routing, publishing, commands, persistence, migrations,
  rate limits, caches, chart fallbacks, and startup errors. A suite-wide socket
  guard blocks accidental requests unless an integration run explicitly opts in;
  Matplotlib uses a temporary cache and test-created event loops are closed.
  CI installs the Python 3.9 lock and runs full discovery on pull requests and
  pushes to `main`. Tests use a temporary data directory. Documentation checks also enforce
  synchronized editable root sections, a 12 KiB budget per root
  file, and existing local link targets/Markdown anchors. Exact commands are in
  [AGENTS.md](../AGENTS.md#verification).

### Filtered personal win rates

Usage: /winrate [username] [champion] [queue] [role] [server] [teammate] [group]

`queue` offers `champstats.WINRATE_SCOPES`: the champion commands' four scopes plus Normal
(Draft), ARAM, and Arena. ARAM and Arena select every queue with that word in its name, so ARAM
includes ARAM: Mayhem and ARAM Clash; Ranked leaves out Ranked 5s. One player, pairs, and groups
share `winrate_view.record_embed`: the filters in use, then Win Rate, Record, and Games as columns.
`champion` and `role` apply to the first player (`winrate.played`). `role` is refused for ARAM and
Arena, and Arena for groups, before any lookup.

With `teammate`, the reply is the pair's saved same-team record from every saved game,
without a Riot scan or cooldown (`bot_app/duo_winrate.py`). Arena games count only when
both had the same `playerSubteamId`. `group` lists groups of three to five instead; see
[Party records](#party-records-and-daily-recaps). Without either, the rest of this section applies.
Posts saved while `game_mode` was an option keep that mode when switching accounts.

Defaults to your linked account, all champions, All Games and All Roles.
All filters combine; unavailable outcomes are excluded and remakes count by recorded LP.
Game length alone never removes a game, so early surrenders count.

Game Duration and Completed Items buttons switch between win-rate graphs.
All Sides (default), Blue and Red buttons update the record and both graphs
from the same scanned history. Arena counts only under All Sides, because its `teamId`
follows the result.
Duration shows games lasting at least 0, 5, 10, ... 60 minutes. Items shows
games ending with at least 0 through 6 completed items, excluding boots,
components, consumables and trinkets. Game counts appear above each graph point and win rates (two decimals) below;
empty samples are gaps. Items use final inventories, not inventory at a
particular minute. Unknown metadata does not establish completion.
The selected side record stays above the graph. Anyone can use the buttons.
Graph buttons work for 24 hours, including across restarts, without another scan.

Ranked, Ranked Solo/Duo and Ranked Flex include only the current ranked year:
2026 from January 8, then 2027 from January 6, each at noon server time. All Games
uses all available history.
Riot history and retained cache are merged and deduplicated; failures mark
partial history. When 10 or more games must be fetched, the post shows the saved record
meanwhile. Long scans fetch the full channel message before uploading graph attachments;
partial-message edits do not support file uploads in the installed Pycord.

One scan per user at a time and a shared 60-second cooldown apply across
/winrate, /player builds, /player laning and /player roles. The owner bypasses the cooldown,
but `/winrate` is still refused while that user's scan runs. A scan without a result clears it.

Update the opening in bot_app/winrate.py at the next annual reset.

### Disabled commands

`bot_app/commands/disabled.py` holds the one list of switched-off commands. Both
registration and `/help` read it, so deleting a name turns that command back on.
The champion reports are `/player roles`, `builds`, `matchups`, `laning`, and `ranking`, each
switched on by its own line; `/player` registers with only the ones that are on.
`PLAYER_GROUP` in the same file is the one place that names the group. Each report
stays in its `champ_*.py` module and `commands/__init__.py` assembles the group.
`/owner disabled` privately lists them with their registered descriptions under Worlds
and Other, leaving out an empty group. The groups come from the same list, so it needs no upkeep. It covers commands only, not the Worlds or
TFT live pollers.
Besides the Worlds commands the list holds `/match-stats`, `/lane-compare`, `/jungle-lanes`,
and `/group-champs`. Their modules, saved data, collection jobs, tests, and
the descriptions in this file are retained. Controls on their existing posts keep working
until those posts are 24 hours old. Match posts keep their own charts and win rates.

### Saved matches first

Commands and pollers ask Riot only for the short list of a player's match IDs, so new
games always appear, then read each match from SQLite and fetch only missing ones.
Every finished League match with a tracked player, and its timeline once fetched, is saved in
the match cache; every
finished TFT match is saved in `post_matches`, outside League statistics. Unfinished
or malformed responses are not saved, nor are matches or timelines whose own ID differs from
the one requested. If Riot cannot list
matches, `/match-history`, `/player roles`, `/tft-match-history`, `/winrate`, `/player matchups`,
`/player laning`, `/player builds`, and `/player ranking` use saved games and say "Partial history".
Commands about one latest game report the failure instead of showing an older game.

### Games without a tracked player

The database gets a League match, timeline, live lobby, or expired post only if a tracked main
or alt (`accounts.json`, by PUUID) played in it. Teammates and partymates do not count.
`MatchCache._place` decides this for every write. If the account list is missing, empty, damaged,
or partly readable, or a record names no players, the game is saved. Games already
in the database are never removed, also when their account is.

- Other games are held in `lookups`, an in-memory SQLite database on the same connection with the
  same tables, compressed. Queries about a player read it after the season files, so `/winrate`,
  `/match-history`, and the `/player` reports find downloaded games as before. Statistics over every
  saved game (live role model, `/player ranking`, baselines) leave them out.
- A game leaves memory two hours after its last use (`LOOKUP_SECONDS`), or sooner, longest unused
  first, above 256 MB (`LOOKUP_BYTES`; 1,000 games with timelines take about 80 MB). A restart
  empties it. After that, a repeated lookup downloads the games again.
- When an account becomes tracked, its games still in memory move to their season files, 100 per
  database operation. The rest are fetched and saved when a command asks for them.
- `/winrate` with `teammate` or `group` asks Riot for nothing, so for untracked players it counts
  only games that are saved or still in memory.
- Post buttons: a match post carries its match and fetches a missing timeline. A `/player matchups`
  or `/player laning` post about an untracked player fetches the history again on the first click
  after a restart: it acknowledges, says so privately, shares one scan among clicks, and edits the
  post through the channel. If nothing can be fetched the post stays as it was.

### Games before patch 26.1

League games from before patch 26.1 are neither saved nor counted. Riot records patch 26.x
as `gameVersion` 16.x, so `history.is_from_dropped_patch` drops a major version below 16 and
keeps later ones and games without a readable version. `MatchCache.put` refuses dropped games
and the history scans skip them without calling them failures. `RiotClient.match_ids` never
lists games from before January 1, 2026 UTC (`history.MATCH_LIST_START`), so older ones are not
downloaded on each scan. TFT is unaffected.

### Indefinite stored-history retention

League and TFT matches, participants, fetched timelines, live encounter observations, rank
history, lane/rating aggregates, recap events and
delivery receipts, and Worlds schedule records have no age or count expiry.
Legacy prune calls are non-destructive. Deleted-message cleanup and completed
live-post cleanup still remove obsolete operational pointers. Report lookback
windows (including recap catch-up's 14 days), recent
encounter rules, and refresh TTLs remain independent of permanent storage.
Saved controls of Discord posts are the exception: at startup and every hour, records
of posts at least 24 hours old are removed in small batches. A match found only in
such a post (TFT results, and tracked League lobbies without a saved result) is first copied
to the separate `post_matches` table in the same transaction, outside League
statistics. Finished matches are copied there as they are posted. Records that cannot
be read or recognized are kept and counted in the log.
Previously pruned records are not restored. Only data actually fetched is stored.

## Games missed while the bot was off

One file, made in `data/` while the bot is stopped, decides what happens to the backlog
(`bot_app/catch_up.py`). Without either, the regular checks post up to 20 per account.

**Post them all:** `missed_games.json` with `{"ended_after_ms": <stop time in epoch ms>}`.

- `tracker_missed.py` lists every League game since then, 100 per page without a limit, and TFT
  pages back the same way. Only games that ended after the stop and are not in the processed
  ledger are posted; being saved does not count as handled. Older
  games are never posted, also after the catch-up, because the file stays in place.
- League goes out oldest first, one at a time through the regular collector and publisher, with
  a 3 second pause after each; then TFT the same way. Riot work has background priority and
  listing holds no state lock, so commands and live-game checks go on. New finished games follow
  the backlog. A restart continues where it stopped. A post that has not reached Discord yet
  holds the rest.
- A game or account Riot will not return is retried for an hour after the rest is posted, then
  given up on and logged. An outage of all of Riot never counts toward that hour. Modes that Riot does not list, such
  as ARAM: Mayhem, cannot be found afterwards.
- LP is shown only for a player's single missed game in that queue, when the saved and current
  win and loss counts differ by exactly that game and both ranks are below Diamond (which
  decays). Otherwise it is left out. The rank after a game is shown only on the last one, when the counts match.
- Daily recaps wait until the catch-up is finished, also past 4 p.m., then every day since the
  stop is posted, even beyond the usual 14 days.
- `finished_ms` is written into the file at the end.

**Post none:** `quiet_catch_up.json` with `{}`. League and TFT games that ended more than 30
minutes before the first match check are remembered, ranks are resynced, and none is posted or
counted in a daily recap. It is ignored when `missed_games.json` exists.

In regular checks too, a rank that counts more than one new game since the saved one gives no LP.
