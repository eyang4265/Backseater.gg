## Hard rules

This section is owned by the user. Never add, edit, reword, reorder, or remove
anything in it — not to reflect a code change, not to keep `AGENTS.md` and
`CLAUDE.md` in sync, not as cleanup — unless the user explicitly asks for that
change in this section. Every other instruction in this file, including the
"update the implemented-features sections" rule below, stops at this heading.
If a hard rule conflicts with anything else in this file or with a request,
say so and follow the hard rule.

<!-- Add hard rules below this line. -->

### Embed interactions must never time out

Every embed button, dropdown, and other component interaction must be
acknowledged within Discord's interaction deadline, including before any slow
Riot API, chart-rendering, or database work.

### Slash-command registration must remain sync-safe

Every Discord slash command must place all required options before all optional
options. Discord rejects the entire bulk command sync when a required option
follows an optional one, leaving existing commands with stale schemas. Before
finishing any public command change, run the network-free registration test and
verify startup logs contain `Synchronized application commands`.

### `/match` and `/live-game` are the announcements, not copies of them

Completed matches are one code path and live games are another, and the slash
command and the automatic announcement must each go through the same functions
in the same order.

Completed match — `announce.format_match` → `announce.build_announcement_embed`
→ `announce.MatchAnnouncementView` → `announce.remember_match_view_state`.
Callers: `/match` (`commands/match/match.py`) and the match poller
(`tracker.poll_and_announce` → `announce.publish`).

Live game — `announce.format_live_game` → `announce.build_live_game_embed` →
`announce.LiveGameAnnouncementView` → `announce.remember_live_game_view_state`.
Callers: `/live-game` (`commands/player/profile.py`) and the live-game poller
(`tracker.poll_live_games_and_announce` → `announce.publish_live_games`).

Never write a second embed builder, view, dropdown, chart, or button set for
either surface. Never branch inside those functions on whether the caller is a
command or a poller. Never inline "just this one field" into a command handler.
Any change to layout, fields, dropdown options, charts, or buttons goes into the
shared function, so both surfaces change together in the same edit.

Where the two genuinely must differ, the difference is a field on the
announcement dataclass that the shared code reads, never a forked call path.
If a change cannot be expressed that way, say so and stop rather than forking.

Deploy and restart production after code or runtime changes. Documentation-only edits (such as Markdown files) require no deployment or restart unless explicitly requested. For restarts, first stop every production bot process, then use system Python 3.9.25: `/usr/bin/python3 main.py`, never `.venv`.

Push only on an explicit request for that push; prior permission never covers
follow-up fixes. Push from the Oracle VM, never the laptop.

When you add or change a public slash command, update the `/help` command directory with its current description and usage instructions. Keep owner-only commands out of that directory.
Keep each public slash command in its own command module named after the command (for example, `/mastery` belongs in `commands/mastery.py`). Move reusable logic shared by multiple commands into a separate shared module.

For any new command that requires a player, default to the account linked to the invoking Discord user when no player is supplied. For commands that require a match, default to that account's most recent match. Player-oriented commands should provide an optional `server` option plus a single combined `username` option (League or Discord username) so callers can select another account when needed; resolve it through `shared.resolve_username`/`target_for`, never separate `summoner`/`user` options.

Default embed layout for tabular data should follow `/jungle-lanes`'s pattern: separate inline `embed.add_field` columns (name/label, then each stat) so Discord aligns the values automatically, rather than single-line text with inline markdown or manual padding.

Every Discord embed field value must be 1,024 characters or fewer. When a
tabular result can exceed that limit, split it at row boundaries into multiple
fields or pages before sending or editing the embed.

Automatic match announcements and `/match` must always render the same embed layout, fields, toggles, and buttons; keep them using the same shared rendering code rather than diverging implementations. The same requirement applies to automatic live-game announcements and `/live-game`.

Whenever functionality is added, changed, or removed, update the implemented-
features sections in both `AGENTS.md` and `CLAUDE.md`, keep their development
instructions synchronized, and update all affected docstrings before finishing
the task.

## Development instructions

Commands with a `queue` option default to shared `QUEUE_SCOPES`: All Games, Ranked, Ranked Solo/Duo, Ranked Flex; default selection is All Games. Use other choices only when explicitly requested.

Read the [feature reference](docs/implemented-features.md) first; update it
and root summaries for behavior changes. Keep debugging in Git on the VM.

`/help` and `/commands` share [help_menu.py](bot_app/commands/help_menu.py); change
them together. Guides in [info/commands.py](bot_app/commands/info/commands.py) name every
public option in backticks, and `tests/test_help.py` checks this.

Keep all command responses concise: results, filters, dates, and page numbers.
Put command descriptions, methodology, and retention notes in `/help`
and docs. Keep error, empty, progress, and partial-result statuses brief.

Always update `/emoji` and its help/docs when adding, changing, or removing
emojis, markers, aliases, or their meanings.

Keep [Bot Patch Notes](PATCH_NOTES.md) for impactful public-facing changes only;
ask before adding entries. Never include owner-only command additions or updates.
Use the current date, newest first, with an America/Los_Angeles timestamp per
entry. `/patch-notes` reads this file directly; describe behavior, not commits.

Keep everything from this heading onward identical in `AGENTS.md` and `CLAUDE.md`.
Each root file has a 12 KiB budget; move editable detail to the reference.
`tests/test_agent_docs.py` checks synchronization, size, and local Markdown links.
It never rewrites either hard-rule section.

Declare slash-command options with `@discord.option(...)` decorators. Postponed
`discord.Option(...)` annotations can register as strings and fail at invocation.
Register commands explicitly through `bot_app.commands.register_all`; keep Riot
transport, retries, and rate limits in `RiotClient`.

## Shared code

Use these, and extend them instead of writing another. If one doesn't fit, say why first.

- **One match:** `RiotClient.match`, `tft_match`, `match_timeline`; all read saved data before asking Riot.
- **Latest game:** `latest_match_id_or_reply`, `recent_match_id` in [shared.py](bot_app/commands/shared.py).
- **Match lists:** [match_history.py](bot_app/match_history.py): `saved_first_pages` for lists shown to a player
  (`tft=True` for TFT), `history_pages` for long scans.
- **Scan cooldown:** `limit_history_scan`; return True only once the user has a result.
- **Threads:** `riot_to_thread` for a command's Riot work, `run_background` for long scans.
  Acknowledge the interaction before either.
- **Match SQL:** only in [MatchCache](bot_app/match_cache.py), which writes only games with a tracked
  player to disk and holds others in memory for a while.
- **Results:** `player_result`, `tft_result`, `result_label` in [history.py](bot_app/history.py). A remake is a win if
  it gained LP, a loss if it lost LP, and otherwise left out. `remake_lp_changes` supplies that LP.
- **LP text:** `format_lp_change`: unknown LP stays blank, and a 0 LP loss is `-0`. Omit `won` for totals.
- **Days and sessions:** `daily_summary.PACIFIC`; `recent_standings`, `season_standings`, `days_label` in
  [lp_history.py](bot_app/lp_history.py). Sessions: its `session_start`; recap rules in [recap_sessions.py](bot_app/recap_sessions.py).
- **Players:** `target_or_reply`, `tft_target_for`; a League name without a tag means a tracked account, then `#NA1`; `send_player_reply` adds the dropdown for a player's other accounts, and `renders(combined=…)` its All Accounts entry.
- **Queues:** names and IDs in [queues.py](bot_app/queues.py); `champstats.QUEUE_SCOPES` for filters.
- **Pages and buttons:** `Paginator`; `PostView` with `remember_view_state` for 24-hour controls.

`tests/test_architecture.py` lists the allowed exceptions.

## Project map

| Work area | Start here |
| --- | --- |
| Startup and settings | [main.py](main.py), [config.py](bot_app/config.py), [runtime.py](bot_app/runtime.py) |
| Commands and registration | [commands/](bot_app/commands/), [register_all](bot_app/commands/__init__.py); public usage in [commands/](commands/) |
| Player lookup and defaults | [shared.py](bot_app/commands/shared.py), [routing.py](bot_app/routing.py), [account_registry.py](bot_app/account_registry.py) |
| Announcements and polling | [announce.py](bot_app/announce.py), [announcement_models.py](bot_app/announcement_models.py), [tracker.py](bot_app/tracker.py) |
| Shared embeds, charts, controls | [render.py](bot_app/render.py), [charts.py](bot_app/charts.py), [command_views.py](bot_app/command_views.py) |
| Riot and metadata access | [riot.py](bot_app/riot.py), [ddragon.py](bot_app/ddragon.py) |
| Persistence | [store.py](bot_app/store.py), [match_cache.py](bot_app/match_cache.py), [deliveries.py](bot_app/deliveries.py) |
| Analysis | [timeline.py](bot_app/timeline.py), [rating.py](bot_app/rating.py), [rating_baselines.py](bot_app/rating_baselines.py), [lane_matchups/](bot_app/lane_matchups/) |
| Regression tests | [tests/](tests/); patch names where split modules (`announce_*`, `store_*`…) use them |

## Verification

Run checks on the VM with system Python; registration/docs are offline.

```sh
# Documentation checks
/usr/bin/python3 -m unittest tests.test_agent_docs

# Registration and architecture
/usr/bin/python3 -m unittest tests.test_architecture

# Shared announcements, publishing, and rendering
/usr/bin/python3 -m unittest tests.test_announce tests.test_publish tests.test_render

# Full offline suite
/usr/bin/python3 -m unittest discover -s tests -t .
```

## Deployment

Work only through `ssh backseater-prod` in `/opt/discord-bot`: edit, test,
debug, commit, and push to GitHub on the VM. Keep no laptop checkout or backups.
Never sync laptop files onto production. Before code/runtime restarts, stop
`discord-bot.service` and every bot process; use `/usr/bin/python3 main.py`
(Python 3.9.25). Verify active service and fresh logs containing
`Synchronized application commands`. Docs need no restart. Keep secrets,
runtime data, caches, and migration backups out of Git.

## Implemented features

Details are in the [feature reference](docs/implemented-features.md):

- [League announcements and controls](docs/implemented-features.md#league-announcements-and-persistent-controls)
- [Worlds](docs/implemented-features.md#worlds-esports-announcements) (switched off, code kept)
- [Teamfight Tactics](docs/implemented-features.md#teamfight-tactics)
- [Accounts and player resolution](docs/implemented-features.md#accounts-and-player-resolution)
- [Commands and statistics](docs/implemented-features.md#commands-and-champion-statistics);
  [switched-off commands](docs/implemented-features.md#disabled-commands), listed by `/owner disabled`;
  [owner debug sessions](docs/implemented-features.md#owner-debug-sessions)
- [Timeline analysis and ratings](docs/implemented-features.md#timeline-analysis-and-ratings)
- [Runtime and storage](docs/implemented-features.md#runtime-and-storage)
