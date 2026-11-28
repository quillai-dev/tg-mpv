"""Configuration handling for tg-mpv.

Configuration is sourced primarily from environment variables. An optional
TOML file at ``config.toml`` in the config directory (``~/.config/tg-mpv`` on
Linux/macOS, ``%APPDATA%\\tg-mpv`` on Windows) may supply non-secret defaults
(bot username, host, port, chunk size, cache seconds). Telegram API
credentials are NEVER read from the config file -- only from the environment
-- so they never end up written to disk by accident.
"""

from __future__ import annotations

import json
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


class MissingCredentialsError(ConfigError):
    """Telegram API credentials are not configured (env or ``--setup``)."""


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
    download_dir: Optional[Path] = None  # where --download saves videos (None = default)
    credentials_source: str = ""  # "environment", "saved (--setup)" or ""


# --------------------------------------------------------------------------
# Credentials saved by `tg-mpv --setup`
# --------------------------------------------------------------------------

CREDENTIALS_NAME = "credentials.json"
_API_HASH_RE = re.compile(r"^[0-9a-fA-F]{32}$")


def validate_api_id(value: str) -> int:
    text = (value or "").strip()
    if not text.isdigit() or int(text) <= 0:
        raise ConfigError("api_id must be a number (for example 1234567).")
    return int(text)


def validate_api_hash(value: str) -> str:
    text = (value or "").strip()
    if not _API_HASH_RE.match(text):
        raise ConfigError("api_hash must be 32 hexadecimal characters (0-9, a-f).")
    return text.lower()


def load_saved_credentials(config_dir: Optional[Path] = None) -> Optional[tuple[int, str]]:
    """The (api_id, api_hash) saved by ``tg-mpv --setup``, if any and valid."""
    path = (config_dir or CONFIG_DIR) / CREDENTIALS_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return validate_api_id(str(data["api_id"])), validate_api_hash(str(data["api_hash"]))
    except (OSError, ValueError, KeyError, TypeError, ConfigError):
        return None


def save_credentials(api_id: int, api_hash: str, config_dir: Optional[Path] = None) -> Path:
    """Save credentials readable only by the current user (mode 0600).

    The file is created with restrictive permissions from the start (never
    world-readable, even briefly). On Windows the file lives in your user
    profile (%APPDATA%), which other accounts cannot read by default."""
    directory = config_dir or CONFIG_DIR
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / CREDENTIALS_NAME
    payload = json.dumps({"api_id": int(api_id), "api_hash": api_hash}, indent=1)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(payload)
    try:
        os.chmod(tmp, 0o600)
    except OSError:  # e.g. Windows
        pass
    os.replace(tmp, path)
    return path


# --------------------------------------------------------------------------
# Minimal config.toml editing (used by --setup)
# --------------------------------------------------------------------------


def _toml_literal(value: str) -> str:
    """A TOML string for `value`; literal quoting keeps Windows paths intact."""
    if "'" not in value and "\n" not in value:
        return f"'{value}'"
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


def set_toml_value(path: Path, section: str, key: str, value: str) -> None:
    """Set ``key = value`` inside ``[section]`` of a TOML file, keeping the
    rest (and its comments) as is. Creates the file/section when missing and
    uncomments a commented-out ``# key = ...`` placeholder when present."""
    if path.exists():
        lines = path.read_text(encoding="utf-8").splitlines()
    else:
        lines = CONFIG_TEMPLATE.splitlines()
    header = f"[{section}]"
    new_line = f"{key} = {_toml_literal(value)}"

    start = next((i for i, ln in enumerate(lines) if ln.strip() == header), None)
    if start is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines += [header, new_line]
    else:
        end = next(
            (i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")),
            len(lines),
        )
        active = re.compile(rf"^\s*{re.escape(key)}\s*=")
        commented = re.compile(rf"^\s*#\s*{re.escape(key)}\s*=")
        idx = next((i for i in range(start + 1, end) if active.match(lines[i])), None)
        if idx is None:
            idx = next((i for i in range(start + 1, end) if commented.match(lines[i])), None)
        if idx is not None:
            lines[idx] = new_line
        else:
            lines.insert(start + 1, new_line)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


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
    credentials_source = "environment" if (api_id_raw and api_hash_raw) else ""
    if not credentials_source:
        saved = load_saved_credentials()
        if saved is not None:
            api_id_raw, api_hash_raw = str(saved[0]), saved[1]
            credentials_source = "saved (tg-mpv --setup)"

    if require_credentials:
        if not api_id_raw or not api_hash_raw:
            raise MissingCredentialsError(
                "Telegram credentials are missing.\n"
                "Run the guided setup:\n"
                "    tg-mpv --setup\n\n"
                "or set them yourself (values from https://my.telegram.org/apps):\n"
                f"    {env_var_hint('TG_MPV_API_ID', '...')}\n"
                f"    {env_var_hint('TG_MPV_API_HASH', '...')}"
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

    toml_download = toml_data.get("download", {}) if isinstance(toml_data, dict) else {}
    if not isinstance(toml_download, dict):
        toml_download = {}
    dl_raw = os.environ.get("TG_MPV_DOWNLOAD_DIR") or toml_download.get("dir")
    download_dir = Path(str(dl_raw)).expanduser() if dl_raw else None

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
        download_dir=download_dir,
        credentials_source=credentials_source,
    )


CONFIG_TEMPLATE = """\
# tg-mpv configuration (non-secret settings only).
# Telegram API credentials are NOT stored here: use `tg-mpv --setup`
# (saved in credentials.json, readable only by you) or the environment
# variables TG_MPV_API_ID / TG_MPV_API_HASH.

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

[download]
# Where --download saves videos (default: ~/Downloads/tg-mpv).
# dir = "~/Videos/telegram"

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


def default_download_dir(config: "Config") -> Path:
    """Folder for downloaded videos."""
    return config.download_dir or (Path.home() / "Downloads" / "tg-mpv")
