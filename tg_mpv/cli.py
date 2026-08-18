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
import signal
import sys
from typing import Optional, Sequence

from . import __version__
from .bot import BotAdapter, BotButton, BotError, BotResult
from .config import Config, ConfigError, load_config
from .media import MediaInfo
from .player import MpvError, MpvNotFoundError, MpvPlayer
from .server import StreamServer
from .stream import TelegramMediaStreamer
from .telegram import TelegramAuthError, connected_client, interactive_login, logout, status

logger = logging.getLogger("tg_mpv")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tg-mpv",
        description="Search Telegram (via a bot) and stream a video directly into mpv, "
        "without downloading the whole file first.",
    )
    parser.add_argument("query", nargs="*", help="Search query to send to the bot")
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


async def _select_button(buttons: Sequence[BotButton]) -> BotButton:
    selectable = [b for b in buttons if b.selectable]
    if not selectable:
        raise BotError("The bot only offered link buttons, no selectable options.")
    print("\nOptions:")
    for i, b in enumerate(selectable, start=1):
        print(f"  [{i}] {b.text}")
    idx = await _prompt_index("Select: ", len(selectable))
    return selectable[idx]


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
    """Drive the query -> buttons -> ... -> media workflow to completion."""
    while True:
        if debug:
            _print_debug_result(result)

        if result.has_media:
            if len(result.media) == 1:
                return result.media[0]
            return await _select_media(result.media)

        if not result.has_buttons:
            raise BotError(
                "No playable video was found in the bot response.\n"
                'Try:\n    tg-mpv --debug "query"'
            )

        button = await _select_button(result.buttons)
        result = await adapter.select(result, button)


# --------------------------------------------------------------------------
# Main playback flow
# --------------------------------------------------------------------------


async def _run_playback(config: Config, query: str, debug: bool) -> int:
    async with connected_client(config) as client:
        adapter = BotAdapter(client, config.bot)

        print(f"Searching {config.bot} for: {query}")
        result = await adapter.query(query)
        media = await _resolve_media(adapter, result, debug)

        print(f"\nSelected: {media.name} ({media.size_human})")

        streamer = TelegramMediaStreamer(client, media, config.chunk_size)
        server = StreamServer(config.host, config.port, streamer)
        player = MpvPlayer(config.mpv_bin, config.cache_secs)

        url = await server.start()
        print(f"Streaming endpoint: {url} (localhost only)")
        try:
            print("Launching mpv...")
            exit_code = await player.play(url, title=media.name)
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
    return await _run_playback(config, query, args.debug)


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
    args = parser.parse_args(argv)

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
