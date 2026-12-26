"""Exercise httpx2's real client with an in-memory network transport."""

from __future__ import annotations

import asyncio
import gzip
import ssl
from collections.abc import Callable
from contextlib import aclosing
from types import SimpleNamespace

import httpx2
import pytest
import truststore

from nab_index.errors import HttpError
from nab_index.http import _httpx
from nab_index.http._retry_limits import MAX_REDIRECTS, MAX_RETRIES
from nab_index.http._wire import USER_AGENT
from nab_index.http.httpx2 import Httpx2AsyncTransport
from nab_index.http.transport import IDENTITY_HEADERS
from nab_index.simple.client import AsyncSimpleClient

pytestmark = pytest.mark.anyio

Httpx2TransportFactory = Callable[
    [Callable[[httpx2.Request], httpx2.Response]], Httpx2AsyncTransport
]


@pytest.fixture
def connect(
    monkeypatch: pytest.MonkeyPatch,
) -> Httpx2TransportFactory:
    """Attach a request handler while preserving real client configuration."""
    client_type = httpx2.AsyncClient

    def make(
        handler: Callable[[httpx2.Request], httpx2.Response],
    ) -> Httpx2AsyncTransport:
        def client(
            *,
            http2: bool,
            follow_redirects: bool,
            max_redirects: int,
            verify: ssl.SSLContext,
        ) -> httpx2.AsyncClient:
            assert http2
            assert follow_redirects
            assert max_redirects == MAX_REDIRECTS
            assert isinstance(verify, truststore.SSLContext)

            return client_type(
                http2=http2,
                follow_redirects=follow_redirects,
                max_redirects=max_redirects,
                verify=verify,
                transport=httpx2.MockTransport(handler),
            )

        monkeypatch.setattr(httpx2, "AsyncClient", client)
        return Httpx2AsyncTransport()

    return make


def _response(
    status: int = 200, body: bytes = b"ok", headers: dict[str, str] | None = None
) -> httpx2.Response:
    """Return an unread response so the adapter must consume the raw stream."""
    return httpx2.Response(status, stream=httpx2.ByteStream(body), headers=headers)


async def test_response_and_redirect(connect: Httpx2TransportFactory) -> None:
    requests: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if request.url.path == "/":
            return _response(302, headers={"Location": "/final"})
        return _response(body=b'{"ok":true}', headers={"ETag": "abc"})

    async with aclosing(connect(handle)) as transport:
        response = await transport.get("https://example.com/")

    assert response.status_code == 200
    assert response.url == "https://example.com/final"
    assert response.headers["etag"] == "abc"
    assert response.content == b'{"ok":true}'
    assert response.text == '{"ok":true}'
    response.raise_for_status()
    assert len(requests) == 2
    assert requests[0].headers["User-Agent"] == USER_AGENT
    assert requests[0].headers["Accept-Encoding"] == "gzip"


@pytest.mark.parametrize(
    "status", [408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 527]
)
async def test_status_retry(
    connect: Httpx2TransportFactory, httpx_delays: list[float], status: int
) -> None:
    replies = iter([_response(status, headers={"Retry-After": "1"}), _response()])

    async with aclosing(connect(lambda request: next(replies))) as transport:
        assert (await transport.get("https://example.com/")).status_code == 200

    assert httpx_delays == [1.0]


@pytest.mark.parametrize("status", [304, 404, 503])
async def test_final_status_body(
    connect: Httpx2TransportFactory, httpx_delays: list[float], status: int
) -> None:
    requests: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return _response(status)

    async with aclosing(connect(handle)) as transport:
        response = await transport.get("https://example.com/")

    assert response.status_code == status
    assert response.content == b"ok"
    if status >= 400:
        with pytest.raises(HttpError, match=f"HTTP {status}"):
            response.raise_for_status()
    else:
        response.raise_for_status()

    expected = MAX_RETRIES if status == 503 else 0
    assert len(httpx_delays) == expected
    assert len(requests) == expected + 1


async def test_close_during_backoff_prevents_the_next_request(
    connect: Httpx2TransportFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return _response(503)

    transport = connect(handle)

    async def close(_delay: float) -> None:
        await transport.aclose()

    monkeypatch.setattr(_httpx, "asyncio", SimpleNamespace(sleep=close))

    with pytest.raises(HttpError) as caught:
        await transport.get("https://example.com/")

    assert isinstance(caught.value.__cause__, RuntimeError)
    assert str(caught.value.__cause__) == "HTTP transport is closed"
    assert len(requests) == 1


@pytest.mark.parametrize("recover", [True, False])
@pytest.mark.parametrize("failure", ["connection", "gzip"])
async def test_retry_failures(
    connect: Httpx2TransportFactory,
    httpx_delays: list[float],
    recover: bool,
    failure: str,
) -> None:
    calls = 0

    def handle(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        if recover and calls == 2:
            return _response(
                body=gzip.compress(b"ok"), headers={"Content-Encoding": "gzip"}
            )
        if failure == "connection":
            raise httpx2.ConnectError("connection lost")
        return _response(
            body=gzip.compress(b"ok")[:-4], headers={"Content-Encoding": "gzip"}
        )

    async with aclosing(connect(handle)) as transport:
        if recover:
            assert (await transport.get("https://example.com/")).content == b"ok"
        else:
            with pytest.raises(HttpError, match=r"GET https://example\.com/ failed"):
                await transport.get("https://example.com/")

    assert calls == (2 if recover else MAX_RETRIES + 1)
    assert len(httpx_delays) == calls - 1


@pytest.mark.parametrize("attribute", ["__cause__", "__context__"])
async def test_certificate_failure_is_not_retried(
    connect: Httpx2TransportFactory, httpx_delays: list[float], attribute: str
) -> None:
    certificate = ssl.SSLCertVerificationError("untrusted issuer")
    error = httpx2.ConnectError("certificate rejected")
    setattr(error, attribute, certificate)
    requests: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        raise error

    async with AsyncSimpleClient(connect(handle)) as client:
        with pytest.raises(HttpError, match="certificate rejected") as caught:
            await client.get_metadata_text("https://example.com/demo.whl.metadata")

    assert caught.value.__cause__ is error
    assert getattr(error, attribute) is certificate
    assert len(requests) == 1
    assert httpx_delays == []


@pytest.mark.parametrize("recover", [True, False])
async def test_ordinary_tls_failure_is_retried(
    connect: Httpx2TransportFactory, httpx_delays: list[float], recover: bool
) -> None:
    metadata = "Metadata-Version: 2.1\nName: demo\nVersion: 1.0\n"
    errors: list[httpx2.ConnectError] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        if recover and len(errors) == 1:
            return _response(body=metadata.encode())
        error = httpx2.ConnectError("connection lost", request=request)
        errors.append(error)
        raise error from ssl.SSLError("TLS EOF")

    async with AsyncSimpleClient(connect(handle)) as client:
        if recover:
            text = await client.get_metadata_text(
                "https://example.com/demo.whl.metadata"
            )
            assert text == metadata
        else:
            with pytest.raises(HttpError, match="connection lost") as caught:
                await client.get_metadata_text("https://example.com/demo.whl.metadata")

            assert caught.value.__cause__ is errors[-1]
            assert isinstance(errors[-1].__cause__, ssl.SSLError)

    assert len(errors) == (1 if recover else MAX_RETRIES + 1)
    assert len(httpx_delays) == (1 if recover else MAX_RETRIES)


@pytest.mark.parametrize(
    "error",
    [
        httpx2.TooManyRedirects("loop"),
        httpx2.UnsupportedProtocol("scheme"),
        httpx2.InvalidURL("url"),
        UnicodeError("hostname"),
    ],
)
async def test_permanent_failure(
    connect: Httpx2TransportFactory, httpx_delays: list[float], error: Exception
) -> None:
    calls = 0

    def handle(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        raise error

    async with aclosing(connect(handle)) as transport:
        with pytest.raises(HttpError) as caught:
            await transport.get("https://example.com/")

    assert caught.value.__cause__ is error
    assert calls == 1
    assert httpx_delays == []


async def test_identity_keeps_raw_bytes(connect: Httpx2TransportFactory) -> None:
    body = gzip.compress(b"archive")

    def handle(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["Accept-Encoding"] == "identity"
        assert request.headers["User-Agent"] == USER_AGENT
        return _response(body=body, headers={"Content-Encoding": "gzip"})

    async with aclosing(connect(handle)) as transport:
        response = await transport.get("https://example.com/", headers=IDENTITY_HEADERS)

    assert response.content == body


async def test_cancellation_propagates(
    connect: Httpx2TransportFactory, httpx_delays: list[float]
) -> None:
    def handle(request: httpx2.Request) -> httpx2.Response:
        raise asyncio.CancelledError

    async with aclosing(connect(handle)) as transport:
        with pytest.raises(asyncio.CancelledError):
            await transport.get("https://example.com/")

    assert httpx_delays == []
