"""Configuration handling for tg-mpv.

Configuration is sourced primarily from environment variables. An optional
TOML file at ``config.toml`` in the config directory (``~/.config/tg-mpv`` on
Linux/macOS, ``%APPDATA%\\tg-mpv`` on Windows) may supply non-secret defaults
(bot username, host, port, chunk size, cache seconds). Telegram API
credentials are NEVER read from the config file -- only from the environment
-- so they never end up written to disk by accident.
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .platform_utils import default_config_dir, env_var_hint

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]


# Linux/macOS: ~/.config/tg-mpv   Windows: %APPDATA%\\tg-mpv   (override: TG_MPV_CONFIG_DIR)
CONFIG_DIR = default_config_dir()
CONFIG_FILE = CONFIG_DIR / "config.toml"
SESSION_FILE = CONFIG_DIR / "telegram.session"

DEFAULT_BOT = "@weeceebot"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 0
DEFAULT_CHUNK_SIZE = 512 * 1024  # 524288 bytes, Telegram's max request chunk
DEFAULT_CACHE_SECS = 45
DEFAULT_MPV = "mpv"


class ConfigError(Exception):
    """Raised when required configuration is missing or invalid."""


_SIZE_RE = re.compile(r"^\s*([\d.]+)\s*(b|kb|mb|gb|tb|k|m|g|t)?\s*$", re.IGNORECASE)
_SIZE_UNITS = {"": 1, "b": 1, "k": 1024, "kb": 1024, "m": 1024**2, "mb": 1024**2,
               "g": 1024**3, "gb": 1024**3, "t": 1024**4, "tb": 1024**4}


def parse_size(value) -> int:
    """Parse '2GB', '1500MB', '1.5g' or a bare number of GB (e.g. 2) to bytes."""
    if value is None or value == "":
        return 0
    if isinstance(value, (int, float)):
        return int(float(value) * 1024**3)  # bare numbers are GB
    m = _SIZE_RE.match(str(value))
    if not m:
        raise ConfigError(f"Invalid size {value!r}. Use e.g. 2GB or 1500MB.")
    unit = (m.group(2) or "gb").lower()
    return int(float(m.group(1)) * _SIZE_UNITS[unit])


def parse_quality(value) -> Optional[int]:
    """Parse '1080p' / '1080' / 1080 to 1080 (None when empty)."""
    if value is None or value == "":
        return None
    m = re.fullmatch(r"\s*(\d{3,4})\s*p?\s*", str(value).lower())
    if not m:
        raise ConfigError(f"Invalid quality {value!r}. Use e.g. 1080p or 720p.")
    return int(m.group(1))


def _load_toml_defaults() -> dict:
    """Load optional, non-secret defaults from the TOML config file."""
    if tomllib is None or not CONFIG_FILE.exists():
        return {}
    try:
        with open(CONFIG_FILE, "rb") as fh:
            return tomllib.load(fh)
    except (OSError, ValueError):
        # A broken config file should never crash the app; fall back to
        # environment/defaults.
        return {}


@dataclass(frozen=True)
class Config:
    api_id: int
    api_hash: str
    bot: str = DEFAULT_BOT
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    chunk_size: int = DEFAULT_CHUNK_SIZE
    cache_secs: int = DEFAULT_CACHE_SECS
    mpv_bin: str = DEFAULT_MPV
    session_file: Path = field(default_factory=lambda: SESSION_FILE)
    config_dir: Path = field(default_factory=lambda: CONFIG_DIR)
    # --- user preferences (config.toml [preferences] / env / CLI) ---
    quality: Optional[int] = None  # preferred resolution, e.g. 1080
    max_size: int = 0  # bytes; 0 = no limit
    auto: bool = False  # auto-pick when the choice is unambiguous
    no_subs: bool = False


def load_config(require_credentials: bool = True) -> Config:
    """Build the runtime configuration from environment + optional TOML file.

    Precedence: environment variables > TOML file > built-in defaults.
    """
    toml_data = _load_toml_defaults()
    toml_telegram = toml_data.get("telegram", {}) if isinstance(toml_data, dict) else {}
    toml_server = toml_data.get("server", {}) if isinstance(toml_data, dict) else {}
    toml_stream = toml_data.get("stream", {}) if isinstance(toml_data, dict) else {}
    toml_mpv = toml_data.get("mpv", {}) if isinstance(toml_data, dict) else {}
    toml_prefs = toml_data.get("preferences", {}) if isinstance(toml_data, dict) else {}
    if not isinstance(toml_prefs, dict):
        toml_prefs = {}

    api_id_raw = os.environ.get("TG_MPV_API_ID")
    api_hash_raw = os.environ.get("TG_MPV_API_HASH")

    if require_credentials:
        if not api_id_raw or not api_hash_raw:
            raise ConfigError(
                "Telegram credentials are missing.\n"
                "Run:\n"
                f"    {env_var_hint('TG_MPV_API_ID', '...')}\n"
                f"    {env_var_hint('TG_MPV_API_HASH', '...')}\n\n"
                "You can obtain these at https://my.telegram.org/apps"
            )
        try:
            api_id = int(api_id_raw)
        except ValueError as exc:
            raise ConfigError("TG_MPV_API_ID must be an integer.") from exc
        api_hash = api_hash_raw
    else:
        # Allow --status / --logout to run without credentials configured.
        try:
            api_id = int(api_id_raw) if api_id_raw else 0
        except ValueError:
            api_id = 0
        api_hash = api_hash_raw or ""

    bot = os.environ.get("TG_MPV_BOT", toml_telegram.get("bot", DEFAULT_BOT))
    host = os.environ.get("TG_MPV_HOST", toml_server.get("host", DEFAULT_HOST))
    port = int(os.environ.get("TG_MPV_PORT", toml_server.get("port", DEFAULT_PORT)))
    chunk_size = int(
        os.environ.get("TG_MPV_CHUNK_SIZE", toml_stream.get("chunk_size", DEFAULT_CHUNK_SIZE))
    )
    cache_secs = int(
        os.environ.get("TG_MPV_CACHE_SECS", toml_mpv.get("cache_secs", DEFAULT_CACHE_SECS))
    )
    mpv_bin = os.environ.get("MPV", toml_mpv.get("bin", DEFAULT_MPV))

    if host != "127.0.0.1" and host != "localhost":
        # Enforce the localhost-only security requirement regardless of what
        # the user configured.
        print(
            f"warning: TG_MPV_HOST={host!r} is not localhost; forcing 127.0.0.1 "
            "for security reasons.",
            file=sys.stderr,
        )
        host = "127.0.0.1"

    quality = parse_quality(os.environ.get("TG_MPV_QUALITY", toml_prefs.get("quality")))
    max_size = parse_size(os.environ.get("TG_MPV_MAX_SIZE", toml_prefs.get("max_size")))
    auto_raw = os.environ.get("TG_MPV_AUTO", toml_prefs.get("auto", False))
    auto = str(auto_raw).strip().lower() in ("1", "true", "yes", "on")
    nosubs_raw = os.environ.get("TG_MPV_NO_SUBS", toml_prefs.get("no_subs", False))
    no_subs = str(nosubs_raw).strip().lower() in ("1", "true", "yes", "on")

    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)

    return Config(
        api_id=api_id,
        api_hash=api_hash,
        bot=bot,
        host=host,
        port=port,
        chunk_size=chunk_size,
        cache_secs=cache_secs,
        mpv_bin=mpv_bin,
        session_file=SESSION_FILE,
        config_dir=CONFIG_DIR,
        quality=quality,
        max_size=max_size,
        auto=auto,
        no_subs=no_subs,
    )


CONFIG_TEMPLATE = """\
# tg-mpv configuration (non-secret settings only).
# Telegram API credentials stay in the environment: TG_MPV_API_ID / TG_MPV_API_HASH.

[telegram]
# bot = "@weeceebot"

[preferences]
# Preferred resolution. The video list highlights the best match (press Enter),
# and with auto = true it is picked automatically when the choice is unambiguous
# (same series and episode in several qualities).
# quality = "1080p"
# Prefer files not bigger than this when picking (e.g. "2GB", "1500MB").
# max_size = "2GB"
# auto = false
# Never load subtitle files sent by the bot.
# no_subs = false

[mpv]
# bin = "mpv"
# cache_secs = 45
"""


def write_config_template() -> Path:
    """Create config.toml with commented defaults if it does not exist."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not CONFIG_FILE.exists():
        CONFIG_FILE.write_text(CONFIG_TEMPLATE, encoding="utf-8")
    return CONFIG_FILE
