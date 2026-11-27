"""``tg-mpv --install-mpv``: install mpv with the system's package manager.

pip cannot install mpv (it is a native program, not a Python package), so
this helper finds a package manager on the machine, shows the exact command
and -- only after you confirm -- runs it (never through a shell).
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from typing import Callable, Optional

from .config import Config
from .platform_utils import mpv_install_command

MPV_DOWNLOADS = "https://mpv.io/installation"


def _yes(answer: str) -> bool:
    return answer.strip().lower() in ("y", "yes", "ي", "نعم")


def install_mpv(
    config: Config,
    ask: Callable[[str], str] = input,
    run: Callable[..., "subprocess.CompletedProcess"] = subprocess.run,
    command: Optional[list[str]] = None,
    assume_yes: bool = False,
) -> bool:
    """Install mpv if it is missing. Returns True when mpv is available
    afterwards (either it already was, or the install worked)."""
    if shutil.which(config.mpv_bin):
        print(f"mpv is already installed ({shutil.which(config.mpv_bin)}).")
        return True

    cmd = command if command is not None else mpv_install_command()
    if cmd is None:
        print("No supported package manager was found, so mpv cannot be installed automatically.")
        if sys.platform == "win32":
            print("Install Scoop (https://scoop.sh) or Chocolatey and run this again,")
        print(f"or download mpv yourself from {MPV_DOWNLOADS} and put it on PATH "
              "(or set MPV=/full/path/to/mpv).")
        return False

    shown = " ".join(cmd)
    print(f"mpv is not installed. This command will install it:\n    {shown}")
    if not assume_yes:
        try:
            answer = ask("Run it now? [y/N]: ")
        except (EOFError, KeyboardInterrupt):  # no terminal / user aborted
            answer = ""
        if not _yes(answer):
            print("\nSkipped. You can run that command yourself, then try again.")
            return False

    try:
        result = run(cmd)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Could not run the installer: {exc}")
        return False
    if getattr(result, "returncode", 1) != 0:
        print(f"The installer failed (exit code {result.returncode}). "
              f"Try it manually, or see {MPV_DOWNLOADS}")
        return False

    if shutil.which(config.mpv_bin):
        print("mpv installed.")
        return True
    print("The installer finished, but mpv is not on PATH yet. "
          "Open a NEW terminal and run tg-mpv again.")
    return False


def ensure_mpv(config: Config) -> None:
    """Before playback: if mpv is missing and we are in an interactive
    terminal, offer to install it. Raises MpvNotFoundError otherwise."""
    from .player import MpvNotFoundError, resolve_mpv_binary

    try:
        resolve_mpv_binary(config.mpv_bin)
        return
    except MpvNotFoundError as exc:
        if not (sys.stdin and sys.stdin.isatty()):
            raise
        print(str(exc).splitlines()[0])
        if install_mpv(config):
            return
        raise
