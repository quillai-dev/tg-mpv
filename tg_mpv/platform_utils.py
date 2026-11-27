"""Everything that differs between Linux, macOS and Windows, in one place.

Keeping the platform checks here means the rest of the code can stay
platform-neutral. Functions take their platform inputs as optional arguments
so they can be unit-tested for every platform from any machine.
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Optional

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"

# AF_UNIX socket paths are limited to ~104 bytes on macOS (108 on Linux).
_MAX_UNIX_SOCKET_PATH = 100


# --------------------------------------------------------------------------
# Config directory
# --------------------------------------------------------------------------


def default_config_dir(
    environ: Optional[dict] = None, windows: Optional[bool] = None, home: Optional[Path] = None
) -> Path:
    """Where tg-mpv keeps its settings, session and saved data.

    * ``TG_MPV_CONFIG_DIR`` overrides everything.
    * Windows: ``%APPDATA%\\tg-mpv``
    * Linux/macOS: ``$XDG_CONFIG_HOME/tg-mpv`` or ``~/.config/tg-mpv``
    """
    env = os.environ if environ is None else environ
    is_win = IS_WINDOWS if windows is None else windows
    base_home = home if home is not None else Path.home()

    override = env.get("TG_MPV_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    if is_win:
        appdata = env.get("APPDATA")
        base = Path(appdata) if appdata else base_home / "AppData" / "Roaming"
        return base / "tg-mpv"
    xdg = env.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else base_home / ".config"
    return base / "tg-mpv"


# --------------------------------------------------------------------------
# Console
# --------------------------------------------------------------------------


def configure_console() -> None:
    """Make printing never crash on exotic characters.

    Video names are often Arabic/Cyrillic/CJK; a legacy Windows console
    (cp1252, cp437...) cannot encode them and ``print`` would raise
    UnicodeEncodeError. Prefer UTF-8, and fall back to replacing characters.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            if IS_WINDOWS:
                reconfigure(encoding="utf-8", errors="replace")
            else:
                reconfigure(errors="replace")
        except (ValueError, OSError):
            pass


# --------------------------------------------------------------------------
# File names
# --------------------------------------------------------------------------

_BAD_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


def safe_filename(name: str, fallback: str = "file") -> str:
    """A file name valid on every platform (strips path parts, reserved
    characters and Windows reserved names)."""
    base = re.split(r"[\\/]", name or "")[-1]
    base = _BAD_FILENAME_CHARS.sub("_", base).strip(" .")
    if not base:
        return fallback
    stem = base.split(".", 1)[0].lower()
    if stem in _WINDOWS_RESERVED:
        base = "_" + base
    return base[:150]


# --------------------------------------------------------------------------
# mpv IPC endpoint
# --------------------------------------------------------------------------


def make_ipc_endpoint(windows: Optional[bool] = None) -> tuple[str, Optional[str]]:
    """Return (endpoint passed to ``--input-ipc-server``, temp dir to delete).

    Windows uses a named pipe (no directory needed); elsewhere a unix socket
    inside a private temp dir, kept short enough for macOS's path limit.
    """
    is_win = IS_WINDOWS if windows is None else windows
    if is_win:
        return rf"\\.\pipe\tg-mpv-{os.getpid()}-{uuid.uuid4().hex[:8]}", None
    tmp = tempfile.mkdtemp(prefix="tgm-")
    path = os.path.join(tmp, "m.sock")
    if len(path) > _MAX_UNIX_SOCKET_PATH:  # e.g. macOS's long $TMPDIR
        os.rmdir(tmp)
        tmp = tempfile.mkdtemp(prefix="tgm-", dir="/tmp")
        path = os.path.join(tmp, "m.sock")
    return path, tmp


# --------------------------------------------------------------------------
# Human-readable hints
# --------------------------------------------------------------------------


def mpv_install_hint(platform: Optional[str] = None) -> str:
    plat = sys.platform if platform is None else platform
    if plat == "win32":
        return ("Install mpv (winget install mpv  /  scoop install mpv  /  choco install mpv), "
                "make sure mpv.exe is on PATH, or set MPV=C:\\path\\to\\mpv.exe")
    if plat == "darwin":
        return "Install mpv (brew install mpv) or set MPV=/path/to/mpv"
    return ("Install mpv with your package manager (e.g. sudo apt install mpv / "
            "sudo dnf install mpv / sudo pacman -S mpv) or set MPV=/path/to/mpv")


def kill_hint(pid: Optional[int], platform: Optional[str] = None) -> str:
    plat = sys.platform if platform is None else platform
    if plat == "win32":
        if pid:
            return f"taskkill /PID {pid} /F"
        return "Close the other tg-mpv window, or end it in Task Manager"
    if pid:
        return f"kill {pid}"
    return "pkill -f tg-mpv"


def find_process_hint(platform: Optional[str] = None) -> str:
    plat = sys.platform if platform is None else platform
    if plat == "win32":
        return 'tasklist /FI "IMAGENAME eq python.exe"'
    return "pgrep -af tg-mpv"


def env_var_hint(name: str, value: str, platform: Optional[str] = None) -> str:
    """How to set an environment variable in the platform's usual shell."""
    plat = sys.platform if platform is None else platform
    if plat == "win32":
        return f'setx {name} "{value}"   (then open a new terminal)'
    return f"export {name}='{value}'"
