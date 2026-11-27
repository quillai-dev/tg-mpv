from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

import tg_mpv.installer as inst
from tg_mpv.config import Config
from tg_mpv.platform_utils import mpv_install_command


def _has(*names):
    return lambda n: f"/bin/{n}" if n in names else None


def test_install_command_per_platform():
    assert mpv_install_command("win32", _has("scoop", "choco")) == ["scoop", "install", "mpv"]
    assert mpv_install_command("win32", _has("choco")) == ["choco", "install", "mpvio", "-y"]
    assert mpv_install_command("win32", _has()) is None
    assert mpv_install_command("darwin", _has("brew")) == ["brew", "install", "mpv"]
    assert mpv_install_command("darwin", _has()) is None
    assert mpv_install_command("linux", _has("apt-get", "sudo"), is_root=False) == ["sudo", "apt-get", "install", "-y", "mpv"]
    assert mpv_install_command("linux", _has("apt-get", "sudo"), is_root=True) == ["apt-get", "install", "-y", "mpv"]
    assert mpv_install_command("linux", _has("pacman", "sudo"), is_root=False) == ["sudo", "pacman", "-S", "--needed", "mpv"]
    assert mpv_install_command("linux", _has("dnf"), is_root=False) == ["dnf", "install", "-y", "mpv"]
    assert mpv_install_command("linux", _has(), is_root=False) is None


def _cfg():
    return Config(api_id=1, api_hash="x", mpv_bin="definitely-missing-mpv")


def test_already_installed_does_nothing(monkeypatch, capsys):
    monkeypatch.setattr(inst.shutil, "which", lambda n: "/usr/bin/mpv")
    called = []
    assert inst.install_mpv(_cfg(), run=lambda *a, **k: called.append(1)) is True
    assert not called and "already installed" in capsys.readouterr().out


def test_declined_does_not_run(monkeypatch):
    monkeypatch.setattr(inst.shutil, "which", lambda n: None)
    ran = []
    ok = inst.install_mpv(_cfg(), ask=lambda p: "n", run=lambda *a, **k: ran.append(a), command=["x", "y"])
    assert ok is False and not ran


def test_confirmed_install_runs_argv_without_shell(monkeypatch):
    state = {"installed": False}
    monkeypatch.setattr(inst.shutil, "which", lambda n: "/bin/mpv" if state["installed"] else None)
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["kw"] = cmd, kw
        state["installed"] = True
        return SimpleNamespace(returncode=0)

    assert inst.install_mpv(_cfg(), ask=lambda p: "y", run=fake_run, command=["scoop", "install", "mpv"]) is True
    assert seen["cmd"] == ["scoop", "install", "mpv"] and "shell" not in seen["kw"]


def test_failed_install_and_not_on_path(monkeypatch, capsys):
    monkeypatch.setattr(inst.shutil, "which", lambda n: None)
    assert inst.install_mpv(_cfg(), assume_yes=True, command=["a"], run=lambda c: SimpleNamespace(returncode=1)) is False
    assert "failed" in capsys.readouterr().out
    assert inst.install_mpv(_cfg(), assume_yes=True, command=["a"], run=lambda c: SimpleNamespace(returncode=0)) is False
    assert "NEW terminal" in capsys.readouterr().out

    def boom(c):
        raise FileNotFoundError("a")

    assert inst.install_mpv(_cfg(), assume_yes=True, command=["a"], run=boom) is False


def test_no_package_manager(monkeypatch, capsys):
    monkeypatch.setattr(inst.shutil, "which", lambda n: None)
    monkeypatch.setattr(inst, "mpv_install_command", lambda: None)
    assert inst.install_mpv(_cfg()) is False
    assert "mpv.io/installation" in capsys.readouterr().out


def test_ensure_mpv_raises_when_not_interactive(monkeypatch):
    from tg_mpv.player import MpvNotFoundError

    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: False))
    with pytest.raises(MpvNotFoundError):
        inst.ensure_mpv(_cfg())


def test_ensure_mpv_offers_install_when_interactive(monkeypatch):
    from tg_mpv.player import MpvNotFoundError

    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(inst, "install_mpv", lambda cfg: True)
    inst.ensure_mpv(_cfg())  # install "succeeded": no exception
    monkeypatch.setattr(inst, "install_mpv", lambda cfg: False)
    with pytest.raises(MpvNotFoundError):
        inst.ensure_mpv(_cfg())


def test_eof_on_prompt_counts_as_no(monkeypatch):
    monkeypatch.setattr(inst.shutil, "which", lambda n: None)

    def eof(prompt):
        raise EOFError

    ran = []
    assert inst.install_mpv(_cfg(), ask=eof, run=lambda *a, **k: ran.append(1), command=["x"]) is False
    assert not ran
