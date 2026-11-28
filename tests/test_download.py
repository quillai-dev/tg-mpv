"""--download: saving a video to disk (resume, naming, space, CLI wiring)."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import tg_mpv.cli as cli
import tg_mpv.download as dl
from tg_mpv.media import MediaInfo


def make_media(size=5000, name="Show S01E01.mkv"):
    return MediaInfo(message_id=7, chat_id=1, document=SimpleNamespace(id=99), mime="video/x-matroska",
                     name=name, size=size)


class FakeClient:
    """iter_download over an in-memory file; can fail once mid-way."""

    def __init__(self, data, fail_after=None):
        self.data, self.fail_after, self.calls = data, fail_after, []

    async def iter_download(self, doc, offset, request_size, chunk_size, limit, file_size):
        self.calls.append(offset)
        for i in range(limit):
            start = offset + i * chunk_size
            if start >= len(self.data):
                return
            if self.fail_after is not None and len(self.calls) == 1 and i == self.fail_after:
                raise ConnectionError("boom")
            yield self.data[start:start + chunk_size]


DATA = bytes(range(256)) * 20  # 5120 bytes
CHUNK = 1024


def run(coro):
    import asyncio
    return asyncio.run(coro)


def quiet(**kw):
    out = []
    return out, dict(say=out.append, progress=lambda s: None, **kw)


def test_download_saves_complete_file(tmp_path):
    media = make_media(size=len(DATA))
    out, kw = quiet()
    path = run(dl.download_media(FakeClient(DATA), media, tmp_path, CHUNK, **kw))
    assert path == tmp_path / "Show S01E01.mkv"
    assert path.read_bytes() == DATA
    assert not list(tmp_path.glob("*.part"))


def test_download_skips_when_already_complete(tmp_path):
    media = make_media(size=len(DATA))
    (tmp_path / "Show S01E01.mkv").write_bytes(DATA)
    out, kw = quiet()
    client = FakeClient(DATA)
    assert run(dl.download_media(client, media, tmp_path, CHUNK, **kw)).name == "Show S01E01.mkv"
    assert client.calls == [] and any("Already downloaded" in s for s in out)


def test_download_never_overwrites_a_different_file(tmp_path):
    media = make_media(size=len(DATA))
    (tmp_path / "Show S01E01.mkv").write_bytes(b"other")
    out, kw = quiet()
    path = run(dl.download_media(FakeClient(DATA), media, tmp_path, CHUNK, **kw))
    assert path.name == "Show S01E01 (1).mkv" and path.read_bytes() == DATA
    assert (tmp_path / "Show S01E01.mkv").read_bytes() == b"other"


def test_interrupted_download_keeps_part_and_resumes(tmp_path):
    media = make_media(size=len(DATA))
    out, kw = quiet()
    with pytest.raises(ConnectionError):
        # more failures than the retry budget -> error propagates
        class Failing(FakeClient):
            async def iter_download(self, *a, **k):
                self.calls.append(k["offset"])
                yield self.data[k["offset"]:k["offset"] + CHUNK * 2]
                raise ConnectionError("down")

        import tg_mpv.stream as stream
        stream.MAX_FETCH_RETRIES, old = 0, stream.MAX_FETCH_RETRIES
        try:
            run(dl.download_media(Failing(DATA), media, tmp_path, CHUNK, **kw))
        finally:
            stream.MAX_FETCH_RETRIES = old
    part = tmp_path / "Show S01E01.mkv.part"
    assert part.exists() and part.stat().st_size == CHUNK * 2
    assert any("resume" in s for s in out)

    out2, kw2 = quiet()
    client = FakeClient(DATA)
    path = run(dl.download_media(client, media, tmp_path, CHUNK, **kw2))
    assert client.calls[0] == CHUNK * 2  # continued, not restarted
    assert path.read_bytes() == DATA and not part.exists()


def test_resume_offset_rounds_down_and_ignores_bad_parts(tmp_path):
    part = tmp_path / "x.part"
    assert dl.resume_offset(part, CHUNK, 5000) == 0
    part.write_bytes(b"a" * 2500)
    assert dl.resume_offset(part, CHUNK, 5000) == 2048
    part.write_bytes(b"a" * 6000)  # bigger than the file: unusable
    assert dl.resume_offset(part, CHUNK, 5000) == 0


def test_not_enough_disk_space(tmp_path, monkeypatch):
    monkeypatch.setattr(dl.shutil, "disk_usage", lambda p: SimpleNamespace(free=10))
    out, kw = quiet()
    with pytest.raises(dl.DownloadError) as exc:
        run(dl.download_media(FakeClient(DATA), make_media(size=len(DATA)), tmp_path, CHUNK, **kw))
    assert "Not enough free disk space" in str(exc.value)


def test_target_name_is_safe_and_has_extension():
    assert dl.target_name(make_media(name='a/b:c?.mkv')) == "b_c_.mkv"
    assert dl.target_name(make_media(name="no extension")).endswith(".mp4")
    assert dl.target_name(make_media(name="CON.mp4")) == "_CON.mp4"


def test_formatting():
    assert dl.human_size(512) == "512 B" and dl.human_size(1536) == "1.5 KB"
    assert dl.human_size(3 * 1024**3) == "3.0 GB"
    assert dl.human_time(75) == "1:15" and dl.human_time(3725) == "1:02:05"


def test_progress_is_reported(tmp_path):
    media = make_media(size=len(DATA))
    lines, ticks = [], iter(range(0, 1000))
    run(dl.download_media(FakeClient(DATA), media, tmp_path, CHUNK, say=lambda s: None,
                          progress=lines.append, clock=lambda: next(ticks)))
    assert any("%" in l and "ETA" in l for l in lines)


# -- CLI wiring ----------------------------------------------------------------

def test_flags_parse():
    args = cli.build_parser().parse_args(["--download", "--output-dir", "/x", "movie"])
    assert args.download and args.output_dir == "/x"


async def test_start_menu_offers_download(monkeypatch):
    answers = iter(["3"])
    monkeypatch.setattr("builtins.input", lambda p="": next(answers))
    assert await cli._prompt_start_time(None, None) == (cli.DOWNLOAD_CHOICE, None)


async def test_download_one_uses_output_dir_and_reports_space_errors(tmp_path, monkeypatch, capsys):
    from tg_mpv.config import Config

    seen = {}

    async def fake_download(client, media, dest, chunk, **kw):
        seen["dest"] = dest
        return dest / "v.mkv"

    monkeypatch.setattr(cli, "download_media", fake_download)
    pool = SimpleNamespace(subtitles=[])
    conf = Config(api_id=1, api_hash="x")
    opts = cli.PlayOptions(output_dir=str(tmp_path / "out"), no_subs=True)
    assert await cli._download_one(conf, None, make_media(), pool, opts) == 0
    assert seen["dest"] == tmp_path / "out"

    async def full(*a, **k):
        raise dl.DownloadError("Not enough free disk space")

    monkeypatch.setattr(cli, "download_media", full)
    assert await cli._download_one(conf, None, make_media(), pool, opts) == 1
    assert "Not enough" in capsys.readouterr().err


def test_download_dir_from_env_and_toml(tmp_path, monkeypatch):
    import tg_mpv.config as cfg

    monkeypatch.setattr(cfg, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(cfg, "CONFIG_FILE", tmp_path / "config.toml")
    monkeypatch.setattr(cfg, "SESSION_FILE", tmp_path / "s")
    for v in ("TG_MPV_API_ID", "TG_MPV_API_HASH", "TG_MPV_DOWNLOAD_DIR"):
        monkeypatch.delenv(v, raising=False)
    conf = cfg.load_config(require_credentials=False)
    assert cfg.default_download_dir(conf) == Path.home() / "Downloads" / "tg-mpv"
    (tmp_path / "config.toml").write_text('[download]\ndir = "~/Vids"\n')
    assert cfg.load_config(require_credentials=False).download_dir == Path("~/Vids").expanduser()
    monkeypatch.setenv("TG_MPV_DOWNLOAD_DIR", str(tmp_path / "env"))
    assert cfg.load_config(require_credentials=False).download_dir == tmp_path / "env"
