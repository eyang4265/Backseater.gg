# Simpler, consistent `/player` commands

Status: draft, waiting for approval. Written against commit `15faab6`.

## Why

The `/player` commands have too many options and do not match each other or the rest
of the bot. In about 20 logged runs since September 20, only `champion`, `role`, and
`username` were ever set.

## Goals

- Type who and which champion. Change everything else on the post.
- Use the same queue choices, role names, defaults, and account dropdown in all five.
- Keep `builds` as one command that covers runes, items, and boots.

## Not included

- `/winrate` and `/match-history` keep their typed filters.
- No separate `/player runes` command and no merge of `matchups` and `laning`.
- No "All Accounts" entry; the Account dropdown shows one account at a time.
- Which games count, and how wins and gold leads are worked out, stay the same.

It has failed if a filter click is left unanswered, or if changing a filter lists a
tracked player's whole history from Riot again.

## Approaches considered

1. **Dropdowns on the post (chosen).** Fewest options, and a filter change needs no new
   command. Costs more work: `builds` and `ranking` posts save only a finished result.
2. **Options only.** Match names and defaults, and drop `filter` and `since_patch`.
   Quicker, but `builds` keeps six options and every change means running it again.

## Commands

| Command | Options, in order | Controls on the post |
| --- | --- | --- |
| `/player roles` | `username`, `server` | Queue, Account |
| `/player builds` | `champion` (required), `username`, `server`, `patch` | Build and Runes buttons, pages, Queue, Role, Account |
| `/player matchups` | `champion` (required), `username`, `server` | Your role, Enemy role, Queue, Account, pages |
| `/player laning` | `champion` (required), `username`, `server` | Same as `matchups` |
| `/player ranking` | `min_games` (default 10) | Queue, pages |

Removed options: `queue`, `role`, `filter`, `since_patch`.

Discord allows five rows of controls. `matchups` and `laning` use all five. `builds`
uses four, because its two view buttons share a row with the page buttons. Account
appears only for someone with several linked accounts, as elsewhere.

### `builds` post

```text
Jayce Builds — Name#Tag
All Games · Top · 84 games · 47W–37L · 56.0% WR
Final Items      Record         Win Rate
...
Boots            Record         Win Rate
...
Under 1% usage or 3 games hidden · Page 1/2
[Build] [Runes] [Previous] [Next]
[Queue: All Games]
[Role: Top]
[Account]
```

It opens on Build, which shows final items and boots together. Runes shows keystones
and other runes, as today. Both views come from the saved report, so switching between
them loads nothing. The command description names runes, items, and boots.

## Shared behavior

- **Queue:** `QUEUE_SCOPES` (All Games, Ranked, Ranked Solo/Duo, Ranked Flex), opening on
  All Games. `roles` can count only games that have roles, so its All Games equals
  today's All SR. `ranking` loses its ARAM, Arena, and other single-mode filters.
- **Role:** All Roles plus the five roles. It opens on the role with the most counted
  games on that champion across all queues. A tie goes to the first in Top, Jungle, Mid,
  ADC, Support order; with no games it is All Roles. The role is saved with the post and
  stays the same when the account changes.
- **Enemy role:** opens on All Roles and can return to it, which the current buttons cannot.
- **Patch:** suggestions list each of the six newest patches twice, as `26.24` and
  `Since 26.24`. Typing an older patch works in either form. Anything else gets a short
  private error before a scan starts.
- **Rare picks:** always hidden, and the footer says so. `builds` hides choices below 1%
  usage or 3 games, except No Boots. `matchups` and `laning` hide enemies at 1% of games or
  less, with no 3-game minimum, since that would empty the table for less-played champions.
  If hiding would leave a table empty, it shows every row and omits that footer note.
- **Titles:** `<Champion> Builds — <player>`, `<Champion> Matchups — <player>`,
  `<Champion> Laning — <player>`, `Champion Roles` (the player stays in the author line),
  and `Champion Ranking`. Progress and error posts use the same title.

## Loading and clicks

- Every click is acknowledged before any loading.
- `matchups` and `laning` still show the saved table during the first scan, but controls
  appear only when the scan ends. This stops a click and the scan overwriting each other,
  and lets the opening role use the full history.
- **Filter change, tracked player:** worked out again from saved games, without listing
  Riot history. `laning`, and `builds` for ADC games, may need timelines that were not
  loaded for the first role. Only missing ones are fetched.
- **Filter change, untracked player:** saved games may be gone, so they are fetched again,
  as `matchups` does today.
- **Account change:** scans the chosen account, as `/winrate` does. It follows the command's
  own cooldown rule: shared 60 seconds for `roles`, `builds`, and `laning`, none for `matchups`.
  If the reader already has a scan running, they get a private message to wait.
- **Slow change:** the reader gets a private "fetching" message and the post changes when
  it is done. If it fails, the post stays as it was and the reader is told privately.
- **Ranking:** the scan works out all four queues at once and saves their rows with the
  post, so changing queue is immediate. Its controls now last 24 hours instead of 2 minutes.
- Controls work for anyone for 24 hours and survive restarts.

## Posts made before the update

`builds`, `matchups`, and `laning` posts under 24 hours old have controls that no longer fit.
A click on one gets a private reply to run the command again. Their old control IDs are
not reused.

## How it fits the code

- Queue, Role, Enemy role, and Account use `SettingMenu`, `renders`, and `send_player_reply`
  from `commands/account_switch.py`. `prepare` handles loading, following `/winrate`.
- `ranking` has no player to switch, so it has its own saved view built on `PostView`.
- `matchups` and `laning` keep sharing `commands/matchup_report.py`.
- `answer_expired_click` in `post_records.py` answers the old controls, next to those of
  removed commands.
- Scans keep using `every_match`, `with_progress`, and `queue_player_scan`.

## Checks

- Registration: exact options and order for all five, required ones first.
- Each filter gives the same numbers as today's matching typed option.
- Opening role: most played, tie, and no games. Patch: both forms, older, and invalid.
- Rare picks: hidden, No Boots kept, and the everything-would-be-hidden case.
- Clicks: acknowledged first, work after a restart, tracked players do not trigger a
  history listing, failures leave the post alone, and old posts get their reply.
- At most five control rows with several linked accounts; fields stay within 1,024 characters.
- `/help` names every option. Full offline suite passes on system Python.

## Also update

`/help` guides, `commands/champ-*.md`, `docs/implemented-features.md`, and docstrings.
Adding a `PATCH_NOTES.md` entry needs the owner's approval. Deploy with the restart steps
in `AGENTS.md`, and confirm the log shows `Synchronized application commands`.

## Left to the builder

Internal names, control IDs, how saved records are laid out, and the exact wording of
short status messages.
