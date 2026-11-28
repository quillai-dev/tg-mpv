"""Local, localhost-only HTTP server exposing a single Telegram media item
as an HTTP resource with correct Range support, so mpv can stream and seek
it without ever downloading the whole file.

Security: binds only to 127.0.0.1 (or "localhost"), serves exactly one
path ("/stream") for exactly the media object it was constructed with. It
is not a general file/proxy server.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from aiohttp import web

from .stream import TelegramMediaStreamer

logger = logging.getLogger("tg_mpv.server")

STREAM_PATH = "/stream"


class RangeNotSatisfiable(Exception):
    """Raised when a Range header cannot be satisfied for the resource."""


def parse_range_header(header: str, size: int) -> tuple[int, int]:
    """Parse a single-range ``Range: bytes=...`` header.

    Returns a half-open ``(start, end)`` byte range where ``0 <= start <
    end <= size``.

    Raises:
        ValueError: the header is syntactically invalid.
        RangeNotSatisfiable: the header is well-formed but out of bounds.
    """
    if size <= 0:
        raise RangeNotSatisfiable("empty resource")

    if not header or not header.startswith("bytes="):
        raise ValueError("Unsupported range unit")

    # Only the first range of a (possibly multi-range) request is honored.
    # This is a standard, widely-compatible simplification for media
    # streaming servers; mpv/ffmpeg never send multi-range requests.
    spec = header[len("bytes="):].split(",")[0].strip()
    if "-" not in spec:
        raise ValueError("Malformed range")

    start_s, sep, end_s = spec.partition("-")
    if not sep:
        raise ValueError("Malformed range")

    if start_s == "" and end_s == "":
        raise ValueError("Malformed range")

    if start_s == "":
        # Suffix range: last N bytes, e.g. "bytes=-500"
        try:
            suffix_len = int(end_s)
        except ValueError as exc:
            raise ValueError("Malformed suffix range") from exc
        if suffix_len <= 0:
            raise ValueError("Malformed suffix range")
        suffix_len = min(suffix_len, size)
        start = size - suffix_len
        end = size
    else:
        try:
            start = int(start_s)
        except ValueError as exc:
            raise ValueError("Malformed range start") from exc
        if end_s == "":
            end = size
        else:
            try:
                end = int(end_s) + 1  # HTTP ranges are inclusive
            except ValueError as exc:
                raise ValueError("Malformed range end") from exc

    if start < 0 or end <= start or start >= size:
        raise RangeNotSatisfiable(f"bytes */{size}")

    end = min(end, size)
    return start, end


class StreamServer:
    """Owns the aiohttp runner lifecycle for the local streaming endpoint."""

    def __init__(self, host: str, port: int, streamer: TelegramMediaStreamer) -> None:
        if host not in ("127.0.0.1", "localhost"):
            # Defense in depth: config.py already enforces this, but this
            # module must never trust a caller to have done so.
            raise ValueError("StreamServer must bind to 127.0.0.1/localhost only")
        self._host = host
        self._port = port
        self._streamer = streamer
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None
        self._bound_port: Optional[int] = None

    @property
    def url(self) -> str:
        if self._bound_port is None:
            raise RuntimeError("Server has not been started")
        return f"http://{self._host}:{self._bound_port}{STREAM_PATH}"

    async def start(self) -> str:
        app = web.Application()
        app.router.add_route("GET", STREAM_PATH, self._handle)
        app.router.add_route("HEAD", STREAM_PATH, self._handle)

        # aiohttp prints a full traceback for every aborted request; the
        # handler already reports real failures itself, so keep aiohttp quiet
        # unless --debug asked for everything.
        if not logging.getLogger("tg_mpv").isEnabledFor(logging.DEBUG):
            logging.getLogger("aiohttp.server").setLevel(logging.CRITICAL)

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, host=self._host, port=self._port)
        await self._site.start()

        # Discover the actual bound port when port=0 was requested.
        server = self._site._server  # type: ignore[attr-defined]
        sockets = server.sockets if server else None
        if sockets:
            self._bound_port = sockets[0].getsockname()[1]
        else:
            self._bound_port = self._port

        logger.debug("Streaming server listening on %s", self.url)
        return self.url

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None
            logger.debug("Streaming server stopped")

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        size = self._streamer.size
        mime = self._streamer.mime
        range_header = request.headers.get("Range")

        if range_header:
            try:
                start, end = parse_range_header(range_header, size)
            except RangeNotSatisfiable:
                return web.Response(
                    status=416,
                    headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
                )
            except ValueError:
                return web.Response(status=400, text="Malformed Range header")
            status = 206
        else:
            start, end = 0, size
            status = 200

        headers = {
            "Accept-Ranges": "bytes",
            "Content-Type": mime,
            "Content-Length": str(end - start),
        }
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"

        response = web.StreamResponse(status=status, headers=headers)
        await response.prepare(request)

        if request.method == "HEAD":
            return response

        chunks = self._streamer.iter_range(start, end)
        try:
            async for chunk in chunks:
                try:
                    await response.write(chunk)
                except ConnectionError:
                    # mpv closed the connection: normal when it seeks (it aborts
                    # the in-flight request and opens a new one) or when it
                    # exits. Not an error: print nothing, re-raise nothing.
                    logger.debug("Client disconnected mid-stream (start=%s end=%s)", start, end)
                    return response
            await response.write_eof()
        except asyncio.CancelledError:
            # aiohttp cancels the handler when the player closes the socket.
            logger.debug("Request cancelled (start=%s end=%s)", start, end)
            raise
        except Exception as exc:
            # A real failure on the Telegram side (including network errors that
            # outlived the retries). Re-raise so the connection is dropped and
            # mpv does not wait for bytes that will never come, but report it
            # once, briefly.
            logger.warning("Streaming bytes %s-%s failed: %s: %s", start, end, type(exc).__name__, exc)
            logger.debug("Traceback for the failure above", exc_info=True)
            raise
        finally:
            aclose = getattr(chunks, "aclose", None)
            if aclose is not None:
                await aclose()

        return response
