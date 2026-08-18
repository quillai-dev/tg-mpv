import pytest

from tg_mpv.config import ConfigError, load_config


def test_missing_credentials_raises(monkeypatch):
    monkeypatch.delenv("TG_MPV_API_ID", raising=False)
    monkeypatch.delenv("TG_MPV_API_HASH", raising=False)
    with pytest.raises(ConfigError):
        load_config(require_credentials=True)


def test_defaults_applied(monkeypatch, tmp_path):
    monkeypatch.setenv("TG_MPV_API_ID", "12345")
    monkeypatch.setenv("TG_MPV_API_HASH", "deadbeef")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("TG_MPV_BOT", raising=False)
    monkeypatch.delenv("TG_MPV_HOST", raising=False)
    monkeypatch.delenv("TG_MPV_PORT", raising=False)
    monkeypatch.delenv("TG_MPV_CHUNK_SIZE", raising=False)
    monkeypatch.delenv("TG_MPV_CACHE_SECS", raising=False)
    monkeypatch.delenv("MPV", raising=False)

    import tg_mpv.config as config_mod

    monkeypatch.setattr(config_mod, "CONFIG_DIR", tmp_path / "tg-mpv")
    monkeypatch.setattr(config_mod, "CONFIG_FILE", tmp_path / "tg-mpv" / "config.toml")
    monkeypatch.setattr(config_mod, "SESSION_FILE", tmp_path / "tg-mpv" / "telegram.session")

    cfg = load_config(require_credentials=True)
    assert cfg.api_id == 12345
    assert cfg.api_hash == "deadbeef"
    assert cfg.bot == "@weeceebot"
    assert cfg.host == "127.0.0.1"
    assert cfg.port == 0
    assert cfg.chunk_size == 524288
    assert cfg.cache_secs == 45
    assert cfg.mpv_bin == "mpv"


def test_env_overrides(monkeypatch, tmp_path):
    monkeypatch.setenv("TG_MPV_API_ID", "1")
    monkeypatch.setenv("TG_MPV_API_HASH", "x")
    monkeypatch.setenv("TG_MPV_BOT", "@somebot")
    monkeypatch.setenv("TG_MPV_CHUNK_SIZE", "65536")
    monkeypatch.setenv("TG_MPV_CACHE_SECS", "10")
    monkeypatch.setenv("MPV", "/usr/bin/mpv")

    import tg_mpv.config as config_mod

    monkeypatch.setattr(config_mod, "CONFIG_DIR", tmp_path / "tg-mpv")
    monkeypatch.setattr(config_mod, "CONFIG_FILE", tmp_path / "tg-mpv" / "config.toml")
    monkeypatch.setattr(config_mod, "SESSION_FILE", tmp_path / "tg-mpv" / "telegram.session")

    cfg = load_config(require_credentials=True)
    assert cfg.bot == "@somebot"
    assert cfg.chunk_size == 65536
    assert cfg.cache_secs == 10
    assert cfg.mpv_bin == "/usr/bin/mpv"


def test_non_localhost_host_is_forced(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("TG_MPV_API_ID", "1")
    monkeypatch.setenv("TG_MPV_API_HASH", "x")
    monkeypatch.setenv("TG_MPV_HOST", "0.0.0.0")

    import tg_mpv.config as config_mod

    monkeypatch.setattr(config_mod, "CONFIG_DIR", tmp_path / "tg-mpv")
    monkeypatch.setattr(config_mod, "CONFIG_FILE", tmp_path / "tg-mpv" / "config.toml")
    monkeypatch.setattr(config_mod, "SESSION_FILE", tmp_path / "tg-mpv" / "telegram.session")

    cfg = load_config(require_credentials=True)
    assert cfg.host == "127.0.0.1"
    captured = capsys.readouterr()
    assert "forcing 127.0.0.1" in captured.err
