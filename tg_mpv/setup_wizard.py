"""``tg-mpv --setup``: a guided first-time setup.

Steps (each can be skipped by pressing Enter to keep the current value):

1. Telegram API credentials (explains how to get them, opens the page,
   saves them privately).
2. The default bot.
3. mpv: install it if missing, and make sure it can be found (adds it to
   PATH on Windows; records its full path in config.toml on every platform).
4. Log in to Telegram.

Everything that talks to the user or the system is injectable so the wizard
can be tested without a terminal, a browser or a real installation.
"""

from __future__ import annotations

import getpass
import re
import os
import shutil
import sys
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from . import config as cfg
from .config import (
    DEFAULT_BOT,
    Config,
    ConfigError,
    load_config,
    load_saved_credentials,
    save_credentials,
    set_toml_value,
    validate_api_hash,
    validate_api_id,
)
from .installer import install_mpv, register_mpv
from .platform_utils import IS_WINDOWS, find_mpv_file

API_PAGE = "https://my.telegram.org/apps"
_BOT_RE = re.compile(r"^@?([A-Za-z][A-Za-z0-9_]{3,31})$")

CREDENTIAL_STEPS = f"""\
To use Telegram you need an "API id" and an "API hash". They are free and take
about three minutes (you do this once):

  1. Open {API_PAGE}
  2. Log in with your phone number (Telegram sends a code to your Telegram app).
  3. Click "API development tools" and fill the form:
       App title:   tg-mpv        Short name: tgmpv      Platform: Desktop
     (the other fields can stay empty), then press "Create application".
  4. Copy the two values shown: "App api_id" (a number) and "App api_hash"
     (32 letters/digits).

These identify *your own* app to Telegram. They stay on this computer, in a file
only you can read, and are never printed or logged. If the page shows an ERROR,
wait a minute and retry (or try a VPN)."""


@dataclass
class SetupIO:
    """Everything the wizard needs from the outside world."""

    ask: Callable[[str], str] = input
    ask_secret: Callable[[str], str] = getpass.getpass
    say: Callable[[str], None] = print
    open_browser: Callable[[str], object] = webbrowser.open
    is_tty: Callable[[], bool] = lambda: bool(sys.stdin and sys.stdin.isatty())


def normalize_bot(value: str) -> str:
    """'wecmbot' / '@WecmBot' -> '@WecmBot'. Raises ConfigError if invalid."""
    match = _BOT_RE.match((value or "").strip())
    if not match:
        raise ConfigError(
            "A bot username has 5-32 letters, digits or underscores (for example @weeceebot)."
        )
    return "@" + match.group(1)


def _yes(answer: str, default: bool) -> bool:
    text = answer.strip().lower()
    if not text:
        return default
    return text in ("y", "yes", "ي", "نعم")


# --------------------------------------------------------------------------
# Steps
# --------------------------------------------------------------------------


def step_credentials(io: SetupIO, config_dir: Optional[Path] = None) -> bool:
    """Collect and save the API credentials. Returns True when credentials
    are available afterwards."""
    io.say("\n== Step 1/4: Telegram API credentials ==")
    saved = load_saved_credentials(config_dir)
    if saved is not None:
        io.say(f"Already saved (api_id {saved[0]}).")
        if not _yes(io.ask("Replace them? [y/N]: "), default=False):
            return True
    else:
        if os.environ.get("TG_MPV_API_ID") and os.environ.get("TG_MPV_API_HASH"):
            io.say("They are set through environment variables (TG_MPV_API_ID / TG_MPV_API_HASH).")
            if not _yes(io.ask("Save your own copy with this setup instead? [y/N]: "), default=False):
                return True

    io.say(CREDENTIAL_STEPS)
    if _yes(io.ask("\nOpen that page in your browser now? [Y/n]: "), default=True):
        try:
            io.open_browser(API_PAGE)
        except Exception:  # noqa: BLE001 - the URL is printed above anyway
            pass

    while True:
        try:
            api_id = validate_api_id(io.ask("api_id: "))
            break
        except ConfigError as exc:
            io.say(str(exc))
    while True:
        try:
            api_hash = validate_api_hash(io.ask_secret("api_hash (typing is hidden): "))
            break
        except ConfigError as exc:
            io.say(str(exc))

    path = save_credentials(api_id, api_hash, config_dir)
    io.say(f"Saved to {path} (readable only by you).")
    return True


def step_bot(io: SetupIO, config_file: Optional[Path] = None, current: str = DEFAULT_BOT) -> str:
    io.say("\n== Step 2/4: default bot ==")
    io.say("The bot tg-mpv asks for videos. You can change it later with --bot or in config.toml.")
    while True:
        answer = io.ask(f"Default bot [{current}]: ").strip()
        if not answer:
            bot = current
            break
        try:
            bot = normalize_bot(answer)
            break
        except ConfigError as exc:
            io.say(str(exc))
    set_toml_value(config_file or cfg.CONFIG_FILE, "telegram", "bot", bot)
    io.say(f"Default bot: {bot}")
    return bot


def step_mpv(
    io: SetupIO,
    config: Config,
    config_file: Optional[Path] = None,
    install: Callable[..., bool] = install_mpv,
    register: Callable[..., str] = register_mpv,
    find_file: Callable[[], Optional[str]] = find_mpv_file,
) -> bool:
    """Make sure mpv exists and can be found. Returns True on success."""
    io.say("\n== Step 3/4: mpv ==")
    if shutil.which(config.mpv_bin):
        io.say(f"mpv found: {shutil.which(config.mpv_bin)}")
        return True

    # Installed but not on PATH? (the common Windows case)
    found = find_file()
    if found:
        io.say(f"mpv is installed at {found} but is not on your PATH.")
        io.say(register(found, config_file))
        return True

    io.say("mpv is not installed.")
    if not install(config, ask=io.ask):
        io.say("Skipping for now. Install mpv later with: tg-mpv --install-mpv")
        return False
    # Right after an install the program may still be missing from PATH.
    if not shutil.which(config.mpv_bin):
        found = find_file()
        if found:
            io.say(register(found, config_file))
            return True
        return False
    return True


async def step_login(io: SetupIO, login: Callable) -> bool:
    io.say("\n== Step 4/4: log in to Telegram ==")
    if not _yes(io.ask("Log in to Telegram now? [Y/n]: "), default=True):
        io.say("Skipped. Run `tg-mpv --login` when you are ready.")
        return False
    try:
        config = load_config(require_credentials=True)
    except ConfigError as exc:
        io.say(str(exc))
        return False
    await login(config)
    return True


async def run_setup(
    io: Optional[SetupIO] = None,
    login: Optional[Callable] = None,
) -> int:
    """Run the whole wizard. Returns a process exit code."""
    io = io or SetupIO()
    if login is None:
        from .telegram import interactive_login as login  # noqa: PLC0415

    io.say("tg-mpv setup -- press Ctrl+C at any time to stop; you can re-run this later.")
    try:
        step_credentials(io)
        config = load_config(require_credentials=False)
        step_bot(io, current=config.bot)
        config = load_config(require_credentials=False)
        step_mpv(io, config)
        logged_in = await step_login(io, login)
    except (EOFError, KeyboardInterrupt):
        io.say("\nSetup stopped. Run `tg-mpv --setup` to continue.")
        return 1

    io.say("\nAll set. Check everything with:  tg-mpv --doctor")
    io.say('Then try:  tg-mpv "movie name"' if logged_in else "Then log in with:  tg-mpv --login")
    if IS_WINDOWS:
        io.say("(If a command is not found, open a NEW terminal so the updated PATH is picked up.)")
    return 0
