"""Configuration parsing and validation."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bot_app.config import ConfigError, get_settings


VALID_SETTINGS = {
    "discord_token": "discord-token",
    "riot_api_key": "riot-key",
    "discord_owner_id": "123",
    "announcement_channel_id": "456",
}


class SettingsTests(unittest.TestCase):
    def _settings(self, values: dict[str, object]):
        """Handle settings."""
        get_settings.cache_clear()
        self.addCleanup(get_settings.cache_clear)
        with (
            patch("bot_app.config._load_secrets_file", return_value=values),
            patch.dict("os.environ", {}, clear=True),
        ):
            return get_settings()

    def test_environment_values_override_the_secrets_file(self) -> None:
        """Verify that environment values override the secrets file."""
        get_settings.cache_clear()
        self.addCleanup(get_settings.cache_clear)
        with (
            patch("bot_app.config._load_secrets_file", return_value=VALID_SETTINGS),
            patch.dict(
                "os.environ", {"DISCORD_TOKEN": "environment-token"}, clear=True
            ),
        ):
            self.assertEqual(get_settings().discord_token, "environment-token")

    def test_systemd_credentials_sit_between_environment_and_file(self) -> None:
        """Environment beats a credential, which beats the secrets file."""
        self.addCleanup(get_settings.cache_clear)
        with tempfile.TemporaryDirectory() as directory:
            for name in ("discord_token", "riot_api_key"):
                (Path(directory) / name).write_text(f"credential-{name}\n")
            (Path(directory) / "tft_api_key").write_text("\n")
            get_settings.cache_clear()
            with (
                patch("bot_app.config._load_secrets_file",
                      return_value={**VALID_SETTINGS, "tft_api_key": "file-tft"}),
                patch.dict("os.environ", {"CREDENTIALS_DIRECTORY": directory,
                                          "RIOT_API_KEY": "environment-riot"}, clear=True),
            ):
                settings = get_settings()
        self.assertEqual(settings.discord_token, "credential-discord_token")
        self.assertEqual(settings.riot_api_key, "environment-riot")
        self.assertEqual(settings.tft_api_key, "file-tft")
        self.assertEqual(settings.discord_owner_id, 123)

    def test_parses_guild_ids_and_positive_runtime_values(self) -> None:
        """Verify that parses guild ids and positive runtime values."""
        settings = self._settings(
            {
                **VALID_SETTINGS,
                "guild_ids": "100, 200 300",
                "poll_interval_seconds": "45",
                "request_timeout_seconds": "2.5",
                "max_retries": "3",
            }
        )
        self.assertEqual(settings.guild_ids, (100, 200, 300))
        self.assertEqual(settings.poll_interval_seconds, 45)
        self.assertEqual(settings.request_timeout_seconds, 2.5)
        self.assertEqual(settings.max_retries, 3)

    def test_rejects_invalid_numeric_configuration(self) -> None:
        """Verify that rejects invalid numeric configuration."""
        for key, value in (
            ("poll_interval_seconds", "0"),
            ("max_retries", "nope"),
            ("announcement_channel_id", "-1"),
            ("riot_rate_limits", "twenty"),
            ("riot_rate_limits", "0:1"),
            ("riot_background_share", "1.5"),
            ("riot_rate_limit_margin_seconds", "0"),
        ):
            with self.subTest(key=key):
                with self.assertRaises(ConfigError):
                    self._settings({**VALID_SETTINGS, key: value})

    def test_riot_limits_default_and_can_be_configured(self) -> None:
        """Defaults match a personal key; overrides use Riot's header format."""
        settings = self._settings(VALID_SETTINGS)
        self.assertEqual(settings.riot_rate_limits, ((20, 1.0), (100, 120.0)))
        self.assertEqual(settings.riot_background_share, 0.75)
        settings = self._settings({**VALID_SETTINGS, "riot_rate_limits": "10:1, 50:120"})
        self.assertEqual(settings.riot_rate_limits, ((10, 1.0), (50, 120.0)))

    def test_parses_feature_settings(self) -> None:
        """Verify that parses feature settings."""
        settings = self._settings(
            {
                **VALID_SETTINGS,
                "max_tracked_accounts": "30",
                "match_cache_enabled": "false",
            }
        )
        self.assertEqual(settings.max_tracked_accounts, 30)
        self.assertFalse(settings.match_cache_enabled)


if __name__ == "__main__":
    unittest.main()
