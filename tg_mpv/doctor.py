"""``tg-mpv --doctor``: self-diagnosis.

Runs a series of independent checks and prints, for each one, whether it
passed and -- when it did not -- exactly what to do about it.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import platform as _platform
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Optional

from .config import CONFIG_FILE, Config
from .platform_utils import IS_WINDOWS, env_var_hint, kill_hint, mpv_install_hint
from .state import InstanceLock, InstanceLockError

NETWORK_TIMEOUT_SECS = 15


@dataclass
class Check:
    status: str  # "ok" | "warn" | "fail"
    title: str
    detail: str = ""
    hint: str = ""


_LABEL = {"ok": "[ OK ]", "warn": "[WARN]", "fail": "[FAIL]"}


def format_check(check: Check) -> str:
    lines = [f"{_LABEL[check.status]} {check.title}" + (f": {check.detail}" if check.detail else "")]
    if check.hint and check.status != "ok":
        lines.append(f"       -> {check.hint}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Individual checks (each returns a list of Check; none raises)
# --------------------------------------------------------------------------


def check_python() -> list[Check]:
    ver = _platform.python_version()
    if sys.version_info < (3, 10):
        return [Check("fail", "Python", ver, "Python 3.10 or newer is required.")]
    return [Check("ok", "Python", f"{ver} on {_platform.system()} {_platform.release()}")]


def check_dependencies() -> list[Check]:
    checks = []
    for module in ("telethon", "aiohttp"):
        try:
            mod = importlib.import_module(module)
            checks.append(Check("ok", f"Library {module}", getattr(mod, "__version__", "")))
        except ImportError:
            checks.append(Check("fail", f"Library {module}", "not installed", f"pip install {module}"))
    return checks


def check_mpv(config: Config) -> list[Check]:
    path = shutil.which(config.mpv_bin)
    if path is None:
        return [Check("fail", "mpv", f"{config.mpv_bin!r} not found on PATH",
                      mpv_install_hint())]
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10)
        first = (out.stdout or "").splitlines()[0] if out.stdout else path
    except (OSError, subprocess.SubprocessError):
        first = path
    return [Check("ok", "mpv", first)]


def check_credentials() -> list[Check]:
    api_id, api_hash = os.environ.get("TG_MPV_API_ID"), os.environ.get("TG_MPV_API_HASH")
    hint = (
        f"{env_var_hint('TG_MPV_API_ID', '...')} and {env_var_hint('TG_MPV_API_HASH', '...')} "
        "(values from https://my.telegram.org/apps)"
    )
    if not api_id or not api_hash:
        return [Check("fail", "Telegram API credentials", "not set in the environment", hint)]
    if not api_id.isdigit():
        return [Check("fail", "Telegram API credentials", "TG_MPV_API_ID must be a number", hint)]
    return [Check("ok", "Telegram API credentials", "set")]


def _json_state(path, what: str) -> Check:
    if not path.exists():
        return Check("ok", what, "empty (nothing saved yet)")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Check("warn", what, "unreadable or corrupt", f"Delete it: rm {path}")
    count = len(data) if hasattr(data, "__len__") else 0
    return Check("ok", what, f"{count} entries")


def check_files(config: Config) -> list[Check]:
    checks = []
    if os.access(config.config_dir, os.W_OK):
        checks.append(Check("ok", "Config directory", str(config.config_dir)))
    else:
        fix = ("Check the folder's permissions" if IS_WINDOWS
               else f"chmod u+w {config.config_dir}")
        checks.append(Check("fail", "Config directory", f"{config.config_dir} is not writable", fix))
    checks.append(
        Check("ok", "config.toml", str(CONFIG_FILE) if CONFIG_FILE.exists()
              else "not created (using defaults; run: tg-mpv --config)")
    )
    for name, what in (("history.json", "Watch history"), ("catalog.json", "Video catalog"),
                       ("prefs.json", "Learned preferences")):
        checks.append(_json_state(config.config_dir / name, what))
    return checks


async def check_session_and_bot(config: Config, bot: str) -> list[Check]:
    from .telegram import build_client

    if not config.session_file.exists():
        return [Check("fail", "Telegram session", "no session file", "Run: tg-mpv --login")]
    if not config.api_id or not config.api_hash:
        return [Check("warn", "Telegram session", "skipped (credentials missing)")]

    client = build_client(config)
    checks: list[Check] = []
    try:
        try:
            await asyncio.wait_for(client.connect(), NETWORK_TIMEOUT_SECS)
        except (asyncio.TimeoutError, OSError, ConnectionError) as exc:
            return [Check("fail", "Connection to Telegram", type(exc).__name__,
                          "Check your internet connection / VPN / proxy and try again.")]
        checks.append(Check("ok", "Connection to Telegram"))

        authorized = await asyncio.wait_for(client.is_user_authorized(), NETWORK_TIMEOUT_SECS)
        if not authorized:
            checks.append(Check("fail", "Telegram session", "not authorized", "Run: tg-mpv --login"))
            return checks
        me = await asyncio.wait_for(client.get_me(), NETWORK_TIMEOUT_SECS)
        who = getattr(me, "username", None) or getattr(me, "first_name", "") or "account"
        checks.append(Check("ok", "Telegram session", f"logged in as {who}"))

        try:
            await asyncio.wait_for(client.get_entity(bot), NETWORK_TIMEOUT_SECS)
            checks.append(Check("ok", f"Bot {bot}", "reachable"))
        except Exception as exc:  # noqa: BLE001 - report any lookup failure
            checks.append(Check("fail", f"Bot {bot}", type(exc).__name__,
                                "Check the username (--bot @name / TG_MPV_BOT) and that the bot exists."))
    except Exception as exc:  # noqa: BLE001
        checks.append(Check("fail", "Telegram", f"{type(exc).__name__}: {exc}"))
    finally:
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass
    return checks


def describe_bot_profile(profile: dict) -> Check:
    if not profile:
        return Check("ok", "Learned bot behaviour", "nothing yet (it is learned as you use the bot)")
    bits = []
    if "first_useful_delay" in profile:
        bits.append(f"usually answers in ~{profile['first_useful_delay']:.1f}s")
    if profile.get("shape"):
        bits.append(f"replies with {profile['shape']}")
    if profile.get("load_more_texts"):
        bits.append("load-more buttons: " + ", ".join(repr(t) for t in profile["load_more_texts"]))
    return Check("ok", "Learned bot behaviour", "; ".join(bits))


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


async def run_doctor(config: Config, bot: str) -> int:
    from .state import PrefsStore

    checks: list[Check] = []
    checks += check_python()
    checks += check_dependencies()
    checks += check_mpv(config)
    checks += check_credentials()
    checks += check_files(config)

    lock = InstanceLock(config.config_dir / "tg-mpv.lock")
    try:
        lock.acquire()
    except InstanceLockError as exc:
        pid = f" (PID {exc.pid})" if exc.pid else ""
        checks.append(Check("fail", "Single-instance lock", f"held by another tg-mpv{pid}",
                            kill_hint(exc.pid)))
        checks.append(Check("warn", "Telegram checks", "skipped while the session is in use"))
    else:
        try:
            checks += await check_session_and_bot(config, bot)
        finally:
            lock.release()

    checks.append(describe_bot_profile(PrefsStore(config.config_dir / "prefs.json").bot_profile(bot)))

    print(f"tg-mpv doctor (bot: {bot})\n")
    for check in checks:
        print(format_check(check))
    failed = sum(1 for c in checks if c.status == "fail")
    warned = sum(1 for c in checks if c.status == "warn")
    print()
    if failed:
        print(f"{failed} problem(s) found. Fix the items marked [FAIL] above.")
        return 1
    print("Everything looks fine." if not warned else f"OK, with {warned} warning(s).")
    return 0
