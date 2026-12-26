# VibeCode Bot

A Discord bot that tracks Riot accounts: it announces League ranked matches
with LP changes and a damage chart, plus completed Teamfight Tactics
placements with per-tracked-player LP changes. It renders League live lobbies
with each player's rank and exposes TFT through the explicitly prefixed
`/tft-match` command. (TFT live lobbies are disabled while Riot's
Spectator-TFT-V5 endpoint returns HTTP 403 for the TFT key.) Owner-only
`/account add` resolves and stores both the League
and TFT PUUIDs; `/tft-add` remains available when the TFT Riot ID differs or its
half needs to be retried, and `/tft-update` refreshes the TFT PUUID from a
stored League PUUID for every tracked account. It also answers profile and mastery
lookups. (`/match-stats` and the other commands listed in
`bot_app/commands/disabled.py` are switched off for now.) `/match-history` shows up to
ten recent games with their result, champion, KDA, CS, queue, duration, and a
W/L score; mode and champion filters search recent games for up to ten matches.

`/help` lists the public League/general commands, with buttons to switch to the
TFT-prefixed ones. Both lists are generated from the registered command tree, so
new public commands appear automatically.

## Running it

```bash
python3 -m pip install -r requirements.txt
```

Configuration is read from environment variables first, then systemd credentials,
then `json/secrets.json` (gitignored — copy `json/secrets.example.json` and fill it
in). Required: `DISCORD_TOKEN`, `RIOT_API_KEY`, `DISCORD_OWNER_ID`,
`ANNOUNCEMENT_CHANNEL_ID`. TFT commands additionally require `TFT_API_KEY`.
Optional: `GUILD_IDS`,
`POLL_INTERVAL_SECONDS`, `MAX_TRACKED_ACCOUNTS`,
`MATCH_CACHE_ENABLED`, `LOG_LEVEL`, and `VIBECODE_DATA_DIR` (defaults to the
gitignored `data/` directory).

```bash
/usr/bin/python3 main.py
```

## Tests

```bash
python3 -m unittest discover -s tests -t .
```

The suite covers pure logic, pollers, registry, LP history, guild routing, and
SQLite storage. Network access is blocked unless `VIBECODE_TEST_NETWORK=1` is
set explicitly, so ordinary discovery needs neither live services nor credentials.

For focused test commands and a code map, see [the agent guide](AGENTS.md#verification).
Documentation checks run with normal test discovery or on their own:

```bash
/usr/bin/python3 -m unittest tests.test_agent_docs
```

They check that editable `AGENTS.md`/`CLAUDE.md` sections match, each root guide
stays within 12 KiB, and local Markdown links and section anchors resolve.
The checks do not modify the protected hard rules.

## Layout

`bot_app` separates pure rules, adapters, presentation, and Discord handlers.
Architecture tests keep pure modules free of I/O dependencies and keep shared
modules from importing commands. `announce`, `tracker`, `store`, `render`, and
`charts` are the entry points for modules with the same prefix (`state_files` and
`chart_style` hold their shared basics).

| Layer | Modules | Responsibility |
| --- | --- | --- |
| Configuration | `config`, `runtime` | Settings, and the handle to the Discord client |
| Domain | `routing`, `queues`, `positions`, `timeline` | Pure logic, no I/O |
| Services | `ranks`, `history`, `lp_history`, `leaderboard` | Rank math and stored-state queries; `ranks.fetch_ranks` delegates to Riot |
| Adapters | `riot`, `ddragon`, `store`, `match_cache` | Riot API, Data Dragon, JSON and SQLite state |
| Presentation | `emoji`, `render`, `charts` | Embeds, team columns, images |
| Features | `announce`, `tracker`, `account_registry` | Polling, formatting, publishing, account management |
| Interface | `commands/` | Slash-command cogs |

Two rules keep it that way:

- **`riot.RiotClient` owns every call to the Riot API.** Rate limiting,
  retries, and response caching live there and nowhere else.
- **Commands are registered explicitly** via `commands.register_all(bot)`, not
  as an import side effect, so no module depends on import order.

## Notes for maintainers

- Data Dragon data is indexed once per patch; look champions up through
  `ddragon.catalog()` rather than scanning the payload.
- Per-player lookups in a ten-player lobby are fanned out concurrently in
  `render`. Adding a new per-player Riot call means adding it to
  `render._lookup_player`, not calling it in the row loop.
- Poller state files are written atomically. Anything persisted per player
  belongs on `store.PlayerState`.
- Mutable accounts, poller state, caches and diagnostics live
  under `data/`, never in source control. Legacy `json/` state is copied there
  automatically when it is newer and retained as a local backup, which keeps
  upgrades safe while the previous bot process is still running.
- Edit `requirements.in` when dependencies change; `requirements.txt` is the
  Python 3.9 production lock consumed by local setup and CI.
