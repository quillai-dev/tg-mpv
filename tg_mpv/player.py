"""mpv process lifecycle management.

Launches mpv against the local HTTP streaming URL using
``asyncio.create_subprocess_exec`` (never a shell), with options that make
the network stream properly seekable and reasonably cached.
"""

from __future__ import annotations

import asyncio
import shutil
from typing import Optional


class MpvNotFoundError(Exception):
    pass


class MpvError(Exception):
    pass


def resolve_mpv_binary(mpv_bin: str) -> str:
    """Resolve the mpv executable path, raising a friendly error if missing."""
    resolved = shutil.which(mpv_bin)
    if resolved is None:
        raise MpvNotFoundError(
            f"mpv was not found (looked for {mpv_bin!r} on PATH).\n"
            "Install mpv or set MPV=/path/to/mpv"
        )
    return resolved


class MpvPlayer:
    """Wraps an mpv subprocess playing a single URL."""

    def __init__(self, mpv_bin: str, cache_secs: int) -> None:
        self._mpv_bin = mpv_bin
        self._cache_secs = cache_secs
        self._process: Optional[asyncio.subprocess.Process] = None

    async def play(
        self, url: str, title: Optional[str] = None, start: Optional[str] = None
    ) -> int:
        """Launch mpv against `url` and wait for it to exit.

        Returns the process exit code. Raises MpvNotFoundError if the mpv
        binary cannot be located.
        """
        binary = resolve_mpv_binary(self._mpv_bin)

        args = [
            binary,
            "--cache=yes",
            f"--cache-secs={self._cache_secs}",
            "--force-seekable=yes",
            "--demuxer-seekable-cache=yes",
            "--keep-open=yes",
        ]
        if title:
            args.append(f"--force-media-title={title}")
        if start:
            args.append(f"--start={start}")
        args.append(url)

        self._process = await asyncio.create_subprocess_exec(*args)
        try:
            return await self._process.wait()
        except asyncio.CancelledError:
            await self.terminate()
            raise

    async def terminate(self) -> None:
        """Terminate mpv if it is still running (used on Ctrl+C/SIGTERM)."""
        proc = self._process
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        except ProcessLookupError:
            pass
