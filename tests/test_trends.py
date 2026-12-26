"""``/trends`` champion icon, layout, and control tests."""

import asyncio
import inspect
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from bot_app import command_views
from bot_app.commands import trends
from bot_app.commands.trends import TrendsCommands, TrendsGameLengthView, trends_embed
from bot_app.opgg import ChampionTrend, OPGGError

LENGTHS = (0, 25, 30, 35, 40)
# Display name, OP.GG id, icon name: long names plus every mismatched id.
CHAMPIONS = (
    ("Aurelion Sol", "aurelionsol", "AurelionSol"),
    ("Miss Fortune", "missfortune", "MissFortune"),
    ("Twisted Fate", "twistedfate", "TwistedFate"),
    ("Renata Glasc", "renata", "Renata"),
    ("Heimerdinger", "heimerdinger", "Heimerdinger"),
    ("Mordekaiser", "mordekaiser", "Mordekaiser"),
    ("Tahm Kench", "tahmkench", "TahmKench"),
    ("Dr. Mundo", "drmundo", "DrMundo"),
    ("Bel'Veth", "belveth", "Belveth"),
    ("Wukong", "monkeyking", "Wukong"),
)
# The ten longest rows OP.GG's support page could produce on 2026-12-25; of the five
# roles, support has the longest list.
LONGEST = (
    ("Blitzcrank", "blitzcrank"),
    ("Renata Glasc", "renata"),
    ("Tahm Kench", "tahmkench"),
    ("Seraphine", "seraphine"),
    ("Nautilus", "nautilus"),
    ("Pantheon", "pantheon"),
    ("Alistar", "alistar"),
    ("Morgana", "morgana"),
    ("Camille", "camille"),
    ("LeBlanc", "leblanc"),
)
TRENDS = tuple(
    ChampionTrend(name, ident, 100.0 - index)
    for index, (name, ident, _) in enumerate(CHAMPIONS)
)


def _markup(name: str) -> str:
    """Return custom emoji markup at its real length."""
    return f"<:{name}:1536851988518801418>"


def _icons(*names: str):
    """Patch the bot's emoji set."""
    return patch(
        "bot_app.emoji._emoji_index",
        return_value={name.lower(): _markup(name) for name in names},
    )


def _columns(embed):
    """Return the champion and win-rate rows."""
    return tuple(field.value.split("\n") for field in embed.fields)


class TrendsEmbedTests(unittest.TestCase):
    """Icons fit Discord's limits and rows stay aligned."""

    def test_every_row_has_its_icon_before_the_link(self) -> None:
        """Names that differ from OP.GG ids resolve too."""
        with _icons(*(icon for _, _, icon in CHAMPIONS)):
            champions, rates = _columns(trends_embed("mid", 0, LENGTHS, TRENDS))
        for index, (name, ident, icon) in enumerate(CHAMPIONS):
            self.assertEqual(
                champions[index],
                f"**{index + 1}.** {_markup(icon)} [{name}](https://op.gg/champions/"
                f"{ident}/trends/mid)",
            )
            self.assertEqual(rates[index], f"**{100.0 - index:.2f}%**")

    def test_ten_rows_are_one_field_pair_within_discord_limits(self) -> None:
        """The longest names stay in one linked list for the longest role name."""
        longest = tuple(ChampionTrend(name, ident, 50.0) for name, ident in LONGEST)
        with _icons(*(name.replace(" ", "").replace("'", "") for name, _ in LONGEST)):
            embed = trends_embed("support", 0, LENGTHS, longest)
        self.assertEqual([field.name for field in embed.fields], ["Champion", "Win rate"])
        self.assertTrue(all(field.inline for field in embed.fields))
        self.assertEqual([len(rows) for rows in _columns(embed)], [10, 10])
        self.assertLessEqual(len(embed.fields[0].value), 1024)
        self.assertEqual(embed.fields[0].value.count("<:"), 10)
        self.assertEqual(embed.fields[0].value.count("](https://op.gg/champions/"), 10)
        self.assertLessEqual(len(embed), 6000)

    def test_rows_that_cannot_fit_all_drop_their_links(self) -> None:
        """No row keeps a link unless every row does; icons and names stay."""
        long = tuple(ChampionTrend("Aurelion Sol", "aurelionsol", 50.0) for _ in range(10))
        with _icons("AurelionSol"), patch("bot_app.commands.trends.FIELD_LIMIT", 900):
            champions, rates = _columns(trends_embed("support", 0, LENGTHS, long))
        self.assertEqual(
            champions, [f"**{n}.** {_markup('AurelionSol')} Aurelion Sol" for n in range(1, 11)]
        )
        self.assertEqual(len(rates), 10)

    def test_missing_icons_keep_linked_names(self) -> None:
        """A champion without an emoji is still listed and linked."""
        with _icons():
            champions, _ = _columns(trends_embed("mid", 0, LENGTHS, TRENDS))
        self.assertEqual(len(champions), 10)
        self.assertTrue(champions[0].startswith("**1.** [Aurelion Sol]("))


def _by_time(*lengths, count=23):
    """The same ranked champions, repeated to ``count``, at each game length."""
    rows = tuple(
        ChampionTrend(CHAMPIONS[index % 10][0], CHAMPIONS[index % 10][1], 60.0 - index)
        for index in range(count)
    )
    return {length: rows for length in lengths or LENGTHS}


class _Post:
    """One Discord post: what it shows, and clicks on its controls."""

    def __init__(self, view, embed=None) -> None:
        """Start from a view, with or without its champions."""
        self.view = view
        self.id = 7
        self.embeds = [embed or discord.Embed(title="Before")]
        self.log = []

    async def edit(self, *, embed, view, attachments=None) -> None:
        """The final edit, through the message."""
        self.log.append("edit")
        self.view, self.embeds, self.attachments = view, [embed], attachments

    async def click(self, control=None, *, role=None):
        """Pick a role, or press the button with this label."""
        async def defer():
            self.log.append("defer")

        async def show_loading(*, embed, view):
            self.log.append("loading")
            self.view, self.embeds = view, [embed]

        interaction = SimpleNamespace(
            response=SimpleNamespace(defer=defer, edit_message=show_loading),
            followup=SimpleNamespace(send=AsyncMock()),
            message=self,
            data={"values": [role]} if role else {},
        )
        wanted = "embed:trends:role" if role else None
        item = next(
            item for item in self.view.children
            if (item.custom_id == wanted if role else getattr(item, "label", None) == control)
        )
        if role:
            item.refresh_state(interaction)
        await item.callback(interaction)
        return interaction

    def shown(self):
        """The selected role, the highlighted button, and the footer."""
        select = next(item for item in self.view.children if isinstance(item, discord.ui.Select))
        return (
            [option.value for option in select.options if option.default],
            [item.label for item in self.view.children
             if getattr(item, "style", None) is discord.ButtonStyle.primary],
            self.embeds[0].footer.text if self.embeds[0].footer else None,
        )


class TrendsControlTests(unittest.IsolatedAsyncioTestCase):
    """The role dropdown, game-length buttons, and page buttons."""

    def setUp(self) -> None:
        """Replace OP.GG, the emoji set, and saved state."""
        module = "bot_app.commands.trends"
        self.fetch = Mock(side_effect=lambda role: _by_time())
        self.ready = Mock(return_value=True)
        self.preload = Mock()
        self.remember = AsyncMock()
        for patcher in (
            _icons("AurelionSol"),
            patch(f"{module}.log_command"),
            patch(f"{module}.fetch_champion_trends", self.fetch),
            patch(f"{module}.trends_ready", self.ready),
            patch(f"{module}.preload_champion_trends", self.preload),
            patch(f"{module}.remember_view_state", self.remember),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def saved(self):
        """The last saved state, rebuilt as a restart would."""
        state = {"message_id": 7, "kind": "trends",
                 "payload": json.loads(json.dumps(self.remember.await_args.args[2]))}
        bot = Mock()
        with patch.object(command_views, "load_embed_button_states", return_value=[state]):
            command_views.register_persistent_command_views(bot)
        view = bot.add_view.call_args.args[0]
        self.assertTrue(view.is_persistent())
        return view

    async def test_command_opens_on_top_then_loads_the_other_roles(self) -> None:
        """It has no options, no image below the list, and at most five rows of controls."""
        self.assertEqual(
            list(inspect.signature(TrendsCommands.trends.callback).parameters), ["self", "ctx"]
        )
        ctx = SimpleNamespace(defer=AsyncMock(), respond=AsyncMock())
        self.preload.side_effect = lambda roles: ctx.respond.assert_awaited_once()
        await TrendsCommands.trends.callback(TrendsCommands(Mock()), ctx)
        self.assertEqual(
            list(self.preload.call_args.args[0]), ["top", "jungle", "mid", "adc", "support"]
        )
        sent = ctx.respond.await_args.kwargs
        self.assertEqual(sorted(sent), ["embed", "view"])
        self.assertFalse(sent["embed"].image)
        self.assertTrue(sent["embed"].title.endswith("Top · Under 25"))
        rows = [
            [item.get("label", "Role") for item in row["components"]]
            for row in sent["view"].to_components()
        ]
        self.assertEqual(rows, [
            ["Role"],
            ["Under 25", "25–30", "30–35", "35–40", "40+"],
            ["« First", "◀ Prev", "Next ▶", "Last »"],
        ])
        self.fetch.assert_called_once_with("top")

    async def test_pages_continue_the_numbering_and_stop_at_the_ends(self) -> None:
        """Paging keeps role and length; either of those returns to page one."""
        post = _Post(TrendsGameLengthView("adc", LENGTHS, 30, _by_time()))
        disabled = lambda: [i.label for i in post.view.children if getattr(i, "disabled", False)]
        self.assertEqual(disabled(), ["« First", "◀ Prev"])
        await post.click("Next ▶")
        self.assertEqual(post.shown(), (["adc"], ["30–35"], "Page 2/3"))
        champions, rates = _columns(post.embeds[0])
        self.assertTrue(champions[0].startswith(f"**11.** {_markup('AurelionSol')} ["))
        self.assertEqual((len(champions), len(rates), rates[0]), (10, 10, "**50.00%**"))
        await post.click("Last »")
        self.assertEqual(len(_columns(post.embeds[0])[0]), 3)
        self.assertEqual(disabled(), ["Next ▶", "Last »"])
        await post.click("40+")
        self.assertEqual(post.shown(), (["adc"], ["40+"], "Page 1/3"))
        await post.click("Next ▶")
        await post.click(role="mid")
        self.assertEqual(post.shown(), (["mid"], ["40+"], "Page 1/3"))
        self.fetch.assert_called_once_with("mid")  # Pages and lengths need no fetch.
        self.assertNotIn("loading", post.log)
        self.assertEqual(post.log, ["defer", "edit"] * 5)
        self.assertEqual(post.attachments, [])

    async def test_ten_rows_fit_on_later_pages(self) -> None:
        """Two-digit ranks still leave room for every link."""
        longest = tuple(ChampionTrend(name, ident, 50.0) for name, ident in LONGEST)
        with _icons(*(name.replace(" ", "").replace("'", "") for name, _ in LONGEST)):
            embed = trends_embed("support", 0, LENGTHS, longest, 5, 6)
        self.assertLessEqual(len(embed.fields[0].value), 1024)
        self.assertEqual(embed.fields[0].value.count("](https://op.gg/champions/"), 10)

    async def test_controls_work_after_a_restart(self) -> None:
        """The page is kept, and Last still knows where the end is."""
        post = _Post(TrendsGameLengthView("mid", LENGTHS, 25, _by_time()))
        await post.click("Next ▶")
        for label, page in (("Next ▶", "Page 3/3"), ("Last »", "Page 3/3"), ("◀ Prev", "Page 1/3")):
            with self.subTest(label=label):
                restored = _Post(self.saved())
                await restored.click(label)
                self.assertEqual(restored.shown(), (["mid"], ["25–30"], page))
                await post.click("« First")
                await post.click("Next ▶")

    async def test_posts_from_before_this_release_keep_their_buttons(self) -> None:
        """Their saved state has no page; a click adds everything new and drops the image."""
        self.remember.await_args = SimpleNamespace(
            args=(None, None, {"role": "mid", "game_lengths": list(LENGTHS), "selected": 0})
        )
        embed = discord.Embed(title="Old", image=discord.EmbedMedia("https://x/spacer.png"))
        post = _Post(self.saved(), embed)
        ids = {item.custom_id for item in post.view.children}
        self.assertLessEqual({f"embed:trends:{length}" for length in LENGTHS}, ids)
        await post.click("30–35")
        self.assertEqual(post.shown(), (["mid"], ["30–35"], "Page 1/3"))
        self.assertFalse(post.embeds[0].image)
        self.assertEqual(post.attachments, [])

    async def test_role_without_the_game_length_shows_its_first(self) -> None:
        """OP.GG may not have every range for a role."""
        self.fetch.side_effect = lambda role: _by_time(0, 25)
        post = _Post(TrendsGameLengthView("top", LENGTHS, 40, _by_time()))
        await post.click(role="support")
        self.assertEqual(post.shown(), (["support"], ["Under 25"], "Page 1/3"))

    async def test_waiting_shows_loading_before_the_fetch(self) -> None:
        """The first response to a slow pick is the loading message."""
        self.ready.return_value = False
        post = _Post(TrendsGameLengthView("top", LENGTHS, 0, _by_time()))

        def fetch(role):
            self.assertEqual(post.log, ["loading"])
            self.assertEqual(post.embeds[0].description, "Loading…")
            self.assertEqual(post.shown()[0], ["jungle"])
            return _by_time()

        self.fetch.side_effect = fetch
        await post.click(role="jungle")
        self.assertEqual(post.log, ["loading", "edit"])
        self.assertEqual(post.shown(), (["jungle"], ["Under 25"], "Page 1/3"))

    async def test_failed_or_empty_fetch_puts_the_post_back(self) -> None:
        """The answer is private, and the old list and its controls return."""
        for ready in (True, False):
            for result in (OPGGError("down"), {}, {0: ()}):
                with self.subTest(ready=ready, result=result):
                    self.ready.return_value = ready
                    self.fetch.side_effect = [result]
                    view = TrendsGameLengthView("top", LENGTHS, 0, _by_time())
                    post = _Post(view)
                    interaction = await post.click(role="mid")
                    self.assertEqual(post.log, ["defer"] if ready else ["loading", "edit"])
                    self.assertEqual(post.embeds[0].title, "Before")
                    self.assertIs(post.view, view)
                    self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])
                    self.remember.assert_not_awaited()

    async def test_the_last_pick_wins(self) -> None:
        """A slower earlier pick never replaces a later one, even if the later one fails."""
        for fails in (False, True):
            with self.subTest(fails=fails):
                self.remember.reset_mock()
                self.ready.return_value = False
                release, started = threading.Event(), threading.Event()

                def fetch(role):
                    if role == "jungle":
                        started.set()
                        release.wait(5)
                    elif fails:
                        raise OPGGError("down")
                    return _by_time()

                self.fetch.side_effect = fetch
                post = _Post(TrendsGameLengthView("top", LENGTHS, 0, _by_time()))
                first = asyncio.create_task(post.click(role="jungle"))
                await asyncio.to_thread(started.wait, 5)
                await post.click(role="mid")
                release.set()
                await first
                if fails:
                    self.assertEqual(post.embeds[0].title, "Before")
                    self.assertEqual(post.shown()[0], ["top"])
                    self.remember.assert_not_awaited()
                else:
                    self.assertEqual(post.shown()[0], ["mid"])
                    self.remember.assert_awaited_once()
                self.assertEqual(trends._latest_click, {})


if __name__ == "__main__":
    unittest.main()
