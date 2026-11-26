"""Media detection and metadata extraction for Telegram messages.

Prefers MIME type and Telegram's own media attributes over filename
extensions, per the design requirement that filenames are not authoritative.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from telethon.tl.types import (
    Message,
    DocumentAttributeFilename,
    DocumentAttributeVideo,
    MessageMediaDocument,
)

# MIME type prefixes/values we consider "video" even if wrapped in a generic
# Document. Telegram videos sent as documents commonly use these.
VIDEO_MIME_PREFIXES = ("video/",)
VIDEO_MIME_EXTRA = {
    "application/x-matroska",  # some clients mislabel .mkv this way
}


@dataclass(frozen=True)
class MediaInfo:
    """Normalized, playable-media metadata extracted from a Telegram message."""

    message_id: int
    chat_id: int
    document: object  # telethon Document (kept generic to avoid tight coupling)
    mime: str
    name: str
    size: int
    duration: Optional[float] = None
    width: Optional[int] = None
    height: Optional[int] = None
    caption: str = ""

    @property
    def label(self) -> str:
        """Human-friendly one-line label for CLI menus."""
        parts = [self.name]
        if self.width and self.height:
            parts.append(f"{self.width}x{self.height}")
        if self.duration:
            parts.append(_format_duration(self.duration))
        return " | ".join(parts)

    @property
    def size_human(self) -> str:
        return _format_size(self.size)


def _format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0:
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} {unit}"
        size /= 1024.0
    return f"{size:.1f} PB"


def _format_duration(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:d}:{s:02d}"


def _is_video_mime(mime: str | None) -> bool:
    if not mime:
        return False
    mime = mime.lower()
    return mime.startswith(VIDEO_MIME_PREFIXES) or mime in VIDEO_MIME_EXTRA


def extract_media_info(message: Message) -> Optional[MediaInfo]:
    """Inspect a Telethon message and return MediaInfo if it contains a
    playable video (native video message or a document that is a video).

    Returns None if the message has no playable video media.
    """
    if message is None or message.media is None:
        return None

    media = message.media
    if not isinstance(media, MessageMediaDocument) or media.document is None:
        return None

    document = media.document
    mime = getattr(document, "mime_type", None) or ""
    size = getattr(document, "size", 0) or 0

    filename = None
    duration = None
    width = None
    height = None

    for attr in getattr(document, "attributes", []) or []:
        if isinstance(attr, DocumentAttributeFilename):
            filename = attr.file_name
        elif isinstance(attr, DocumentAttributeVideo):
            duration = attr.duration
            width = attr.w
            height = attr.h

    is_video = _is_video_mime(mime) or (
        width is not None and height is not None and duration is not None
    )
    if not is_video:
        return None

    caption = (getattr(message, "message", "") or "").strip()
    caption_name = caption.splitlines()[0].strip() if caption else ""
    name = filename or caption_name or f"video_{message.id}.mp4"
    if not mime:
        mime = _guess_mime_from_name(name)

    return MediaInfo(
        message_id=message.id,
        chat_id=message.chat_id,
        document=document,
        mime=mime,
        name=name,
        size=size,
        duration=duration,
        width=width,
        height=height,
        caption=caption,
    )


def _guess_mime_from_name(name: str) -> str:
    """Fallback MIME guess used only when Telegram provides no mime_type at
    all (rare). Extension is never trusted over an actual mime_type."""
    lowered = name.lower()
    if lowered.endswith((".mkv",)):
        return "video/x-matroska"
    if lowered.endswith((".webm",)):
        return "video/webm"
    if lowered.endswith((".mov",)):
        return "video/quicktime"
    if lowered.endswith((".avi",)):
        return "video/x-msvideo"
    return "video/mp4"


# --------------------------------------------------------------------------
# Subtitles
# --------------------------------------------------------------------------

SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt", ".sub")
SUBTITLE_MIMES = {
    "application/x-subrip",
    "text/x-subrip",
    "text/vtt",
    "text/x-ssa",
    "application/x-subtitle",
}
MAX_SUBTITLE_BYTES = 5 * 1024 * 1024


@dataclass(frozen=True)
class SubtitleInfo:
    """A subtitle file attached to a Telegram message."""

    message_id: int
    document: object
    name: str
    size: int


def extract_subtitle_info(message: Message) -> Optional[SubtitleInfo]:
    """Return SubtitleInfo if `message` carries a small subtitle document."""
    if message is None or message.media is None:
        return None
    media = message.media
    if not isinstance(media, MessageMediaDocument) or media.document is None:
        return None
    document = media.document
    mime = (getattr(document, "mime_type", None) or "").lower()
    size = getattr(document, "size", 0) or 0
    filename = None
    for attr in getattr(document, "attributes", []) or []:
        if isinstance(attr, DocumentAttributeFilename):
            filename = attr.file_name
    if not filename:
        return None
    is_sub = filename.lower().endswith(SUBTITLE_EXTENSIONS) or mime in SUBTITLE_MIMES
    if not is_sub or size > MAX_SUBTITLE_BYTES:
        return None
    return SubtitleInfo(message_id=message.id, document=document, name=filename, size=size)


# --------------------------------------------------------------------------
# Episode / resolution helpers (used for "next episode" and filtering)
# --------------------------------------------------------------------------

_EPISODE_RE = re.compile(r"s(\d{1,2})\s*[ ._-]?\s*e(\d{1,3})", re.IGNORECASE)
_EPISODE_ALT_RE = re.compile(r"\b(\d{1,2})x(\d{1,3})\b", re.IGNORECASE)


def episode_tag(text: str) -> Optional[tuple[int, int]]:
    """Extract (season, episode) from text like 'Mr.Robot S04E13' or '4x13'."""
    if not text:
        return None
    m = _EPISODE_RE.search(text) or _EPISODE_ALT_RE.search(text)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def media_title_text(info: "MediaInfo") -> str:
    return f"{info.name} {info.caption}"


def media_episode(info: "MediaInfo") -> Optional[tuple[int, int]]:
    return episode_tag(info.name) or episode_tag(info.caption)


def series_key_from_name(name: str) -> str:
    """Show title with the episode tag removed, for same-series matching."""
    base = name or ""
    m = _EPISODE_RE.search(base) or _EPISODE_ALT_RE.search(base)
    if m:
        base = base[: m.start()]
    return re.sub(r"[^\w]+", "", base).lower()


def _series_key(info: "MediaInfo") -> str:
    return series_key_from_name(info.name)


def find_next_episode(current: "MediaInfo", pool: list["MediaInfo"]) -> Optional["MediaInfo"]:
    """Find the next episode of `current` inside `pool` (same season, then
    first episode of the following season). Returns None if not found."""
    cur = media_episode(current)
    if cur is None:
        return None
    key = _series_key(current)
    season, ep = cur
    candidates = [
        m for m in pool if m is not current and _series_key(m) == key and media_episode(m)
    ]
    for wanted in ((season, ep + 1), (season + 1, 1)):
        matches = [m for m in candidates if media_episode(m) == wanted]
        if matches:
            # Prefer the same resolution bucket as the current video.
            same = [m for m in matches if resolution_bucket(m) == resolution_bucket(current)]
            return (same or matches)[0]
    return None


_RES_BUCKETS = (2160, 1440, 1080, 720, 480, 360, 240)


def resolution_bucket(info: "MediaInfo") -> Optional[int]:
    """Map a video's dimensions to a nominal resolution (1080, 720, ...)."""
    w, h = info.width or 0, info.height or 0
    if not w and not h:
        return None
    for b in _RES_BUCKETS:
        if h >= b * 0.9 or w >= b * 16 / 9 * 0.9:
            return b
    return _RES_BUCKETS[-1]


def matches_filter(info: "MediaInfo", text: str) -> bool:
    """Case-insensitive filter. `1080p`/`720p` match by resolution (or by
    text in the name/caption); everything else is a substring match against
    the name and caption. Several space-separated terms must all match."""
    terms = [t for t in (text or "").lower().split() if t]
    haystack = media_title_text(info).lower()
    for term in terms:
        res = re.fullmatch(r"(\d{3,4})p", term)
        if res:
            if resolution_bucket(info) == int(res.group(1)) or term in haystack:
                continue
            return False
        if term not in haystack:
            return False
    return True


def find_next_episode_by_name(name: str, season_episode: tuple[int, int], names: list[str]) -> Optional[int]:
    """Index in `names` of the episode following `season_episode` of the same
    series as `name` (same season first, then the next season's first)."""
    key = series_key_from_name(name)
    season, ep = season_episode
    for wanted in ((season, ep + 1), (season + 1, 1)):
        for i, candidate in enumerate(names):
            if series_key_from_name(candidate) == key and episode_tag(candidate) == wanted:
                return i
    return None
