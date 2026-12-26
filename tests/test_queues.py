"""Curated current-game-mode allowlist backing /match-history's game_mode filter."""

import unittest
from unittest.mock import patch

from bot_app.queues import (
    ARENA_QUEUE_IDS,
    ARENA_TEAM_SIZES,
    current_queue_names,
    is_ranked,
    lobby_queue_name,
    queue_name,
    tft_queue_choices,
    tft_queue_name,
    validate_current_queue_ids,
)


class QueueLabelsTests(unittest.TestCase):
    def test_custom_league_queue_has_a_label_in_matches_and_lobbies(self):
        label = "Summoner's Rift Blind Pick (Custom)"
        self.assertEqual(queue_name(3100), label)
        self.assertEqual(lobby_queue_name(3100), label)
        self.assertFalse(is_ranked(3100))

    def test_urf_and_arurf_have_distinct_labels(self):
        self.assertEqual(queue_name(900), "ARURF")
        self.assertEqual(queue_name(1900), "URF")

    def test_tft_event_and_custom_labels_are_searchable(self):
        self.assertEqual(tft_queue_name(1220), "TFT Tocker's Trials")
        self.assertEqual(tft_queue_name(3020), "TFT Double Up (Custom)")
        self.assertIn("TFT Tocker's Trials", tft_queue_choices("tocker"))
        self.assertIn("TFT Double Up (Custom)", tft_queue_choices("double up"))
        self.assertLessEqual(len(tft_queue_choices("tft")), 25)

    def test_unknown_queues_preserve_fallbacks(self):
        self.assertEqual(queue_name(999999), "Queue 999999")
        self.assertEqual(lobby_queue_name(999999), "Custom/Other Game (Queue 999999)")
        self.assertEqual(tft_queue_name(999999, "TFT_NEW_MODE"), "TFT New Mode")


class CurrentQueueNamesTests(unittest.TestCase):
    def test_bravery_arena_has_shared_three_player_team_metadata(self) -> None:
        """Queue 1740 renders as six Arena teams instead of blue versus red."""
        self.assertIn(1740, ARENA_QUEUE_IDS)
        self.assertEqual(ARENA_TEAM_SIZES[1740], 3)
        self.assertEqual(queue_name(1740), "Bravery Arena")

    def test_every_current_id_has_a_known_name(self) -> None:
        """Verify that the shipped allowlist has no stale/typo'd queue ids."""
        self.assertEqual(validate_current_queue_ids(), ())

    def test_game_mode_choices_are_limited_to_supported_modes(self) -> None:
        """Verify only the requested modes are offered by the shared filter."""
        self.assertEqual(
            current_queue_names(),
            ("ARAM", "Arena", "Normal (Draft)", "Ranked Flex", "Ranked Solo/Duo"),
        )

    def test_shared_name_survives_if_either_id_is_current(self) -> None:
        """Verify a name mapped from multiple ids appears if any one of them is current."""
        # "Arena" is shared by 1700 and 1710; only 1700 needs to stay current.
        with patch("bot_app.queues.CURRENT_QUEUE_IDS", frozenset({1700})):
            self.assertIn("Arena", current_queue_names())

    def test_validate_flags_a_stale_id(self) -> None:
        """Verify that an id with no QUEUE_NAMES entry is reported, not silently dropped."""
        with patch("bot_app.queues.CURRENT_QUEUE_IDS", frozenset({420, 999999})):
            self.assertEqual(validate_current_queue_ids(), (999999,))


if __name__ == "__main__":
    unittest.main()
