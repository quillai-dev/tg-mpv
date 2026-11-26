"""Translate HTTP byte ranges into Telegram partial media downloads.

Uses Telethon's ``iter_download`` to fetch only the requested byte range
from Telegram, aligned to ``chunk_size`` boundaries (max ~512 KiB per
Telegram request). Chunks are forwarded to the HTTP layer as they arrive --
nothing is buffered in full, keeping memory usage bounded regardless of file
size.

A small bounded in-memory cache keeps the most recently fetched aligned
chunks around, since players commonly re-request the same header bytes
(e.g. to parse an MP4 ``moov`` atom) or re-issue overlapping range requests
while probing/seeking.
"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from typing import AsyncIterator

from telethon import TelegramClient
from telethon.errors import RPCError

from .media import MediaInfo

logger = logging.getLogger("tg_mpv.stream")

# Transient network failures are retried this many times (with backoff)
# before the error is propagated to the HTTP layer.
MAX_FETCH_RETRIES = 4
RETRY_BASE_DELAY_SECS = 1.0

# Telegram's minimum download chunk alignment.
MIN_CHUNK_ALIGN = 4096

# How many aligned chunks to keep in the in-memory cache. Bounded on
# purpose: at the default 512 KiB chunk size this is at most ~4 MiB.
MAX_CACHED_CHUNKS = 8


class ChunkCache:
    """A tiny bounded LRU cache of (document_id, aligned_offset) -> bytes."""

    def __init__(self, max_entries: int = MAX_CACHED_CHUNKS) -> None:
        self._max_entries = max_entries
        self._data: "OrderedDict[tuple[int, int], bytes]" = OrderedDict()

    def get(self, doc_id: int, offset: int) -> bytes | None:
        key = (doc_id, offset)
        value = self._data.get(key)
        if value is not None:
            self._data.move_to_end(key)
        return value

    def put(self, doc_id: int, offset: int, chunk: bytes) -> None:
        key = (doc_id, offset)
        self._data[key] = chunk
        self._data.move_to_end(key)
        while len(self._data) > self._max_entries:
            self._data.popitem(last=False)


def _align_down(offset: int, chunk_size: int) -> int:
    return offset - (offset % chunk_size)


class TelegramMediaStreamer:
    """Streams arbitrary byte ranges of a Telegram document."""

    def __init__(self, client: TelegramClient, media: MediaInfo, chunk_size: int) -> None:
        self._client = client
        self._media = media
        self._chunk_size = chunk_size
        self._cache = ChunkCache()

    @property
    def size(self) -> int:
        return self._media.size

    @property
    def mime(self) -> str:
        return self._media.mime

    async def iter_range(self, start: int, end: int) -> AsyncIterator[bytes]:
        """Yield bytes covering the half-open range [start, end).

        `end` must satisfy `0 <= start < end <= self.size`.
        """
        chunk_size = self._chunk_size
        doc = self._media.document
        doc_id = getattr(doc, "id", 0)

        aligned_start = _align_down(start, chunk_size)
        skip = start - aligned_start
        remaining = end - start
        total_span = skip + remaining
        num_chunks = (total_span + chunk_size - 1) // chunk_size

        offset = aligned_start
        yielded = 0

        # Fast path: every needed chunk is already cached.
        cached_chunks: list[bytes] = []
        all_cached = True
        probe_offset = aligned_start
        for _ in range(num_chunks):
            cached = self._cache.get(doc_id, probe_offset)
            if cached is None:
                all_cached = False
                break
            cached_chunks.append(cached)
            probe_offset += chunk_size

        if all_cached:
            for chunk in cached_chunks:
                out = chunk
                if skip:
                    if skip >= len(out):
                        skip -= len(out)
                        continue
                    out = out[skip:]
                    skip = 0
                if yielded + len(out) > remaining:
                    out = out[: remaining - yielded]
                if not out:
                    continue
                yielded += len(out)
                yield out
                if yielded >= remaining:
                    return
            if yielded >= remaining:
                return
            # fall through to network fetch if we somehow came up short
            # (shouldn't normally happen).

        attempt = 0
        while True:
            done_chunks = (offset - aligned_start) // chunk_size
            if done_chunks >= num_chunks:
                return
            try:
                async for raw_chunk in self._client.iter_download(
                    doc,
                    offset=offset,
                    request_size=chunk_size,
                    chunk_size=chunk_size,
                    limit=num_chunks - done_chunks,
                    file_size=self._media.size,
                ):
                    chunk = bytes(raw_chunk)
                    self._cache.put(doc_id, offset, chunk)
                    offset += chunk_size
                    attempt = 0  # progress made: reset the retry budget

                    out = chunk
                    if skip:
                        if skip >= len(out):
                            skip -= len(out)
                            continue
                        out = out[skip:]
                        skip = 0

                    if yielded + len(out) > remaining:
                        out = out[: remaining - yielded]

                    if not out:
                        continue

                    yielded += len(out)
                    yield out

                    if yielded >= remaining:
                        return
                return
            except (ConnectionError, OSError, asyncio.TimeoutError, RPCError) as exc:
                attempt += 1
                if attempt > MAX_FETCH_RETRIES:
                    raise
                delay = RETRY_BASE_DELAY_SECS * (2 ** (attempt - 1))
                wait = getattr(exc, "seconds", None)  # FloodWaitError
                if isinstance(wait, int) and 0 < wait <= 30:
                    delay = wait
                logger.warning(
                    "Telegram download interrupted (%s); retry %d/%d in %.0fs",
                    type(exc).__name__, attempt, MAX_FETCH_RETRIES, delay,
                )
                await asyncio.sleep(delay)
