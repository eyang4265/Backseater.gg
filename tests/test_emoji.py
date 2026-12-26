"""Custom-emoji lookup tests."""

import unittest
from unittest.mock import patch

from bot_app import daily_summary as daily
from bot_app.commands.emoji import build_emoji_legend
from bot_app.emoji import item_emoji, rune_emoji


class EmojiGuideTests(unittest.TestCase):
    """The public /emoji legend."""

    def test_daily_recap_squares_are_explained_within_discord_limits(self):
        embed = build_emoji_legend()
        section = next(field.value for field in embed.fields if field.name == "Daily Recap")
        self.assertIn(f"{daily.LP_GAIN_MARKER} — Gained LP", section)
        self.assertIn(f"{daily.LP_LOSS_MARKER} — Lost LP", section)
        self.assertLessEqual(max(len(field.value) for field in embed.fields), 1024)
        self.assertLessEqual(len(embed), 6000)


class ItemEmojiTests(unittest.TestCase):
    """Historical match ids can use the configured current item asset."""

    def test_old_stormrazor_id_uses_3097_icon(self) -> None:
        """Final items with id 3095 render the existing 3097 emoji."""
        current_icon = object()
        with patch("bot_app.emoji._emoji_index", return_value={"3097": current_icon}):
            self.assertIs(item_emoji("Stormrazor", item_id=3095), current_icon)



class RuneEmojiTests(unittest.TestCase):
    """Verify OP.GG shard labels select the configured shard assets."""

    def test_opgg_shards_use_configured_assets(self) -> None:
        """Map OP.GG's shard labels to the server's short asset names."""
        aliases = {
            "Adaptive Force": "AdaptiveForce",
            "Adaptive Force Scaling": "AdaptiveForceScaling",
            "Attack Speed": "AttackSpeed",
            "Armor": "Armor",
            "Ability Haste": "CDRScaling",
            "Cooldown Reduction": "CDRScaling",
            "Health": "HealthPlus",
            "Health Scaling": "HealthScaling",
            "Magic Resist": "MagicRes",
            "Move Speed": "MovementSpeed",
            "Movement Speed": "MovementSpeed",
            "Nimbus Cloak": "NimbusCloak",
            "Tenacity": "Tenacity",
        }
        emoji_by_name = {name.lower(): object() for name in set(aliases.values())}
        with patch(
            "bot_app.emoji._emoji_index",
            return_value=emoji_by_name,
        ):
            for label, emoji_name in aliases.items():
                self.assertIs(rune_emoji(label), emoji_by_name[emoji_name.lower()])


if __name__ == "__main__":
    unittest.main()
