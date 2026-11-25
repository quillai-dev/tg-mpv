"""Media detection and metadata extraction for Telegram messages.

Prefers MIME type and Telegram's own media attributes over filename
extensions, per the design requirement that filenames are not authoritative.
"""

from __future__ import annotations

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
