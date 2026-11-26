"""Tests for: next-episode detection, filtering, subtitles, history/resume,
single-instance lock, media pool load-more, and download retry."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from tg_mpv import stream as stream_mod
from tg_mpv.bot import BotButton, BotResult, BotAdapter, ResultOption
from tg_mpv.cli import MediaPool, PlayOptions, _media_menu, pick_subtitles
from tg_mpv.media import (
    MediaInfo,
    SubtitleInfo,
    episode_tag,
    find_next_episode,
    matches_filter,
    resolution_bucket,
)
from tg_mpv.state import HistoryStore, InstanceLock, InstanceLockError


def _media(name, msg_id=1, w=1920, h=1080, size=100, caption=""):
    return MediaInfo(
        message_id=msg_id, chat_id=1, document=SimpleNamespace(id=msg_id * 10), mime="video/mp4",
        name=name, size=size, duration=3000, width=w, height=h, caption=caption,
    )


# -- episodes / filter ------------------------------------------------------

def test_episode_tag_formats():
    assert episode_tag("Mr.Robot S04E13 (final)") == (4, 13)
    assert episode_tag("show 3x07") == (3, 7)
    assert episode_tag("A movie") is None


def test_find_next_episode_same_season_and_next_season():
    e12 = _media("Mr.Robot S04E12", 1)
    e13 = _media("Mr.Robot S04E13", 2)
    other = _media("Other Show S04E13", 3)
    assert find_next_episode(e12, [e13, other, e12]) is e13
    s5 = _media("Mr.Robot S05E01", 4)
    assert find_next_episode(e13, [s5, e12]) is s5
    assert find_next_episode(e13, [e12]) is None


def test_next_episode_prefers_same_resolution():
    cur = _media("Show S01E01", 1, 1920, 1080)
    lo = _media("Show S01E02", 2, 1280, 720)
    hi = _media("Show S01E02", 3, 1920, 1080)
    assert find_next_episode(cur, [lo, hi]) is hi


def test_resolution_and_filter():
    m1080 = _media("Show S01E01", w=1920, h=800)
    m720 = _media("Show S01E02", w=1280, h=720)
    assert resolution_bucket(m1080) == 1080
    assert resolution_bucket(m720) == 720
    assert matches_filter(m1080, "1080p")
    assert not matches_filter(m720, "1080p")
    assert matches_filter(m720, "s01 e02")  # every term is a substring
    assert matches_filter(m720, "S01E02")
    assert matches_filter(m720, "")


# -- subtitles --------------------------------------------------------------

def test_pick_subtitles_by_episode():
    sub1 = SubtitleInfo(1, object(), "Show.S01E01.srt", 10)
    sub2 = SubtitleInfo(2, object(), "Show.S01E02.srt", 10)
    generic = SubtitleInfo(3, object(), "arabic.srt", 10)
    media = _media("Show S01E02")
    assert pick_subtitles(media, [sub1, sub2, generic]) == [sub2]
    assert pick_subtitles(media, [sub1, generic]) == [generic]
    assert pick_subtitles(_media("A Movie"), [sub1, generic]) == [sub1, generic]


# -- history / resume -------------------------------------------------------

def test_history_resume_and_finished(tmp_path):
    store = HistoryStore(tmp_path / "h.json")
    store.record("k", "Movie", "movie", "@bot", position=2166, duration=6000, finished=False)
    entry = HistoryStore(tmp_path / "h.json").get("k")  # persisted
    assert entry.resumable and entry.position == 2166

    store.record("k", "Movie", "movie", "@bot", position=5990, duration=6000, finished=False)
    entry = store.get("k")
    assert entry.finished and not entry.resumable and entry.position == 0

    store.record("short", "Clip", "clip", "@bot", position=5, duration=6000, finished=False)
    assert not store.get("short").resumable


def test_history_ignores_corrupt_file(tmp_path):
    path = tmp_path / "h.json"
    path.write_text("{not json")
    assert HistoryStore(path).recent() == []


# -- single instance lock ---------------------------------------------------

def test_instance_lock_blocks_second_holder(tmp_path):
    a = InstanceLock(tmp_path / "l.lock")
    a.acquire()
    try:
        with pytest.raises(InstanceLockError) as exc:
            InstanceLock(tmp_path / "l.lock").acquire()
        assert "already running" in str(exc.value)
    finally:
        a.release()
    b = InstanceLock(tmp_path / "l.lock")
    b.acquire()  # free again after release
    b.release()


# -- media pool + menu ------------------------------------------------------

class PagedAdapter(BotAdapter):
    def __init__(self, pages):
        super().__init__(client=None, bot_username="@fake")
        self.pages = list(pages)
        self.calls = 0

    async def load_more(self, option):
        self.calls += 1
        return self.pages.pop(0)


def _more_result(media, with_more):
    msg = SimpleNamespace(chat_id=1, id=900 + len(media))
    buttons = [BotButton(text="⬇️ تحميل المزيد", row=0, col=0)] if with_more else []
    return BotResult(
        messages=[], text="عرض 2 من 4 نتيجة", buttons=buttons, media=media,
        _button_message=msg if buttons else None,
    )


async def test_media_menu_load_more_then_filter_then_pick(monkeypatch):
    first = _more_result([_media("Show S01E01", 1, 1280, 720), _media("Show S01E02", 2)], True)
    second = _more_result([_media("Show S01E03", 3), _media("Show S01E04", 4, 1280, 720)], False)
    adapter = PagedAdapter([second])
    pool = MediaPool(adapter)
    pool.absorb(first)
    assert pool.load_more is not None

    answers = iter(["n", "f 720p", "2"])  # load more, filter 720p, pick 2nd shown
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    chosen = await _media_menu(pool, PlayOptions())
    assert chosen.name == "Show S01E04"
    assert adapter.calls == 1
    assert pool.load_more is None


async def test_media_menu_autopicks_history_target(monkeypatch):
    first = _more_result([_media("A", 1)], True)
    second = _more_result([_media("B", 2)], False)
    pool = MediaPool(PagedAdapter([second]))
    pool.absorb(first)
    monkeypatch.setattr("builtins.input", lambda prompt="": pytest.fail("should not prompt"))
    chosen = await _media_menu(pool, PlayOptions(target_key="20"))  # doc id of msg 2
    assert chosen.name == "B"


async def test_pool_stops_offering_load_more_when_nothing_new():
    first = _more_result([_media("A", 1)], True)
    again = _more_result([_media("A", 1)], True)
    pool = MediaPool(PagedAdapter([again]))
    pool.absorb(first)
    assert await pool.load_next_page() == 0
    assert pool.load_more is None


# -- download retry ---------------------------------------------------------

class FlakyClient:
    def __init__(self, fail_times):
        self.fail_times = fail_times
        self.calls = 0

    async def iter_download(self, doc, offset, request_size, chunk_size, limit, file_size):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise ConnectionError("boom")
        for i in range(limit):
            yield bytes([(offset // chunk_size + i) % 256]) * chunk_size


async def test_streamer_retries_transient_errors(monkeypatch):
    monkeypatch.setattr(stream_mod, "RETRY_BASE_DELAY_SECS", 0)
    media = _media("x", 1, size=4096 * 3)
    media = MediaInfo(**{**media.__dict__, "size": 4096 * 3})
    client = FlakyClient(fail_times=2)
    streamer = stream_mod.TelegramMediaStreamer(client, media, 4096)
    data = b"".join([c async for c in streamer.iter_range(0, 4096 * 3)])
    assert len(data) == 4096 * 3
    assert client.calls == 3


async def test_streamer_gives_up_after_max_retries(monkeypatch):
    monkeypatch.setattr(stream_mod, "RETRY_BASE_DELAY_SECS", 0)
    media = MediaInfo(**{**_media("x", 1).__dict__, "size": 4096})
    streamer = stream_mod.TelegramMediaStreamer(FlakyClient(fail_times=99), media, 4096)
    with pytest.raises(ConnectionError):
        _ = [c async for c in streamer.iter_range(0, 4096)]


# -- full playback flow (resume + next episode) -----------------------------

async def test_run_playback_resume_then_next_episode(monkeypatch, tmp_path):
    from contextlib import asynccontextmanager
    import tg_mpv.cli as cli
    from tg_mpv.config import Config

    config = Config(api_id=1, api_hash="x", config_dir=tmp_path, session_file=tmp_path / "s.session")
    e1 = _media("Show S01E01", 1)
    e2 = _media("Show S01E02", 2)

    # Previously stopped at 36:06 in E01.
    HistoryStore(tmp_path / "history.json").record(
        "10", e1.name, "show", "@bot", position=2166, duration=3000, finished=False
    )

    @asynccontextmanager
    async def fake_client(cfg):
        yield SimpleNamespace()

    class FakeAdapter:
        async def search(self, q):
            return BotResult(messages=[], media=[e1, e2])

        def classify_buttons(self, result):
            return [], None

    played = []

    class FakePlayer:
        def __init__(self, *a):
            self.position, self.duration, self.finished = 0.0, 0.0, False

        async def play(self, url, title=None, start=None, sub_files=()):
            played.append((title, start))
            self.position, self.duration, self.finished = 3000.0, 3000.0, True
            return 0

    class FakeServer:
        def __init__(self, *a):
            pass

        async def start(self):
            return "http://127.0.0.1:1/stream"

        async def stop(self):
            pass

    monkeypatch.setattr(cli, "connected_client", fake_client)
    monkeypatch.setattr(cli, "get_bot_adapter", lambda c, b: FakeAdapter())
    monkeypatch.setattr(cli, "MpvPlayer", FakePlayer)
    monkeypatch.setattr(cli, "StreamServer", FakeServer)
    # menu: pick video 1 ; start prompt: [1] resume ; next-episode prompt: Enter (default yes, finished)
    # then start prompt for E02 (no history): [1] beginning
    answers = iter(["1", "1", "", "1"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))

    code = await cli._run_playback(config, "show", False, "@bot", None, PlayOptions())
    assert code == 0
    assert played == [("Show S01E01", "00:36:06"), ("Show S01E02", None)]
    # Finished episodes are no longer resumable.
    assert not HistoryStore(tmp_path / "history.json").get("10").resumable
