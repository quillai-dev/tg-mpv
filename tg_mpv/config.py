"""Configuration handling for tg-mpv.

Configuration is sourced primarily from environment variables. An optional
TOML file at ``~/.config/tg-mpv/config.toml`` may supply non-secret defaults
(bot username, host, port, chunk size, cache seconds). Telegram API
credentials are NEVER read from the config file -- only from the environment
-- so they never end up written to disk by accident.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]


XDG_CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser()
CONFIG_DIR = XDG_CONFIG_HOME / "tg-mpv"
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


def load_config(require_credentials: bool = True) -> Config:
    """Build the runtime configuration from environment + optional TOML file.

    Precedence: environment variables > TOML file > built-in defaults.
    """
    toml_data = _load_toml_defaults()
    toml_telegram = toml_data.get("telegram", {}) if isinstance(toml_data, dict) else {}
    toml_server = toml_data.get("server", {}) if isinstance(toml_data, dict) else {}
    toml_stream = toml_data.get("stream", {}) if isinstance(toml_data, dict) else {}
    toml_mpv = toml_data.get("mpv", {}) if isinstance(toml_data, dict) else {}

    api_id_raw = os.environ.get("TG_MPV_API_ID")
    api_hash_raw = os.environ.get("TG_MPV_API_HASH")

    if require_credentials:
        if not api_id_raw or not api_hash_raw:
            raise ConfigError(
                "Telegram credentials are missing.\n"
                "Run:\n"
                "    export TG_MPV_API_ID=...\n"
                "    export TG_MPV_API_HASH='...'\n\n"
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
    )
