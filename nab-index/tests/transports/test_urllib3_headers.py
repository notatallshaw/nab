"""Exercise header framing through urllib3's real parser, pools and retries."""

from __future__ import annotations

import http.client
import io
import socket
from collections.abc import Iterator
from contextlib import aclosing
from pathlib import Path
from unittest.mock import patch

import anyio
import pytest
import urllib3

from nab_index.cache import OnDiskCache
from nab_index.errors import HttpError
from nab_index.http._retry_limits import MAX_RETRIES
from nab_index.http.urllib3 import (
    Urllib3AsyncTransport,
    _FinalStatusResponse,
    _HTTPConnection,
    _HTTPSConnection,
)
from nab_index.simple.cached import CachedAsyncSimpleClient

pytestmark = pytest.mark.anyio

METADATA = b"Metadata-Version: 2.1\nName: demo\nVersion: 1.0\nRequires-Dist: leaf\n"
COMPLETE = (
    b"HTTP/1.1 200 OK\r\nContent-Length: "
    + str(len(METADATA)).encode()
    + b"\r\n\r\n"
    + METADATA
)
INCOMPLETE = [
    pytest.param(b"HTTP/1.1 200 OK\r\n", id="status-only"),
    pytest.param(b"HTTP/1.1 200 OK\r\nContent-Type: text/", id="partial-header"),
    pytest.param(
        b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n", id="missing-terminator"
    ),
]
INFORMATIONAL = [
    pytest.param(b"", id="final-only"),
    pytest.param(b"HTTP/1.1 100 Continue\r\n\r\n", id="continue"),
    pytest.param(b"HTTP/1.1 103 Early Hints\r\n\r\n", id="early-hints"),
]


class _WireSocket:
    """Replace socket IO with a tracked byte stream, leaving HTTP parsing intact."""

    def __init__(self, response: bytes) -> None:
        self.reader = io.BytesIO(response)

    def makefile(self, mode: str) -> io.BytesIO:
        return self.reader

    def settimeout(self, timeout: float | None) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        pass

    def close(self) -> None:
        pass


@pytest.fixture
def wire_sockets(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[_WireSocket]]:
    """Serve queued responses through both pool types without opening sockets."""
    sockets: list[_WireSocket] = []

    def connect(connection: _HTTPConnection | _HTTPSConnection) -> None:
        monkeypatch.setattr(connection, "sock", sockets.pop(0))
        connection.is_verified = True

    monkeypatch.setattr(_HTTPConnection, "connect", connect)
    monkeypatch.setattr(_HTTPSConnection, "connect", connect)
    with patch("nab_index.http.urllib3.time.sleep"):
        yield sockets


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("informational", INFORMATIONAL)
@pytest.mark.parametrize("incomplete", INCOMPLETE)
async def test_header_eof_recovers_before_caching_metadata(
    tmp_path: Path,
    wire_sockets: list[_WireSocket],
    scheme: str,
    informational: bytes,
    incomplete: bytes,
) -> None:
    responses = [_WireSocket(informational + incomplete), _WireSocket(COMPLETE)]
    wire_sockets.extend(responses)
    index_url = f"{scheme}://index.example/simple/"
    metadata_url = index_url + "demo/demo-1.0-py3-none-any.whl.metadata"
    cache = OnDiskCache(tmp_path, index_url)

    async with CachedAsyncSimpleClient(Urllib3AsyncTransport(), cache) as client:
        fetched = await client.get_metadata_text("demo", "1.0", metadata_url)
        cached = await client.get_metadata_text("demo", "1.0", metadata_url)

    assert fetched == cached == METADATA.decode()

    assert not wire_sockets
    assert cache.get_metadata("demo", metadata_url) == METADATA.decode()
    assert all(response.reader.closed for response in responses)


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("informational", INFORMATIONAL)
@pytest.mark.parametrize("incomplete", INCOMPLETE)
async def test_persistent_header_eof_does_not_publish_metadata(
    tmp_path: Path,
    wire_sockets: list[_WireSocket],
    scheme: str,
    informational: bytes,
    incomplete: bytes,
) -> None:
    attempts = 2 * (MAX_RETRIES + 1)
    responses = [_WireSocket(informational + incomplete) for _ in range(attempts)]
    wire_sockets.extend(responses)
    index_url = f"{scheme}://index.example/simple/"
    metadata_url = index_url + "demo/demo-1.0-py3-none-any.whl.metadata"
    cache = OnDiskCache(tmp_path, index_url)

    async with CachedAsyncSimpleClient(Urllib3AsyncTransport(), cache) as client:
        for _ in range(2):
            with pytest.raises(HttpError) as error:
                await client.get_metadata_text("demo", "1.0", metadata_url)

            retry_error = error.value.__cause__
            assert isinstance(retry_error, urllib3.exceptions.MaxRetryError)
            reason = retry_error.reason
            assert isinstance(reason, urllib3.exceptions.ProtocolError)
            assert isinstance(reason.args[1], http.client.IncompleteRead)

            assert cache.get_metadata("demo", metadata_url) is None

    cached_files = [
        path async for path in anyio.Path(tmp_path).rglob("*") if await path.is_file()
    ]
    assert not cached_files
    assert not wire_sockets
    assert all(response.reader.closed for response in responses)


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize(
    ("raw", "status", "body"),
    [
        pytest.param(COMPLETE, 200, METADATA, id="length"),
        pytest.param(
            b"HTTP/1.1 200 OK\r\n\r\n" + METADATA, 200, METADATA, id="close-delimited"
        ),
        pytest.param(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
            + f"{len(METADATA):x}\r\n".encode()
            + METADATA
            + b"\r\n0\r\n\r\n",
            200,
            METADATA,
            id="chunked",
        ),
        pytest.param(
            b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n", 200, b"", id="empty-length"
        ),
        pytest.param(b"HTTP/1.1 200 OK\r\n\r\n", 200, b"", id="empty-close-delimited"),
        pytest.param(
            b"HTTP/1.1 304 Not Modified\r\nContent-Length: 64\r\n\r\n",
            304,
            b"",
            id="304",
        ),
        pytest.param(COMPLETE.replace(b"\r\n", b"\n"), 200, METADATA, id="lf-only"),
        pytest.param(
            b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 103 Early Hints\r\n\r\n" + COMPLETE,
            200,
            METADATA,
            id="informational",
        ),
    ],
)
async def test_complete_headers_preserve_response_body(
    wire_sockets: list[_WireSocket], scheme: str, raw: bytes, status: int, body: bytes
) -> None:
    response = _WireSocket(raw)
    wire_sockets.append(response)

    async with aclosing(Urllib3AsyncTransport()) as transport:
        result = await transport.get(f"{scheme}://index.example/demo.metadata")

    assert result.status_code == status
    assert result.content == body
    assert not wire_sockets
    assert response.reader.closed


@pytest.mark.parametrize("scheme", ["http", "https"])
async def test_invalid_status_closes_header_stream(
    wire_sockets: list[_WireSocket], scheme: str
) -> None:
    responses = [_WireSocket(b"not HTTP\r\n\r\n") for _ in range(MAX_RETRIES + 1)]
    wire_sockets.extend(responses)

    async with aclosing(Urllib3AsyncTransport()) as transport:
        with pytest.raises(HttpError) as error:
            await transport.get(f"{scheme}://index.example/demo.metadata")

        retry_error = error.value.__cause__
        assert isinstance(retry_error, urllib3.exceptions.MaxRetryError)
        reason = retry_error.reason
        assert isinstance(reason, urllib3.exceptions.ProtocolError)
        assert isinstance(reason.args[1], http.client.BadStatusLine)

    assert not wire_sockets
    assert all(response.reader.closed for response in responses)


def test_begin_again_preserves_body_reader() -> None:
    reader, writer = socket.socketpair()
    with reader, writer:
        writer.sendall(COMPLETE)
        writer.shutdown(socket.SHUT_WR)

        with _FinalStatusResponse(reader) as response:
            stream = response.fp
            response.begin()
            response.begin()

            assert response.fp is stream
            assert response.read() == METADATA

    assert stream.closed
