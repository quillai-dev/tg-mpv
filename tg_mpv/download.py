"""Save a video from Telegram to disk (instead of streaming it to mpv).

* Written to ``<name>.part`` and renamed when complete, so a half-finished
  file is never mistaken for a finished one.
* **Resumable**: running the same download again continues the ``.part``.
* Never overwrites a different existing file (``name (1).mp4`` is used).
* Checks free disk space first; shows progress, speed and time left.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Callable, Optional

from .media import MediaInfo
from .platform_utils import safe_filename
from .stream import TelegramMediaStreamer

PART_SUFFIX = ".part"
PROGRESS_INTERVAL_SECS = 0.5


class DownloadError(Exception):
    """A download cannot start (for example, not enough disk space)."""


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} GB"  # pragma: no cover


def human_time(seconds: float) -> str:
    seconds = int(max(0, seconds))
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def target_name(media: MediaInfo) -> str:
    """A file name that is valid on every OS, with an extension."""
    name = safe_filename(media.name, f"video-{media.message_id}")
    if not os.path.splitext(name)[1]:
        name += ".mp4"
    return name


def plan_paths(dest_dir: Path, media: MediaInfo) -> tuple[Path, Path, bool]:
    """Return (final path, part path, already_complete).

    * the file already exists with the right size -> already complete
    * it exists with another size -> pick a free ``name (N).ext``
    * otherwise the plain name
    """
    final = dest_dir / target_name(media)
    if final.exists():
        if media.size and final.stat().st_size == media.size:
            return final, final.with_name(final.name + PART_SUFFIX), True
        stem, ext = os.path.splitext(final.name)
        n = 1
        while True:
            candidate = dest_dir / f"{stem} ({n}){ext}"
            part = candidate.with_name(candidate.name + PART_SUFFIX)
            if not candidate.exists():
                # keep resuming a numbered part file if one exists
                return candidate, part, False
            if media.size and candidate.stat().st_size == media.size:
                return candidate, part, True
            n += 1
    return final, final.with_name(final.name + PART_SUFFIX), False


def resume_offset(part: Path, chunk_size: int, size: int) -> int:
    """Where to continue a partial file: its size rounded down to a whole
    chunk (Telegram downloads are chunk-aligned). 0 if it cannot be used."""
    if not part.exists():
        return 0
    have = part.stat().st_size
    if have >= size or have <= 0:
        return 0
    return have - (have % chunk_size)


def check_disk_space(dest_dir: Path, needed: int) -> None:
    free = shutil.disk_usage(dest_dir).free
    if needed > free:
        raise DownloadError(
            f"Not enough free disk space in {dest_dir}: need {human_size(needed)}, "
            f"have {human_size(free)}."
        )


async def download_media(
    client,
    media: MediaInfo,
    dest_dir: Path,
    chunk_size: int,
    say: Callable[[str], None] = print,
    progress: Optional[Callable[[str], None]] = None,
    clock: Callable[[], float] = time.monotonic,
) -> Optional[Path]:
    """Download `media` into `dest_dir`. Returns the final path (None if the
    download was interrupted -- the ``.part`` file is kept for resuming)."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    final, part, complete = plan_paths(dest_dir, media)
    if complete:
        say(f"Already downloaded: {final}")
        return final

    offset = resume_offset(part, chunk_size, media.size)
    if part.exists() and offset == 0:
        part.unlink()  # unusable leftovers
    needed = media.size - offset
    check_disk_space(dest_dir, needed)

    if offset:
        say(f"Resuming from {human_size(offset)} of {human_size(media.size)}")
    say(f"Downloading to {final}")

    write = progress or (lambda line: print(line, end="", flush=True))
    streamer = TelegramMediaStreamer(client, media, chunk_size)
    started = last = clock()
    done = offset
    fetched = 0
    try:
        mode = "r+b" if offset else "wb"
        with open(part, mode) as fh:
            if offset:
                fh.seek(offset)
                fh.truncate()
            if offset < media.size:
                async for chunk in streamer.iter_range(offset, media.size):
                    fh.write(chunk)
                    done += len(chunk)
                    fetched += len(chunk)
                    now = clock()
                    if now - last >= PROGRESS_INTERVAL_SECS:
                        last = now
                        speed = fetched / max(now - started, 1e-6)
                        left = (media.size - done) / speed if speed else 0
                        write(
                            f"\r  {done * 100 // max(media.size, 1):3d}%  "
                            f"{human_size(done)} / {human_size(media.size)}  "
                            f"{human_size(speed)}/s  ETA {human_time(left)}   "
                        )
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        write("\n")
        say(f"Interrupted. Run the same command again to resume ({part.name}).")
        raise
    write("\n")

    if part.stat().st_size != media.size:
        say(f"Download incomplete ({human_size(part.stat().st_size)} of {human_size(media.size)}); "
            "run it again to resume.")
        return None
    os.replace(part, final)
    say(f"Saved: {final}")
    return final
