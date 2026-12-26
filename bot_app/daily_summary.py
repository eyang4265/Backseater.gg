"""Persistent per-channel recaps of Solo, Flex, and other League games, one per Pacific day.

Each player's sessions count whole for one day and the post waits for running ones;
``recap_sessions`` holds those rules.
"""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
import logging
import re
import threading
from zoneinfo import ZoneInfo

import discord

from . import catch_up, ddragon
from .config import DATA_DIR, get_settings
from .channel_preferences import disabled_guilds, channel_is_disabled
from .emoji import champion_emoji, prefixed
from .history import format_lp_change, game_span, is_remake, remake_result
from .match_cache import get_match_cache
from .paginator import Paginator
from .queues import FLEX_QUEUE_ID, SOLO_QUEUE_ID, queue_name
from .render import make_embed
from .render_text import standing_text
from .store import (StateFileError, load_accounts, load_guild_channels, load_teammates, load_tft_accounts,
                    read_cache_json, read_json, remember_embed_button_state, write_json)

LOGGER = logging.getLogger(__name__)
STATE_PATH = DATA_DIR / "daily_summary.json"
PACIFIC = ZoneInfo("America/Los_Angeles")


@dataclass(frozen=True)
class RecapPage:
    """One recap page: its button, wording, and queue (None for every other mode).

    The footer also marks saved embeds as this page's player-block layout.
    """

    key: str
    button: str
    title: str
    footer: str
    empty: str
    queue_id: int | None = None


SOLO_PAGE = RecapPage("solo", "Solo", "Daily Ranked Solo Recap", "Ranked Solo/Duo · 4 AM Pacific reset",
                      "No ranked solo games this gaming day.", SOLO_QUEUE_ID)
FLEX_PAGE = RecapPage("flex", "Flex", "Daily Ranked Flex Recap", "Ranked Flex · 4 AM Pacific reset",
                      "No ranked flex games this gaming day.", FLEX_QUEUE_ID)
OTHER_PAGE = RecapPage("other", "Other Games", "Daily Other Games Recap",
                       "ARAM, normals and other modes · 4 AM Pacific reset", "No other games this gaming day.")
RECAP_PAGES = (SOLO_PAGE, FLEX_PAGE, OTHER_PAGE)
# Whether a player gained or lost LP over the day; explained by /emoji.
LP_GAIN_MARKER, LP_LOSS_MARKER = "🟦", "🟥"
_STATE_LOCK = threading.RLock()
_POLL_LOCK = asyncio.Lock()
_HELD = {}  # Why each channel is waiting, so a hold is logged once and not every minute.


class RecapPaginator(Paginator):
    """One public recap message with persistent, immediately acknowledged buttons.

    Every embed of every page is held in one list. Page buttons (Solo, Flex, Other
    Games) jump to a page's first embed, and First/Prev/Next/Last, shown only when
    the open page has several embeds, stay within it. Recaps saved before there were
    pages have no page buttons.
    """

    def __init__(self, embeds, *, page=0):
        """Restore aligned embeds and the selected one with stable button IDs."""
        if not embeds:
            raise ValueError("A recap needs at least one page")
        embeds = [_align_recap_embed(embed) for embed in embeds]
        # Each group is a page and the range of its embeds; old recaps are one group.
        self._groups = []
        for index, embed in enumerate(embeds):
            kind = _recap_page(embed)
            if self._groups and self._groups[-1][0] == kind:
                self._groups[-1][2] = index
            else:
                self._groups.append([kind, index, index])
        self._mode_buttons, self._nav_buttons = [], []
        super().__init__(embeds, author_id=0, page_size=1, timeout=None,
                         render_page=lambda items, _page, _pages: items[0])
        paged = len(self._groups) > 1
        for kind, first, _last in self._groups if paged else ():
            button = discord.ui.Button(label=kind.button if kind else "Recap", row=0,
                                       custom_id=f"daily_recap:page:{kind.key if kind else 'old'}")
            button.callback = self._opens(first)
            self._mode_buttons.append(button)
        for original, action in zip(tuple(self.children), ("first", "previous", "next", "last")):
            button = discord.ui.Button(label=original.label, style=original.style, row=int(paged),
                                       custom_id=f"daily_recap:{action}")
            button.callback = self._moves(action)
            self._nav_buttons.append(button)
            setattr(self, f"{action}_button", button)
        self.page = min(max(page, 0), self.max_page)
        self._sync_buttons()

    def _group(self):
        """Return the open page with its first and last embed positions."""
        return next(group for group in self._groups if group[1] <= self.page <= group[2])

    def _opens(self, first):
        """Return the callback of a button that opens a page at its first embed."""
        async def callback(interaction):
            await self._go_to(first, interaction)
        return callback

    def _moves(self, action):
        """Return the callback of a button that moves within the open page only."""
        async def callback(interaction):
            _kind, first, last = self._group()
            target = {"first": first, "previous": self.page - 1, "next": self.page + 1, "last": last}[action]
            await self._go_to(min(max(target, first), last), interaction)
        return callback

    def _sync_buttons(self):
        """Highlight the open page and show movement buttons only when it overflows."""
        if not self._nav_buttons:
            return  # Still being built.
        group = self._group()
        _kind, first, last = group
        self.clear_items()
        for button, other in zip(self._mode_buttons, self._groups):
            button.disabled = other is group
            button.style = discord.ButtonStyle.primary if button.disabled else discord.ButtonStyle.secondary
            self.add_item(button)
        self.first_button.disabled = self.previous_button.disabled = self.page == first
        self.next_button.disabled = self.last_button.disabled = self.page == last
        for button in self._nav_buttons if last > first else ():
            self.add_item(button)

    async def _go_to(self, page, interaction):
        """Acknowledge before editing or saving the page for restart restoration."""
        await interaction.response.defer()
        self.page = min(max(page, 0), self.max_page)
        self._sync_buttons()
        await interaction.edit_original_response(embed=self.render(), view=self)
        await remember_recap_view(interaction.message, interaction.channel_id, self)


async def remember_recap_view(message, channel_id, view):
    """Save every embed and the selected one in the existing persistent-view store.

    A failed save is only logged: the buttons then last until a restart, while an
    error here would make an automatic recap post again.
    """
    try:
        await asyncio.to_thread(remember_embed_button_state, message.id, channel_id, "daily_recap",
                                {"embeds": [embed.to_dict() for embed in view.items], "page": view.page})
    except Exception:
        LOGGER.exception("Could not save the buttons of a daily recap in channel=%s", channel_id)


def completed_window(now):
    """Return the latest closed local 4-to-4 window, preserving DST boundaries."""
    local = now.astimezone(PACIFIC)
    end_day = local.date() if local.hour >= 4 else local.date() - timedelta(days=1)
    end = datetime.combine(end_day, time(4), PACIFIC)
    start = datetime.combine(end_day - timedelta(days=1), time(4), PACIFIC)
    return start, end


def _prune(state, now):
    """Retain recap events and delivery receipts indefinitely."""
    return None


def _state(now_ms):
    """Load private journal state; a new install starts collecting from now."""
    state = read_json(STATE_PATH, {})
    state.setdefault("started_ms", now_ms)
    state.setdefault("channels", {})
    return state


def _known_names(game_type):
    """Resolve registered identities, including League teammates missing from Mayhem payloads."""
    registries = (load_tft_accounts(),) if game_type == "tft" else (load_teammates(), load_accounts())
    return {account.puuid: account.riot_id for registry in registries for account in registry.values()
            if account.riot_id and account.riot_id not in ("Unknown player", "Unknown teammate", "Unknown TFT player")}


def record_announcement(channel_id, announcement, *, now=None, names=None):
    """Journal automatic matches from every queue, with registered names, champions, and the queue ID.

    Recaps sort the games into pages when they are built; LP history reads all events.
    The real start and end are saved too, because recaps group games into sessions.
    """
    metadata = announcement.match.get("metadata", {})
    match_id = metadata.get("matchId") or metadata.get("match_id")
    if not isinstance(channel_id, int) or not match_id:
        return
    now = now or datetime.now(timezone.utc)
    now_ms = int(now.timestamp() * 1000)
    known = _known_names(announcement.game_type)
    known.update({puuid: name for puuid, name in (names or {}).items()
                  if name and name != "Unknown player"})
    players = []
    for p in announcement.match.get("info", {}).get("participants", []):
        puuid = p.get("puuid")
        if puuid not in announcement.highlight_puuids:
            continue
        name = p.get("riotIdGameName") or p.get("summonerName")
        tag = p.get("riotIdTagline")
        if name and tag:
            name += "#" + tag
        name = known.get(puuid) or name or p.get("riotId") or "Unknown player"
        lp_text = announcement.lp_changes.get(puuid, "")
        lp = re.fullmatch(r"([+-]?\d+) LP", lp_text)
        player = {"puuid": puuid, "name": name, "win": p.get("win"),
                  "placement": p.get("placement"), "lp": int(lp[1]) if lp else None}
        # Live lobbies, all that is known of a game without results, only have the ID.
        champion = p.get("championName") or p.get("championId")
        if champion:
            player["champion"] = champion
        players.append(player)
    info = announcement.match.get("info", {})
    event = {"posted_ms": now_ms, "game_type": announcement.game_type,
             "queue_id": info.get("queueId") or info.get("queue_id"),
             "unavailable": announcement.result_unavailable, "remake": is_remake(info), "players": players}
    span = game_span(announcement.match)
    if span:
        event["start_ms"], event["end_ms"] = span
    with _STATE_LOCK:
        state = _state(now_ms)
        channel = state["channels"].setdefault(str(channel_id), {"events": {}, "sent": {}, "started_ms": now_ms})
        channel["events"].setdefault(f"{announcement.game_type}:{match_id}", event)
        _prune(state, now)
        write_json(STATE_PATH, state)


def announced_lp_changes(game_type, puuid, match_ids):
    """Read this player's recorded LP for the requested games from the announcement journal."""
    changes = {}
    for channel in read_json(STATE_PATH, {}).get("channels", {}).values():
        events = channel.get("events", {})
        for match_id in match_ids:
            event = events.get(f"{game_type}:{match_id}", {})
            for player in event.get("players", []):
                if player.get("puuid") == puuid and type(player.get("lp")) is int:
                    changes[match_id] = player["lp"]
    return changes


def _recap_page(embed):
    """Return the page an embed belongs to, or None for the older column layouts."""
    footer = (embed.footer.text or "") if embed.footer else ""
    # Recaps saved before sessions were used end in "4 AM–4 AM Pacific".
    return next((page for page in RECAP_PAGES if footer.startswith(page.footer.replace(" Pacific reset", ""))), None)


def _align_recap_embed(embed):
    """Upgrade recaps saved with columns; player-block recaps come back unchanged."""
    embed = embed.copy()
    if _recap_page(embed):  # Player names may match old column headers.
        return embed
    fields = {field.name: field.value.splitlines() for field in embed.fields}
    game_key = "G" if "G" in fields else "Games"
    if set(fields) == {"Player", game_key, "W/L · LP"}:
        players, games, records = fields["Player"], fields[game_key], fields["W/L · LP"]
        if len(players) == len(games) == len(records) and all(" · " in row for row in records):
            stats, lps = [], []
            for games_played, row in zip(games, records):
                record, lp = row.rsplit(" · ", 1)
                record = "" if record in ("-", r"\-", "—") else record.replace(" / ", "/")
                stats.append(f"{games_played} {record}".rstrip())
                lps.append("−" + lp[1:] if lp.startswith("-") else lp)
            embed.clear_fields()
            for name, values in (("Player", players), ("Games W/L", stats), ("LP", lps)):
                embed.add_field(name=name, value="\n".join(values), inline=True)
    for index, field in enumerate(embed.fields):
        if field.name == "G · W/L":
            stats = []
            for line in field.value.splitlines():
                games_played, _separator, record = line.partition(" · ")
                record = "" if record in ("-", r"\-", "—") else record
                stats.append(f"{games_played} {record}".rstrip())
            embed.set_field_at(index, name="Games W/L", value="\n".join(stats), inline=field.inline)
        if field.name == "G W/L":
            embed.set_field_at(index, name="Games W/L", value=field.value, inline=field.inline)
        if field.name == "LP":
            # Discord strips empty lines; invisible cells retain each player's row.
            values = ["\u200b" if line in ("", "-", r"\-", "—") else line
                      for line in field.value.splitlines()]
            embed.set_field_at(index, name=field.name, value="\n".join(values) or "\u200b", inline=field.inline)
        if field.name == "Player":
            names = []
            for line in field.value.splitlines():
                suffix = " (TFT)" if line.endswith(" (TFT)") else ""
                name = line[:-len(suffix)] if suffix else line
                names.append(name.rsplit("#", 1)[0] + suffix)
            embed.set_field_at(index, name=field.name, value="\n".join(names), inline=field.inline)
        if field.name == "Games":
            embed.set_field_at(index, name="G", value=field.value, inline=field.inline)
        if field.name == "W/L · LP":
            value = "\n".join("\\" + line if line.startswith("- · ") else line
                              for line in field.value.splitlines())
            embed.set_field_at(index, name=field.name, value=value, inline=field.inline)
    fields = {field.name: field.value.splitlines() for field in embed.fields}
    if set(fields) == {"Player", "Games W/L", "LP"}:
        names, stats, lps = fields["Player"], fields["Games W/L"], fields["LP"]
        records = [re.fullmatch(r"(\d+)(?:\s+(\d+/\d+))?", row) for row in stats]
        if len(names) == len(records) == len(lps) and all(records):
            embed.clear_fields()
            values = (("Player (Games)", [f"{name} ({row[1]})" for name, row in zip(names, records)]),
                      ("W/L", [row[2] or "\u200b" for row in records]), ("LP", lps))
            for name, rows in values:
                embed.add_field(name=name, value="\n".join(rows), inline=True)
    return embed


def _record_with_lp(record, lp):
    """Keep W/L and LP on aligned rows without Markdown list markers."""
    record = re.sub(r" · \d+ unavailable$", "", record)
    if re.fullmatch(r"0\s*/\s*0", record):
        record = "-"
    if record == "-":
        record = r"\-"
    lp = re.sub(r" \(\d+ games\)$", "", lp)
    return f"{record} · {lp}"


def _signed(lp, won=None):
    """Format an LP change with a true minus; a single lost game's zero shows −0."""
    return format_lp_change(lp, won).replace("-", "−")


def _champion_key(champion):
    """Return one lowercase name for a champion saved by name or live-game ID, or None."""
    if isinstance(champion, int):
        catalog = ddragon.catalog()
        found = catalog.by_key(champion) if catalog else None
        champion = found.internal_id if found else None
    return champion.lower() if champion else None


def _most_played(champions):
    """Return the champion played most, or of those tied the latest; expects play order."""
    counts = Counter(champions)
    return max(reversed(champions), key=counts.__getitem__, default=None)


def _ranks(rows, page):
    """Return each player's rank values around the day's games, from saved standings only.

    A failed read leaves the ranks out rather than holding back the page.
    """
    from .lp_history import match_standings, rank_values  # It imports this module.

    if page.queue_id is None or not rows:
        return {}
    try:
        standings = match_standings([puuid for _game_type, puuid in rows], page.queue_id)
        return {key: rank_values(standings[key[1]], row["match_ids"], row["lp"]) for key, row in rows.items()}
    except Exception:
        LOGGER.exception("Could not read the ranks for the %s page of a daily recap", page.key)
        return {}


def _player_block(row, page, suffix="", ranks=()):
    """Return one player's field name and value, led by their most-played champion's icon.

    Ranked pages show name and LP, marked 🟦 for a gain or 🟥 for a loss (nothing for 0),
    then the rank before and after the day's games, then record and games. Unknown icons,
    LP, ranks, or results are left out. Other Games shows name and games, then the games
    per mode, most played first.
    """
    name = row["name"].rsplit("#", 1)[0].strip() or "Unknown player"
    title = discord.utils.escape_markdown(name[:80])[:100] + suffix
    title = prefixed(champion_emoji(None, name=_most_played(row["champions"])), title)
    if page.queue_id is None:
        modes = sorted(row["modes"].items(), key=lambda item: (-item[1], item[0]))
        return f"{title} · {_count_games(_played(row))}", " · ".join(f"{count} {mode}" for mode, count in modes)[:1024]
    wins, games = row["wins"], row["games"]
    if row["lp_games"]:
        won = wins == 1 if games == 1 and not row["unknown"] else None
        marker = LP_GAIN_MARKER if row["lp"] > 0 else LP_LOSS_MARKER if row["lp"] < 0 else None
        title += f' · {prefixed(marker, _signed(row["lp"], won))} LP'
    record = f"{wins}W {games-wins}L · " if games else ""
    lines = [" → ".join(map(standing_text, ranks))] if ranks else []
    return title, "\n".join([*lines, f"{record}{_count_games(_played(row))}"])


def _played(row):
    """Return a player's games, including those with an unavailable result."""
    return row["games"] + row["unknown"]


def _count_games(count):
    """Return a game count with its unit."""
    return f"{count} game{'' if count == 1 else 's'}"


def summary_embeds(events, start, end, page=SOLO_PAGE):
    """Render one recap page: its day total and one block per player.

    Ranked pages run from the highest LP change to the lowest. Each of their embeds
    repeats the page's distinct match count and net LP, which also picks the side
    color: green up, red down, gold for 0, unknown LP, or no games. Other Games is
    grey, counts matches without LP, and lists the most games first.
    Events come in the order played. Reads saved ranks, so call it off the event loop.
    Names of older events are recovered by PUUID. Blocks stay readable on phones,
    where Discord stacks inline columns; the owner chose them as an exception to
    the table-column rule, for this recap only.

    A remake counts only by its recorded LP, in player blocks and the total alike.
    """
    totals = defaultdict(lambda: {"name": "", "games": 0, "wins": 0, "unknown": 0, "lp": 0, "lp_games": 0,
                                  "modes": Counter(), "champions": [], "match_ids": []})
    known = {}
    matches = 0
    for event in events:
        counted = False
        for player in event["players"]:
            remake = event.get("remake") and not event["unavailable"]
            if remake and remake_result(player.get("lp")) is None:
                continue
            counted = True
            row = totals[(event["game_type"], player["puuid"])]
            name = player["name"]
            if not name or name == "Unknown player":
                kind = event["game_type"]
                if kind not in known:
                    known[kind] = _known_names(kind)
                name = known[kind].get(player["puuid"], name)
            if name and (name != "Unknown player" or not row["name"]):
                row["name"] = name
            if event["game_type"] == "tft":
                place = player.get("placement")
                win = 0 < place <= 4 if isinstance(place, int) and place > 0 else None
            else:
                win = remake_result(player.get("lp")) if remake else player.get("win")
            if event["unavailable"] or not isinstance(win, bool):
                row["unknown"] += 1
            else:
                row["games"] += 1
                row["wins"] += int(win)
            row["modes"][queue_name(event.get("queue_id"))] += 1
            row["match_ids"].append(event.get("match_id"))
            champion = _champion_key(player.get("champion"))
            if champion:
                row["champions"].append(champion)
            if player.get("lp") is not None and not event["unavailable"]:
                row["lp"] += player["lp"]
                row["lp_games"] += 1
        matches += counted
    ranked = page.queue_id is not None
    # Highest LP change first, with players without a recorded change last; or most games first.
    rows = sorted(totals.items(), key=lambda item: (
        *((not item[1]["lp_games"], -item[1]["lp"]) if ranked else (-_played(item[1]),)),
        item[1]["name"].casefold()))
    ranks = _ranks(totals, page)
    chunks = [rows[i:i+8] for i in range(0, len(rows), 8)] or [[]]
    net_lp = sum(row["lp"] for row in totals.values())
    color = discord.Color.green() if net_lp > 0 else discord.Color.red() if net_lp < 0 else discord.Color.gold()
    summary = page.empty
    if rows:
        # Each event is one match, however many tracked players were in it.
        summary = f"**{_count_games(matches)}**"
        if ranked and any(row["lp_games"] for row in totals.values()):
            summary += f" · **{_signed(net_lp)} LP**"
    embeds = []
    for index, chunk in enumerate(chunks):
        embed = _page_embed(page, start, summary, color if ranked else discord.Color.light_grey())
        for key, row in chunk:
            name, value = _player_block(row, page, " (TFT)" if key[0] == "tft" else "", ranks.get(key, ()))
            embed.add_field(name=name, value=value, inline=False)
        if len(chunks) > 1:
            embed.set_footer(text=f"{page.footer} · Page {index+1}/{len(chunks)}")
        embeds.append(embed)
    return embeds


def _page_embed(page, start, description, color):
    """Start a page's embed with its title and identifying footer."""
    embed = make_embed(description, title=f"{page.title} — {start:%b %d}", color=color)
    embed.set_footer(text=page.footer)
    return embed


def recap_embeds(events, start, end):
    """Build every embed of one day's Solo, Flex, and Other Games pages, in that order.

    A page that cannot be built says so instead of holding back the others; only
    when all fail is the error raised. Reads the database, so call it off the event loop.
    """
    by_page = recap_events(events)
    embeds, errors = [], []
    for page in RECAP_PAGES:
        try:
            embeds += summary_embeds(by_page[page.key], start, end, page)
        except Exception as error:
            LOGGER.exception("Could not build the %s page of a daily recap", page.key)
            errors.append(error)
            embeds.append(_page_embed(page, start, "This page could not be built.", discord.Color.light_grey()))
    if len(errors) == len(RECAP_PAGES):
        raise errors[0]
    return embeds


def recap_events(events):
    """Sort one day's keyed League events into the recap pages, by page key, in posting order.

    Events journaled before queue IDs were stored are looked up in the saved
    matches and live lobbies, never from Riot, and left out when not found: a
    recorded LP change cannot tell Solo/Duo from Flex. Older events also learn here whether the game
    was a remake, and which champions were played. Reads the database, so call it
    off the event loop.
    """
    pages = {page.key: [] for page in RECAP_PAGES}
    by_queue = {page.queue_id: page.key for page in RECAP_PAGES if page.queue_id is not None}
    remakes = get_match_cache().remake_match_ids()
    # Sorting is stable, so events without a time keep their saved order.
    ordered = sorted(events.items(), key=lambda item: item[1].get("posted_ms", 0))
    champions = get_match_cache().champions_played([
        key.split(":", 1)[1] for key, event in ordered
        if key.startswith("lol:") and not all(player.get("champion") for player in event["players"])
    ])
    for key, event in ordered:
        game_type, match_id = key.split(":", 1)
        if game_type != "lol":
            continue
        queue_id = event.get("queue_id") or get_match_cache().match_queue_id(match_id)
        if queue_id is None:
            continue
        played = champions.get(match_id, {})
        event = {**event, "queue_id": queue_id, "match_id": match_id, "players": [
            {**player, "champion": player.get("champion") or played.get(player["puuid"])}
            for player in event["players"]]}
        if match_id in remakes:
            event["remake"] = True
        pages[by_queue.get(queue_id, OTHER_PAGE.key)].append(event)
    return pages


def _count_posted_days(saved):
    """Mark the games of recaps posted without marks; return whether any were.

    Those recaps, from before sessions were used, counted games by posting time.
    """
    counted = saved.setdefault("counted_days", [])
    days = {day for day, progress in saved["sent"].items() if progress == "done"} - set(counted)
    if not days:
        return False
    for key, event in saved["events"].items():
        posted = datetime.fromtimestamp(event["posted_ms"] / 1000, PACIFIC)
        day = (posted.date() if posted.hour >= 4 else posted.date() - timedelta(days=1)).isoformat()
        if day in days and key.startswith("lol:"):
            for player in event["players"]:
                player.setdefault("recap", day)
    counted.extend(sorted(days))
    return True


def _add_game_times(events):
    """Look up the real times of events journaled without them; return whether any were found."""
    missing = [key.split(":", 1)[1] for key, event in events.items()
               if key.startswith("lol:") and "end_ms" not in event]
    times = get_match_cache().game_times(missing) if missing else {}
    for match_id, (start_ms, end_ms) in times.items():
        events[f"lol:{match_id}"].update(start_ms=start_ms, end_ms=end_ms)
    return bool(times)


def _recent_events(events, day):
    """Return the events that can matter to this day's recap, with a day to spare for sessions."""
    since = int(datetime.combine(day - timedelta(days=1), time(4), PACIFIC).timestamp() * 1000)
    return {key: event for key, event in events.items() if event["posted_ms"] >= since}


def _games_by_day(events, days):
    """Split the games no recap has counted over these unposted days, oldest first.

    Each player's game goes to its session's day, or to the first unposted day after
    it when that recap is already out. Games of days still open are left for later.
    """
    from .recap_sessions import game_days

    homes = game_days(events)
    chosen = {day: {} for day in days}
    for key, event in events.items():
        split = defaultdict(list)
        for player in event["players"]:
            home = homes.get((key, player["puuid"]))
            if home is None or "recap" in player:
                continue
            day = next((day for day in days if day >= home), None)
            if day is not None:
                split[day].append(player)
        for day, players in split.items():
            chosen[day][key] = {**event, "players": players}
    return chosen


def _load_due(channel_ids, now, start, end):
    """Snapshot closed days, including up to 14 days of downtime or send retries.

    Each day comes with its uncounted games of every queue, keyed by game type and
    match ID and limited to the players whose session belongs to it. Oldest day first.
    """
    now_ms = int(now.timestamp() * 1000)
    due = []
    with _STATE_LOCK:
        state = _state(now_ms)
        # Every channel is added below, so note what is missing before that happens.
        changed = state["started_ms"] == now_ms or any(
            str(channel_id) not in state["channels"] for channel_id in channel_ids
        )
        _prune(state, now)
        started = datetime.fromtimestamp(state["started_ms"] / 1000, PACIFIC)
        first_day = start.date() - timedelta(days=13)
        if stopped_ms := catch_up.recaps_since_ms():
            # Every day since the bot stopped is due, however long it was off.
            stopped = datetime.fromtimestamp(stopped_ms / 1000, PACIFIC)
            first_day = min(first_day, stopped.date() - timedelta(days=1))
        first_day = max(started.date() - timedelta(days=1), first_day)
        for channel_id in sorted(channel_ids):
            saved = state["channels"].setdefault(str(channel_id), {"events": {}, "sent": {}, "started_ms": now_ms})
            changed |= _count_posted_days(saved)
            windows = {}
            for offset in range((start.date() - first_day).days + 1):
                day = first_day + timedelta(days=offset)
                closing = datetime.combine(day + timedelta(days=1), time(4), PACIFIC)
                end_ms = int(closing.timestamp() * 1000)
                # New routes start on their first observed gaming day, never backfill unrelated channels.
                if (end_ms > state["started_ms"] and end_ms > saved.get("started_ms", state["started_ms"])
                        and saved["sent"].get(day.isoformat()) != "done"):
                    windows[day] = (datetime.combine(day, time(4), PACIFIC), closing)
            if not windows:
                continue
            events = _recent_events(saved["events"], min(windows))
            changed |= _add_game_times(events)
            for day, games in _games_by_day(events, list(windows)).items():
                due.append((channel_id, games, int(saved["sent"].get(day.isoformat(), 0)), *windows[day]))
        if changed:
            write_json(STATE_PATH, state)
    return sorted(due, key=lambda item: (item[3], item[0]))


def _live_path():
    """Return the file of running and just-ended lobbies, kept beside the journal."""
    return STATE_PATH.with_name("daily_recap_live.json")


def _live_games():
    """Read the lobbies seen by live-game checks; the next check rebuilds a damaged file."""
    return read_cache_json(_live_path(), {})


def note_live_games(lobbies, begun):
    """Save the lobbies of a completed live-game check, and when missing ones ended.

    Ended lobbies are kept for a day, so a recap can wait for their result, also
    after a restart. The file is only written when a lobby starts or ends.
    """
    from .recap_sessions import CHECKS

    begun_ms = int(begun.timestamp() * 1000)
    with _STATE_LOCK:
        saved = _live_games()
        games = {match_id: {
            "players": sorted({*lobby["players"], *saved.get(match_id, {}).get("players", ())}),
            "start_ms": lobby["start_ms"] or saved.get(match_id, {}).get("start_ms") or begun_ms,
            "ended_ms": None,
        } for match_id, lobby in lobbies.items()}
        for match_id, game in saved.items():
            ended_ms = game["ended_ms"] or begun_ms
            if match_id not in games and begun_ms - ended_ms < 24 * 60 * 60 * 1000:
                games[match_id] = {**game, "ended_ms": ended_ms}
        if games != saved:
            write_json(_live_path(), games)
    CHECKS.note("live", begun)


def _mid_session(channel_id, day, now_ms, seen_ms):
    """List why players may still be mid-session on this day, with a lobby's players or None.

    A lobby's players are given when only a live game shows it, because this channel
    may not cover them. ``seen_ms`` is when the latest checks began: a game started
    after that is not known yet, so the break is measured up to then.
    """
    from .recap_sessions import RESULT_WAIT_MS, SESSION_GAP_MS, player_games, session_day

    with _STATE_LOCK:
        saved = read_json(STATE_PATH, {}).get("channels", {}).get(str(channel_id), {})
        lobbies = _live_games()
    events = _recent_events(saved.get("events", {}), day)
    games = player_games(events)
    found = []
    for own in games.values():
        last = max(own, key=lambda key: own[key][1])
        if seen_ms - own[last][1] < SESSION_GAP_MS and session_day(own, last) == day:
            found.append(("a player's last game was under an hour ago", None))
            break
    for match_id, lobby in lobbies.items():
        key, ended_ms = f"lol:{match_id}", lobby["ended_ms"]
        if key in events or (ended_ms and now_ms - ended_ms >= RESULT_WAIT_MS):
            continue
        end_ms = ended_ms or now_ms
        span = (min(lobby["start_ms"], end_ms), end_ms)
        if any(session_day({**games.get(puuid, {}), key: span}, key) == day for puuid in lobby["players"]):
            found.append(("a game has no result yet" if ended_ms else "a player is in a game", set(lobby["players"])))
    return found


async def _hold_reason(bot, channel, day, end, now):
    """Return why this channel's recap must still wait, or None to post it now.

    It waits while a covered player is mid-session in a session of this day, and
    while live-game or match checks are missing, until the 4 p.m. deadline. Games missed
    while the bot was off hold it past the deadline, so they are counted.
    """
    from .announce import resolve_announcement_channels
    from .recap_sessions import CHECKS, RECAP_DEADLINE

    try:
        if await asyncio.to_thread(catch_up.missed_since_ms):
            return "games missed while the bot was off are still being posted"
    except StateFileError:
        LOGGER.exception("Could not read whether missed games are still being posted")
        return "saved games could not be read"
    missing = CHECKS.missing(now)
    if now >= datetime.combine(end.date(), RECAP_DEADLINE, PACIFIC):
        # Only a bot that just started waits longer, to find the games it missed.
        return missing if CHECKS.starting(now) else None
    if missing:
        return missing
    try:
        found = await asyncio.to_thread(
            _mid_session, channel.id, day, int(now.timestamp() * 1000), CHECKS.seen_ms())
        for reason, players in found:
            if players is None or channel.id == get_settings().announcement_channel_id or any(
                    route.id == channel.id
                    for route in await resolve_announcement_channels(bot, players, global_channel=None)):
                return reason
    except Exception:
        LOGGER.exception("Could not check for running sessions before the recap of channel=%s", channel.id)
        return "saved games could not be read"
    return None


def _mark_page(channel_id, day, progress, embeds=None, events=None):
    """Persist delivery receipts, the complete snapshot behind a recap message, and its games.

    Each counted player is marked in the journal, so no later recap counts that game again.
    """
    with _STATE_LOCK:
        state = _state(0)
        saved = state["channels"][str(channel_id)]
        saved["sent"][day] = progress
        if progress == "done" and embeds is not None:
            saved["latest"] = {"day": day, "embeds": [embed.to_dict() for embed in embeds]}
        if progress == "done" and events is not None:
            for key, event in events.items():
                counted = {player["puuid"] for player in event["players"]}
                for player in saved["events"][key]["players"]:
                    if player["puuid"] in counted:
                        player["recap"] = day
            saved.setdefault("counted_days", []).append(day)
        write_json(STATE_PATH, state)


def latest_recap(channel_id):
    """Read the saved recap, upgrading old column layouts and leaving player blocks as posted.

    The latest completed recap and journal events are retained indefinitely.
    A partially sent newer recap does not replace it. Titles and numbers stay as
    posted, including older recaps with other queues or only Solo/Duo. Legacy layouts are upgraded
    without rewriting saved state; games sit beside player names, W/L and LP have
    separate columns, and missing values are blank without losing row alignment.
    """
    with _STATE_LOCK:
        state = read_json(STATE_PATH, {})
        saved = state.get("channels", {}).get(str(channel_id), {}).get("latest", {})
        payloads = saved.get("embeds", [])
        embeds = [discord.Embed.from_dict(payload) for payload in payloads]
        for embed in embeds:
            if _recap_page(embed):
                continue
            if [field.name for field in embed.fields] == ["Player", "Record", "Recorded LP change"]:
                records = [re.fullmatch(
                    r"(\d+) / (\d+) (?:W / L|Top 4 / Bottom 4)(?: · (\d+) unavailable)?", line,
                ) for line in embed.fields[1].value.splitlines()]
                names = embed.fields[0].value
                lps = embed.fields[2].value.splitlines()
                if records and all(records) and len(records) == len(names.splitlines()) == len(lps):
                    games = [str(int(row[1]) + int(row[2]) + int(row[3] or 0)) for row in records]
                    values = [f"{row[1]} / {row[2]}" + (f" · {row[3]} unavailable" if row[3] else "")
                              for row in records]
                    lps = [re.sub(r" \(\d+ games\)$", "", value) for value in lps]
                    embed.clear_fields()
                    for name, value in [("Player", names), ("Games", "\n".join(games)),
                                        ("W/L", "\n".join(values)), ("LP Change", "\n".join(lps))]:
                        embed.add_field(name=name, value=value, inline=True)
            if [field.name for field in embed.fields] == ["Player", "Games", "W/L", "LP Change"]:
                names, games, records, lps = [field.value.splitlines() for field in embed.fields]
                if len(names) == len(games) == len(records) == len(lps):
                    embed.clear_fields()
                    for name, values in [("Player", names), ("Games", games),
                                         ("W/L · LP", [_record_with_lp(record, lp)
                                                       for record, lp in zip(records, lps)])]:
                        embed.add_field(name=name, value="\n".join(values), inline=True)
            if embed.description:
                embed.description = re.sub(
                    r"\A[^\n]+ 4 a\.m\. → [^\n]+ 4 a\.m\. \(Pacific\)\n"
                    r"\*\*\d+ completed-game announcements\*\*\n",
                    "", embed.description,
                )
            if embed.description:
                embed.description = embed.description.replace(
                    "Counts use announcements posted in this channel during the gaming day; "
                    "collection starts when this feature is enabled.", "",
                ).strip()
            if embed.footer and embed.footer.text:
                embed.set_footer(text=embed.footer.text.split(" · LP sums", 1)[0])
        return [_align_recap_embed(embed) for embed in embeds]


async def poll_daily_summary(bot, *, now=None):
    """Post closed days' recaps, open on Solo, with persistent page buttons, skipping opted-out servers.

    A recap waits while one of its players is mid-session (``_hold_reason``). A channel's
    later days wait for its earlier ones, whose unposted games they would otherwise count.
    """
    from .recap_sessions import CHECKS

    async with _POLL_LOCK:
        now = now or datetime.now(timezone.utc)
        CHECKS.starting(now)
        start, end = completed_window(now)
        routes = await asyncio.to_thread(load_guild_channels)
        disabled = await asyncio.to_thread(disabled_guilds, "matches")
        routes = {guild: channel for guild, channel in routes.items() if str(guild) not in disabled}
        channel_ids = set(routes.values()) | {get_settings().announcement_channel_id}
        channel_ids.discard(0)
        due = await asyncio.to_thread(_load_due, channel_ids, now, start, end)
        waiting = set()
        for channel_id, events, _progress, start, end in due:
            if channel_id in waiting:
                continue
            try:
                channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
                if channel is None or channel_is_disabled(channel, disabled):
                    continue
                reason = await _hold_reason(bot, channel, start.date(), end, now)
                if reason != _HELD.get(channel_id):
                    LOGGER.info("Daily recap channel=%s gaming_day=%s: %s", channel_id, start.date(),
                                f"waiting, {reason}" if reason else "no longer waiting")
                _HELD[channel_id] = reason
                if reason:
                    waiting.add(channel_id)
                    continue
                embeds = await asyncio.to_thread(recap_embeds, events, start, end)
                view = RecapPaginator(embeds) if len(embeds) > 1 else None
                options = {"view": view} if view is not None else {}
                message = await channel.send(embed=embeds[0], allowed_mentions=discord.AllowedMentions.none(), **options)
                if view is not None:
                    await remember_recap_view(message, channel_id, view)
                await asyncio.to_thread(_mark_page, channel_id, start.date().isoformat(), "done", embeds, events)
                LOGGER.info("Posted daily recap channel=%s gaming_day=%s", channel_id, start.date())
            except discord.HTTPException:
                waiting.add(channel_id)
                LOGGER.exception("Could not post daily recap to channel=%s; will retry", channel_id)
