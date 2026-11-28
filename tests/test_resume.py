"""Resume bugs: false 'finished' on a cut stream, push-based position, save failures."""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

from tg_mpv.player import EOF_TOLERANCE_SECS, MpvPlayer
from tg_mpv import state
from tg_mpv.state import HistoryStore


def feed(player, *messages):
    for m in messages:
        player._apply_ipc_message(json.dumps(m).encode())


def prop(name, value, rid=1):
    return {"event": "property-change", "id": rid, "name": name, "data": value}


EOF_EVENT = {"event": "end-file", "reason": "eof"}


def test_real_end_of_file_is_finished():
    p = MpvPlayer("mpv", 10)
    feed(p, prop("duration", 3000.0, 2), prop("time-pos", 2995.0), EOF_EVENT)
    assert p.finished and not p.ended_early


def test_eof_in_the_middle_is_a_cut_stream_not_finished():
    p = MpvPlayer("mpv", 10)
    feed(p, prop("duration", 3000.0, 2), prop("time-pos", 1200.0), EOF_EVENT)
    assert not p.finished and p.ended_early and p.position == 1200.0


def test_eof_boundary_uses_tolerance():
    p = MpvPlayer("mpv", 10)
    feed(p, prop("duration", 3000.0, 2), prop("time-pos", 3000.0 - EOF_TOLERANCE_SECS - 1), EOF_EVENT)
    assert not p.finished
    p2 = MpvPlayer("mpv", 10)
    feed(p2, prop("duration", 3000.0, 2), prop("time-pos", 3000.0 - EOF_TOLERANCE_SECS), EOF_EVENT)
    assert p2.finished


def test_unknown_duration_trusts_eof():
    p = MpvPlayer("mpv", 10)
    feed(p, EOF_EVENT)
    assert p.finished


def test_user_quit_is_neither_finished_nor_early():
    p = MpvPlayer("mpv", 10)
    feed(p, prop("time-pos", 500.0), {"event": "end-file", "reason": "quit"})
    assert not p.finished and not p.ended_early


def test_property_changes_ignore_junk():
    p = MpvPlayer("mpv", 10)
    feed(p, prop("time-pos", None), prop("time-pos", True), prop("time-pos", "x"), prop("pause", 1.0))
    assert p.position == 0.0
    feed(p, prop("time-pos", 12.5))
    assert p.position == 12.5


def test_observe_requests_cover_position_and_duration():
    lines = [json.loads(x) for x in MpvPlayer._observe_requests().decode().splitlines()]
    assert [l["command"] for l in lines] == [["observe_property", 1, "time-pos"], ["observe_property", 2, "duration"]]


@pytest.mark.skipif(sys.platform == "win32", reason="unix socket")
async def test_track_pushes_position_without_polling(tmp_path):
    """A fake mpv unix socket: it must receive observe_property and its pushed
    property-change events must update the player immediately."""
    path = str(tmp_path / "m.sock")
    received = []

    async def handle(reader, writer):
        for _ in range(2):
            received.append(json.loads(await reader.readline()))
        for msg in (prop("duration", 3000.0, 2), prop("time-pos", 42.0), EOF_EVENT):
            writer.write((json.dumps(msg) + "\n").encode())
        await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(handle, path)
    player = MpvPlayer("mpv", 10)
    try:
        await asyncio.wait_for(player._track(path), 5)
    finally:
        server.close()
    assert [r["command"][0] for r in received] == ["observe_property"] * 2
    assert player.position == 42.0 and player.duration == 3000.0
    assert player.ended_early  # eof at 42s of 3000s


def test_history_write_failure_warns_once(tmp_path, capsys, monkeypatch):
    state._warned_paths.clear()
    target = tmp_path / "history.json"
    store = HistoryStore(target)

    def boom(*a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr(os, "replace", boom)
    store.record("k", "n", "q", "@b", position=100.0, duration=3000.0, finished=False)
    store.record("k", "n", "q", "@b", position=200.0, duration=3000.0, finished=False)
    err = capsys.readouterr().err
    assert err.count("could not save") == 1 and "denied" in err


def test_history_is_compact_and_roundtrips(tmp_path):
    f = tmp_path / "history.json"
    s = HistoryStore(f)
    s.record("k", "Ñame ملف", "q", "@b", position=100.0, duration=3000.0, finished=False)
    text = f.read_text(encoding="utf-8")
    assert "\n" not in text and "ملف" in text
    assert HistoryStore(f).get("k").position == 100.0
