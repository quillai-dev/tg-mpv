"""Command-line entry point and orchestration for tg-mpv.

Wires together: telegram.py -> bot.py -> media.py -> server.py -> stream.py
-> player.py, following the lifecycle:

    connect -> query bot -> select result -> select media -> start server
    -> launch mpv -> wait -> stop server -> disconnect
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import re
import shutil
import signal
import sqlite3
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

from . import __version__
from .bot import BotAdapter, BotError, BotResult, NoResultsError, ResultOption, get_bot_adapter, is_promo_button, link_cards
from .config import (
    default_download_dir,
    Config,
    ConfigError,
    MissingCredentialsError,
    load_config,
    parse_quality,
    parse_size,
    write_config_template,
)
from .media import (
    MediaInfo,
    SubtitleInfo,
    _format_duration,
    episode_tag,
    extract_media_info,
    find_next_episode,
    matches_filter,
    media_episode,
    resolution_bucket,
    series_key_from_name,
)
from .doctor import run_doctor
from .download import DownloadError, download_media
from .installer import ensure_mpv, install_mpv
from .setup_wizard import run_setup
from .platform_utils import configure_console, find_process_hint, kill_hint, safe_filename
from .player import MpvError, MpvNotFoundError, MpvPlayer
from .server import StreamServer
from .state import (
    Catalog,
    HistoryEntry,
    HistoryStore,
    InstanceLock,
    InstanceLockError,
    PrefsStore,
    format_hms,
)
from .stream import TelegramMediaStreamer
from .telegram import TelegramAuthError, connected_client, interactive_login, logout, status

logger = logging.getLogger("tg_mpv")


class UserQuit(Exception):
    """Raised when the user explicitly chooses to quit a selection menu."""


_BEGIN_WORDS = {"begin", "beginning", "start", "0", "from-start"}
_TIME_RE = re.compile(r"^(?:(?:(\d+):)?(\d+):)?(\d+)(?:\.\d+)?$")


def parse_start_time(raw: str) -> Optional[str]:
    """Parse a start position.

    Accepts HH:MM:SS, MM:SS or plain seconds (e.g. 00:36:06, 36:06, 2166).
    The words "begin"/"start" (or 0) mean "from the beginning" and return
    None. Returns a normalized HH:MM:SS string that mpv understands.
    Raises ValueError on invalid input.
    """
    text = (raw or "").strip().lower()
    if text in _BEGIN_WORDS:
        return None
    match = _TIME_RE.match(text)
    if not match:
        raise ValueError(
            f"Invalid time {raw!r}. Use HH:MM:SS (e.g. 00:36:06), MM:SS, seconds, or 'begin'."
        )
    hours, minutes, seconds = (int(g) if g else 0 for g in match.groups())
    if minutes > 59 and match.group(1) is not None:
        raise ValueError(f"Invalid time {raw!r}: minutes must be below 60.")
    total = hours * 3600 + minutes * 60 + seconds
    if total == 0:
        return None
    h, rem = divmod(total, 3600)
    m, sec = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{sec:02d}"


def _start_arg(value: str) -> str:
    try:
        parse_start_time(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc))
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tg-mpv",
        description="Search Telegram (via a bot) and stream a video directly into mpv, "
        "without downloading the whole file first.",
    )
    parser.add_argument("query", nargs="*", help="Search query to send to the bot")
    parser.add_argument(
        "--bot",
        default=None,
        metavar="@botusername",
        help="Telegram bot to query (default: @weeceebot, or TG_MPV_BOT)",
    )
    parser.add_argument(
        "--start",
        default=None,
        type=_start_arg,
        metavar="HH:MM:SS|begin",
        help="Start position (e.g. 00:36:06), or 'begin' to start from the "
        "beginning. If omitted you will be asked after choosing a video.",
    )
    parser.add_argument(
        "--filter",
        default=None,
        metavar="TEXT",
        help="Only list videos matching TEXT (e.g. 1080p, S04). Can be changed in the menu with 'f TEXT'.",
    )
    parser.add_argument(
        "--sort", choices=["size", "none"], default="none", help="Sort the video list (default: as sent by the bot)"
    )
    parser.add_argument("--no-subs", action="store_true", help="Do not load subtitle files sent by the bot")
    parser.add_argument(
        "--download", action="store_true",
        help="Save the chosen video to disk instead of playing it (resumable)",
    )
    parser.add_argument(
        "--output-dir", default=None, metavar="DIR",
        help="Folder for downloads (default: ~/Downloads/tg-mpv, or TG_MPV_DOWNLOAD_DIR)",
    )
    parser.add_argument(
        "--quality", default=None, metavar="1080p",
        help="Preferred resolution; the best match is highlighted (press Enter) in the list",
    )
    parser.add_argument(
        "--max-size", default=None, metavar="2GB",
        help="Prefer videos not bigger than this when choosing automatically",
    )
    parser.add_argument(
        "--auto", action="store_true",
        help="Pick automatically when the choice is unambiguous (same episode in several qualities)",
    )
    parser.add_argument(
        "--continue", dest="cont", action="store_true",
        help="Continue the last unfinished video, or play the next episode of the last finished one",
    )
    parser.add_argument("--config", action="store_true", help="Create/show config.toml and the effective settings")
    parser.add_argument(
        "--setup", action="store_true",
        help="Guided first-time setup: API credentials, default bot, mpv, login",
    )
    parser.add_argument(
        "--install-mpv", dest="install_mpv", action="store_true",
        help="Install mpv with your system's package manager (asks first)",
    )
    parser.add_argument("--doctor", action="store_true", help="Check the setup and explain any problem")
    parser.add_argument("--history", action="store_true", help="Show recently watched videos and replay one")
    parser.add_argument("--version", action="store_true", help="Print version and exit")
    parser.add_argument("--login", action="store_true", help="Interactively log in to Telegram")
    parser.add_argument("--logout", action="store_true", help="Log out and remove the local session")
    parser.add_argument("--status", action="store_true", help="Show login/session status")
    parser.add_argument(
        "--debug", action="store_true", help="Print detailed bot interaction debug info"
    )
    return parser


def _configure_logging(debug: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    # Telethon is chatty at INFO; keep it quiet unless debugging deeply.
    if not debug:
        logging.getLogger("telethon").setLevel(logging.WARNING)


# --------------------------------------------------------------------------
# Debug printing (never prints secrets: api hash, codes, 2FA, session bytes)
# --------------------------------------------------------------------------


def _no_video_message(result: BotResult) -> str:
    """Why nothing playable was found, with whatever the bot did send."""
    lines = ["No playable video was found in the bot response."]
    hidden = [b.text for b in result.buttons if b.selectable and is_promo_button(b.text)]
    cards = link_cards(result.messages)
    if cards:
        lines.append(
            f"The bot answered with {len(cards)} link(s) instead of video files "
            "(tg-mpv cannot open those yet):"
        )
        for title, url in cards[:5]:
            lines.append(f"  - {title}\n    {url}")
    if hidden:
        lines.append(f"({len(hidden)} subscription/ad/close button(s) from the bot were ignored.)")
    lines.append('Try:\n    tg-mpv --debug "query"')
    return "\n".join(lines)


def _print_debug_result(result: BotResult) -> None:
    from .media import extract_media_info

    for msg in result.messages:
        print("MESSAGE")
        print("-------")
        print(f"id: {msg.id}")
        print(f"sender: {getattr(msg, 'sender_id', 'unknown')}")
        print(f"date: {msg.date}")
        text = (getattr(msg, "message", "") or "").strip()
        print(f"text: {text!r}")
        for title, url in link_cards([msg]):
            print(f"link: {url}   (in a message titled {title!r})")
        print()

        info: Optional[MediaInfo] = extract_media_info(msg)
        if info is not None:
            print("MEDIA")
            print("-----")
            print("type: video")
            print(f"mime: {info.mime}")
            print(f"filename: {info.name}")
            print(f"size: {info.size_human}")
            print(f"duration: {info.duration if info.duration else 'unknown'}")
            res = f"{info.width}x{info.height}" if info.width and info.height else "unknown"
            print(f"resolution: {res}")
            print()

        if msg.buttons:
            print("BUTTONS")
            print("-------")
            idx = 0
            for row in msg.buttons:
                for btn in row:
                    print(f"[{idx}] {btn.text}")
                    idx += 1
            print()


# --------------------------------------------------------------------------
# Interactive selection helpers
# --------------------------------------------------------------------------


async def _prompt_index(prompt: str, count: int) -> int:
    """Read a validated integer index (1-based on screen) from stdin."""
    loop = asyncio.get_event_loop()
    while True:
        raw = await loop.run_in_executor(None, input, prompt)
        raw = raw.strip()
        if not raw:
            continue
        try:
            choice = int(raw)
        except ValueError:
            print("Please enter a number.")
            continue
        if 1 <= choice <= count:
            return choice - 1
        print(f"Please enter a number between 1 and {count}.")


async def _prompt_pagination_choice(
    options: Sequence[ResultOption], has_more: bool
) -> tuple[str, Optional[int]]:
    """Show accumulated result options plus [n] Load more / [q] Quit.

    Returns ("select", index), ("load_more", None), or ("quit", None).
    """
    loop = asyncio.get_event_loop()
    print("\nResults:")
    for i, opt in enumerate(options, start=1):
        print(f"  [{i}] {opt.button.text}")
    if has_more:
        print("  [n] Load more")
    print("  [q] Quit")

    while True:
        raw = await loop.run_in_executor(None, input, "Select: ")
        raw = raw.strip()
        if not raw:
            continue
        lowered = raw.lower()
        if lowered == "q":
            return ("quit", None)
        if has_more and lowered == "n":
            return ("load_more", None)
        try:
            choice = int(raw)
        except ValueError:
            print("Please enter a number, 'n' to load more, or 'q' to quit."
                  if has_more else "Please enter a number or 'q' to quit.")
            continue
        if 1 <= choice <= len(options):
            return ("select", choice - 1)
        print(f"Please enter a number between 1 and {len(options)}.")


DOWNLOAD_CHOICE = "download"  # returned by _prompt_start_time instead of a start time


async def _prompt_start_time(
    resume: Optional[HistoryEntry] = None,
    skip_intro_secs: Optional[int] = None,
    allow_download: bool = True,
) -> tuple[Optional[str], Optional[int]]:
    """Ask where to start: resume point (if known), beginning, the remembered
    intro-skip point (if any) or a specific time.

    Returns (start position or None, seconds typed by the user or None). The
    second value is set only when the user typed a custom time -- it is what
    the caller may remember as the series' intro offset."""
    loop = asyncio.get_event_loop()
    print("\nStart playback:")
    options: list[str] = []
    resumable = resume is not None and resume.resumable
    if resumable:
        options.append("resume")
        print(f"  [{len(options)}] Resume from {format_hms(resume.position)}")
    options.append("begin")
    print(f"  [{len(options)}] From the beginning")
    if skip_intro_secs and not resumable:
        options.append("skip")
        print(f"  [{len(options)}] Skip intro (start at {format_hms(skip_intro_secs)}, like last time)")
    options.append("time")
    print(f"  [{len(options)}] From a specific time")
    if allow_download:
        options.append("download")
        print(f"  [{len(options)}] Download to disk instead")
    choice = options[await _prompt_index("Select: ", len(options))]
    if choice == "download":
        return DOWNLOAD_CHOICE, None
    if choice == "resume" and resume is not None:
        return format_hms(resume.position), None
    if choice == "begin":
        return None, None
    if choice == "skip" and skip_intro_secs:
        return format_hms(skip_intro_secs), None
    while True:
        raw = await loop.run_in_executor(None, input, "Start time (HH:MM:SS): ")
        try:
            value = parse_start_time(raw)
        except ValueError as exc:
            print(exc)
            continue
        return value, (int(_start_seconds(value)) if value else None)


async def _confirm(prompt: str, default: bool) -> bool:
    loop = asyncio.get_event_loop()
    suffix = " [Y/n]: " if default else " [y/N]: "
    raw = (await loop.run_in_executor(None, input, prompt + suffix)).strip().lower()
    if not raw:
        return default
    return raw in ("y", "yes", "ي", "نعم")


# --------------------------------------------------------------------------
# Media pool: every video/subtitle seen so far, plus "load more" support
# --------------------------------------------------------------------------

MAX_AUTO_LOAD_PAGES = 5


@dataclass
class PlayOptions:
    start: Optional[str] = None
    filter_text: str = ""
    sort_size: bool = False
    no_subs: bool = False
    target_key: Optional[str] = None  # auto-pick this document (from --history / --continue)
    after_name: Optional[str] = None  # pick the episode that follows this one (--continue)
    quality: Optional[int] = None  # preferred resolution (1080, 720, ...)
    max_size: int = 0  # preferred maximum size in bytes (0 = none)
    auto: bool = False  # auto-pick when the choice is unambiguous
    download: bool = False  # save to disk instead of playing
    output_dir: Optional[str] = None  # download folder override
    downloaded: bool = False  # the last video was saved, not played


class MediaPool:
    """Accumulates playable media (and subtitles) across LOAD_MORE pages."""

    def __init__(self, adapter: BotAdapter, learn_load_more=None) -> None:
        self.adapter = adapter
        self.media: list[MediaInfo] = []
        self.subtitles: list[SubtitleInfo] = []
        self.load_more: Optional[ResultOption] = None
        self._seen: set[int] = set()
        self._seen_subs: set[int] = set()
        # Optional callback(label) invoked when a button proved to be "load more".
        self._learn_load_more = learn_load_more

    def add_media(self, info: MediaInfo) -> None:
        if info.message_id not in self._seen:
            self._seen.add(info.message_id)
            self.media.append(info)

    def absorb(self, result: BotResult) -> int:
        """Add the media/subtitles from `result`; return how many new videos."""
        added = 0
        for info in result.media:
            if info.message_id not in self._seen:
                self.add_media(info)
                added += 1
        for sub in result.subtitles:
            if sub.message_id not in self._seen_subs:
                self._seen_subs.add(sub.message_id)
                self.subtitles.append(sub)
        if result.has_buttons:
            _, self.load_more = self.adapter.classify_buttons(result)
        return added

    async def load_next_page(self) -> int:
        if self.load_more is None:
            return 0
        label = self.load_more.button.text
        result = await self.adapter.load_more(self.load_more)
        added = self.absorb(result)
        if added and self._learn_load_more is not None:
            self._learn_load_more(label)
        if added == 0 or not result.has_buttons:
            # Nothing new, or the bot sent no further button: the last page.
            self.load_more = None
        return added


def media_key(media: MediaInfo) -> str:
    return str(getattr(media.document, "id", None) or f"msg{media.message_id}")


def _media_line(index: int, m: MediaInfo, width: int) -> str:
    bits = []
    res = resolution_bucket(m)
    if res:
        bits.append(f"{res}p")
    elif m.width and m.height:
        bits.append(f"{m.width}x{m.height}")
    if m.duration:
        bits.append(_format_duration(m.duration))
    meta = f"  ({', '.join(bits)})" if bits else ""
    return f"  [{index}] {m.name:<{width}}  {m.size_human}{meta}"


def preference_key(m: MediaInfo, quality: Optional[int], max_size: int) -> tuple:
    """Sort key where a LARGER tuple is a better match for the user's
    preferences (size limit first, then resolution closest to `quality`)."""
    res = resolution_bucket(m) or 0
    fits = (not max_size) or m.size <= max_size
    if quality:
        within = 0 < res <= quality
        return (fits, within, -abs(quality - res), -m.size)
    return (fits, res, -m.size)


def best_index(shown: Sequence[MediaInfo], opts: "PlayOptions") -> Optional[int]:
    """Index (in `shown`) of the video that best matches the preferences, or
    None when no preference is configured."""
    if not shown or not (opts.quality or opts.max_size):
        return None
    return max(range(len(shown)), key=lambda i: preference_key(shown[i], opts.quality, opts.max_size))


def _is_unambiguous(shown: Sequence[MediaInfo]) -> bool:
    """True when every video is the same episode of the same series (just in
    different qualities/versions), so choosing automatically is safe."""
    keys = set()
    for m in shown:
        tag = media_episode(m)
        if tag is None:
            return False
        keys.add((series_key_from_name(m.name), tag))
    return len(keys) == 1


def episode_matches_after(after_name: str, pool_media: Sequence[MediaInfo]) -> list[MediaInfo]:
    """All videos that are the episode following `after_name` (same season
    first, then the first episode of the next season)."""
    tag = episode_tag(after_name)
    if tag is None:
        return []
    key = series_key_from_name(after_name)
    season, ep = tag
    for wanted in ((season, ep + 1), (season + 1, 1)):
        found = [m for m in pool_media if series_key_from_name(m.name) == key and media_episode(m) == wanted]
        if found:
            return found
    return []


async def _media_menu(pool: MediaPool, opts: PlayOptions) -> MediaInfo:
    """Interactive list of videos with load-more, filter, sort and a
    preference-based default."""
    loop = asyncio.get_event_loop()
    filter_text = opts.filter_text
    sort_size = opts.sort_size

    # Coming from --continue: pick the episode after the last finished one.
    if opts.after_name:
        for attempt in range(MAX_AUTO_LOAD_PAGES + 1):
            found = episode_matches_after(opts.after_name, pool.media)
            if found:
                idx = best_index(found, opts)
                return found[idx if idx is not None else 0]
            if attempt == MAX_AUTO_LOAD_PAGES or pool.load_more is None:
                break
            await pool.load_next_page()
        print("Could not find the next episode in the results; choose one below.")

    # Coming from --history / --continue: pick the remembered video
    # automatically, loading more pages if needed.
    if opts.target_key:
        for attempt in range(MAX_AUTO_LOAD_PAGES + 1):
            for m in pool.media:
                if media_key(m) == opts.target_key:
                    return m
            if attempt == MAX_AUTO_LOAD_PAGES or pool.load_more is None:
                break
            await pool.load_next_page()
        print("Could not find that exact video again; choose one below.")

    # A single video with nothing else to offer: no menu needed.
    if len(pool.media) == 1 and pool.load_more is None and not filter_text:
        return pool.media[0]

    while True:
        shown = [m for m in pool.media if matches_filter(m, filter_text)]
        if sort_size:
            shown.sort(key=lambda m: m.size, reverse=True)
        default = best_index(shown, opts)

        # --auto: same episode in several qualities -> take the best match.
        if opts.auto and default is not None and _is_unambiguous(shown):
            print(f"Auto-selected: {shown[default].name} ({shown[default].size_human})")
            return shown[default]

        print("\nAvailable videos" + (f" (filter: {filter_text})" if filter_text else "") + ":")
        if not shown:
            print("  (no videos match)")
        width = max((len(m.name) for m in shown), default=10)
        for i, m in enumerate(shown, start=1):
            line = _media_line(i, m, width)
            print(line + ("   <- best match" if default is not None and i - 1 == default else ""))
        cmds = ["number = play"]
        if default is not None:
            cmds.append(f"Enter = {default + 1}")
        if pool.load_more is not None:
            cmds.append("n = load more")
        cmds.append("f TEXT = filter (e.g. f 1080p, f S04)")
        if filter_text:
            cmds.append("f = clear filter")
        cmds.append("s = sort by size " + ("off" if sort_size else "on"))
        cmds.append("q = quit")
        print("  " + " | ".join(cmds))

        prompt = f"Select [{default + 1}]: " if default is not None else "Select: "
        raw = (await loop.run_in_executor(None, input, prompt)).strip()
        if not raw:
            if default is not None:
                return shown[default]
            continue
        lowered = raw.lower()
        if lowered == "q":
            raise UserQuit()
        if lowered == "n":
            if pool.load_more is None:
                print("No more results.")
            else:
                added = await pool.load_next_page()
                print(f"Loaded {added} more." if added else "No more results.")
            continue
        if lowered == "s":
            sort_size = not sort_size
            continue
        if lowered == "f" or lowered.startswith("f "):
            filter_text = raw[1:].strip()
            continue
        try:
            choice = int(raw)
        except ValueError:
            print("Enter a number, 'n', 'f TEXT', 's' or 'q'.")
            continue
        if 1 <= choice <= len(shown):
            return shown[choice - 1]
        print(f"Please enter a number between 1 and {len(shown)}.")


async def _resolve_media_with_pool(
    adapter: BotAdapter,
    result: BotResult,
    debug: bool,
    opts: Optional[PlayOptions] = None,
    learn_load_more=None,
) -> tuple[MediaInfo, MediaPool]:
    """Drive the search -> [paginate] -> select -> ... -> media workflow to
    completion.

    Each "stage" (e.g. the movie list, then a quality-selection menu)
    accumulates its own selectable options across any number of LOAD_MORE
    clicks, de-duplicated by stable Telegram identity, before the user
    picks one and the loop moves on to the next stage. Once the bot returns
    playable videos, they go into a `MediaPool` (with their own load-more,
    filter and sort handling).
    """
    opts = opts or PlayOptions()
    accumulated: list[ResultOption] = []
    seen_ids: set[tuple] = set()
    stage = 0  # 0 = still looking at the first reply to the search

    while True:
        # Only the very first reply may raise NoResultsError (which makes the
        # caller try reworded queries); later failures would be confusing to retry.
        fail = NoResultsError if stage == 0 else BotError
        if debug:
            _print_debug_result(result)

        # A response carrying playable media directly (no further button
        # navigation needed) ends the button workflow.
        if result.has_media:
            pool = MediaPool(adapter, learn_load_more=learn_load_more)
            pool.absorb(result)
            return await _media_menu(pool, opts), pool

        if not result.has_buttons and not accumulated:
            raise fail(_no_video_message(result))

        if result.has_buttons:
            selectable, load_more = adapter.classify_buttons(result)
        else:
            selectable, load_more = [], None

        for option in selectable:
            if option.identity not in seen_ids:
                seen_ids.add(option.identity)
                accumulated.append(option)

        if not accumulated:
            raise fail(_no_video_message(result))

        action, index = await _prompt_pagination_choice(accumulated, has_more=load_more is not None)

        if action == "quit":
            raise UserQuit()

        if action == "load_more":
            result = await adapter.load_more(load_more)
            continue

        # action == "select": move to the next stage, resetting
        # accumulation for the fresh menu the bot is about to show us.
        chosen = accumulated[index]
        result = await adapter.select_result(chosen)
        accumulated = []
        seen_ids = set()
        stage += 1


async def _resolve_media(
    adapter: BotAdapter, result: BotResult, debug: bool, opts: Optional[PlayOptions] = None
) -> MediaInfo:
    media, _pool = await _resolve_media_with_pool(adapter, result, debug, opts)
    return media


# --------------------------------------------------------------------------
# Subtitles
# --------------------------------------------------------------------------

MAX_SUBTITLES = 3


def pick_subtitles(media: MediaInfo, subs: Sequence[SubtitleInfo]) -> list[SubtitleInfo]:
    """Choose the subtitle files that belong to `media`: same episode tag
    when there is one, otherwise untagged subtitles."""
    if not subs:
        return []
    tag = media_episode(media)
    if tag is not None:
        matching = [s for s in subs if episode_tag(s.name) == tag]
        if matching:
            return matching[:MAX_SUBTITLES]
        return [s for s in subs if episode_tag(s.name) is None][:MAX_SUBTITLES]
    return list(subs)[:MAX_SUBTITLES]


async def _download_subtitles(
    client, media: MediaInfo, pool: MediaPool, tmpdir: str
) -> list[str]:
    paths: list[str] = []
    for sub in pick_subtitles(media, pool.subtitles):
        target = os.path.join(tmpdir, safe_filename(sub.name, f"sub{sub.message_id}.srt"))
        try:
            got = await client.download_media(sub.document, file=target)
        except Exception as exc:  # subtitles are optional; never block playback
            logger.warning("Could not download subtitle %s: %s", sub.name, exc)
            continue
        if got:
            paths.append(str(got))
    if paths:
        print(f"Subtitles: {', '.join(os.path.basename(p) for p in paths)}")
    return paths


# --------------------------------------------------------------------------
# Playback
# --------------------------------------------------------------------------


def query_variants(query: str) -> list[str]:
    """Reworded versions of `query` worth trying when nothing is found
    (never includes the original): without a year, without punctuation,
    without a leading article, without an episode tag."""
    q = re.sub(r"\s+", " ", query).strip()
    out: list[str] = []

    def add(value: str) -> None:
        value = re.sub(r"\s+", " ", value).strip()
        if value and value.lower() != q.lower() and value.lower() not in (o.lower() for o in out):
            out.append(value)

    no_year = re.sub(r"[(\[]?\b(?:19|20)\d{2}\b[)\]]?", " ", q)
    add(no_year)
    no_punct = re.sub(r"[^\w\s]", " ", no_year)
    add(no_punct)
    add(re.sub(r"^(?:the|a|an)\s+", "", no_punct.strip(), flags=re.IGNORECASE))
    add(re.sub(r"\bs\d{1,2}\s*e\d{1,3}\b.*$", "", no_punct, flags=re.IGNORECASE))
    return out[:3]


def _learn(prefs: PrefsStore, adapter: BotAdapter, bot_name: str, **fields) -> None:
    prefs.update_bot_profile(bot_name, **fields)
    adapter.profile = prefs.bot_profile(bot_name)


async def _search_and_resolve(
    adapter: BotAdapter,
    query: str,
    bot_name: str,
    debug: bool,
    opts: PlayOptions,
    prefs: PrefsStore,
) -> tuple[MediaInfo, MediaPool]:
    """Search the bot; when nothing is found retry with reworded queries
    (and remember which rewording worked, for next time)."""
    candidates: list[str] = []
    for q in [prefs.alias(query), query, *query_variants(query)]:
        if q and q.lower() not in (c.lower() for c in candidates):
            candidates.append(q)
    candidates = candidates[:5]

    def learn_load_more(label: str) -> None:
        prefs.add_load_more_text(bot_name, label)
        adapter.profile = prefs.bot_profile(bot_name)

    last_error: Optional[Exception] = None
    for i, q in enumerate(candidates):
        if i:
            print(f"No results; trying: {q}")
        print(f"Searching {bot_name} for: {q}")
        try:
            result = await adapter.search(q)
            delay = getattr(adapter, "last_first_useful_delay", None)
            if delay:
                old = prefs.bot_profile(bot_name).get("first_useful_delay")
                new = round(delay if not old else 0.5 * old + 0.5 * delay, 2)
                _learn(prefs, adapter, bot_name, first_useful_delay=new)
            _learn(prefs, adapter, bot_name, shape="videos" if result.has_media else "buttons")
            media, pool = await _resolve_media_with_pool(
                adapter, result, debug, opts, learn_load_more=learn_load_more
            )
        except NoResultsError as exc:
            last_error = exc
            continue
        if q.lower() != query.lower():
            prefs.set_alias(query, q)
        return media, pool
    assert last_error is not None
    raise last_error


async def _fetch_catalog_media(client, entry: Optional[dict]) -> Optional[MediaInfo]:
    """Re-fetch a previously seen video straight from the bot chat (no
    search). Returns None if the message is gone or unreachable."""
    if not entry:
        return None
    try:
        msg = await client.get_messages(entry["chat_id"], ids=entry["message_id"])
    except Exception as exc:  # noqa: BLE001 - any failure just means "fall back to search"
        logger.debug("catalog fetch failed: %s", exc)
        return None
    if isinstance(msg, list):
        msg = msg[0] if msg else None
    if msg is None:
        return None
    return extract_media_info(msg)


async def _find_next(
    pool: MediaPool,
    media: MediaInfo,
    client=None,
    catalog: Optional[Catalog] = None,
    opts: Optional[PlayOptions] = None,
) -> Optional[MediaInfo]:
    """Find the next episode: first in what we already have, then in the
    catalog of previously seen videos (no search), then by loading more pages."""
    if media_episode(media) is None:
        return None
    nxt = find_next_episode(media, pool.media)
    if nxt is not None:
        return nxt

    if catalog is not None and client is not None:
        fetched = await _fetch_catalog_media(client, catalog.find_next(media.name))
        if fetched is not None:
            pool.add_media(fetched)
            return fetched

    pages = 0
    while nxt is None and pool.load_more is not None and pages < MAX_AUTO_LOAD_PAGES:
        if pages == 0:
            print("Looking for the next episode...")
        pages += 1
        await pool.load_next_page()
        nxt = find_next_episode(media, pool.media)
    return nxt


async def _play_one(
    config: Config,
    client,
    media: MediaInfo,
    pool: MediaPool,
    query: str,
    bot_name: str,
    history: HistoryStore,
    start: Optional[str],
    opts: PlayOptions,
    prefs: Optional[PrefsStore] = None,
) -> tuple[int, bool]:
    """Play a single video. Returns (mpv exit code, finished-to-the-end)."""
    print(f"\nSelected: {media.name} ({media.size_human})")

    opts.downloaded = False
    key = media_key(media)
    series = series_key_from_name(media.name) if media_episode(media) else ""
    if opts.download:
        start_pos = DOWNLOAD_CHOICE
    elif start is not None:
        start_pos = parse_start_time(start)
    else:
        saved = history.get(key)
        skip = prefs.series_start(series) if (prefs is not None and series) else None
        start_pos, custom = await _prompt_start_time(saved, skip)
        # A time typed for a fresh episode of a series is most likely "where
        # the intro ends": remember it for the next episodes.
        if custom and series and prefs is not None and 0 < custom <= 600 and not (saved and saved.resumable):
            prefs.set_series_start(series, custom)
    if start_pos == DOWNLOAD_CHOICE:
        opts.downloaded = True
        return await _download_one(config, client, media, pool, opts), False
    if start_pos:
        print(f"Starting at {start_pos}")

    streamer = TelegramMediaStreamer(client, media, config.chunk_size)
    server = StreamServer(config.host, config.port, streamer)
    player = MpvPlayer(config.mpv_bin, config.cache_secs)

    tmpdir = tempfile.mkdtemp(prefix="tg-mpv-subs-")
    try:
        sub_files: list[str] = []
        if not opts.no_subs:
            sub_files = await _download_subtitles(client, media, pool, tmpdir)

        url = await server.start()
        print(f"Streaming endpoint: {url} (localhost only)")
        try:
            print("Launching mpv...")
            exit_code = await player.play(
                url, title=media.name, start=start_pos, sub_files=sub_files
            )
        finally:
            await server.stop()
            # Save where we stopped (even when interrupted).
            begin = _start_seconds(start_pos)
            position = max(player.position, 0.0) or begin
            if player.position > 0 or player.finished:
                history.record(
                    key,
                    media.name,
                    query,
                    bot_name,
                    position=position,
                    duration=player.duration or (media.duration or 0.0),
                    finished=player.finished,
                )
        if getattr(player, "ended_early", False):
            print(
                f"\nPlayback stopped early at {format_hms(player.position)} -- the connection to "
                "Telegram was probably interrupted. Your position was saved; open the video again to resume."
            )
        return exit_code, player.finished
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


async def _download_one(config: Config, client, media: MediaInfo, pool: MediaPool, opts: PlayOptions) -> int:
    """Save one video (and its subtitles) to the download folder. Returns an exit code."""
    dest = Path(opts.output_dir).expanduser() if opts.output_dir else default_download_dir(config)
    try:
        saved = await download_media(client, media, dest, config.chunk_size)
    except DownloadError as exc:
        print(exc, file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"Could not write to {dest}: {exc}", file=sys.stderr)
        return 1
    if saved is None:
        return 1
    if not opts.no_subs:
        tmpdir = tempfile.mkdtemp(prefix="tg-mpv-subs-")
        try:
            for i, sub in enumerate(await _download_subtitles(client, media, pool, tmpdir), start=1):
                ext = os.path.splitext(sub)[1] or ".srt"
                target = saved.with_suffix("")
                name = f"{target.name}{ext}" if i == 1 else f"{target.name}.{i}{ext}"
                shutil.move(sub, str(saved.with_name(name)))
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
    return 0


def _start_seconds(start_pos: Optional[str]) -> float:
    if not start_pos:
        return 0.0
    h, m, sec = (int(p) for p in start_pos.split(":"))
    return float(h * 3600 + m * 60 + sec)


async def _run_playback(
    config: Config,
    query: str,
    debug: bool,
    bot_name: str,
    start: Optional[str] = None,
    opts: Optional[PlayOptions] = None,
) -> int:
    opts = opts or PlayOptions(start=start)
    history = HistoryStore(config.config_dir / "history.json")
    prefs = PrefsStore(config.config_dir / "prefs.json")
    catalog = Catalog(config.config_dir / "catalog.json")
    async with connected_client(config) as client:
        adapter = get_bot_adapter(client, bot_name)
        adapter.profile = prefs.bot_profile(bot_name)

        # Reopen a known video straight from the chat -- no search needed.
        media: Optional[MediaInfo] = None
        pool: Optional[MediaPool] = None
        entry = None
        if opts.target_key:
            entry = catalog.get(opts.target_key)
        elif opts.after_name:
            entry = catalog.find_next(opts.after_name)
        if entry is not None:
            media = await _fetch_catalog_media(client, entry)
            if media is not None:
                print(f"Opening from your catalog: {media.name}")
                pool = MediaPool(adapter)
                pool.add_media(media)
            else:
                print("That video is no longer available in the chat; searching instead.")

        if media is None or pool is None:
            media, pool = await _search_and_resolve(adapter, query, bot_name, debug, opts, prefs)
        catalog.add_many(pool.media)

        start_arg = start
        while True:
            exit_code, finished = await _play_one(
                config, client, media, pool, query, bot_name, history, start_arg, opts, prefs
            )
            start_arg = None  # an explicit --start only applies to the first video
            if exit_code != 0 and not finished:
                return exit_code

            nxt = await _find_next(pool, media, client, catalog, opts)
            catalog.add_many(pool.media)
            if nxt is None:
                return 0
            verb = "Download" if opts.downloaded else "Play"
            if not await _confirm(f"\n{verb} next episode: {nxt.name}?", default=finished or opts.downloaded):
                return 0
            if opts.downloaded:
                opts.download = True
            media = nxt


def _time_ago(ts: float) -> str:
    delta = max(0, int(time.time() - ts))
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    return f"{delta // 86400}d ago"


async def _pick_from_history(config: Config) -> Optional[HistoryEntry]:
    history = HistoryStore(config.config_dir / "history.json")
    entries = history.recent(20)
    if not entries:
        print("No watch history yet.")
        return None
    print("\nRecently watched:")
    for i, e in enumerate(entries, start=1):
        if e.finished:
            state = "finished"
        elif e.position:
            state = f"at {format_hms(e.position)}"
        else:
            state = "not started"
        print(f"  [{i}] {e.name}  ({state}, {_time_ago(e.updated)})  <- {e.query!r}")
    print("  [q] Quit")
    loop = asyncio.get_event_loop()
    while True:
        raw = (await loop.run_in_executor(None, input, "Select: ")).strip().lower()
        if raw == "q":
            return None
        try:
            choice = int(raw)
        except ValueError:
            continue
        if 1 <= choice <= len(entries):
            return entries[choice - 1]


async def _config_with_credentials() -> Config:
    """Load the config; if the Telegram credentials are missing and we are in
    a terminal, offer the guided setup instead of just failing."""
    try:
        return load_config(require_credentials=True)
    except MissingCredentialsError as exc:
        if not (sys.stdin and sys.stdin.isatty()):
            raise
        print(str(exc).splitlines()[0])
        try:
            answer = input("Run the guided setup now? [Y/n]: ")
        except (EOFError, KeyboardInterrupt):
            answer = "n"
        if answer.strip().lower() not in ("", "y", "yes", "ي", "نعم"):
            raise
        with _instance_lock(load_config(require_credentials=False)):
            await run_setup()
        return load_config(require_credentials=True)


def build_play_options(args: argparse.Namespace, config: Config) -> PlayOptions:
    """Merge config-file preferences with command-line flags (flags win)."""
    return PlayOptions(
        start=args.start,
        filter_text=args.filter or "",
        sort_size=(args.sort == "size"),
        no_subs=bool(args.no_subs or config.no_subs),
        quality=parse_quality(args.quality) if args.quality else config.quality,
        max_size=parse_size(args.max_size) if args.max_size else config.max_size,
        auto=bool(args.auto or config.auto),
        download=bool(args.download),
        output_dir=args.output_dir,
    )


def _show_config(config: Config) -> None:
    path = write_config_template()
    print(f"Config file: {path}")
    print("Effective settings:")
    print(f"  bot       = {config.bot}")
    print(f"  mpv       = {config.mpv_bin}")
    print(f"  quality   = {config.quality or '(none)'}")
    print(f"  max_size  = {format_size(config.max_size) if config.max_size else '(none)'}")
    print(f"  auto      = {config.auto}")
    print(f"  no_subs   = {config.no_subs}")
    print(f"  downloads = {default_download_dir(config)}")
    print("Edit the file above to change them (command-line flags override it).")


def format_size(num_bytes: int) -> str:
    return f"{num_bytes / 1024**3:.1f} GB" if num_bytes >= 1024**3 else f"{num_bytes / 1024**2:.0f} MB"


async def _async_main(args: argparse.Namespace) -> int:
    if args.setup:
        with _instance_lock(load_config(require_credentials=False)):
            return await run_setup()

    if args.login:
        config = await _config_with_credentials()
        with _instance_lock(config):
            await interactive_login(config)
        return 0

    if args.logout:
        config = load_config(require_credentials=False)
        with _instance_lock(config):
            await logout(config)
        return 0

    if args.status:
        config = load_config(require_credentials=False)
        with _instance_lock(config):
            ok = await status(config)
        return 0 if ok else 1

    if args.config:
        _show_config(load_config(require_credentials=False))
        return 0

    if args.install_mpv:
        config = load_config(require_credentials=False)
        return 0 if install_mpv(config) else 1

    if args.doctor:
        config = load_config(require_credentials=False)
        return await run_doctor(config, args.bot or config.bot)

    if args.cont:
        config = await _config_with_credentials()
        history = HistoryStore(config.config_dir / "history.json")
        recent = history.recent(1)
        if not recent:
            print("Nothing to continue yet: watch something first.")
            return 0
        entry = recent[0]
        opts = build_play_options(args, config)
        if entry.resumable:
            print(f"Continuing: {entry.name} from {format_hms(entry.position)}")
            opts.target_key = entry.key
            opts.start = args.start or format_hms(entry.position)
        elif entry.finished and episode_tag(entry.name) is not None:
            print(f"Last watched: {entry.name} (finished). Looking for the next episode...")
            opts.after_name = entry.name
        elif entry.finished:
            print(f"Last watched: {entry.name} (finished, not an episode). Use --history to pick something.")
            return 0
        else:
            opts.target_key = entry.key
        ensure_mpv(config)
        with _instance_lock(config):
            return await _run_playback(
                config, entry.query, args.debug, args.bot or entry.bot, opts.start, opts
            )

    if args.history:
        config = load_config(require_credentials=False)
        entry = await _pick_from_history(config)
        if entry is None:
            return 0
        config = await _config_with_credentials()
        opts = build_play_options(args, config)
        opts.target_key = entry.key
        ensure_mpv(config)
        with _instance_lock(config):
            return await _run_playback(
                config, entry.query, args.debug, args.bot or entry.bot, args.start, opts
            )

    query = " ".join(args.query).strip()
    if not query:
        query = _ask_for_query()
    if not query:
        print("Usage: tg-mpv \"movie name\"\n\nRun `tg-mpv --help` for all options.", file=sys.stderr)
        return 2

    config = await _config_with_credentials()
    opts = build_play_options(args, config)
    bot_name = args.bot or config.bot
    ensure_mpv(config)  # offers to install mpv when it is missing
    with _instance_lock(config):
        return await _run_playback(config, query, args.debug, bot_name, args.start, opts)


def _ask_for_query() -> str:
    """When tg-mpv is started without a query in a terminal, ask for it.
    Returns "" if there is no terminal, the input ends, or nothing is typed."""
    if not (sys.stdin and sys.stdin.isatty()):
        return ""
    try:
        return input("What do you want to watch? ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return ""


@contextlib.contextmanager
def _instance_lock(config: Config):
    """Hold the single-instance lock while this process uses the session."""
    lock = InstanceLock(config.config_dir / "tg-mpv.lock")
    lock.acquire()
    try:
        yield
    finally:
        lock.release()


def _install_signal_handlers(loop: asyncio.AbstractEventLoop, task: "asyncio.Task") -> None:
    def _cancel() -> None:
        task.cancel()

    # Ctrl+C, kill, terminal closed, and Ctrl+Z. Ctrl+Z would otherwise
    # leave a suspended process that keeps the Telegram session locked, so
    # it is treated as "quit and clean up" instead.
    names = ("SIGINT", "SIGTERM", "SIGHUP", "SIGTSTP")
    for name in names:
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, _cancel)
        except (NotImplementedError, RuntimeError, ValueError):
            # e.g. on platforms without signal support in the event loop
            pass


async def _main_with_signals(args: argparse.Namespace) -> int:
    loop = asyncio.get_event_loop()
    task = asyncio.ensure_future(_async_main(args))
    _install_signal_handlers(loop, task)
    try:
        return await task
    except asyncio.CancelledError:
        print("\nInterrupted, shutting down...", file=sys.stderr)
        return 130


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    raw_args = list(sys.argv[1:] if argv is None else argv)
    # Be forgiving about a typo'd triple dash: ---start -> --start
    raw_args = ["--start" if a == "---start" else a for a in raw_args]
    args = parser.parse_args(raw_args)
    configure_console()

    if args.version:
        print(f"tg-mpv {__version__}")
        return 0

    _configure_logging(args.debug)

    try:
        return asyncio.run(_main_with_signals(args))
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except InstanceLockError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 7
    except sqlite3.OperationalError as exc:
        # Session DB locked by something that is not holding our lock file
        # (e.g. an older tg-mpv version still running).
        print(
            f"error: the Telegram session file is in use ({exc}).\n"
            "Another tg-mpv process is probably still running. Find it with:\n"
            f"    {find_process_hint()}\n"
            "and stop it with:\n"
            f"    {kill_hint(None)}",
            file=sys.stderr,
        )
        return 7
    except TelegramAuthError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3
    except UserQuit:
        print("Cancelled.", file=sys.stderr)
        return 0
    except BotError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 4
    except MpvNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 5
    except MpvError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 6
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
