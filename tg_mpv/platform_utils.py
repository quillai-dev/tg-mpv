"""Everything that differs between Linux, macOS and Windows, in one place.

Keeping the platform checks here means the rest of the code can stay
platform-neutral. Functions take their platform inputs as optional arguments
so they can be unit-tested for every platform from any machine.
"""

from __future__ import annotations

import ntpath
import os
import re
import shutil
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


def mpv_install_command(
    platform: Optional[str] = None, which=None, is_root: Optional[bool] = None
) -> Optional[list[str]]:
    """The command (argv list, never a shell string) that installs mpv with
    a package manager found on this machine, or None if there is none.

    * Windows: Scoop (``scoop install mpv``) or Chocolatey (``choco install mpvio``)
    * macOS: Homebrew (``brew install mpv``)
    * Linux: apt, dnf, pacman or zypper (through ``sudo`` unless already root)
    """
    plat = sys.platform if platform is None else platform
    find = shutil.which if which is None else which
    if plat == "win32":
        if find("scoop"):
            return ["scoop", "install", "mpv"]
        if find("choco"):
            return ["choco", "install", "mpvio", "-y"]
        return None
    if plat == "darwin":
        return ["brew", "install", "mpv"] if find("brew") else None

    root = (hasattr(os, "geteuid") and os.geteuid() == 0) if is_root is None else is_root
    prefix = [] if root else (["sudo"] if find("sudo") else [])
    for manager, args in (
        ("apt-get", ["apt-get", "install", "-y", "mpv"]),
        ("dnf", ["dnf", "install", "-y", "mpv"]),
        ("pacman", ["pacman", "-S", "--needed", "mpv"]),
        ("zypper", ["zypper", "install", "-y", "mpv"]),
    ):
        if find(manager):
            return prefix + args
    return None


def mpv_install_hint(platform: Optional[str] = None) -> str:
    plat = sys.platform if platform is None else platform
    if plat == "win32":
        return ("Run: tg-mpv --install-mpv   (or: scoop install mpv  /  choco install mpvio, "
                "or download from https://mpv.io/installation). "
                "Make sure mpv.exe is on PATH, or set MPV=C:\\path\\to\\mpv.exe")
    if plat == "darwin":
        return "Run: tg-mpv --install-mpv   (or: brew install mpv), or set MPV=/path/to/mpv"
    return ("Run: tg-mpv --install-mpv   (or install it with your package manager, e.g. "
            "sudo apt install mpv / sudo dnf install mpv / sudo pacman -S mpv), "
            "or set MPV=/path/to/mpv")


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


# --------------------------------------------------------------------------
# Finding mpv when it is installed but not on PATH, and putting it on PATH
# --------------------------------------------------------------------------


def common_mpv_locations(platform: Optional[str] = None, environ: Optional[dict] = None) -> list[str]:
    """Places where mpv is usually installed (checked when it is not on PATH)."""
    plat = sys.platform if platform is None else platform
    env = os.environ if environ is None else environ
    if plat == "win32":
        home = env.get("USERPROFILE") or str(Path.home())
        scoop = env.get("SCOOP") or ntpath.join(home, "scoop")
        bases = [
            ntpath.join(scoop, "shims", "mpv.exe"),
            ntpath.join(scoop, "apps", "mpv", "current", "mpv.exe"),
            ntpath.join(env.get("ChocolateyInstall", r"C:\ProgramData\chocolatey"), "bin", "mpv.exe"),
            ntpath.join(env.get("ProgramFiles", r"C:\Program Files"), "mpv", "mpv.exe"),
            ntpath.join(env.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "mpv", "mpv.exe"),
            ntpath.join(env.get("LOCALAPPDATA", ntpath.join(home, "AppData", "Local")), "Programs", "mpv", "mpv.exe"),
            ntpath.join(env.get("LOCALAPPDATA", ntpath.join(home, "AppData", "Local")), "mpv", "mpv.exe"),
            r"C:\mpv\mpv.exe",
            ntpath.join(home, "mpv", "mpv.exe"),
        ]
        return bases
    if plat == "darwin":
        return [
            "/opt/homebrew/bin/mpv",
            "/usr/local/bin/mpv",
            "/Applications/mpv.app/Contents/MacOS/mpv",
            "/opt/local/bin/mpv",
        ]
    return ["/usr/bin/mpv", "/usr/local/bin/mpv", "/snap/bin/mpv", "/var/lib/flatpak/exports/bin/io.mpv.Mpv"]


def find_mpv_file(platform: Optional[str] = None, environ: Optional[dict] = None, exists=None) -> Optional[str]:
    """First existing mpv executable among the usual install locations."""
    check = os.path.isfile if exists is None else exists
    for candidate in common_mpv_locations(platform, environ):
        if check(candidate):
            return candidate
    return None


def add_dir_to_path_value(current: str, directory: str, windows: Optional[bool] = None) -> Optional[str]:
    """`current` PATH string with `directory` appended, or None if it is
    already there (compared case-insensitively on Windows)."""
    is_win = IS_WINDOWS if windows is None else windows
    sep = ";" if is_win else ":"

    def norm(p: str) -> str:
        p = p.strip().strip('"').rstrip("\\/")
        return p.lower() if is_win else p

    parts = [p for p in (current or "").split(sep) if p.strip()]
    if norm(directory) in {norm(p) for p in parts}:
        return None
    return sep.join(parts + [directory])


def add_to_process_path(directory: str) -> None:
    """Make `directory` visible to this process (and to mpv it launches)."""
    new = add_dir_to_path_value(os.environ.get("PATH", ""), directory)
    if new is not None:
        os.environ["PATH"] = new


def add_to_user_path_windows(directory: str, winreg_module=None, broadcast=None) -> bool:
    """Append `directory` to the *user* PATH in the Windows registry
    (HKCU\\Environment) and tell running programs about it.

    Returns True when the registry was changed, False when it already
    contained the directory. (``setx`` is deliberately not used: it silently
    truncates PATH to 1024 characters.)"""
    winreg = winreg_module
    if winreg is None:
        import winreg  # type: ignore[no-redef]  # Windows only

    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE)
    try:
        try:
            current, reg_type = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            current, reg_type = "", winreg.REG_EXPAND_SZ
        new = add_dir_to_path_value(current, directory, windows=True)
        if new is None:
            return False
        winreg.SetValueEx(key, "Path", 0, reg_type, new)
    finally:
        winreg.CloseKey(key)

    if broadcast is None:
        broadcast = _broadcast_environment_change
    broadcast()
    return True


def _broadcast_environment_change() -> None:  # pragma: no cover - Windows only
    """Tell Explorer/new terminals that environment variables changed."""
    try:
        import ctypes

        HWND_BROADCAST, WM_SETTINGCHANGE, SMTO_ABORTIFHUNG = 0xFFFF, 0x1A, 0x0002
        ctypes.windll.user32.SendMessageTimeoutW(
            HWND_BROADCAST, WM_SETTINGCHANGE, 0, "Environment", SMTO_ABORTIFHUNG, 5000, None
        )
    except Exception:  # noqa: BLE001 - best effort
        pass
