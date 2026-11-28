"""--setup wizard, saved credentials, config.toml editing, mpv discovery/PATH."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import tg_mpv.cli as cli
import tg_mpv.config as cfg
import tg_mpv.installer as inst
import tg_mpv.setup_wizard as sw
from tg_mpv import platform_utils as pu
from tg_mpv.config import (
    Config,
    ConfigError,
    MissingCredentialsError,
    load_config,
    load_saved_credentials,
    save_credentials,
    set_toml_value,
    validate_api_hash,
    validate_api_id,
)

HASH = "0123456789abcdef0123456789ABCDEF"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Point every config path at a temp dir and clear credential env vars."""
    d = tmp_path / "tg-mpv"
    d.mkdir()
    monkeypatch.setattr(cfg, "CONFIG_DIR", d)
    monkeypatch.setattr(cfg, "CONFIG_FILE", d / "config.toml")
    monkeypatch.setattr(cfg, "SESSION_FILE", d / "telegram.session")
    for var in ("TG_MPV_API_ID", "TG_MPV_API_HASH", "TG_MPV_BOT", "MPV"):
        monkeypatch.delenv(var, raising=False)
    return d


# -- credentials --------------------------------------------------------------

def test_validation():
    assert validate_api_id(" 1234567 ") == 1234567
    assert validate_api_hash(HASH) == HASH.lower()
    for bad in ("", "abc", "-5", "0", "12.5"):
        with pytest.raises(ConfigError):
            validate_api_id(bad)
    for bad in ("", "short", "z" * 32, HASH + "0"):
        with pytest.raises(ConfigError):
            validate_api_hash(bad)


def test_save_and_load_credentials_private(home):
    path = save_credentials(1234567, HASH.lower(), home)
    assert path.name == "credentials.json"
    assert json.loads(path.read_text()) == {"api_id": 1234567, "api_hash": HASH.lower()}
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load_saved_credentials(home) == (1234567, HASH.lower())
    assert not list(home.glob("*.tmp"))


def test_load_saved_credentials_rejects_garbage(home):
    (home / "credentials.json").write_text("{nope")
    assert load_saved_credentials(home) is None
    (home / "credentials.json").write_text(json.dumps({"api_id": "x", "api_hash": "y"}))
    assert load_saved_credentials(home) is None


def test_load_config_precedence_env_over_saved(home, monkeypatch):
    save_credentials(111, HASH.lower(), home)
    conf = load_config(require_credentials=True)
    assert (conf.api_id, conf.api_hash) == (111, HASH.lower())
    assert "saved" in conf.credentials_source
    monkeypatch.setenv("TG_MPV_API_ID", "222")
    monkeypatch.setenv("TG_MPV_API_HASH", "f" * 32)
    conf = load_config(require_credentials=True)
    assert (conf.api_id, conf.credentials_source) == (222, "environment")


def test_missing_credentials_error_mentions_setup(home):
    with pytest.raises(MissingCredentialsError) as exc:
        load_config(require_credentials=True)
    assert "tg-mpv --setup" in str(exc.value)
    assert load_config(require_credentials=False).api_id == 0


# -- config.toml editing --------------------------------------------------------

def test_set_toml_value_creates_updates_and_keeps_comments(tmp_path):
    import tomllib

    f = tmp_path / "config.toml"
    set_toml_value(f, "telegram", "bot", "@wecmbot")
    set_toml_value(f, "mpv", "bin", r"C:\Users\me\scoop\shims\mpv.exe")
    data = tomllib.loads(f.read_text())
    assert data["telegram"]["bot"] == "@wecmbot"
    assert data["mpv"]["bin"] == r"C:\Users\me\scoop\shims\mpv.exe"
    assert "# quality" in f.read_text()  # template comments survive

    set_toml_value(f, "telegram", "bot", "@other")  # update, not duplicate
    assert f.read_text().count("bot = ") == 1
    assert tomllib.loads(f.read_text())["telegram"]["bot"] == "@other"

    set_toml_value(f, "brand_new", "k", "it's")
    assert tomllib.loads(f.read_text())["brand_new"]["k"] == "it's"


def test_set_toml_value_in_existing_user_file(tmp_path):
    import tomllib

    f = tmp_path / "config.toml"
    f.write_text('[server]\nport = 5\n\n[mpv]\ncache_secs = 10\n')
    set_toml_value(f, "mpv", "bin", "/usr/bin/mpv")
    data = tomllib.loads(f.read_text())
    assert data == {"server": {"port": 5}, "mpv": {"cache_secs": 10, "bin": "/usr/bin/mpv"}}


# -- bot name ------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [("wecmbot", "@wecmbot"), ("@WecmBot", "@WecmBot"), (" @weeceebot ", "@weeceebot")])
def test_normalize_bot(raw, expected):
    assert sw.normalize_bot(raw) == expected


@pytest.mark.parametrize("raw", ["", "@", "ab", "1bot", "has space", "@" + "x" * 40])
def test_normalize_bot_rejects(raw):
    with pytest.raises(ConfigError):
        sw.normalize_bot(raw)


# -- wizard steps ---------------------------------------------------------------

def make_io(answers, secrets=(), opened=None):
    said = []
    ans, sec = iter(answers), iter(secrets)
    io = sw.SetupIO(
        ask=lambda p: next(ans),
        ask_secret=lambda p: next(sec),
        say=said.append,
        open_browser=(opened.append if opened is not None else (lambda u: None)),
        is_tty=lambda: True,
    )
    return io, said


def test_step_credentials_collects_validates_and_saves(home):
    opened = []
    # open browser? y | api_id: bad, then good | hash: bad, then good
    io, said = make_io(["y", "abc", "1234567"], ["short", HASH], opened)
    assert sw.step_credentials(io, home) is True
    assert opened == [sw.API_PAGE]
    assert load_saved_credentials(home) == (1234567, HASH.lower())
    text = "\n".join(said)
    assert "my.telegram.org/apps" in text and "api_id must be a number" in text and "32 hexadecimal" in text
    assert HASH not in text  # the secret is never echoed


def test_step_credentials_keeps_existing(home):
    save_credentials(5, "a" * 32, home)
    io, _ = make_io(["n"])
    assert sw.step_credentials(io, home) is True
    assert load_saved_credentials(home) == (5, "a" * 32)


def test_step_credentials_replace_existing(home):
    save_credentials(5, "a" * 32, home)
    io, _ = make_io(["y", "n", "99"], [HASH])
    sw.step_credentials(io, home)
    assert load_saved_credentials(home)[0] == 99


def test_step_credentials_env_vars_kept_by_default(home, monkeypatch):
    monkeypatch.setenv("TG_MPV_API_ID", "1")
    monkeypatch.setenv("TG_MPV_API_HASH", "f" * 32)
    io, said = make_io([""])
    assert sw.step_credentials(io, home) is True
    assert load_saved_credentials(home) is None
    assert any("environment variables" in s for s in said)


def test_step_bot_default_and_custom(home):
    io, _ = make_io([""])
    assert sw.step_bot(io, home / "config.toml", current="@weeceebot") == "@weeceebot"
    io, said = make_io(["??", "wecmbot"])
    assert sw.step_bot(io, home / "config.toml", current="@weeceebot") == "@wecmbot"
    assert load_config(require_credentials=False).bot == "@wecmbot"


def _config():
    return Config(api_id=1, api_hash="x", mpv_bin="mpv-under-test")


def test_step_mpv_already_on_path(monkeypatch):
    monkeypatch.setattr(sw.shutil, "which", lambda n: "/usr/bin/mpv")
    io, said = make_io([])
    assert sw.step_mpv(io, _config()) is True
    assert any("mpv found" in s for s in said)


def test_step_mpv_installed_but_not_on_path_registers_it(monkeypatch):
    monkeypatch.setattr(sw.shutil, "which", lambda n: None)
    calls = []
    io, said = make_io([])
    ok = sw.step_mpv(
        io, _config(),
        find_file=lambda: r"C:\mpv\mpv.exe",
        register=lambda path, cf: calls.append(path) or "registered!",
        install=lambda *a, **k: pytest.fail("must not install"),
    )
    assert ok and calls == [r"C:\mpv\mpv.exe"] and "registered!" in said


def test_step_mpv_installs_then_registers_if_not_on_path(monkeypatch):
    monkeypatch.setattr(sw.shutil, "which", lambda n: None)
    found = iter([None, "/opt/homebrew/bin/mpv"])  # nothing before install, found after
    registered = []
    io, _ = make_io([])
    ok = sw.step_mpv(
        io, _config(),
        find_file=lambda: next(found),
        register=lambda path, cf: registered.append(path) or "ok",
        install=lambda cfg_, ask: True,
    )
    assert ok and registered == ["/opt/homebrew/bin/mpv"]


def test_step_mpv_declined_install(monkeypatch):
    monkeypatch.setattr(sw.shutil, "which", lambda n: None)
    io, said = make_io([])
    ok = sw.step_mpv(io, _config(), find_file=lambda: None, install=lambda cfg_, ask: False)
    assert ok is False and any("--install-mpv" in s for s in said)


# -- full wizard ----------------------------------------------------------------

async def test_run_setup_end_to_end(home, monkeypatch):
    monkeypatch.setattr(sw.shutil, "which", lambda n: "/usr/bin/mpv")
    logged = []

    async def fake_login(config):
        logged.append((config.api_id, config.api_hash))

    # browser: n | api_id | (hash secret) | bot | login: y
    io, said = make_io(["n", "7654321", "wecmbot", "y"], [HASH])
    code = await sw.run_setup(io, login=fake_login)
    assert code == 0
    assert logged == [(7654321, HASH.lower())]
    conf = load_config(require_credentials=True)
    assert conf.bot == "@wecmbot" and "saved" in conf.credentials_source
    assert any("tg-mpv --doctor" in s for s in said)


async def test_run_setup_can_skip_login_and_survives_ctrl_c(home, monkeypatch):
    monkeypatch.setattr(sw.shutil, "which", lambda n: "/usr/bin/mpv")

    async def no_login(config):
        pytest.fail("login must be skipped")

    io, _ = make_io(["n", "1234567", "", "n"], [HASH])
    assert await sw.run_setup(io, login=no_login) == 0

    def interrupted(prompt):
        raise KeyboardInterrupt

    io2 = sw.SetupIO(ask=interrupted, ask_secret=interrupted, say=lambda s: None, open_browser=lambda u: None)
    assert await sw.run_setup(io2, login=no_login) == 1


# -- PATH helpers ---------------------------------------------------------------

def test_add_dir_to_path_value():
    assert pu.add_dir_to_path_value(r"C:\a;C:\B\\", r"c:\b", windows=True) is None  # case/slash-insensitive
    assert pu.add_dir_to_path_value(r"C:\a", r"C:\mpv", windows=True) == r"C:\a;C:\mpv"
    assert pu.add_dir_to_path_value("", r"C:\mpv", windows=True) == r"C:\mpv"
    assert pu.add_dir_to_path_value("/a:/b", "/c", windows=False) == "/a:/b:/c"
    assert pu.add_dir_to_path_value("/a:/b", "/A", windows=False) == "/a:/b:/A"  # case-sensitive on unix


def test_add_to_process_path(monkeypatch):
    monkeypatch.setenv("PATH", "/a")
    pu.add_to_process_path("/mpvdir")
    pu.add_to_process_path("/mpvdir")
    assert os.environ["PATH"].split(os.pathsep).count("/mpvdir") == 1 if os.pathsep == ":" else True


class FakeWinreg:
    HKEY_CURRENT_USER, KEY_READ, KEY_WRITE, REG_EXPAND_SZ, REG_SZ = "HKCU", 1, 2, 2, 1

    def __init__(self, value=None, reg_type=2):
        self.store = {} if value is None else {"Path": (value, reg_type)}
        self.closed = False

    def OpenKey(self, *a):
        return self

    def QueryValueEx(self, key, name):
        if name not in self.store:
            raise FileNotFoundError
        return self.store[name]

    def SetValueEx(self, key, name, reserved, reg_type, value):
        self.store[name] = (value, reg_type)

    def CloseKey(self, key):
        self.closed = True


def test_add_to_user_path_windows_appends_and_preserves_type():
    reg, broadcasts = FakeWinreg(r"C:\Windows;%USERPROFILE%\bin", reg_type=2), []
    assert pu.add_to_user_path_windows(r"C:\mpv", reg, lambda: broadcasts.append(1)) is True
    assert reg.store["Path"] == (r"C:\Windows;%USERPROFILE%\bin;C:\mpv", 2)
    assert broadcasts == [1] and reg.closed
    # second time: already there -> untouched, no broadcast
    assert pu.add_to_user_path_windows(r"C:\MPV", reg, lambda: broadcasts.append(1)) is False
    assert broadcasts == [1]


def test_add_to_user_path_windows_when_no_path_value_yet():
    reg = FakeWinreg()
    assert pu.add_to_user_path_windows(r"C:\mpv", reg, lambda: None) is True
    assert reg.store["Path"][0] == r"C:\mpv"


def test_find_mpv_file_uses_first_existing():
    locs = pu.common_mpv_locations("win32", {"USERPROFILE": r"C:\Users\me"})
    assert locs[0].endswith(r"scoop\shims\mpv.exe")
    wanted = locs[3]
    assert pu.find_mpv_file("win32", {"USERPROFILE": r"C:\Users\me"}, exists=lambda p: p == wanted) == wanted
    assert pu.find_mpv_file("win32", {}, exists=lambda p: False) is None
    assert "/opt/homebrew/bin/mpv" in pu.common_mpv_locations("darwin")


# -- register_mpv / ensure_mpv --------------------------------------------------

def test_register_mpv_windows_updates_path_config_and_process(home, monkeypatch):
    import tomllib

    monkeypatch.setenv("PATH", "/x")
    added = []
    msg = inst.register_mpv(
        r"C:\mpv\mpv.exe", home / "config.toml", windows=True,
        add_user_path=lambda d: added.append(d) or True,
    )
    assert added == [os.path.dirname(r"C:\mpv\mpv.exe")]
    assert "user PATH" in msg and "NEW terminal" in msg
    assert tomllib.loads((home / "config.toml").read_text())["mpv"]["bin"] == r"C:\mpv\mpv.exe"


def test_register_mpv_never_fails_when_registry_errors(home):
    def boom(d):
        raise PermissionError("denied")

    msg = inst.register_mpv("/usr/local/bin/mpv", home / "config.toml", windows=True, add_user_path=boom)
    assert "Could not update PATH" in msg and "Recorded the mpv location" in msg


def test_register_mpv_unix_only_records_config(home):
    called = []
    msg = inst.register_mpv("/opt/mpv/mpv", home / "config.toml", windows=False, add_user_path=lambda d: called.append(d))
    assert not called and "Recorded" in msg


def test_ensure_mpv_finds_mpv_outside_path(monkeypatch, home):
    from tg_mpv.player import MpvNotFoundError  # noqa: F401

    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: False))
    monkeypatch.setattr(inst, "find_mpv_file", lambda: "/somewhere/mpv")
    seen = []
    monkeypatch.setattr(inst, "add_to_process_path", seen.append)
    inst.ensure_mpv(Config(api_id=1, api_hash="x", mpv_bin="definitely-missing-mpv"))  # no exception
    assert seen == ["/somewhere"]


def test_ensure_mpv_interactive_registers_when_confirmed(monkeypatch, home):
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(inst, "find_mpv_file", lambda: "/somewhere/mpv")
    registered = []
    monkeypatch.setattr(inst, "register_mpv", lambda p, *a, **k: registered.append(p) or "done")
    monkeypatch.setattr("builtins.input", lambda p="": "")
    inst.ensure_mpv(Config(api_id=1, api_hash="x", mpv_bin="definitely-missing-mpv"))
    assert registered == ["/somewhere/mpv"]


# -- CLI integration ------------------------------------------------------------

async def test_config_with_credentials_offers_setup(home, monkeypatch):
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", lambda p="": "y")

    async def fake_setup():
        save_credentials(42, HASH.lower(), home)
        return 0

    monkeypatch.setattr(cli, "run_setup", fake_setup)
    conf = await cli._config_with_credentials()
    assert conf.api_id == 42


async def test_config_with_credentials_raises_when_not_interactive_or_declined(home, monkeypatch):
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: False))
    with pytest.raises(MissingCredentialsError):
        await cli._config_with_credentials()
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", lambda p="": "n")
    with pytest.raises(MissingCredentialsError):
        await cli._config_with_credentials()


def test_setup_flag_is_parsed():
    assert cli.build_parser().parse_args(["--setup"]).setup is True


async def test_doctor_reports_saved_credentials(home, capsys):
    from tg_mpv.doctor import run_doctor

    save_credentials(1234567, HASH.lower(), home)
    conf = load_config(require_credentials=False)
    await run_doctor(conf, "@wecmbot")
    assert "[ OK ] Telegram API credentials: saved" in capsys.readouterr().out


# -- asking for the query when none is given -------------------------------------

def test_ask_for_query_in_terminal(monkeypatch):
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", lambda p="": "  Mr Robot ")
    assert cli._ask_for_query() == "Mr Robot"


def test_ask_for_query_without_terminal_or_on_eof(monkeypatch):
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: False))
    assert cli._ask_for_query() == ""
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))

    def eof(p=""):
        raise EOFError

    monkeypatch.setattr("builtins.input", eof)
    assert cli._ask_for_query() == ""
