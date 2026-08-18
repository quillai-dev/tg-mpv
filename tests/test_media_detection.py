from types import SimpleNamespace

from telethon.tl.types import (
    Document,
    DocumentAttributeFilename,
    DocumentAttributeVideo,
    MessageMediaDocument,
    PeerUser,
)

from tg_mpv.media import extract_media_info


def _make_document(mime, size, attributes):
    return Document(
        id=1,
        access_hash=0,
        file_reference=b"",
        date=None,
        mime_type=mime,
        size=size,
        dc_id=1,
        attributes=attributes,
    )


def _make_message(media=None, text=""):
    # A minimal stand-in with just the attributes extract_media_info reads.
    return SimpleNamespace(id=42, chat_id=100, media=media, message=text, buttons=None)


def test_video_message_detected():
    doc = _make_document(
        "video/mp4",
        123456,
        [
            DocumentAttributeFilename(file_name="Movie.mp4"),
            DocumentAttributeVideo(duration=120.0, w=1920, h=1080, supports_streaming=True),
        ],
    )
    msg = _make_message(media=MessageMediaDocument(document=doc))
    info = extract_media_info(msg)
    assert info is not None
    assert info.mime == "video/mp4"
    assert info.name == "Movie.mp4"
    assert info.width == 1920
    assert info.height == 1080
    assert info.duration == 120.0
    assert info.size == 123456


def test_document_video_by_mime_detected():
    doc = _make_document(
        "video/x-matroska",
        999,
        [DocumentAttributeFilename(file_name="Movie.mkv")],
    )
    msg = _make_message(media=MessageMediaDocument(document=doc))
    info = extract_media_info(msg)
    assert info is not None
    assert info.mime == "video/x-matroska"
    assert info.name == "Movie.mkv"


def test_non_video_document_ignored():
    doc = _make_document(
        "application/pdf",
        500,
        [DocumentAttributeFilename(file_name="notes.pdf")],
    )
    msg = _make_message(media=MessageMediaDocument(document=doc))
    info = extract_media_info(msg)
    assert info is None


def test_text_message_has_no_media():
    msg = _make_message(media=None, text="hello world")
    info = extract_media_info(msg)
    assert info is None


def test_video_detected_via_attribute_even_without_video_mime():
    # Some bots send video with a generic mime type but proper video
    # attributes; we should still recognize it as playable.
    doc = _make_document(
        "application/octet-stream",
        4096,
        [
            DocumentAttributeFilename(file_name="clip.bin"),
            DocumentAttributeVideo(duration=5.0, w=640, h=480, supports_streaming=False),
        ],
    )
    msg = _make_message(media=MessageMediaDocument(document=doc))
    info = extract_media_info(msg)
    assert info is not None
    assert info.width == 640
    assert info.height == 480
