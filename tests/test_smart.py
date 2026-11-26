"""Tests for: query rewording, quality preference/auto-pick, --continue
helpers, skip-intro memory, catalog, bot learning, config prefs, doctor."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

import tg_mpv.cli as cli
from tg_mpv.bot import BotAdapter, BotButton, BotResult, NoResultsError
from tg_mpv.cli import (
    MediaPool,
    PlayOptions,
    _media_menu,
    best_index,
    episode_matches_after,
    query_variants,
)
from tg_mpv.config import Config, ConfigError, parse_quality, parse_size
from tg_mpv.doctor import Check, describe_bot_profile, format_check, run_doctor
from tg_mpv.media import MediaInfo
from tg_mpv.state import Catalog, HistoryStore, PrefsStore

GB = 1024**3


def _m(name, msg_id, w=1920, h=1080, size=GB):
    return MediaInfo(
        message_id=msg_id, chat_id=7, document=SimpleNamespace(id=msg_id * 10), mime="video/mp4",
        name=name, size=size, duration=3000, width=w, height=h,
    )


# -- 2. query rewording ------------------------------------------------------

def test_query_variants():
    v = query_variants("The Mr. Robot (2015) S04E13")
    assert "The Mr. Robot S04E13" in v or any("Robot" in x for x in v)
    assert all(x.lower() != "the mr. robot (2015) s04e13" for x in v)
    assert query_variants("mr robot") == []
    assert "WarGames" in query_variants("WarGames 1983")


class SearchAdapter(BotAdapter):
    def __init__(self, replies):
        super().__init__(client=None, bot_username="@b")
        self.replies = dict(replies)
        self.asked = []

    async def search(self, text):
        self.asked.append(text)
        r = self.replies.get(text)
        if r is None:
            raise NoResultsError("none")
        return r


async def test_search_retries_with_variant_and_remembers_alias(tmp_path):
    good = BotResult(messages=[], media=[_m("WarGames", 1)])
    adapter = SearchAdapter({"WarGames": good})
    prefs = PrefsStore(tmp_path / "p.json")
    media, pool = await cli._search_and_resolve(adapter, "WarGames 1983", "@b", False, PlayOptions(), prefs)
    assert media.name == "WarGames"
    assert adapter.asked[0] == "WarGames 1983" and "WarGames" in adapter.asked
    assert prefs.alias("wargames 1983") == "WarGames"

    # Next time the alias is tried first.
    adapter2 = SearchAdapter({"WarGames": good})
    await cli._search_and_resolve(adapter2, "WarGames 1983", "@b", False, PlayOptions(), prefs)
    assert adapter2.asked[0] == "WarGames"


async def test_search_gives_up_with_no_results(tmp_path):
    adapter = SearchAdapter({})
    with pytest.raises(NoResultsError):
        await cli._search_and_resolve(adapter, "zzz 2001", "@b", False, PlayOptions(), PrefsStore(tmp_path / "p.json"))


# -- 3. quality preference ---------------------------------------------------

def test_best_index_prefers_quality_and_size():
    shown = [_m("A S01E01", 1, 3840, 2160, 4 * GB), _m("A S01E01", 2, 1920, 1080, 3 * GB),
             _m("A S01E01", 3, 1920, 1080, 1 * GB), _m("A S01E01", 4, 1280, 720, GB // 2)]
    assert best_index(shown, PlayOptions()) is None
    assert best_index(shown, PlayOptions(quality=1080)) == 2  # 1080p, smaller of the two
    assert best_index(shown, PlayOptions(quality=1080, max_size=2 * GB)) == 2
    assert best_index(shown, PlayOptions(quality=720)) == 3
    assert best_index(shown, PlayOptions(max_size=GB // 2)) == 3  # only one fits


async def test_auto_picks_same_episode_but_not_different_ones(monkeypatch):
    adapter = SearchAdapter({})
    pool = MediaPool(adapter)
    pool.add_media(_m("Show S01E02", 1, 1280, 720, GB // 2))
    pool.add_media(_m("Show S01E02", 2, 1920, 1080, GB))
    monkeypatch.setattr("builtins.input", lambda p="": pytest.fail("must not prompt"))
    got = await _media_menu(pool, PlayOptions(quality=1080, auto=True))
    assert got.message_id == 2

    pool2 = MediaPool(adapter)
    pool2.add_media(_m("Show S01E01", 1))
    pool2.add_media(_m("Show S01E02", 2))
    monkeypatch.setattr("builtins.input", lambda p="": "2")
    assert (await _media_menu(pool2, PlayOptions(quality=1080, auto=True))).message_id == 2


async def test_enter_selects_best_match(monkeypatch):
    pool = MediaPool(SearchAdapter({}))
    pool.add_media(_m("Movie one", 1, 1280, 720))
    pool.add_media(_m("Movie two", 2, 1920, 1080))
    monkeypatch.setattr("builtins.input", lambda p="": "")
    assert (await _media_menu(pool, PlayOptions(quality=1080))).message_id == 2


def test_parse_size_and_quality():
    assert parse_size("2GB") == 2 * GB
    assert parse_size("1500MB") == 1500 * 1024**2
    assert parse_size(2) == 2 * GB
    assert parse_size("") == 0
    assert parse_quality("1080p") == 1080 and parse_quality(720) == 720 and parse_quality(None) is None
    with pytest.raises(ConfigError):
        parse_size("lots")
    with pytest.raises(ConfigError):
        parse_quality("hd")


def test_config_reads_preferences(monkeypatch, tmp_path):
    import tg_mpv.config as c

    d = tmp_path / "tg-mpv"
    d.mkdir()
    (d / "config.toml").write_text('[preferences]\nquality = "720p"\nmax_size = "1GB"\nauto = true\n')
    monkeypatch.setattr(c, "CONFIG_DIR", d)
    monkeypatch.setattr(c, "CONFIG_FILE", d / "config.toml")
    monkeypatch.setattr(c, "SESSION_FILE", d / "s.session")
    for k in ("TG_MPV_QUALITY", "TG_MPV_MAX_SIZE", "TG_MPV_AUTO"):
        monkeypatch.delenv(k, raising=False)
    cfg = c.load_config(require_credentials=False)
    assert (cfg.quality, cfg.max_size, cfg.auto) == (720, GB, True)
    monkeypatch.setenv("TG_MPV_QUALITY", "1080")
    assert c.load_config(require_credentials=False).quality == 1080


# -- 4. continue helpers -----------------------------------------------------

def test_episode_matches_after():
    pool = [_m("Show S01E03", 1, 1280, 720), _m("Show S01E03", 2), _m("Show S01E05", 3), _m("Other S01E03", 4)]
    got = episode_matches_after("Show S01E02", pool)
    assert {m.message_id for m in got} == {1, 2}
    assert episode_matches_after("Show S01E05", pool) == []
    assert episode_matches_after("A Movie", pool) == []


async def test_menu_continue_after_name_loads_more_pages():
    class A(BotAdapter):
        def __init__(self):
            super().__init__(client=None, bot_username="@b")

        async def load_more(self, option):
            return BotResult(messages=[], media=[_m("Show S01E03", 9)], buttons=[], _button_message=None)

    adapter = A()
    pool = MediaPool(adapter)
    pool.add_media(_m("Show S01E01", 1))
    pool.load_more = SimpleNamespace(button=BotButton(text="more", row=0, col=0), source_message=None)
    got = await _media_menu(pool, PlayOptions(after_name="Show S01E02"))
    assert got.message_id == 9


# -- 5. skip intro memory ----------------------------------------------------

def test_series_start_memory(tmp_path):
    prefs = PrefsStore(tmp_path / "p.json")
    assert prefs.series_start("show") is None
    prefs.set_series_start("show", 95)
    assert PrefsStore(tmp_path / "p.json").series_start("show") == 95


async def test_prompt_offers_skip_intro_and_reports_custom(monkeypatch):
    answers = iter(["2"])  # [1] beginning, [2] skip intro
    monkeypatch.setattr("builtins.input", lambda p="": next(answers))
    assert await cli._prompt_start_time(None, 95) == ("00:01:35", None)

    answers = iter(["3", "00:02:00"])  # [3] specific time
    monkeypatch.setattr("builtins.input", lambda p="": next(answers))
    assert await cli._prompt_start_time(None, 95) == ("00:02:00", 120)


# -- 6. catalog --------------------------------------------------------------

def test_catalog_roundtrip_and_next(tmp_path):
    cat = Catalog(tmp_path / "c.json")
    cat.add_many([_m("Show S01E01", 1), _m("Show S01E02", 2)])
    again = Catalog(tmp_path / "c.json")
    assert again.get("10")["message_id"] == 1
    nxt = again.find_next("Show S01E01")
    assert nxt["message_id"] == 2 and nxt["key"] == "20"
    assert again.find_next("Show S01E02") is None
    assert again.find_next("Movie") is None


async def test_fetch_catalog_media_handles_missing_and_errors():
    class C:
        async def get_messages(self, chat, ids):
            return None

    assert await cli._fetch_catalog_media(C(), {"chat_id": 1, "message_id": 2}) is None
    assert await cli._fetch_catalog_media(C(), None) is None

    class Boom:
        async def get_messages(self, chat, ids):
            raise RuntimeError("x")

    assert await cli._fetch_catalog_media(Boom(), {"chat_id": 1, "message_id": 2}) is None


async def test_find_next_uses_catalog_before_loading_pages():
    cur = _m("Show S01E01", 1)
    fetched = _m("Show S01E02", 2)

    class FakeCatalog:
        def find_next(self, name):
            return {"chat_id": 7, "message_id": 2}

    async def fake_fetch(client, entry):
        return fetched

    pool = MediaPool(SearchAdapter({}))
    pool.add_media(cur)
    orig = cli._fetch_catalog_media
    cli._fetch_catalog_media = fake_fetch
    try:
        assert await cli._find_next(pool, cur, object(), FakeCatalog()) is fetched
    finally:
        cli._fetch_catalog_media = orig
    assert fetched in pool.media


# -- 1. bot learning ---------------------------------------------------------

def test_adapter_patience_adapts_to_learned_delay():
    a = BotAdapter(client=None, bot_username="@b")
    assert a._patient_quiet_period() == 8.0
    a.profile = {"first_useful_delay": 1.0}
    assert a._patient_quiet_period() == 4.0
    a.profile = {"first_useful_delay": 5.0}
    assert a._patient_quiet_period() == 10.0
    a.profile = {"first_useful_delay": 60.0}
    assert a._patient_quiet_period() == 15.0


def test_learned_load_more_label_is_recognised():
    a = BotAdapter(client=None, bot_username="@b")
    odd = BotButton(text="⏭ التالي!!", row=0, col=0)
    assert a.is_load_more_button(odd, "") is False
    a.profile = {"load_more_texts": ["⏭ التالي!!"]}
    assert a.is_load_more_button(odd, "") is True


async def test_pool_reports_learned_load_more_label():
    seen = []

    class A(BotAdapter):
        def __init__(self):
            super().__init__(client=None, bot_username="@b")

        async def load_more(self, option):
            return BotResult(messages=[], media=[_m("x", 5)], buttons=[], _button_message=None)

    pool = MediaPool(A(), learn_load_more=seen.append)
    pool.load_more = SimpleNamespace(button=BotButton(text="⏭ next", row=0, col=0), source_message=None)
    assert await pool.load_next_page() == 1
    assert seen == ["⏭ next"]


def test_bot_profile_persists(tmp_path):
    prefs = PrefsStore(tmp_path / "p.json")
    prefs.update_bot_profile("@WecmBot", first_useful_delay=3.2, shape="videos")
    prefs.add_load_more_text("@wecmbot", "المزيد")
    prof = PrefsStore(tmp_path / "p.json").bot_profile("@wecmbot")
    assert prof["first_useful_delay"] == 3.2 and prof["load_more_texts"] == ["المزيد"]


# -- 8. doctor ---------------------------------------------------------------

def test_doctor_formatting_and_profile():
    assert format_check(Check("ok", "mpv", "v0.41")) == "[ OK ] mpv: v0.41"
    text = format_check(Check("fail", "mpv", "missing", "install it"))
    assert "[FAIL]" in text and "-> install it" in text
    assert "~3.0s" in describe_bot_profile({"first_useful_delay": 3.0, "shape": "videos"}).detail


async def test_doctor_runs_offline_and_reports_lock(monkeypatch, tmp_path, capsys):
    from tg_mpv.state import InstanceLock

    cfg = Config(api_id=0, api_hash="", config_dir=tmp_path, session_file=tmp_path / "s.session", mpv_bin="definitely-not-mpv")
    monkeypatch.delenv("TG_MPV_API_ID", raising=False)
    monkeypatch.delenv("TG_MPV_API_HASH", raising=False)
    holder = InstanceLock(tmp_path / "tg-mpv.lock")
    holder.acquire()
    try:
        code = await run_doctor(cfg, "@wecmbot")
    finally:
        holder.release()
    out = capsys.readouterr().out
    assert code == 1
    assert "[FAIL] mpv" in out and "[FAIL] Telegram API credentials" in out
    assert "[FAIL] Single-instance lock" in out
    assert "Library telethon" in out


async def test_doctor_without_lock_and_session(monkeypatch, tmp_path, capsys):
    cfg = Config(api_id=0, api_hash="", config_dir=tmp_path, session_file=tmp_path / "s.session")
    await run_doctor(cfg, "@wecmbot")
    out = capsys.readouterr().out
    assert "[FAIL] Telegram session: no session file" in out
    assert "Run: tg-mpv --login" in out


# -- full flow: --continue opens the next episode from the catalog, no search --

async def test_run_playback_opens_next_episode_from_catalog_without_search(monkeypatch, tmp_path):
    cfg = Config(api_id=1, api_hash="x", config_dir=tmp_path, session_file=tmp_path / "s.session")
    e1, e2 = _m("Show S01E01", 1), _m("Show S01E02", 2)
    Catalog(tmp_path / "catalog.json").add_many([e1, e2])

    @asynccontextmanager
    async def fake_client(c):
        yield SimpleNamespace()

    class NoSearchAdapter:
        profile: dict = {}

        async def search(self, q):
            pytest.fail("search must not run: the video is in the catalog")

    async def fake_fetch(client, entry):
        return e2 if entry and entry["message_id"] == 2 else None

    played = []

    class P:
        def __init__(self, *a):
            self.position = self.duration = 0.0
            self.finished = False

        async def play(self, url, title=None, start=None, sub_files=()):
            played.append(title)
            return 0

    class S:
        def __init__(self, *a): pass
        async def start(self): return "http://127.0.0.1:1/stream"
        async def stop(self): pass

    monkeypatch.setattr(cli, "connected_client", fake_client)
    monkeypatch.setattr(cli, "get_bot_adapter", lambda c, b: NoSearchAdapter())
    monkeypatch.setattr(cli, "_fetch_catalog_media", fake_fetch)
    monkeypatch.setattr(cli, "MpvPlayer", P)
    monkeypatch.setattr(cli, "StreamServer", S)
    answers = iter(["1"])  # start prompt: from the beginning
    monkeypatch.setattr("builtins.input", lambda p="": next(answers))

    code = await cli._run_playback(
        cfg, "show", False, "@bot", None, PlayOptions(after_name="Show S01E01")
    )
    assert code == 0 and played == ["Show S01E02"]
