import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from tg_mpv.server import STREAM_PATH, StreamServer


class FakeStreamer:
    """A minimal stand-in for TelegramMediaStreamer, backed by an in-memory
    buffer, so HTTP-layer behavior can be tested without any real Telegram
    connection."""

    def __init__(self, data: bytes, mime: str = "video/mp4"):
        self._data = data
        self.mime = mime

    @property
    def size(self) -> int:
        return len(self._data)

    async def iter_range(self, start: int, end: int):
        # Yield in a couple of chunks to exercise streaming, not just a
        # single blob.
        step = 7
        pos = start
        while pos < end:
            nxt = min(pos + step, end)
            yield self._data[pos:nxt]
            pos = nxt


@pytest.fixture
def data():
    return bytes(range(256)) * 100  # 25,600 bytes


async def _make_client(streamer):
    server = StreamServer(host="127.0.0.1", port=0, streamer=streamer)
    # Reuse StreamServer's own route wiring by building the aiohttp app the
    # same way `start()` does, but drive it through aiohttp's test utils
    # instead of a real TCP bind for speed/determinism.
    app = web.Application()
    app.router.add_route("GET", STREAM_PATH, server._handle)
    app.router.add_route("HEAD", STREAM_PATH, server._handle)
    test_server = TestServer(app)
    client = TestClient(test_server)
    await client.start_server()
    return client


@pytest.mark.asyncio
async def test_full_get_returns_200(data):
    client = await _make_client(FakeStreamer(data))
    try:
        resp = await client.get(STREAM_PATH)
        assert resp.status == 200
        assert resp.headers["Accept-Ranges"] == "bytes"
        assert resp.headers["Content-Length"] == str(len(data))
        body = await resp.read()
        assert body == data
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_head_request(data):
    client = await _make_client(FakeStreamer(data))
    try:
        resp = await client.head(STREAM_PATH)
        assert resp.status == 200
        assert resp.headers["Content-Length"] == str(len(data))
        body = await resp.read()
        assert body == b""
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_range_request_returns_206(data):
    client = await _make_client(FakeStreamer(data))
    try:
        resp = await client.get(STREAM_PATH, headers={"Range": "bytes=100-199"})
        assert resp.status == 206
        assert resp.headers["Content-Range"] == f"bytes 100-199/{len(data)}"
        assert resp.headers["Content-Length"] == "100"
        body = await resp.read()
        assert body == data[100:200]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_suffix_range_request(data):
    client = await _make_client(FakeStreamer(data))
    try:
        resp = await client.get(STREAM_PATH, headers={"Range": "bytes=-100"})
        assert resp.status == 206
        body = await resp.read()
        assert body == data[-100:]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_open_ended_range(data):
    client = await _make_client(FakeStreamer(data))
    try:
        resp = await client.get(STREAM_PATH, headers={"Range": "bytes=25000-"})
        assert resp.status == 206
        body = await resp.read()
        assert body == data[25000:]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_out_of_range_returns_416(data):
    client = await _make_client(FakeStreamer(data))
    try:
        resp = await client.get(STREAM_PATH, headers={"Range": f"bytes={len(data) + 100}-"})
        assert resp.status == 416
        assert resp.headers["Content-Range"] == f"bytes */{len(data)}"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_malformed_range_returns_400(data):
    client = await _make_client(FakeStreamer(data))
    try:
        resp = await client.get(STREAM_PATH, headers={"Range": "bytes=abc-def"})
        assert resp.status == 400
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_content_type_matches_mime(data):
    client = await _make_client(FakeStreamer(data, mime="video/x-matroska"))
    try:
        resp = await client.get(STREAM_PATH)
        assert resp.headers["Content-Type"] == "video/x-matroska"
    finally:
        await client.close()


class SlowStreamer(FakeStreamer):
    """Yields many chunks slowly so the client can hang up mid-stream."""

    async def iter_range(self, start: int, end: int):
        import asyncio

        pos = start
        while pos < end:
            nxt = min(pos + 1000, end)
            yield self._data[pos:nxt]
            pos = nxt
            await asyncio.sleep(0.01)


class FailingStreamer(FakeStreamer):
    async def iter_range(self, start: int, end: int):
        yield self._data[start:start + 10]
        raise ConnectionError("telegram went away")


@pytest.mark.asyncio
async def test_client_hanging_up_mid_stream_prints_no_error(caplog):
    """mpv aborts requests whenever it seeks or exits: that must be silent."""
    import asyncio
    import logging

    big = bytes(range(256)) * 2000
    caplog.set_level(logging.DEBUG)
    logging.getLogger("aiohttp.server").setLevel(logging.NOTSET)
    server = StreamServer(host="127.0.0.1", port=0, streamer=SlowStreamer(big))
    url = await server.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", int(url.rsplit(":", 1)[1].split("/")[0]))
        writer.write(f"GET {STREAM_PATH} HTTP/1.1\r\nHost: x\r\nRange: bytes=0-\r\n\r\n".encode())
        await writer.drain()
        await reader.read(2000)  # some data has arrived...
        writer.transport.abort()  # ...and the player hangs up
        await asyncio.sleep(0.3)
    finally:
        await server.stop()
    errors = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert not errors, [r.getMessage() for r in errors]


@pytest.mark.asyncio
async def test_real_streaming_failure_is_reported_once_and_drops_connection(caplog):
    import logging

    import aiohttp

    caplog.set_level(logging.WARNING)
    client = await _make_client(FailingStreamer(bytes(range(256)) * 10))
    try:
        with pytest.raises(aiohttp.ClientError):
            resp = await client.get(STREAM_PATH)
            await resp.read()  # truncated body -> payload error
    finally:
        await client.close()
    warnings = [r for r in caplog.records if r.name == "tg_mpv.server" and r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "telegram went away" in warnings[0].getMessage()
