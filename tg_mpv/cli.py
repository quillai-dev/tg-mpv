"""Command-line entry point and orchestration for tg-mpv.

Wires together: telegram.py -> bot.py -> media.py -> server.py -> stream.py
-> player.py, following the lifecycle:

    connect -> query bot -> select result -> select media -> start server
    -> launch mpv -> wait -> stop server -> disconnect
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
import signal
import sys
from typing import Optional, Sequence

from . import __version__
from .bot import BotAdapter, BotError, BotResult, ResultOption, get_bot_adapter
from .config import Config, ConfigError, load_config
from .media import MediaInfo
from .player import MpvError, MpvNotFoundError, MpvPlayer
from .server import StreamServer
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


async def _prompt_media_pagination_choice(
    media_list: Sequence[MediaInfo], has_more: bool
) -> tuple[str, Optional[int]]:
    """Same contract as `_prompt_pagination_choice`, for the case where the
    accumulated, selectable options are playable media entries (e.g.
    @weeceebot's search-results page) rather than plain bot buttons.

    Returns ("select", index), ("load_more", None), or ("quit", None).
    """
    loop = asyncio.get_event_loop()
    print("\nAvailable videos:")
    width = max((len(m.name) for m in media_list), default=10)
    for i, m in enumerate(media_list, start=1):
        meta_bits = []
        if m.width and m.height:
            meta_bits.append(f"{m.width}x{m.height}")
        if m.duration:
            from .media import _format_duration

            meta_bits.append(_format_duration(m.duration))
        meta = f"  ({', '.join(meta_bits)})" if meta_bits else ""
        print(f"  [{i}] {m.name:<{width}}  {m.size_human}{meta}")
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
        if 1 <= choice <= len(media_list):
            return ("select", choice - 1)
        print(f"Please enter a number between 1 and {len(media_list)}.")


async def _prompt_start_time() -> Optional[str]:
    """Ask whether to play from the beginning or from a given position."""
    loop = asyncio.get_event_loop()
    print("\nStart playback:")
    print("  [1] From the beginning")
    print("  [2] From a specific time")
    choice = await _prompt_index("Select: ", 2)
    if choice == 0:
        return None
    while True:
        raw = await loop.run_in_executor(None, input, "Start time (HH:MM:SS): ")
        try:
            return parse_start_time(raw)
        except ValueError as exc:
            print(exc)


async def _select_media(media_list: Sequence[MediaInfo]) -> MediaInfo:
    print("\nAvailable videos:")
    width = max((len(m.name) for m in media_list), default=10)
    for i, m in enumerate(media_list, start=1):
        meta_bits = []
        if m.width and m.height:
            meta_bits.append(f"{m.width}x{m.height}")
        if m.duration:
            from .media import _format_duration

            meta_bits.append(_format_duration(m.duration))
        meta = f"  ({', '.join(meta_bits)})" if meta_bits else ""
        print(f"  [{i}] {m.name:<{width}}  {m.size_human}{meta}")
    idx = await _prompt_index("Select: ", len(media_list))
    return media_list[idx]


async def _resolve_media(adapter: BotAdapter, result: BotResult, debug: bool) -> MediaInfo:
    """Drive the search -> [paginate] -> select -> ... -> media workflow to
    completion.

    Each "stage" (e.g. the movie list, then a quality-selection menu)
    accumulates its own selectable options across any number of LOAD_MORE
    clicks, de-duplicated by stable Telegram identity, before the user
    picks one and the loop moves on to the next stage.
    """
    accumulated: list[ResultOption] = []
    seen_ids: set[tuple] = set()
    accumulated_media: list[MediaInfo] = []
    seen_media_ids: set[tuple] = set()

    while True:
        if debug:
            _print_debug_result(result)

        # Classify buttons FIRST, before deciding whether media alone ends
        # the workflow. A burst can legitimately contain BOTH playable
        # media AND a LOAD_MORE control on a separate, non-media message
        # (this is exactly what @weeceebot's search-results page does: the
        # video messages plus a trailing "عرض N من M نتيجة" / "تحميل
        # المزيد" message). Checking result.has_media first -- as this
        # function used to -- would return before classify_buttons() ever
        # ran, silently dropping a real LOAD_MORE button the bot sent.
        selectable, load_more = ([], None)
        if result.has_buttons:
            selectable, load_more = adapter.classify_buttons(result)

        for m in result.media:
            m_id = (m.chat_id, m.message_id)
            if m_id not in seen_media_ids:
                seen_media_ids.add(m_id)
                accumulated_media.append(m)

        if accumulated_media:
            if load_more is None:
                # No further pages available: safe to conclude now, same
                # as the original single-stage behavior.
                if len(accumulated_media) == 1:
                    return accumulated_media[0]
                return await _select_media(accumulated_media)

            # Media AND a real LOAD_MORE control are both present: let the
            # user pick a video now, or fetch the next page without
            # losing what the bot already sent.
            action, index = await _prompt_media_pagination_choice(
                accumulated_media, has_more=True
            )
            if action == "quit":
                raise UserQuit()
            if action == "load_more":
                result = await adapter.load_more(load_more)
                continue
            return accumulated_media[index]

        if not result.has_buttons and not accumulated:
            raise BotError(
                "No playable video was found in the bot response.\n"
                'Try:\n    tg-mpv --debug "query"'
            )

        for option in selectable:
            if option.identity not in seen_ids:
                seen_ids.add(option.identity)
                accumulated.append(option)

        if not accumulated:
            raise BotError(
                "No playable video was found in the bot response.\n"
                'Try:\n    tg-mpv --debug "query"'
            )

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


# --------------------------------------------------------------------------
# Main playback flow
# --------------------------------------------------------------------------


async def _run_playback(
    config: Config, query: str, debug: bool, bot_name: str, start: Optional[str] = None
) -> int:
    async with connected_client(config) as client:
        adapter = get_bot_adapter(client, bot_name)

        print(f"Searching {bot_name} for: {query}")
        result = await adapter.search(query)
        media = await _resolve_media(adapter, result, debug)

        print(f"\nSelected: {media.name} ({media.size_human})")

        if start is None:
            start_pos = await _prompt_start_time()
        else:
            start_pos = parse_start_time(start)
        if start_pos:
            print(f"Starting at {start_pos}")

        streamer = TelegramMediaStreamer(client, media, config.chunk_size)
        server = StreamServer(config.host, config.port, streamer)
        player = MpvPlayer(config.mpv_bin, config.cache_secs)

        url = await server.start()
        print(f"Streaming endpoint: {url} (localhost only)")
        try:
            print("Launching mpv...")
            exit_code = await player.play(url, title=media.name, start=start_pos)
            return 0 if exit_code == 0 else exit_code
        finally:
            await server.stop()


async def _async_main(args: argparse.Namespace) -> int:
    if args.login:
        config = load_config(require_credentials=True)
        await interactive_login(config)
        return 0

    if args.logout:
        config = load_config(require_credentials=False)
        await logout(config)
        return 0

    if args.status:
        config = load_config(require_credentials=False)
        ok = await status(config)
        return 0 if ok else 1

    query = " ".join(args.query).strip()
    if not query:
        print("Usage: tg-mpv \"movie name\"\n\nRun `tg-mpv --help` for all options.", file=sys.stderr)
        return 2

    config = load_config(require_credentials=True)
    bot_name = args.bot or config.bot
    return await _run_playback(config, query, args.debug, bot_name, args.start)


def _install_signal_handlers(loop: asyncio.AbstractEventLoop, task: "asyncio.Task") -> None:
    def _cancel() -> None:
        task.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _cancel)
        except NotImplementedError:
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

    if args.version:
        print(f"tg-mpv {__version__}")
        return 0

    _configure_logging(args.debug)

    try:
        return asyncio.run(_main_with_signals(args))
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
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
