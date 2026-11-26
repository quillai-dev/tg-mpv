"""mpv process lifecycle management.

Launches mpv against the local HTTP streaming URL using
``asyncio.create_subprocess_exec`` (never a shell), with options that make
the network stream properly seekable and reasonably cached.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import tempfile
from typing import Optional, Sequence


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
    """Wraps an mpv subprocess playing a single URL.

    While mpv runs, a tiny JSON-IPC client polls the playback position so
    the caller can save it (resume feature) after mpv exits. If IPC is not
    available (e.g. non-POSIX platform) playback still works normally.
    """

    def __init__(self, mpv_bin: str, cache_secs: int) -> None:
        self._mpv_bin = mpv_bin
        self._cache_secs = cache_secs
        self._process: Optional[asyncio.subprocess.Process] = None
        # Filled in during/after play():
        self.position: float = 0.0
        self.duration: float = 0.0
        self.finished: bool = False

    async def play(
        self,
        url: str,
        title: Optional[str] = None,
        start: Optional[str] = None,
        sub_files: Sequence[str] = (),
    ) -> int:
        """Launch mpv against `url` and wait for it to exit.

        Returns the process exit code. Raises MpvNotFoundError if the mpv
        binary cannot be located.
        """
        binary = resolve_mpv_binary(self._mpv_bin)
        self.position, self.duration, self.finished = 0.0, 0.0, False

        ipc_dir = tempfile.mkdtemp(prefix="tg-mpv-")
        ipc_path = os.path.join(ipc_dir, "mpv.sock")

        args = [
            binary,
            "--cache=yes",
            f"--cache-secs={self._cache_secs}",
            "--force-seekable=yes",
            "--demuxer-seekable-cache=yes",
            # Exit at end of file so the caller can offer the next episode.
            "--keep-open=no",
            f"--input-ipc-server={ipc_path}",
        ]
        if title:
            args.append(f"--force-media-title={title}")
        if start:
            args.append(f"--start={start}")
        for sub in sub_files:
            args.append(f"--sub-file={sub}")
        args.append(url)

        self._process = await asyncio.create_subprocess_exec(*args)
        tracker = asyncio.ensure_future(self._track(ipc_path))
        try:
            return await self._process.wait()
        except asyncio.CancelledError:
            await self.terminate()
            raise
        finally:
            tracker.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await tracker
            await self.terminate()
            shutil.rmtree(ipc_dir, ignore_errors=True)

    async def _track(self, ipc_path: str) -> None:
        """Poll mpv over its IPC socket for position/duration/EOF."""
        reader = writer = None
        for _ in range(50):  # wait up to ~10s for the socket to appear
            try:
                reader, writer = await asyncio.open_unix_connection(ipc_path)
                break
            except (OSError, AttributeError, NotImplementedError):
                await asyncio.sleep(0.2)
        if reader is None or writer is None:
            return

        async def _poll() -> None:
            while True:
                for req_id, prop in ((1, "time-pos"), (2, "duration")):
                    msg = {"command": ["get_property", prop], "request_id": req_id}
                    writer.write((json.dumps(msg) + "\n").encode())
                await writer.drain()
                await asyncio.sleep(2)

        poller = asyncio.ensure_future(_poll())
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    data = json.loads(line)
                except ValueError:
                    continue
                if data.get("event") == "end-file":
                    if data.get("reason") == "eof":
                        self.finished = True
                    continue
                if data.get("error") == "success" and isinstance(data.get("data"), (int, float)):
                    if data.get("request_id") == 1:
                        self.position = float(data["data"])
                    elif data.get("request_id") == 2:
                        self.duration = float(data["data"])
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            poller.cancel()
            with contextlib.suppress(Exception):
                writer.close()

    async def terminate(self) -> None:
        """Terminate mpv if it is still running (used on Ctrl+C/SIGTERM)."""
        proc = self._process
        if proc is None or proc.returncode is not None:
            return
        try:
            # A process stopped with Ctrl+Z ignores SIGTERM until resumed.
            try:
                proc.send_signal(signal.SIGCONT)
            except (AttributeError, ProcessLookupError):
                pass
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        except ProcessLookupError:
            pass
