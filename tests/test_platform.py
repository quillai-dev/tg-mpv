"""Cross-platform behaviour, exercised for every OS from any machine."""

from __future__ import annotations

import io
import json
import os
import threading
from pathlib import Path

import pytest

import tg_mpv.state as state
from tg_mpv import platform_utils as pu
from tg_mpv.player import MpvPlayer


# -- config directory ---------------------------------------------------------

def test_config_dir_per_platform(tmp_path):
    home = tmp_path / "home"
    assert pu.default_config_dir({}, windows=False, home=home) == home / ".config" / "tg-mpv"
    assert pu.default_config_dir({"XDG_CONFIG_HOME": str(tmp_path / "x")}, windows=False, home=home) == tmp_path / "x" / "tg-mpv"
    assert pu.default_config_dir({"APPDATA": str(tmp_path / "ad")}, windows=True, home=home) == tmp_path / "ad" / "tg-mpv"
    assert pu.default_config_dir({}, windows=True, home=home) == home / "AppData" / "Roaming" / "tg-mpv"
    # explicit override wins everywhere
    over = {"TG_MPV_CONFIG_DIR": str(tmp_path / "custom"), "APPDATA": "ignored"}
    assert pu.default_config_dir(over, windows=True, home=home) == tmp_path / "custom"
    assert pu.default_config_dir(over, windows=False, home=home) == tmp_path / "custom"


# -- file names ---------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("movie.srt", "movie.srt"),
    ("Mr.Robot S04E13: Final?.srt", "Mr.Robot S04E13_ Final_.srt"),
    ("../../etc/passwd", "passwd"),
    ("C:\\Users\\me\\sub.srt", "sub.srt"),
    ("CON.srt", "_CON.srt"),
    ("nul", "_nul"),
    ("   ...  ", "file"),
    ("", "file"),
    ("ترجمة الحلقة.srt", "ترجمة الحلقة.srt"),
])
def test_safe_filename(raw, expected):
    assert pu.safe_filename(raw) == expected


def test_safe_filename_length_limit():
    assert len(pu.safe_filename("a" * 500 + ".srt")) <= 150


# -- IPC endpoint -------------------------------------------------------------

def test_ipc_endpoint_windows_is_named_pipe():
    path, tmp = pu.make_ipc_endpoint(windows=True)
    assert path.startswith("\\\\.\\pipe\\tg-mpv-") and tmp is None


def test_ipc_endpoint_unix_is_short_socket(tmp_path, monkeypatch):
    path, tmp = pu.make_ipc_endpoint(windows=False)
    try:
        assert os.path.isdir(tmp) and path.startswith(tmp) and len(path) <= 100
    finally:
        os.rmdir(tmp)


def test_ipc_endpoint_falls_back_to_tmp_for_long_tempdir(tmp_path, monkeypatch):
    long_dir = tmp_path / ("d" * 120)
    long_dir.mkdir()
    monkeypatch.setenv("TMPDIR", str(long_dir))
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", None)
    path, tmp = pu.make_ipc_endpoint(windows=False)
    try:
        assert len(path) <= 100
    finally:
        os.rmdir(tmp)


# -- hints --------------------------------------------------------------------

def test_hints_per_platform():
    win = pu.mpv_install_hint("win32")
    assert "scoop install mpv" in win and "choco install mpvio" in win and "mpv.exe" in win
    assert "--install-mpv" in win
    assert "brew install mpv" in pu.mpv_install_hint("darwin")
    assert "apt" in pu.mpv_install_hint("linux")
    assert pu.kill_hint(42, "win32") == "taskkill /PID 42 /F"
    assert pu.kill_hint(42, "linux") == "kill 42"
    assert pu.kill_hint(None, "linux") == "pkill -f tg-mpv"
    assert "Task Manager" in pu.kill_hint(None, "win32")
    assert pu.find_process_hint("win32").startswith("tasklist")
    assert pu.find_process_hint("darwin") == "pgrep -af tg-mpv"
    assert pu.env_var_hint("A", "b", "win32").startswith('setx A "b"')
    assert pu.env_var_hint("A", "b", "linux") == "export A='b'"


# -- console ------------------------------------------------------------------

def test_configure_console_survives_legacy_encoding(monkeypatch):
    raw = io.BytesIO()
    fake = io.TextIOWrapper(raw, encoding="cp1252", errors="strict")
    monkeypatch.setattr("sys.stdout", fake)
    monkeypatch.setattr(pu, "IS_WINDOWS", False)  # keep encoding, only soften errors
    pu.configure_console()
    print("Mr.Robot الحلقة", file=fake)  # would raise UnicodeEncodeError before
    fake.flush()
    assert b"Mr.Robot" in raw.getvalue()


# -- Windows lock backend (simulated) ----------------------------------------

class FakeMsvcrt:
    LK_NBLCK, LK_UNLCK = 2, 0
    locked: set = set()

    @classmethod
    def locking(cls, fd, mode, nbytes):
        key = os.fstat(fd).st_ino
        if mode == cls.LK_NBLCK:
            if key in cls.locked:
                raise PermissionError("locked")
            cls.locked.add(key)
        else:
            cls.locked.discard(key)


def test_instance_lock_with_msvcrt_backend(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "fcntl", None)
    monkeypatch.setattr(state, "msvcrt", FakeMsvcrt)
    FakeMsvcrt.locked = set()
    a = state.InstanceLock(tmp_path / "l.lock")
    a.acquire()
    try:
        with pytest.raises(state.InstanceLockError) as exc:
            state.InstanceLock(tmp_path / "l.lock").acquire()
        assert exc.value.pid == os.getpid()
    finally:
        a.release()
    b = state.InstanceLock(tmp_path / "l.lock")
    b.acquire()
    b.release()


def test_instance_lock_error_message_uses_platform_hint(monkeypatch):
    monkeypatch.setattr(state, "kill_hint", lambda pid: f"taskkill /PID {pid} /F")
    assert "taskkill /PID 7 /F" in str(state.InstanceLockError(7))


# -- Windows named-pipe position tracking (simulated duplex stream) -----------

class FakeMpvPipe:
    """Answers get_property requests like mpv and emits an end-file event."""

    def __init__(self, stop=None, max_cycles=1):
        self._out = io.BytesIO()
        self.written = b""
        self._stop, self._max_cycles, self._cycles = stop, max_cycles, 0

    def write(self, data):
        self._cycles += 1
        if self._stop is not None and self._cycles > self._max_cycles:
            self._stop.set()  # end the poll loop after the allowed cycles
            return
        self.written += data
        lines = [json.loads(x) for x in data.decode().splitlines() if x]
        replies = [{"event": "end-file", "reason": "eof"}]
        for req in lines:
            val = {"time-pos": 61.5, "duration": 3000.0}[req["command"][1]]
            replies.append({"data": val, "request_id": req["request_id"], "error": "success"})
        pos = self._out.tell()
        self._out.seek(0, io.SEEK_END)
        self._out.write(("\n".join(json.dumps(r) for r in replies) + "\n").encode())
        self._out.seek(pos)

    def flush(self):
        pass

    def readline(self):
        return self._out.readline()


def test_poll_stream_reads_position_duration_and_eof():
    player = MpvPlayer("mpv", 10)
    stop = threading.Event()
    player._poll_stream(FakeMpvPipe(stop), stop, interval=0)
    # eof at 61s of 3000s is a cut stream, not a finished video
    assert player.position == 61.5 and player.duration == 3000.0
    assert player.ended_early and not player.finished


def test_pipe_worker_retries_until_pipe_exists_then_polls(monkeypatch):
    monkeypatch.setattr("tg_mpv.player.time.sleep", lambda s: None)
    player = MpvPlayer("mpv", 10)
    stop = threading.Event()
    attempts = []

    class Pipe(FakeMpvPipe):
        def close(self):
            attempts.append("closed")

    def opener(path, mode, buffering):
        attempts.append("open")
        if attempts.count("open") < 3:
            raise FileNotFoundError(path)
        assert (mode, buffering) == ("r+b", 0)
        return Pipe(stop)

    player._pipe_worker(r"\\.\pipe\x", stop, opener=opener)
    assert attempts.count("open") == 3 and attempts[-1] == "closed"
    assert player.position == 61.5


def test_pipe_worker_gives_up_quietly_when_pipe_never_appears(monkeypatch):
    monkeypatch.setattr("tg_mpv.player.time.sleep", lambda s: None)
    player = MpvPlayer("mpv", 10)

    def opener(*a, **k):
        raise FileNotFoundError

    player._pipe_worker("x", threading.Event(), opener=opener)  # must not raise
    assert player.position == 0.0


def test_apply_ipc_message_ignores_garbage():
    p = MpvPlayer("mpv", 10)
    assert p._apply_ipc_message(b"not json") is None
    assert p._apply_ipc_message(b"[1,2]") is None
    assert p._apply_ipc_message(b'{"error":"property unavailable","request_id":1}') == 1
    assert p.position == 0.0
