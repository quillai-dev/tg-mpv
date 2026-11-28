"""mpv process lifecycle management.

Launches mpv against the local HTTP streaming URL using
``asyncio.create_subprocess_exec`` (never a shell), with options that make
the network stream properly seekable and reasonably cached.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import signal
import threading
import time
from typing import Optional, Sequence

from .platform_utils import IS_WINDOWS, make_ipc_endpoint, mpv_install_hint

# mpv reports "eof" both at the real end of the file and when the stream
# stops early (a dropped connection). The video only counts as finished when
# the position is this close to the end.
EOF_TOLERANCE_SECS = 90.0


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
            + mpv_install_hint()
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
        self._eof: bool = False  # mpv said "end of file"

    @property
    def finished(self) -> bool:
        """Played to the end. An "eof" far from the end of a video whose
        length is known is a dropped stream, not a finished video."""
        if not self._eof:
            return False
        return self.duration <= 0 or self.position >= self.duration - EOF_TOLERANCE_SECS

    @property
    def ended_early(self) -> bool:
        """mpv hit end-of-file well before the end (the stream was cut)."""
        return self._eof and not self.finished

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
        self.position, self.duration, self._eof = 0.0, 0.0, False

        # unix socket (Linux/macOS) or named pipe (Windows)
        ipc_path, ipc_dir = make_ipc_endpoint()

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
        stop = threading.Event()
        tracker: Optional["asyncio.Future"] = None
        if IS_WINDOWS:
            # asyncio's Windows loop cannot talk to named pipes: use a thread.
            threading.Thread(
                target=self._pipe_worker, args=(ipc_path, stop), daemon=True
            ).start()
        else:
            tracker = asyncio.ensure_future(self._track(ipc_path))
        try:
            return await self._process.wait()
        except asyncio.CancelledError:
            await self.terminate()
            raise
        finally:
            stop.set()
            if tracker is not None:
                tracker.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await tracker
            await self.terminate()
            if ipc_dir:
                shutil.rmtree(ipc_dir, ignore_errors=True)

    # ------------------------------------------------------------------
    # Position tracking over mpv's JSON IPC
    # ------------------------------------------------------------------

    def _apply_ipc_message(self, line: bytes) -> Optional[int]:
        """Update position/duration/finished from one IPC line.
        Returns the message's request_id (None for events/garbage)."""
        try:
            data = json.loads(line)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        if data.get("event") == "end-file":
            if data.get("reason") == "eof":
                self._eof = True
            return None
        if data.get("event") == "property-change":
            value = data.get("data")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if data.get("name") == "time-pos":
                    self.position = float(value)
                elif data.get("name") == "duration":
                    self.duration = float(value)
            return None
        req_id = data.get("request_id")
        if data.get("error") == "success" and isinstance(data.get("data"), (int, float)):
            if req_id == 1:
                self.position = float(data["data"])
            elif req_id == 2:
                self.duration = float(data["data"])
        return req_id if isinstance(req_id, int) else None

    @staticmethod
    def _observe_requests() -> bytes:
        """Ask mpv to push every change of position/duration (no polling, so
        the saved position is never older than a moment)."""
        return b"".join(
            (json.dumps({"command": ["observe_property", rid, prop]}) + "\n").encode()
            for rid, prop in ((1, "time-pos"), (2, "duration"))
        )

    @staticmethod
    def _poll_requests() -> bytes:
        return b"".join(
            (json.dumps({"command": ["get_property", prop], "request_id": rid}) + "\n").encode()
            for rid, prop in ((1, "time-pos"), (2, "duration"))
        )

    def _poll_stream(self, stream, stop: "threading.Event", interval: float = 1.0) -> None:
        """Blocking request/response loop over a duplex binary stream.

        Used for Windows named pipes, where one synchronous handle must not
        be read and written from different threads at once: each cycle sends
        both requests, then reads until both replies arrived (events such as
        end-file may arrive in between and are handled too)."""
        while not stop.is_set():
            stream.write(self._poll_requests())
            flush = getattr(stream, "flush", None)
            if flush:
                flush()
            pending = {1, 2}
            while pending and not stop.is_set():
                line = stream.readline()
                if not line:
                    return  # mpv closed the pipe: it exited
                req_id = self._apply_ipc_message(line)
                pending.discard(req_id)
            stop.wait(interval)

    def _pipe_worker(self, path: str, stop: "threading.Event", opener=open) -> None:
        """Thread body: connect to the named pipe (retrying while mpv starts)
        and poll until mpv exits. Failures only disable resume tracking."""
        stream = None
        for _ in range(50):  # ~10s for mpv to create the pipe
            if stop.is_set():
                return
            try:
                stream = opener(path, "r+b", buffering=0)
                break
            except OSError:
                time.sleep(0.2)
        if stream is None:
            return
        try:
            self._poll_stream(stream, stop)
        except (OSError, ValueError):
            pass
        finally:
            with contextlib.suppress(Exception):
                stream.close()

    async def _track(self, ipc_path: str) -> None:
        """Poll mpv over its unix socket for position/duration/EOF."""
        reader = writer = None
        for _ in range(50):  # wait up to ~10s for the socket to appear
            try:
                reader, writer = await asyncio.open_unix_connection(ipc_path)
                break
            except (OSError, AttributeError, NotImplementedError):
                await asyncio.sleep(0.2)
        if reader is None or writer is None:
            return

        try:
            writer.write(self._observe_requests())
            await writer.drain()
            while True:
                line = await reader.readline()
                if not line:
                    break
                self._apply_ipc_message(line)
        except (OSError, asyncio.CancelledError):
            pass
        finally:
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
