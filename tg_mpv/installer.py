"""``tg-mpv --install-mpv``: install mpv with the system's package manager.

pip cannot install mpv (it is a native program, not a Python package), so
this helper finds a package manager on the machine, shows the exact command
and -- only after you confirm -- runs it (never through a shell).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

from . import config as cfg
from .config import Config
from .platform_utils import (
    IS_WINDOWS,
    add_to_process_path,
    add_to_user_path_windows,
    find_mpv_file,
    mpv_install_command,
)

MPV_DOWNLOADS = "https://mpv.io/installation"


def _yes(answer: str) -> bool:
    return answer.strip().lower() in ("y", "yes", "ي", "نعم")


def register_mpv(
    mpv_path: str,
    config_file: Optional[Path] = None,
    windows: Optional[bool] = None,
    add_user_path: Callable[[str], bool] = add_to_user_path_windows,
) -> str:
    """Make an mpv found at `mpv_path` usable, and say what was done.

    * this process (and the mpv it launches) gets its folder on PATH;
    * on Windows the folder is also added to your *user* PATH in the
      registry, so it works in new terminals too;
    * its full path is written to config.toml ``[mpv] bin`` so tg-mpv itself
      works immediately and on every platform (no PATH editing needed).
    """
    directory = os.path.dirname(mpv_path)
    add_to_process_path(directory)
    notes: list[str] = []
    if IS_WINDOWS if windows is None else windows:
        try:
            if add_user_path(directory):
                notes.append(f"Added {directory} to your user PATH (open a NEW terminal for other programs to see it).")
            else:
                notes.append(f"{directory} was already on your user PATH.")
        except Exception as exc:  # noqa: BLE001 - never fail the setup over PATH
            notes.append(f"Could not update PATH automatically ({exc}); tg-mpv will use the full path instead.")
    target = config_file or cfg.CONFIG_FILE
    cfg.set_toml_value(target, "mpv", "bin", mpv_path)
    notes.append(f"Recorded the mpv location in {target}.")
    return " ".join(notes)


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
        interactive = bool(sys.stdin and sys.stdin.isatty())

        # Installed, just not on PATH (typical on Windows)?
        found = find_mpv_file()
        if found:
            if interactive:
                print(f"mpv is installed at {found} but is not on your PATH.")
                try:
                    answer = input("Add it to PATH so it is found from now on? [Y/n]: ")
                except (EOFError, KeyboardInterrupt):
                    answer = "n"
                if answer.strip().lower() in ("", "y", "yes", "ي", "نعم"):
                    print(register_mpv(found))
                    return
            add_to_process_path(os.path.dirname(found))  # at least for this run
            return

        if not interactive:
            raise
        print(str(exc).splitlines()[0])
        if install_mpv(config):
            return
        raise
