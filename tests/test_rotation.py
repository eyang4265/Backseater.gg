"""``/rotation`` champion icon tests."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bot_app.commands.info.rotation import RiotInfoCommands
from bot_app.ddragon import Champion, ChampionCatalog

# key, internal id, display name: the rotation of 2026-12-24.
ROTATION = (
    (103, "Ahri", "Ahri"),
    (200, "Belveth", "Bel'Veth"),
    (120, "Hecarim", "Hecarim"),
    (40, "Janna", "Janna"),
    (222, "Jinx", "Jinx"),
    (43, "Karma", "Karma"),
    (30, "Karthus", "Karthus"),
    (240, "Kled", "Kled"),
    (902, "Milio", "Milio"),
    (75, "Nasus", "Nasus"),
    (134, "Syndra", "Syndra"),
    (29, "Twitch", "Twitch"),
    (110, "Varus", "Varus"),
    (161, "Velkoz", "Vel'Koz"),
    (254, "Vi", "Vi"),
    (112, "Viktor", "Viktor"),
    (62, "MonkeyKing", "Wukong"),
    (157, "Yasuo", "Yasuo"),
    (777, "Yone", "Yone"),
    (115, "Ziggs", "Ziggs"),
)


def _markup(name: str) -> str:
    """Return custom emoji markup at its real length."""
    return f"<:{name}:1536851988518801418>"


class RotationTests(unittest.IsolatedAsyncioTestCase):
    """Every rotation line carries the shared champion icon."""

    async def _description(self, emoji_names) -> str:
        """Run ``/rotation`` against a fake emoji set and return its text."""
        catalog = ChampionCatalog(
            "16.24.1", (Champion(key, ident, name, ()) for key, ident, name in ROTATION)
        )
        ctx = SimpleNamespace(defer=AsyncMock(), respond=AsyncMock())
        # Reversed and repeated ids check sorting and de-duplication.
        ids = [row[0] for row in reversed(ROTATION)] + [103]
        client = Mock(champion_rotation=Mock(return_value=ids))
        module = "bot_app.commands.info.rotation"
        with patch(f"{module}.log_command"), patch(
            f"{module}.get_client", return_value=client
        ), patch(f"{module}.ddragon.catalog", return_value=catalog), patch(
            "bot_app.emoji._emoji_index",
            return_value={name.lower(): _markup(name) for name in emoji_names},
        ):
            await RiotInfoCommands.rotation.callback(RiotInfoCommands(Mock()), ctx)
        return ctx.respond.await_args.kwargs["embed"].description

    async def test_every_champion_has_its_icon_within_discord_limit(self) -> None:
        """Names that differ from internal ids resolve too, in one description."""
        emoji_names = [
            "Wukong" if ident == "MonkeyKing" else ident for _, ident, _ in ROTATION
        ]
        text = await self._description(emoji_names)
        self.assertEqual(
            text.split("\n"),
            [f"{_markup(e)} {row[2]}" for e, row in zip(emoji_names, ROTATION)],
        )
        self.assertLessEqual(len(text), 4096)

    async def test_missing_icon_keeps_the_name(self) -> None:
        """A champion without an emoji is still listed."""
        lines = (await self._description(["Ahri"])).split("\n")
        self.assertEqual(lines[:2], [_markup("Ahri") + " Ahri", "Bel'Veth"])
        self.assertEqual(len(lines), len(ROTATION))


if __name__ == "__main__":
    unittest.main()
