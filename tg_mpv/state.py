"""Local state: watch history / resume positions, and a single-instance lock.

* ``HistoryStore`` keeps a small JSON file (``history.json`` in the config
  dir) with the last watched videos: query, name, last position, duration.
  It powers "resume where you stopped" and ``tg-mpv --history``.
* ``InstanceLock`` prevents two tg-mpv processes from using the same
  Telegram session file at once (which otherwise ends with the cryptic
  ``sqlite3.OperationalError: database is locked``).
"""

from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

from .platform_utils import kill_hint

try:  # Linux / macOS
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:  # Windows
    import msvcrt
except ImportError:  # pragma: no cover - Linux / macOS
    msvcrt = None  # type: ignore[assignment]

# Windows locks a byte range; lock one far beyond the PID text we write at
# the start of the file, so other processes can still read the PID.
_WIN_LOCK_OFFSET = 1 << 20

MAX_HISTORY = 100
# Positions shorter than this are not worth resuming.
MIN_RESUME_SECS = 30
# Treat a video as finished when this close to the end.
FINISHED_MARGIN_SECS = 90


@dataclass
class HistoryEntry:
    key: str  # stable identity of the Telegram document
    name: str
    query: str
    bot: str
    position: float = 0.0
    duration: float = 0.0
    finished: bool = False
    updated: float = 0.0

    @property
    def resumable(self) -> bool:
        return (not self.finished) and self.position >= MIN_RESUME_SECS


def format_hms(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


class HistoryStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._entries: list[HistoryEntry] = self._load()

    def _load(self) -> list[HistoryEntry]:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        entries: list[HistoryEntry] = []
        if not isinstance(raw, list):
            return entries
        for item in raw:
            try:
                entries.append(HistoryEntry(**item))
            except TypeError:
                continue
        return entries

    def _save(self) -> None:
        self._entries.sort(key=lambda e: e.updated, reverse=True)
        del self._entries[MAX_HISTORY:]
        _write_json(self._path, [asdict(e) for e in self._entries])

    def get(self, key: str) -> Optional[HistoryEntry]:
        for entry in self._entries:
            if entry.key == key:
                return entry
        return None

    def recent(self, limit: int = 20) -> list[HistoryEntry]:
        return sorted(self._entries, key=lambda e: e.updated, reverse=True)[:limit]

    def record(
        self,
        key: str,
        name: str,
        query: str,
        bot: str,
        position: float,
        duration: float,
        finished: bool,
    ) -> None:
        entry = self.get(key)
        if entry is None:
            entry = HistoryEntry(key=key, name=name, query=query, bot=bot)
            self._entries.append(entry)
        entry.name, entry.query, entry.bot = name, query, bot
        if duration:
            entry.duration = duration
        if duration and position >= duration - FINISHED_MARGIN_SECS:
            finished = True
        entry.finished = finished
        entry.position = 0.0 if finished else position
        entry.updated = time.time()
        self._save()


class InstanceLockError(Exception):
    def __init__(self, pid: Optional[int]) -> None:
        self.pid = pid
        who = f" (PID {pid})" if pid else ""
        hint = f"\nClose it first, or run:  {kill_hint(pid)}" if pid else ""
        super().__init__(
            f"Another tg-mpv instance is already running{who} and is using the "
            f"Telegram session.{hint}"
        )


def _try_lock(fh) -> None:
    """Take a non-blocking exclusive lock on `fh` or raise OSError."""
    if fcntl is not None:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    elif msvcrt is not None:
        fh.seek(_WIN_LOCK_OFFSET)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        fh.seek(0)


def _unlock(fh) -> None:
    if fcntl is not None:
        fcntl.flock(fh, fcntl.LOCK_UN)
    elif msvcrt is not None:
        fh.seek(_WIN_LOCK_OFFSET)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


class InstanceLock:
    """Exclusive lock file, released automatically when the process dies.

    Works on Linux/macOS (flock) and Windows (msvcrt byte-range lock). If
    neither is available the lock is simply skipped."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._fh = None

    def acquire(self) -> None:
        if fcntl is None and msvcrt is None:  # pragma: no cover
            return
        fh = open(self._path, "a+")
        try:
            _try_lock(fh)
        except OSError:
            fh.seek(0)
            try:
                pid: Optional[int] = int(fh.read().strip() or 0) or None
            except ValueError:
                pid = None
            fh.close()
            raise InstanceLockError(pid)
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        self._fh = fh

    def release(self) -> None:
        if self._fh is not None:
            try:
                _unlock(self._fh)
            except OSError:
                pass
            finally:
                self._fh.close()
                self._fh = None


# --------------------------------------------------------------------------
# Small JSON helpers
# --------------------------------------------------------------------------


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


_warned_paths: set = set()


def _write_json(path: Path, data) -> bool:
    """Atomically write compact JSON. Never raises; warns once per file on
    failure (a silent failure would lose resume positions unnoticed)."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError as exc:
        if str(path) not in _warned_paths:
            _warned_paths.add(str(path))
            print(f"warning: could not save {path}: {exc}", file=sys.stderr)
        return False


# --------------------------------------------------------------------------
# Learned preferences / per-bot profile / query aliases
# --------------------------------------------------------------------------

MAX_ALIASES = 200


class PrefsStore:
    """Things tg-mpv learns over time (``prefs.json``):

    * per-bot profile: how long the bot usually takes to send something
      useful, the shape of its replies and which button labels turned out
      to be "load more";
    * per-series intro offset: the start time you picked last time;
    * query aliases: a rewritten query that worked for an original one.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        data = _read_json(path, {})
        self._data: dict = data if isinstance(data, dict) else {}

    def _save(self) -> None:
        _write_json(self._path, self._data)

    # ---- bot profile ----
    def bot_profile(self, bot: str) -> dict:
        return dict(self._data.get("bots", {}).get(bot.lower(), {}))

    def update_bot_profile(self, bot: str, **fields) -> None:
        bots = self._data.setdefault("bots", {})
        prof = bots.setdefault(bot.lower(), {})
        for k, v in fields.items():
            if v is not None:
                prof[k] = v
        self._save()

    def add_load_more_text(self, bot: str, text: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        prof = self._data.setdefault("bots", {}).setdefault(bot.lower(), {})
        texts = prof.setdefault("load_more_texts", [])
        if text not in texts:
            texts.append(text)
            self._save()

    # ---- series intro offsets ----
    def series_start(self, series_key: str) -> Optional[int]:
        value = self._data.get("series_start", {}).get(series_key)
        return int(value) if isinstance(value, (int, float)) and value > 0 else None

    def set_series_start(self, series_key: str, seconds: int) -> None:
        if not series_key:
            return
        self._data.setdefault("series_start", {})[series_key] = int(seconds)
        self._save()

    # ---- query aliases ----
    def alias(self, query: str) -> Optional[str]:
        return self._data.get("aliases", {}).get(query.strip().lower())

    def set_alias(self, original: str, working: str) -> None:
        orig, work = original.strip().lower(), working.strip()
        if not orig or orig == work.lower():
            return
        aliases = self._data.setdefault("aliases", {})
        aliases[orig] = work
        while len(aliases) > MAX_ALIASES:
            aliases.pop(next(iter(aliases)))
        self._save()


# --------------------------------------------------------------------------
# Catalog: every video we have seen, so it can be reopened without a search
# --------------------------------------------------------------------------

MAX_CATALOG = 500


class Catalog:
    """Remembers (chat_id, message_id) of seen videos (``catalog.json``).

    Messages from the bot stay in the chat, so a video can be fetched again
    later with ``client.get_messages`` -- no search needed. If the bot
    deleted the message the fetch simply fails and the caller falls back to
    a normal search.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        data = _read_json(path, {})
        self._entries: dict[str, dict] = data if isinstance(data, dict) else {}

    def add_many(self, media_list) -> None:
        now = time.time()
        changed = False
        for m in media_list:
            key = str(getattr(m.document, "id", None) or f"msg{m.message_id}")
            old = self._entries.get(key)
            if old is None or old.get("message_id") != m.message_id:
                changed = True
            self._entries[key] = {
                "name": m.name,
                "chat_id": m.chat_id,
                "message_id": m.message_id,
                "size": m.size,
                "updated": now if old is None or changed else old.get("updated", now),
            }
        if len(self._entries) > MAX_CATALOG:
            keep = sorted(self._entries.items(), key=lambda kv: kv[1].get("updated", 0), reverse=True)
            self._entries = dict(keep[:MAX_CATALOG])
            changed = True
        if changed:
            _write_json(self._path, self._entries)

    def get(self, key: str) -> Optional[dict]:
        entry = self._entries.get(key)
        return dict(entry, key=key) if entry else None

    def find_next(self, name: str) -> Optional[dict]:
        """Catalog entry for the episode after the one called `name`."""
        from .media import episode_tag, find_next_episode_by_name

        tag = episode_tag(name)
        if tag is None:
            return None
        items = list(self._entries.items())
        idx = find_next_episode_by_name(name, tag, [v.get("name", "") for _, v in items])
        if idx is None:
            return None
        key, value = items[idx]
        return dict(value, key=key)
