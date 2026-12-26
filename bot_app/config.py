"""Process configuration.

Secrets are read from the environment first, then from systemd credentials,
then from ``json/secrets.json`` (which is gitignored) so a local checkout keeps working without exporting
anything. Nothing is hardcoded in source.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import threading
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

LOGGER = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent
JSON_DIR = REPO_ROOT / "json"
DATA_DIR = Path(
    os.environ.get("VIBECODE_DATA_DIR", str(REPO_ROOT / "data"))
).expanduser()
SECRETS_PATH = JSON_DIR / "secrets.json"

# One match database per ranked year, by its last two digits.
MATCH_DB_NAME = "season{:02d}matches.sqlite"

_migration_lock = threading.Lock()


def migrate_legacy_runtime_file(target: Path, legacy: Path) -> Path:
    """Copy one legacy runtime file to its private data location once.

    The source is deliberately retained as a backup. Repositories upgrading
    from the former ``json/`` layout therefore keep all operational state even
    after those files are removed from Git tracking.
    """
    if not legacy.exists():
        return target
    with _migration_lock:
        if not legacy.exists():
            return target
        if target.exists() and target.stat().st_mtime >= legacy.stat().st_mtime:
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(target.suffix + ".migrating")
        shutil.copy2(legacy, temporary)
        temporary.replace(target)
        LOGGER.info(
            "Migrated runtime data from %s to %s",
            legacy,
            target,
            extra={"category": "STARTUP"},
        )
    return target


class ConfigError(RuntimeError):
    """A required setting is missing."""


@dataclass(frozen=True)
class Settings:
    discord_token: str
    riot_api_key: str
    discord_owner_id: int
    guild_ids: tuple[int, ...]
    announcement_channel_id: int
    poll_interval_seconds: int = 120
    max_tracked_accounts: int = 50
    match_cache_enabled: bool = True
    tft_api_key: str = ""
    sync_commands_enabled: bool = True

    # Per key and routing host, as (requests, seconds). See bot_app.rate_limit.
    riot_rate_limits: tuple[tuple[int, float], ...] = ((20, 1.0), (100, 120.0))
    riot_rate_limit_margin_seconds: float = 0.25
    riot_background_share: float = 0.75
    riot_background_max_wait_seconds: float = 30.0
    request_timeout_seconds: float = 20.0
    max_retries: int = 4
    log_level: str = "INFO"
    _source: str = field(default="env", repr=False)


def _load_secrets_file() -> dict[str, object]:
    """Load secrets file."""
    try:
        with SECRETS_PATH.open(encoding="utf-8") as secrets_file:
            data = json.load(secrets_file)
    except FileNotFoundError:
        LOGGER.debug(
            "No secrets file found at %s; using environment only",
            SECRETS_PATH,
            extra={"category": "STARTUP"},
        )
        return {}
    except (json.JSONDecodeError, OSError) as error:
        LOGGER.warning(
            "Ignoring unreadable %s: %s",
            SECRETS_PATH,
            error,
            extra={"category": "STARTUP"},
        )
        return {}
    LOGGER.debug(
        "Loaded %d secret keys from %s",
        len(data) if isinstance(data, dict) else 0,
        SECRETS_PATH,
        extra={"category": "STARTUP"},
    )
    return data if isinstance(data, dict) else {}


def _credential(key: str) -> str | None:
    """Read one value handed over by systemd ``LoadCredential``, if there is one."""
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if not directory:
        return None
    try:
        return (Path(directory) / key).read_text(encoding="utf-8").strip() or None
    except FileNotFoundError:
        return None


def _get(file_values: dict[str, object], key: str, default: object = None) -> object:
    """Environment, then systemd credential, then secrets file, then default."""
    env_value = os.environ.get(key.upper())
    if env_value not in (None, ""):
        return env_value
    credential = _credential(key)
    if credential is not None:
        return credential
    if key in file_values:
        return file_values[key]
    return default


def _require(file_values: dict[str, object], key: str) -> str:
    """Handle require."""
    value = _get(file_values, key)
    if value is None or not str(value).strip():
        raise ConfigError(
            f"Missing required setting {key!r}. Set the {key.upper()} environment "
            f"variable, a systemd credential, or a {key!r} entry in {SECRETS_PATH}."
        )
    return str(value).strip()


def _int_list(value: object) -> tuple[int, ...]:
    """Handle list."""
    if value is None or value == "":
        return ()
    values = value.replace(",", " ").split() if isinstance(value, str) else value
    if not isinstance(values, (list, tuple)):
        values = (values,)
    try:
        return tuple(int(item) for item in values)
    except (TypeError, ValueError) as error:
        raise ConfigError(
            "guild_ids must be a comma-separated list of numeric Discord IDs."
        ) from error


def _positive_int(file_values: dict[str, object], key: str, default: int) -> int:
    """Handle int."""
    try:
        value = int(str(_get(file_values, key, default)))
    except (TypeError, ValueError) as error:
        raise ConfigError(f"{key} must be an integer.") from error
    if value <= 0:
        raise ConfigError(f"{key} must be greater than zero.")
    return value


def _positive_float(file_values: dict[str, object], key: str, default: float) -> float:
    """Handle float."""
    try:
        value = float(str(_get(file_values, key, default)))
    except (TypeError, ValueError) as error:
        raise ConfigError(f"{key} must be a number.") from error
    if value <= 0:
        raise ConfigError(f"{key} must be greater than zero.")
    return value


def _share(file_values: dict[str, object], key: str, default: float) -> float:
    """A fraction above zero and at most one."""
    value = _positive_float(file_values, key, default)
    if value > 1:
        raise ConfigError(f"{key} must be at most 1.")
    return value


def _rate_limits(
    file_values: dict[str, object], key: str, default: tuple[tuple[int, float], ...]
) -> tuple[tuple[int, float], ...]:
    """Limits written like Riot's header: ``"20:1,100:120"``."""
    value = _get(file_values, key)
    if value is None:
        return default
    try:
        limits = tuple(
            (int(count), float(seconds))
            for count, seconds in (part.split(":") for part in str(value).split(","))
        )
    except ValueError as error:
        raise ConfigError(f'{key} must look like "20:1,100:120".') from error
    if any(count <= 0 or not 0 < seconds < float("inf") for count, seconds in limits):
        raise ConfigError(f"{key} values must be greater than zero.")
    return limits


def _boolean(file_values: dict[str, object], key: str, default: bool) -> bool:
    """Handle boolean."""
    value = _get(file_values, key, default)
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{key} must be true or false.")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Resolve settings once per process."""
    LOGGER.debug("Resolving process settings", extra={"category": "STARTUP"})
    file_values = _load_secrets_file()
    settings = Settings(
        discord_token=_require(file_values, "discord_token"),
        riot_api_key=_require(file_values, "riot_api_key"),
        tft_api_key=str(_get(file_values, "tft_api_key", "") or ""),
        discord_owner_id=_positive_int(file_values, "discord_owner_id", 0),
        guild_ids=_int_list(_get(file_values, "guild_ids", ())),
        announcement_channel_id=_positive_int(
            file_values, "announcement_channel_id", 0
        ),
        poll_interval_seconds=_positive_int(file_values, "poll_interval_seconds", 120),
        max_tracked_accounts=_positive_int(file_values, "max_tracked_accounts", 50),
        match_cache_enabled=_boolean(file_values, "match_cache_enabled", True),
        sync_commands_enabled=_boolean(file_values, "sync_commands_enabled", True),
        request_timeout_seconds=_positive_float(
            file_values, "request_timeout_seconds", 20.0
        ),
        max_retries=_positive_int(file_values, "max_retries", 4),
        riot_rate_limits=_rate_limits(
            file_values, "riot_rate_limits", Settings.riot_rate_limits
        ),
        riot_rate_limit_margin_seconds=_positive_float(
            file_values, "riot_rate_limit_margin_seconds", 0.25
        ),
        riot_background_share=_share(file_values, "riot_background_share", 0.75),
        riot_background_max_wait_seconds=_positive_float(
            file_values, "riot_background_max_wait_seconds", 30.0
        ),
        log_level=str(_get(file_values, "log_level", "INFO")),
        _source="env+file" if file_values else "env",
    )
    LOGGER.info(
        "Loaded settings from %s (poll_interval=%ss, log_level=%s)",
        settings._source,
        settings.poll_interval_seconds,
        settings.log_level,
        extra={"category": "STARTUP"},
    )
    return settings
