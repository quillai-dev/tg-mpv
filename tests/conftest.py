"""Make the test-suite hermetic: it must behave the same on every machine.

Without this, a developer who has run ``tg-mpv --setup`` (saved credentials),
has mpv installed, or exports TG_MPV_* variables sees tests fail for reasons
unrelated to the code under test -- and tests could write into the real
``~/.config/tg-mpv``.
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile

# Must happen before ``tg_mpv`` is imported anywhere: the config directory is
# resolved at import time.
_TEST_CONFIG_DIR = tempfile.mkdtemp(prefix="tg-mpv-tests-")
os.environ["TG_MPV_CONFIG_DIR"] = _TEST_CONFIG_DIR
atexit.register(shutil.rmtree, _TEST_CONFIG_DIR, ignore_errors=True)

import pytest  # noqa: E402

_ENV_VARS = (
    "TG_MPV_API_ID", "TG_MPV_API_HASH", "TG_MPV_BOT", "TG_MPV_HOST", "TG_MPV_PORT",
    "TG_MPV_CHUNK_SIZE", "TG_MPV_CACHE_SECS", "TG_MPV_QUALITY", "TG_MPV_MAX_SIZE",
    "TG_MPV_AUTO", "TG_MPV_NO_SUBS", "TG_MPV_DOWNLOAD_DIR", "MPV",
)


def pytest_configure(config):
    try:
        import pytest_asyncio  # noqa: F401
    except ImportError:
        raise pytest.UsageError(
            "pytest-asyncio is not installed, so the async tests cannot run.\n"
            "Install the development dependencies:  python -m pip install -e \".[dev]\""
        ) from None


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    for var in _ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    # A real mpv in /usr/bin (or Scoop, Homebrew...) must not change test outcomes.
    import tg_mpv.installer as installer

    monkeypatch.setattr(installer, "find_mpv_file", lambda *a, **k: None)
    # Saved credentials from an earlier test must not leak into the next one.
    creds = os.path.join(_TEST_CONFIG_DIR, "credentials.json")
    if os.path.exists(creds):
        os.remove(creds)
    yield
