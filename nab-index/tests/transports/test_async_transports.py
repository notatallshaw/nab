"""Tests for the index HTTP transports, clients and archive reads."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import ssl
from base64 import b64encode
from collections.abc import Callable, Generator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, aclosing, contextmanager
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Barrier, Event, Thread
from typing import Literal, TypeVar
from unittest.mock import MagicMock, patch
from urllib.parse import urljoin

import httpx
import pytest
import respx
import truststore
import urllib3
from urllib3.util.retry import RequestHistory

from nab_index._compat import override
from nab_index.cache import NullCache, OnDiskCache
from nab_index.errors import (
    HttpError,
    MalformedSimpleResponseError,
    UnserveableUrlError,
)
from nab_index.http._retry import next_delay
from nab_index.http._retry_limits import MAX_REDIRECTS, MAX_RETRIES, RETRY_STATUSES
from nab_index.http._wire import (
    DEFAULT_HEADERS,
    USER_AGENT,
    ContentDecodingError,
    accepts_gzip,
    decode_body,
    raise_for_error_status,
)
from nab_index.http.httpx import HttpxAsyncTransport
from nab_index.http.httpx2 import Httpx2AsyncTransport
from nab_index.http.transport import IDENTITY_HEADERS, AsyncHttpTransport
from nab_index.http.urllib3 import (
    GET_RETRY,
    Urllib3AsyncTransport,
    _FinalStatusResponse,
    _HTTPSConnection,
    _SSLContext,
    _Urllib3Response,
)
from nab_index.simple.cached import CachedAsyncSimpleClient
from nab_index.simple.client import AsyncSimpleClient
from nab_index.simple.files import SdistFile, WheelFile
from nab_test_support import get_int_max_str_digits
from nab_test_support.archives import build_tarball

from ..http_fixtures import QueueTransport, Response

pytestmark = pytest.mark.anyio

requires_int_limit = pytest.mark.skipif(
    get_int_max_str_digits() == 0, reason="requires an enabled integer conversion limit"
)

LISTING_JSON = {
    "meta": {"api-version": "1.0"},
    "name": "pkg",
    "files": [
        {
            "filename": "pkg-1.0-py3-none-any.whl",
            "url": "https://files.example.com/pkg-1.0-py3-none-any.whl",
            "dist-info-metadata": {"sha256": "abc"},
        },
    ],
}

LISTING_BODY = b'{"files": []}'
GZIP_BODY = gzip.compress(LISTING_BODY)
# Cut after the 10-byte gzip header but before the trailer: a mid-transfer
# connection drop whose Content-Length matches the bytes that did arrive.
TRUNCATED_GZIP_BODY = GZIP_BODY[: len(GZIP_BODY) // 2]

# Only the first is rejected up front; the rest raise out of urllib3's conversions.
UNPARSEABLE_RETRY_AFTERS = [
    pytest.param("soon", id="not-a-date"),
    pytest.param("Wed, 31 Dec 10000 23:59:59 GMT", id="year-past-datetime"),
    pytest.param("9" * 4301, id="digits-past-int-limit", marks=requires_int_limit),
    pytest.param(f"Wed, {'9' * 400} Dec 2020 00:00:00 GMT", id="day-past-float"),
]

# Literals, so dropping a status from RETRY_STATUSES fails a test instead of
# quietly deleting its own cases.
EXPECTED_RETRY_STATUSES = (408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 527)


_Server = TypeVar("_Server", bound=ThreadingHTTPServer)


@contextmanager
def _running_server(server: _Server) -> Generator[_Server, None, None]:
    with server:
        thread = Thread(
            target=partial(server.serve_forever, poll_interval=0.01), daemon=True
        )
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


class _QuietHandler(BaseHTTPRequestHandler):
    """Keep access logs out of captured test output."""

    @override
    def log_message(self, *args: object, **kwargs: str) -> None:
        pass


class _StubIndex(ThreadingHTTPServer):
    """Loopback index that serves each queued status once, then 200.

    A queued 3xx redirects to ``/redirected/``, whose response pops the
    next queued status like any other request.
    """

    statuses: list[int]
    seen: list[str]
    retry_after: str | None


class _StubIndexHandler(_QuietHandler):
    def do_GET(self) -> None:
        assert isinstance(self.server, _StubIndex)
        self.server.seen.append(self.path)
        status = self.server.statuses.pop(0) if self.server.statuses else 200

        body = b"ok"
        self.send_response(status)
        if 300 <= status < 400:
            self.send_header("Location", "/redirected/")
        if self.server.retry_after is not None:
            self.send_header("Retry-After", self.server.retry_after)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _stub_index(
    statuses: list[int], retry_after: str | None = None
) -> AbstractContextManager[_StubIndex]:
    server = _StubIndex(("127.0.0.1", 0), _StubIndexHandler)
    server.statuses = list(statuses)
    server.seen = []
    server.retry_after = retry_after
    return _running_server(server)


class _GzipStubIndex(ThreadingHTTPServer):
    """Loopback index that serves each queued gzip body once, then GZIP_BODY."""

    bodies: list[bytes]
    encoding: str
    seen: list[str]


class _GzipStubIndexHandler(_QuietHandler):
    def do_GET(self) -> None:
        assert isinstance(self.server, _GzipStubIndex)
        self.server.seen.append(self.path)
        body = self.server.bodies.pop(0) if self.server.bodies else GZIP_BODY

        self.send_response(200)
        self.send_header("Content-Encoding", self.server.encoding)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _gzip_stub_index(
    bodies: list[bytes], encoding: str = "gzip"
) -> AbstractContextManager[_GzipStubIndex]:
    server = _GzipStubIndex(("127.0.0.1", 0), _GzipStubIndexHandler)
    server.bodies = list(bodies)
    server.encoding = encoding
    server.seen = []
    return _running_server(server)


class _ArtifactStubIndex(ThreadingHTTPServer):
    """Loopback index that labels a body from its filename.

    ``mimetypes.guess_type("demo-1.0.tar.gz")`` reports a gzip encoding, so a
    static file server sends the archive's own bytes under
    ``Content-Encoding: gzip`` whatever the request asked for.
    """

    body: bytes
    accept_encoding: list[str | None]


class _ArtifactStubIndexHandler(_QuietHandler):
    def do_GET(self) -> None:
        assert isinstance(self.server, _ArtifactStubIndex)
        self.server.accept_encoding.append(self.headers.get("Accept-Encoding"))
        body = self.server.body

        self.send_response(200)
        self.send_header("Content-Type", "application/x-tar")
        self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _artifact_stub_index(body: bytes) -> AbstractContextManager[_ArtifactStubIndex]:
    server = _ArtifactStubIndex(("127.0.0.1", 0), _ArtifactStubIndexHandler)
    server.body = body
    server.accept_encoding = []
    return _running_server(server)


class _UserAgentStubIndex(ThreadingHTTPServer):
    """Loopback index that records each request's User-Agent."""

    user_agents: list[str]
    encodings: list[str]


class _UserAgentStubIndexHandler(_QuietHandler):
    def do_GET(self) -> None:
        assert isinstance(self.server, _UserAgentStubIndex)
        self.server.user_agents.extend(self.headers.get_all("User-Agent", []))
        self.server.encodings.extend(self.headers.get_all("Accept-Encoding", []))

        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _user_agent_stub_index() -> AbstractContextManager[_UserAgentStubIndex]:
    server = _UserAgentStubIndex(("127.0.0.1", 0), _UserAgentStubIndexHandler)
    server.user_agents = []
    server.encodings = []
    return _running_server(server)


EARLY_HINTS_LISTING = (
    b'{"meta": {"api-version": "1.0"}, "name": "pkg", "files": ['
    b'{"filename": "pkg-1.0-py3-none-any.whl", '
    b'"url": "https://files.example.com/pkg-1.0-py3-none-any.whl", '
    b'"hashes": {"sha256": "' + b"0" * 64 + b'"}}]}'
)


class _EarlyHintsIndex(ThreadingHTTPServer):
    """Loopback index that precedes its listing with informational responses.

    Each status in ``informational`` is written raw as a complete 1xx response
    of its own, ahead of the 200 that carries the listing.
    """

    informational: list[int]


class _EarlyHintsIndexHandler(_QuietHandler):
    def do_GET(self) -> None:
        assert isinstance(self.server, _EarlyHintsIndex)
        for status in self.server.informational:
            self.wfile.write(
                f"HTTP/1.1 {status} {HTTPStatus(status).phrase}\r\n"
                "Link: </pkg-1.0-py3-none-any.whl>; rel=preload\r\n"
                "\r\n".encode("latin-1")
            )

        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.pypi.simple.v1+json")
        self.send_header("Content-Length", str(len(EARLY_HINTS_LISTING)))
        self.end_headers()
        self.wfile.write(EARLY_HINTS_LISTING)


def _early_hints_index(
    informational: list[int],
) -> AbstractContextManager[_EarlyHintsIndex]:
    server = _EarlyHintsIndex(("127.0.0.1", 0), _EarlyHintsIndexHandler)
    server.informational = list(informational)
    return _running_server(server)


class _MovedIndex(ThreadingHTTPServer):
    """Loopback index that moves its project page, mapping path to Location.

    ``transient`` queues statuses served once each after the hops are done,
    for a retryable blip between the final redirect and the body.
    """

    hops: dict[str, str]
    body: bytes
    seen: list[str]
    authorization: list[str | None]
    transient: list[int]


class _MovedIndexHandler(_QuietHandler):
    def do_GET(self) -> None:
        assert isinstance(self.server, _MovedIndex)
        self.server.seen.append(self.path)
        self.server.authorization.append(self.headers.get("Authorization"))
        location = self.server.hops.get(self.path)
        if location is not None:
            self.send_response(301)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if self.server.transient:
            self.send_response(self.server.transient.pop(0))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        body = self.server.body
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.pypi.simple.v1+json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _moved_index(
    hops: dict[str, str], body: bytes, transient: Sequence[int] = ()
) -> AbstractContextManager[_MovedIndex]:
    server = _MovedIndex(("127.0.0.1", 0), _MovedIndexHandler)
    server.hops = dict(hops)
    server.body = body
    server.seen = []
    server.authorization = []
    server.transient = list(transient)
    return _running_server(server)


@pytest.fixture
def urllib3_delays(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record the urllib3 transport's retry sleeps instead of taking them."""
    delays: list[float] = []
    monkeypatch.setattr("nab_index.http.urllib3.time.sleep", delays.append)
    return delays


def _requests_before_giving_up(failures: list[Literal["status", "connect"]]) -> int:
    """Count attempts when each type of failure has its own retry budget."""
    retry = GET_RETRY
    response = urllib3.HTTPResponse(status=503)
    timeout = urllib3.exceptions.ConnectTimeoutError()

    attempts = 0
    try:
        for failure in failures * (MAX_RETRIES + 1):
            attempts += 1
            if failure == "status":
                retry = retry.increment("GET", "/pkg/", response=response)
            else:
                retry = retry.increment("GET", "/pkg/", error=timeout)
    except urllib3.exceptions.MaxRetryError:
        return attempts

    pytest.fail(f"retry budget still available after {attempts} attempts")


def _assert_jittered_backoff_schedule(delays: list[float]) -> None:
    """The full three-retry schedule: immediate, then 0.5 and 1.0 plus jitter."""
    assert len(delays) == MAX_RETRIES
    assert delays[0] == 0.0
    assert 0.5 <= delays[1] < 0.5 + GET_RETRY.backoff_jitter
    assert 1.0 <= delays[2] < 1.0 + GET_RETRY.backoff_jitter


def _assert_urllib3_backoff_schedule(delays: list[float]) -> None:
    """Check the positive backoffs; urllib3 does not sleep for its immediate retry."""
    assert len(delays) == 2
    assert 0.5 <= delays[0] < 0.5 + GET_RETRY.backoff_jitter
    assert 1.0 <= delays[1] < 1.0 + GET_RETRY.backoff_jitter


class TestRetryPolicy:
    """The retry policy both transports share."""

    def test_retried_statuses_are_the_expected_set(self) -> None:
        """The policy retries these statuses and no others."""
        assert sorted(RETRY_STATUSES) == list(EXPECTED_RETRY_STATUSES)

    def test_transient_status_is_retried_without_retry_after(self) -> None:
        """A bare 5xx/429 is retried; urllib3's default only retries with Retry-After."""
        assert all(
            GET_RETRY.is_retry("GET", status, has_retry_after=False)
            for status in EXPECTED_RETRY_STATUSES
        )

    def test_client_error_is_not_retried(self) -> None:
        """A 404 (absent package) and a 403 are the index's answer."""
        assert not GET_RETRY.is_retry("GET", 404, has_retry_after=False)
        assert not GET_RETRY.is_retry("GET", 403, has_retry_after=False)

    def test_request_timeout_is_retried(self) -> None:
        """A 408 says the server gave up waiting, so the client may repeat the GET."""
        assert 408 in RETRY_STATUSES
        assert GET_RETRY.is_retry("GET", 408, has_retry_after=False)
        assert GET_RETRY.is_retry("GET", 408, has_retry_after=True)

    def test_cloudflare_transient_5xx_is_retried(self) -> None:
        """Cloudflare's 520-524 and 527 origin errors are blips, so they retry."""
        for status in (520, 521, 522, 523, 524, 527):
            assert status in RETRY_STATUSES
            assert GET_RETRY.is_retry("GET", status, has_retry_after=False)

    def test_budget_is_bounded(self) -> None:
        """Every failure class is capped, so nothing retries forever."""
        assert GET_RETRY.total is None
        assert GET_RETRY.connect == MAX_RETRIES
        assert GET_RETRY.read == MAX_RETRIES
        assert GET_RETRY.status == MAX_RETRIES
        assert GET_RETRY.other == MAX_RETRIES

    def test_each_failure_class_has_its_own_budget(self) -> None:
        """Each class carries its own MAX_RETRIES, so mixed failures retry for longer."""
        assert _requests_before_giving_up(["status"]) == MAX_RETRIES + 1
        assert _requests_before_giving_up(["connect"]) == MAX_RETRIES + 1
        assert _requests_before_giving_up(["status", "connect"]) == 2 * MAX_RETRIES + 1

    def test_redirects_have_their_own_budget(self) -> None:
        """A redirect is not a failure, so it never spends a transient retry."""
        assert GET_RETRY.redirect == MAX_REDIRECTS

    def test_exhausted_status_retries_keep_the_response(self) -> None:
        """A persistent 503 surfaces as HTTP 503, not as a retry error."""
        assert GET_RETRY.raise_on_status is False

    def test_backoff_grows_between_attempts(self) -> None:
        """The first retry is immediate, then urllib3's exponential schedule plus jitter."""
        assert next_delay(1) == 0.0
        assert 0.5 <= next_delay(2) < 0.5 + GET_RETRY.backoff_jitter
        assert 1.0 <= next_delay(3) < 1.0 + GET_RETRY.backoff_jitter

    def test_backoff_carries_jitter_to_desynchronize_retries(self) -> None:
        """Repeated backoff for one failure count spreads across the jitter window."""
        assert GET_RETRY.backoff_jitter > 0.0
        delays = {next_delay(2) for _ in range(200)}
        assert len(delays) > 1
        assert all(0.5 <= d < 0.5 + GET_RETRY.backoff_jitter for d in delays)

    @pytest.mark.parametrize("header", ["2", " \t002 "])
    def test_retry_after_overrides_backoff(self, header: str) -> None:
        assert next_delay(1, header) == 2.0

    @pytest.mark.parametrize(("now", "expected"), [(0, 10), (56, 4), (61, 0)])
    def test_retry_after_http_date(self, now: int, expected: int) -> None:
        header = "Thu, 01 Jan 1970 00:01:00 GMT"

        with patch("time.time", return_value=now):
            assert next_delay(2, header) == expected
            assert GET_RETRY.get_retry_after(_urllib3_response(429, header)) == expected

    def test_retry_after_is_bounded(self) -> None:
        """A long Retry-After cannot park the resolve."""
        assert next_delay(1, "3600") == 10.0
        assert GET_RETRY.get_retry_after(_urllib3_response(503, "3600")) == 10.0

    @pytest.mark.parametrize("retry_after", UNPARSEABLE_RETRY_AFTERS)
    def test_unparseable_retry_after_falls_back_to_backoff(
        self, retry_after: str
    ) -> None:
        assert 0.5 <= next_delay(2, retry_after) < 0.5 + GET_RETRY.backoff_jitter
        assert GET_RETRY.get_retry_after(_urllib3_response(503, retry_after)) is None

    def test_absent_retry_after_falls_back_to_backoff(self) -> None:
        assert GET_RETRY.get_retry_after(_urllib3_response(503, None)) is None

    def test_bound_survives_urllib3s_retry_copies(self) -> None:
        """urllib3 clones the policy per attempt, so the bound must clone with it."""
        retry = GET_RETRY.increment(method="GET", url="/pkg/", error=OSError("boom"))
        assert retry.get_retry_after(_urllib3_response(503, "3600")) == 10.0


def _urllib3_response(status: int, retry_after: str | None) -> urllib3.BaseHTTPResponse:
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    return urllib3.HTTPResponse(status=status, headers=headers)


class TestRaiseForErrorStatus:
    """Which statuses name the URL, and which only name the moment."""

    @pytest.mark.parametrize("status", [200, 203, 204, 301, 304, 399])
    def test_status_under_400_does_not_raise(self, status: int) -> None:
        assert raise_for_error_status(status, "https://example.com/") is None

    @pytest.mark.parametrize("status", [400, 401, 403, 404, 410, 451])
    def test_non_retried_client_error_is_a_verdict_on_the_url(
        self, status: int
    ) -> None:
        """A 4xx the retry policy leaves alone raises the narrow subclass."""
        assert status not in RETRY_STATUSES
        with pytest.raises(UnserveableUrlError, match=f"HTTP {status} for"):
            raise_for_error_status(status, "https://example.com/pkg.metadata")

    @pytest.mark.parametrize("status", EXPECTED_RETRY_STATUSES)
    def test_retried_status_stays_a_bare_http_error(self, status: int) -> None:
        """A status the retry policy calls a blip must not read as a verdict.

        Includes the two transient client errors, 408 and 429, which are 4xx
        but say nothing about the URL.
        """
        with pytest.raises(HttpError) as excinfo:
            raise_for_error_status(status, "https://example.com/pkg.metadata")
        assert not isinstance(excinfo.value, UnserveableUrlError)

    @pytest.mark.parametrize("status", [501, 505])
    def test_unretried_server_error_stays_a_bare_http_error(self, status: int) -> None:
        """A 5xx is the server's state, never a verdict on the URL."""
        with pytest.raises(HttpError) as excinfo:
            raise_for_error_status(status, "https://example.com/pkg.metadata")
        assert not isinstance(excinfo.value, UnserveableUrlError)


class TestDecodeBody:
    """The body decoding both transports share."""

    def test_no_encoding_passes_through(self) -> None:
        assert decode_body(LISTING_BODY, None) == LISTING_BODY

    def test_identity_passes_through(self) -> None:
        assert decode_body(LISTING_BODY, "identity") == LISTING_BODY

    def test_unadvertised_coding_passes_through(self) -> None:
        """Only gzip is decoded; the transports never advertise anything else."""
        assert decode_body(LISTING_BODY, "br") == LISTING_BODY

    def test_gzip_decodes(self) -> None:
        assert decode_body(GZIP_BODY, "gzip") == LISTING_BODY

    def test_gzip_value_is_case_insensitive(self) -> None:
        assert decode_body(GZIP_BODY, " GZip ") == LISTING_BODY

    def test_x_gzip_decodes(self) -> None:
        assert decode_body(GZIP_BODY, "x-gzip") == LISTING_BODY
        assert decode_body(GZIP_BODY, " X-GZip ") == LISTING_BODY

    def test_multi_member_gzip_decodes(self) -> None:
        body = GZIP_BODY + gzip.compress(b" and more")
        assert decode_body(body, "gzip") == LISTING_BODY + b" and more"

    def test_empty_gzip_body_passes_through(self) -> None:
        """A bodiless response (a 304) may still carry Content-Encoding."""
        assert decode_body(b"", "gzip") == b""

    def test_truncated_gzip_raises(self) -> None:
        with pytest.raises(ContentDecodingError, match="truncated or corrupt"):
            decode_body(TRUNCATED_GZIP_BODY, "gzip")

    def test_corrupt_gzip_raises(self) -> None:
        with pytest.raises(ContentDecodingError, match="truncated or corrupt"):
            decode_body(b"not gzip at all", "gzip")


class TestAcceptsGzip:
    """The Accept-Encoding parsing that decides whether a body is decoded."""

    def test_requested_gzip(self) -> None:
        assert accepts_gzip({"Accept-Encoding": "gzip"})

    def test_requested_identity(self) -> None:
        assert not accepts_gzip({"Accept-Encoding": "identity"})

    def test_value_is_case_insensitive(self) -> None:
        assert accepts_gzip({"Accept-Encoding": "GZip"})

    def test_name_is_case_insensitive(self) -> None:
        assert accepts_gzip({"accept-encoding": "gzip"})
        assert not accepts_gzip({"ACCEPT-ENCODING": "identity"})

    def test_caller_override_replaces_the_transport_default(self) -> None:
        """A transport merges the caller's headers over its own ``Accept-Encoding``."""
        assert not accepts_gzip(
            {"Accept-Encoding": "gzip", "accept-encoding": "identity"}
        )

    def test_zero_quality_is_a_refusal(self) -> None:
        """``q=0`` says the coding is not acceptable."""
        assert not accepts_gzip({"Accept-Encoding": "identity, gzip;q=0"})

    def test_quality_above_zero_is_a_request(self) -> None:
        assert accepts_gzip({"Accept-Encoding": "gzip; q=0.5, identity"})

    def test_unparseable_quality_is_a_refusal(self) -> None:
        assert not accepts_gzip({"Accept-Encoding": "gzip;q=high"})

    @pytest.mark.parametrize(
        ("value", "accepted"),
        [
            ("X-GZip;q=0.4", True),
            ("br, *;q=0.1", True),
            ("*;q=0", False),
            ("*, gzip;q=0", False),
            ("x-gzip;q=0, *", False),
            ("*;q=0, gzip", True),
        ],
    )
    def test_alias_and_wildcard_preferences(self, value: str, accepted: bool) -> None:
        assert accepts_gzip({"Accept-Encoding": value}) is accepted

    def test_absent_header(self) -> None:
        assert not accepts_gzip({"Accept": "application/json"})


class TestHttpxAsyncTransport:
    async def test_close_releases_the_httpx_client(self) -> None:
        client = httpx.AsyncClient()
        with patch.object(httpx, "AsyncClient", return_value=client):
            transport = HttpxAsyncTransport()

        try:
            await transport.aclose()
            assert client.is_closed
        finally:
            if not client.is_closed:
                await client.aclose()

    @respx.mock
    async def test_get_returns_response_adapter(self) -> None:
        respx.get("https://example.com/").mock(
            return_value=httpx.Response(200, json={"a": 1}, headers={"etag": "abc"})
        )

        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            response = await transport.get("https://example.com/")
            response.raise_for_status()

        assert response.status_code == 200
        assert response.headers["etag"] == "abc"
        assert response.content == b'{"a":1}'
        assert response.text == '{"a":1}'

    @respx.mock
    async def test_raise_for_status_converts_status_error(self) -> None:
        respx.get("https://example.com/missing").mock(return_value=httpx.Response(404))

        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            response = await transport.get("https://example.com/missing")

        with pytest.raises(HttpError):
            response.raise_for_status()

    @respx.mock
    async def test_get_follows_redirects(self) -> None:
        """A redirect resolves to the final response."""
        respx.get("https://example.com/simple/pkg").mock(
            return_value=httpx.Response(
                301, headers={"Location": "https://example.com/simple/pkg/"}
            )
        )
        respx.get("https://example.com/simple/pkg/").mock(
            return_value=httpx.Response(200, json={"ok": True})
        )

        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            response = await transport.get("https://example.com/simple/pkg")
            response.raise_for_status()

        assert response.status_code == 200
        assert response.content == b'{"ok":true}'

    @respx.mock
    async def test_get_follows_redirects_past_the_transient_retry_budget(self) -> None:
        """A redirect chain longer than MAX_RETRIES is still followed."""
        chain = MAX_RETRIES + 2
        for n in range(chain):
            respx.get(f"https://example.com/r/{n}").mock(
                return_value=httpx.Response(302, headers={"Location": f"/r/{n + 1}"})
            )
        respx.get(f"https://example.com/r/{chain}").mock(
            return_value=httpx.Response(200)
        )

        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            response = await transport.get("https://example.com/r/0")

        response.raise_for_status()
        assert response.status_code == 200

    @respx.mock
    async def test_get_gives_up_on_a_redirect_loop(
        self, httpx_delays: list[float]
    ) -> None:
        """A redirect loop raises rather than being retried."""
        route = respx.get("https://example.com/loop").mock(
            return_value=httpx.Response(302, headers={"Location": "/loop"})
        )

        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            with pytest.raises(HttpError, match="redirects"):
                await transport.get("https://example.com/loop")

        assert route.call_count == MAX_REDIRECTS + 1
        assert httpx_delays == []

    def test_client_takes_the_shared_redirect_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AsyncClient follows redirects with the policy's budget."""
        cls = MagicMock()
        monkeypatch.setattr("nab_index.http.httpx.httpx.AsyncClient", cls)
        HttpxAsyncTransport()
        assert cls.call_args.kwargs["follow_redirects"] is True
        assert cls.call_args.kwargs["max_redirects"] == MAX_REDIRECTS

    @respx.mock
    async def test_get_wraps_connection_error(self, httpx_delays: list[float]) -> None:
        respx.get("https://example.com/").mock(side_effect=httpx.ConnectError("boom"))

        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            with pytest.raises(HttpError, match=r"GET https://example\.com/ failed"):
                await transport.get("https://example.com/")

        _assert_jittered_backoff_schedule(httpx_delays)

    @pytest.mark.parametrize(
        "raised",
        [
            httpx.InvalidURL("Invalid IDNA hostname"),
            UnicodeError("idna codepoint not allowed"),
        ],
    )
    async def test_get_wraps_non_httperror_from_request(
        self, raised: Exception
    ) -> None:
        """A URL the client cannot issue must fail on its first attempt."""
        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            with (
                patch.object(transport._client, "stream", side_effect=raised) as stream,
                pytest.raises(
                    HttpError, match=r"GET https://bad\.example/simple/pkg/ failed"
                ) as caught,
            ):
                await transport.get("https://bad.example/simple/pkg/")

        stream.assert_called_once()
        assert caught.value.__cause__ is raised

    def test_uses_truststore_ssl_context(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """AsyncClient gets a truststore SSLContext via verify=."""
        cls = MagicMock()
        monkeypatch.setattr("nab_index.http.httpx.httpx.AsyncClient", cls)
        HttpxAsyncTransport()
        verify = cls.call_args.kwargs["verify"]
        assert isinstance(verify, truststore.SSLContext)

    @pytest.mark.parametrize(
        "status", [408, 500, 502, 503, 504, 520, 521, 522, 523, 524, 527]
    )
    @respx.mock
    async def test_get_retries_a_transient_status(
        self, status: int, httpx_delays: list[float]
    ) -> None:
        """Retry a transient status even without a Retry-After header."""
        route = respx.get("https://example.com/pkg").mock(
            side_effect=[httpx.Response(status), httpx.Response(200, json={"ok": True})]
        )

        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            response = await transport.get("https://example.com/pkg")

        response.raise_for_status()
        assert response.status_code == 200
        assert route.call_count == 2
        assert httpx_delays == [0.0]

    @respx.mock
    async def test_get_retries_a_transport_error(
        self, httpx_delays: list[float]
    ) -> None:
        """A dropped connection is retried, as it is on the urllib3 backend."""
        route = respx.get("https://example.com/pkg").mock(
            side_effect=[httpx.ConnectError("boom"), httpx.Response(200)]
        )

        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            response = await transport.get("https://example.com/pkg")

        assert response.status_code == 200
        assert route.call_count == 2
        assert httpx_delays == [0.0]

    @respx.mock
    async def test_get_honours_a_bounded_retry_after(
        self, httpx_delays: list[float]
    ) -> None:
        route = respx.get("https://example.com/pkg").mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "3600"}),
                httpx.Response(200),
            ]
        )

        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            response = await transport.get("https://example.com/pkg")

        assert response.status_code == 200
        assert route.call_count == 2
        assert httpx_delays == [10.0]

    @pytest.mark.parametrize("retry_after", UNPARSEABLE_RETRY_AFTERS)
    @respx.mock
    async def test_get_backs_off_when_retry_after_does_not_parse(
        self, retry_after: str, httpx_delays: list[float]
    ) -> None:
        """An unparseable Retry-After must not cost the retry budget."""
        route = respx.get("https://example.com/pkg").mock(
            side_effect=[httpx.Response(429, headers={"Retry-After": retry_after})]
            * (MAX_RETRIES + 1)
        )

        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            response = await transport.get("https://example.com/pkg")

        assert route.call_count == MAX_RETRIES + 1
        _assert_jittered_backoff_schedule(httpx_delays)
        with pytest.raises(HttpError, match="429"):
            response.raise_for_status()

    @respx.mock
    async def test_get_gives_up_on_a_persistent_transient_status(
        self, httpx_delays: list[float]
    ) -> None:
        """The budget is bounded, and the caller still sees the 503."""
        route = respx.get("https://example.com/pkg").mock(
            side_effect=[httpx.Response(503)] * (MAX_RETRIES + 1)
        )

        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            response = await transport.get("https://example.com/pkg")

        assert route.call_count == MAX_RETRIES + 1
        _assert_jittered_backoff_schedule(httpx_delays)
        with pytest.raises(HttpError, match="503"):
            response.raise_for_status()

    @respx.mock
    async def test_get_gives_up_on_a_persistent_transport_error(
        self, httpx_delays: list[float]
    ) -> None:
        route = respx.get("https://example.com/pkg").mock(
            side_effect=httpx.ConnectError("boom")
        )

        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            with pytest.raises(HttpError, match=r"GET https://example\.com/pkg failed"):
                await transport.get("https://example.com/pkg")

        assert route.call_count == MAX_RETRIES + 1
        _assert_jittered_backoff_schedule(httpx_delays)

    @pytest.mark.parametrize(
        "url",
        [
            "ftp://example.com/x.tar.gz",
            "gopher://example.com/x",
            "not-a-url",
            "://nohost/path",
        ],
    )
    async def test_get_does_not_retry_an_unsupported_scheme(
        self, url: str, httpx_delays: list[float]
    ) -> None:
        """Reject unsupported schemes before retrying any requests."""
        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            client = transport._client
            with (
                patch.object(client, "stream", wraps=client.stream) as stream,
                pytest.raises(HttpError, match=f"GET {url} failed"),
            ):
                await transport.get(url)

        stream.assert_called_once()
        assert httpx_delays == []

    @respx.mock
    async def test_get_does_not_retry_a_client_error(
        self, httpx_delays: list[float]
    ) -> None:
        """A 404 is the index's answer, so it is fetched once."""
        route = respx.get("https://example.com/missing").mock(
            return_value=httpx.Response(404)
        )

        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            response = await transport.get("https://example.com/missing")

        assert response.status_code == 404
        assert route.call_count == 1
        assert httpx_delays == []

    @respx.mock
    async def test_get_decodes_a_complete_gzip_body(self) -> None:
        respx.get("https://example.com/pkg").mock(
            return_value=httpx.Response(
                200, headers={"Content-Encoding": "gzip"}, content=GZIP_BODY
            )
        )

        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            response = await transport.get("https://example.com/pkg")

        assert response.content == LISTING_BODY
        assert response.text == LISTING_BODY.decode()

    @respx.mock
    async def test_get_decodes_a_body_labelled_x_gzip(self) -> None:
        """An index may label a gzip body with the coding's older name."""
        respx.get("https://example.com/pkg").mock(
            return_value=httpx.Response(
                200, headers={"Content-Encoding": "x-gzip"}, content=GZIP_BODY
            )
        )

        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            response = await transport.get("https://example.com/pkg")

        assert response.content == LISTING_BODY

    @respx.mock
    async def test_get_retries_a_truncated_gzip_body(
        self, httpx_delays: list[float]
    ) -> None:
        """A gzip body cut before its trailer is retried like a dropped connection."""
        route = respx.get("https://example.com/pkg").mock(
            side_effect=[
                httpx.Response(
                    200,
                    headers={"Content-Encoding": "gzip"},
                    content=TRUNCATED_GZIP_BODY,
                ),
                httpx.Response(
                    200, headers={"Content-Encoding": "gzip"}, content=GZIP_BODY
                ),
            ]
        )

        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            response = await transport.get("https://example.com/pkg")

        assert response.status_code == 200
        assert response.content == LISTING_BODY
        assert route.call_count == 2
        assert httpx_delays == [0.0]

    @respx.mock
    async def test_get_gives_up_on_a_persistent_truncated_gzip_body(
        self, httpx_delays: list[float]
    ) -> None:
        """Truncation retries stop after MAX_RETRIES and raise HttpError."""
        route = respx.get("https://example.com/pkg").mock(
            side_effect=[
                httpx.Response(
                    200,
                    headers={"Content-Encoding": "gzip"},
                    content=TRUNCATED_GZIP_BODY,
                )
            ]
            * (MAX_RETRIES + 1)
        )

        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            with pytest.raises(HttpError, match=r"GET https://example\.com/pkg failed"):
                await transport.get("https://example.com/pkg")

        assert route.call_count == MAX_RETRIES + 1
        _assert_jittered_backoff_schedule(httpx_delays)

    @respx.mock
    async def test_get_requests_gzip_without_caller_headers(self) -> None:
        route = respx.get("https://example.com/").mock(return_value=httpx.Response(200))

        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            await transport.get("https://example.com/")

        assert route.calls[0].request.headers["Accept-Encoding"] == "gzip"

    @respx.mock
    async def test_get_lets_caller_override_accept_encoding(self) -> None:
        route = respx.get("https://example.com/").mock(return_value=httpx.Response(200))

        async with aclosing(HttpxAsyncTransport(http2=False)) as transport:
            await transport.get(
                "https://example.com/", headers={"Accept-Encoding": "identity"}
            )

        assert route.calls[0].request.headers["Accept-Encoding"] == "identity"


_REQUESTED_URL = "https://example.com/simple/pkg/"


def _redirected_response(
    status: int, hops: list[tuple[str, str]]
) -> urllib3.HTTPResponse:
    """A response with one history entry per redirect."""
    history = tuple(
        RequestHistory("GET", url, None, 301, location) for url, location in hops
    )
    return urllib3.HTTPResponse(status=status, retries=urllib3.Retry(history=history))


def _malformed_redirect(method: str, url: str, **kwargs: object) -> str:
    return urljoin(url, "https://[::1/pkg/")


@pytest.fixture
def pool() -> Generator[MagicMock, None, None]:
    """Intercept requests at the connection pool and serve a complete response."""
    with patch.object(urllib3, "PoolManager", autospec=True) as manager:
        pool = manager.return_value
        pool.request.return_value = urllib3.HTTPResponse(status=200, body=b"{}")
        yield pool


class TestUrllib3AsyncTransport:
    async def test_get_returns_response_adapter(self, pool: MagicMock) -> None:
        pool.request.return_value = urllib3.HTTPResponse(status=200, body=b"world")

        async with aclosing(Urllib3AsyncTransport()) as transport:
            response = await transport.get("https://example.com/", headers={"k": "v"})
            response.raise_for_status()

        assert response.content == b"world"
        assert response.text == "world"
        pool.request.assert_called_once_with(
            "GET",
            "https://example.com/",
            headers={**DEFAULT_HEADERS, "k": "v"},
            timeout=5.0,
            retries=GET_RETRY,
            decode_content=False,
        )
        pool.clear.assert_called_once()

    async def test_get_wraps_connection_error(self, pool: MagicMock) -> None:
        """A connection failure reaches the caller as HttpError."""
        pool.request.side_effect = urllib3.exceptions.MaxRetryError(pool, "https://x/")

        async with aclosing(Urllib3AsyncTransport()) as transport:
            with pytest.raises(HttpError, match="GET https://x/ failed"):
                await transport.get("https://x/")

    async def test_get_wraps_malformed_ipv6_redirect(self, pool: MagicMock) -> None:
        """A malformed IPv6 address in a redirect maps to HttpError."""

        pool.request.side_effect = _malformed_redirect

        async with aclosing(Urllib3AsyncTransport()) as transport:
            with pytest.raises(
                HttpError, match=r"GET https://example\.com/simple/pkg/ failed"
            ) as excinfo:
                await transport.get("https://example.com/simple/pkg/")

        assert isinstance(excinfo.value.__cause__, ValueError)

    async def test_get_requests_gzip_without_caller_headers(
        self, pool: MagicMock
    ) -> None:
        """get() advertises gzip even when the caller passes no headers.

        urllib3 sits on stdlib http.client, which emits
        ``Accept-Encoding: identity`` when no Accept-Encoding header is
        supplied, telling the server not to compress.
        """

        async with aclosing(Urllib3AsyncTransport()) as transport:
            await transport.get("https://example.com/")

        pool.request.assert_called_once_with(
            "GET",
            "https://example.com/",
            headers=DEFAULT_HEADERS,
            timeout=5.0,
            retries=GET_RETRY,
            decode_content=False,
        )

    async def test_get_lets_caller_override_accept_encoding(
        self, pool: MagicMock
    ) -> None:
        """A caller-supplied Accept-Encoding overrides the gzip default."""
        async with aclosing(Urllib3AsyncTransport()) as transport:
            await transport.get(
                "https://example.com/", headers={"Accept-Encoding": "identity"}
            )

        pool.request.assert_called_once_with(
            "GET",
            "https://example.com/",
            headers={**DEFAULT_HEADERS, **IDENTITY_HEADERS},
            timeout=5.0,
            retries=GET_RETRY,
            decode_content=False,
        )

    async def test_get_applies_bounded_default_timeout(self, pool: MagicMock) -> None:
        """The default request carries a finite timeout."""
        async with aclosing(Urllib3AsyncTransport()) as transport:
            await transport.get("https://example.com/")

        assert pool.request.call_args.kwargs["timeout"] == 5.0

    async def test_get_forwards_custom_timeout(self, pool: MagicMock) -> None:
        """A caller-chosen timeout reaches the underlying request."""
        async with aclosing(Urllib3AsyncTransport(timeout=1.5)) as transport:
            await transport.get("https://example.com/")

        assert pool.request.call_args.kwargs["timeout"] == 1.5

    @pytest.mark.parametrize(
        "status", [500, 502, 503, 504, 520, 521, 522, 523, 524, 527]
    )
    async def test_get_retries_a_bare_transient_status(self, status: int) -> None:
        """One 5xx with no Retry-After must not read as the index's answer."""
        with _stub_index([status]) as index:
            url = f"http://127.0.0.1:{index.server_port}/pkg/pkg-1.0.whl.metadata"

            async with aclosing(Urllib3AsyncTransport()) as transport:
                response = await transport.get(url)

            response.raise_for_status()
            assert response.status_code == 200
            assert len(index.seen) == 2

    async def test_get_retries_a_request_timeout(self) -> None:
        """One 408 must not end the fetch."""
        with _stub_index([408]) as index:
            url = f"http://127.0.0.1:{index.server_port}/pkg/"

            async with aclosing(Urllib3AsyncTransport()) as transport:
                response = await transport.get(url)

            response.raise_for_status()
            assert response.status_code == 200
            assert len(index.seen) == 2

    @pytest.mark.parametrize("bounded", [False, True], ids=["get", "bounded-get"])
    @pytest.mark.parametrize(
        ("userinfo", "supplied", "expected"),
        [
            pytest.param(
                "u%40team:p%3Ass@",
                None,
                "Basic " + b64encode(b"u@team:p:ss").decode(),
                id="encoded-userinfo",
            ),
            pytest.param(
                "ignored:ignored@", "Bearer fixture", "Bearer fixture", id="explicit"
            ),
            pytest.param("", None, None, id="path-at-sign"),
        ],
    )
    async def test_request_keeps_authentication_on_the_same_origin_only(
        self,
        userinfo: str,
        supplied: str | None,
        expected: str | None,
        *,
        bounded: bool,
    ) -> None:
        with _moved_index({}, b"destination") as target:
            location = f"http://127.0.0.1:{target.server_port}/final"
            with _moved_index({"/start@pkg": "/hop", "/hop": location}, b"") as source:
                url = f"http://{userinfo}127.0.0.1:{source.server_port}/start@pkg"
                headers = None if supplied is None else {"authorization": supplied}

                async with aclosing(Urllib3AsyncTransport()) as transport:
                    if bounded:
                        response = await transport.get_bounded(url, 32, headers=headers)
                    else:
                        response = await transport.get(url, headers=headers)

                assert response.content == b"destination"
                assert source.authorization == [expected, expected]
                assert target.authorization == [None]

    async def test_get_follows_redirects_past_the_transient_retry_budget(self) -> None:
        """A redirect chain longer than MAX_RETRIES is still followed."""
        with _stub_index([302] * (MAX_RETRIES + 2)) as index:
            url = f"http://127.0.0.1:{index.server_port}/pkg/"

            async with aclosing(Urllib3AsyncTransport()) as transport:
                response = await transport.get(url)

            response.raise_for_status()
            assert response.status_code == 200
            assert len(index.seen) == MAX_RETRIES + 3

    async def test_redirect_leaves_the_transient_retry_budget_intact(
        self, urllib3_delays: list[float]
    ) -> None:
        """The redirect target still gets the full transient retry budget."""
        with _stub_index([302, *[503] * MAX_RETRIES]) as index:
            url = f"http://127.0.0.1:{index.server_port}/pkg/"

            async with aclosing(Urllib3AsyncTransport()) as transport:
                response = await transport.get(url)

            response.raise_for_status()
            assert response.status_code == 200
            assert index.seen == ["/pkg/", *["/redirected/"] * (MAX_RETRIES + 1)]
            _assert_urllib3_backoff_schedule(urllib3_delays)

    async def test_get_follows_the_full_redirect_budget(self) -> None:
        with _stub_index([302] * MAX_REDIRECTS) as index:
            url = f"http://127.0.0.1:{index.server_port}/pkg/"

            async with aclosing(Urllib3AsyncTransport()) as transport:
                response = await transport.get(url)

            assert response.status_code == 200
            assert len(index.seen) == MAX_REDIRECTS + 1

    async def test_get_gives_up_on_a_redirect_loop(self) -> None:
        """The redirect budget is finite, so a loop ends in an error."""
        with _stub_index([302] * (MAX_REDIRECTS + 1)) as index:
            url = f"http://127.0.0.1:{index.server_port}/pkg/"

            async with aclosing(Urllib3AsyncTransport()) as transport:
                with pytest.raises(HttpError, match="too many redirects"):
                    await transport.get(url)

            assert len(index.seen) == MAX_REDIRECTS + 1

    async def test_get_gives_up_on_a_persistent_transient_status(
        self, urllib3_delays: list[float]
    ) -> None:
        """The budget is bounded, and the caller still sees the 503."""
        with _stub_index([503] * (MAX_RETRIES + 1)) as index:
            url = f"http://127.0.0.1:{index.server_port}/pkg/"

            async with aclosing(Urllib3AsyncTransport()) as transport:
                response = await transport.get(url)

            assert len(index.seen) == MAX_RETRIES + 1
            with pytest.raises(HttpError, match="HTTP 503"):
                response.raise_for_status()
            _assert_urllib3_backoff_schedule(urllib3_delays)

    async def test_get_backs_off_when_retry_after_does_not_parse(
        self, urllib3_delays: list[float]
    ) -> None:
        """An unparseable Retry-After must not cost the retry budget."""
        with _stub_index(
            [429] * (MAX_RETRIES + 1), retry_after="Wed, 31 Dec 10000 23:59:59 GMT"
        ) as index:
            url = f"http://127.0.0.1:{index.server_port}/pkg/"

            async with aclosing(Urllib3AsyncTransport()) as transport:
                response = await transport.get(url)

            assert len(index.seen) == MAX_RETRIES + 1
            with pytest.raises(HttpError, match="HTTP 429"):
                response.raise_for_status()
            _assert_urllib3_backoff_schedule(urllib3_delays)

    async def test_get_does_not_retry_a_client_error(self) -> None:
        """A 404 is the index's answer, so it is fetched once."""
        with _stub_index([404]) as index:
            url = f"http://127.0.0.1:{index.server_port}/pkg/"

            async with aclosing(Urllib3AsyncTransport()) as transport:
                response = await transport.get(url)

            assert response.status_code == 404
            assert len(index.seen) == 1

    async def test_get_decodes_a_complete_gzip_body(self) -> None:
        with _gzip_stub_index([]) as index:
            url = f"http://127.0.0.1:{index.server_port}/pkg/"

            async with aclosing(Urllib3AsyncTransport()) as transport:
                response = await transport.get(url)

            response.raise_for_status()
            assert response.content == LISTING_BODY
            assert len(index.seen) == 1

    async def test_get_decodes_a_body_labelled_x_gzip(self) -> None:
        """An index may label a gzip body with the coding's older name."""
        with _gzip_stub_index([], encoding="x-gzip") as index:
            url = f"http://127.0.0.1:{index.server_port}/pkg/"

            async with aclosing(Urllib3AsyncTransport()) as transport:
                response = await transport.get(url)

            assert response.content == LISTING_BODY

    async def test_get_retries_a_truncated_gzip_body(
        self, urllib3_delays: list[float]
    ) -> None:
        """A gzip body cut before its trailer is retried like a dropped connection."""
        with _gzip_stub_index([TRUNCATED_GZIP_BODY]) as index:
            url = f"http://127.0.0.1:{index.server_port}/pkg/"

            async with aclosing(Urllib3AsyncTransport()) as transport:
                response = await transport.get(url)

            response.raise_for_status()
            assert response.status_code == 200
            assert response.content == LISTING_BODY
            assert len(index.seen) == 2
            assert urllib3_delays == [0.0]

    async def test_get_gives_up_on_a_persistent_truncated_gzip_body(
        self, urllib3_delays: list[float]
    ) -> None:
        """Truncation retries stop after MAX_RETRIES and raise HttpError."""
        with _gzip_stub_index([TRUNCATED_GZIP_BODY] * (MAX_RETRIES + 1)) as index:
            url = f"http://127.0.0.1:{index.server_port}/pkg/"

            async with aclosing(Urllib3AsyncTransport()) as transport:
                with pytest.raises(HttpError, match=f"GET {url} failed"):
                    await transport.get(url)

            assert len(index.seen) == MAX_RETRIES + 1
            _assert_jittered_backoff_schedule(urllib3_delays)

    def test_response_raise_for_status(self) -> None:
        response = urllib3.HTTPResponse(status=404)

        with pytest.raises(HttpError, match=f"404 for {_REQUESTED_URL}"):
            _Urllib3Response(response, b"", _REQUESTED_URL).raise_for_status()

    def test_response_raise_for_status_names_the_redirect_target(self) -> None:
        response = _redirected_response(500, [(_REQUESTED_URL, "/moved/")])

        with pytest.raises(HttpError, match=r"500 for https://example\.com/moved/"):
            _Urllib3Response(response, b"", _REQUESTED_URL).raise_for_status()

    def test_response_raise_for_status_ok(self) -> None:
        response = urllib3.HTTPResponse(status=200)
        _Urllib3Response(response, b"", _REQUESTED_URL).raise_for_status()

    def test_response_status_code_and_headers(self) -> None:
        response = urllib3.HTTPResponse(status=304, headers={"etag": "abc"})
        adapter = _Urllib3Response(response, b"", _REQUESTED_URL)

        assert adapter.status_code == 304
        assert adapter.headers["etag"] == "abc"

    def test_url_without_a_redirect_is_the_requested_url(self) -> None:
        response = urllib3.HTTPResponse(status=200)

        assert _Urllib3Response(response, b"", _REQUESTED_URL).url == _REQUESTED_URL

    def test_url_resolves_a_relative_location_against_its_own_hop(self) -> None:
        """Relative locations resolve against each hop in the redirect chain."""
        response = _redirected_response(
            200,
            [
                (_REQUESTED_URL, "https://mirror.example.com/pypi/simple/pkg/"),
                ("https://mirror.example.com/pypi/simple/pkg/", "moved/"),
            ],
        )
        adapter = _Urllib3Response(response, b"", _REQUESTED_URL)

        assert adapter.url == "https://mirror.example.com/pypi/simple/pkg/moved/"

    def test_url_ignores_a_retried_status(self) -> None:
        """urllib3 records a status retry with the request path and no Location."""
        history = (RequestHistory("GET", "/simple/pkg/", None, 503, None),)
        response = urllib3.HTTPResponse(
            status=200, retries=urllib3.Retry(history=history)
        )

        assert _Urllib3Response(response, b"", _REQUESTED_URL).url == _REQUESTED_URL

    async def test_each_worker_reuses_its_own_pool_and_tls_context(self) -> None:
        transport = Urllib3AsyncTransport()
        ready = Barrier(2, timeout=10)

        def worker_pool() -> urllib3.PoolManager:
            pool = transport._pool()
            # Both pools must exist before checking reuse on either worker.
            ready.wait()
            assert transport._pool() is pool
            return pool

        async with aclosing(transport):
            with ThreadPoolExecutor(max_workers=2) as executor:
                first_worker = executor.submit(worker_pool)
                second_worker = executor.submit(worker_pool)
                first, second = first_worker.result(), second_worker.result()

            assert first is not second
            assert transport._pools == {first, second}

            first_context = first.connection_pool_kw["ssl_context"]
            second_context = second.connection_pool_kw["ssl_context"]
            assert isinstance(first_context, truststore.SSLContext)
            assert isinstance(second_context, truststore.SSLContext)
            assert first_context is not second_context

    async def test_closing_releases_old_pools_and_keeps_a_new_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        transport = Urllib3AsyncTransport()
        first = transport._pool()
        clearing = Event()
        release = Event()
        clear = first.clear

        def wait_then_clear() -> None:
            clearing.set()
            assert release.wait(timeout=10)
            clear()

        monkeypatch.setattr(first, "clear", wait_then_clear)

        closing = asyncio.create_task(transport.aclose())
        try:
            assert await asyncio.to_thread(clearing.wait, 5)
            second = transport._pool()
            assert second is not first
        finally:
            release.set()
            await closing

        assert transport._pools == {second}
        assert transport._pool() is second

        await transport.aclose()
        assert not transport._pools

    def test_ssl_context_satisfies_urllib3_cert_check(self) -> None:
        """``_SSLContext`` returns a non-empty CA count for urllib3-future.

        urllib3-future calls ``cert_store_stats()`` to decide whether to
        load default certs; truststore raises ``NotImplementedError``
        there, so the subclass returns a non-zero ``x509_ca`` count.
        """
        ctx = _SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        stats = ctx.cert_store_stats()
        assert stats["x509_ca"] >= 1

    async def test_an_https_url_gets_a_pool_that_reads_past_a_1xx(self) -> None:
        """The loopback server only exercises plain HTTP."""
        async with aclosing(Urllib3AsyncTransport()) as transport:
            pool = transport._pool().connection_from_url(
                "https://example.invalid/simple/"
            )

        assert pool.ConnectionCls is _HTTPSConnection
        assert _HTTPSConnection.response_class is _FinalStatusResponse


class TestAsyncSimpleClient:
    """Exercise the Simple API client with queued responses."""

    async def test_get_files(self) -> None:
        body = json.dumps(LISTING_JSON).encode()
        transport = QueueTransport([Response(body)])

        async with AsyncSimpleClient(transport, "https://pypi.org/simple/") as client:
            files = (await client.get_listing("pkg")).files

        assert len(files) == 1
        assert transport.calls[0][0] == "https://pypi.org/simple/pkg/"
        assert transport.calls[0][1] == {
            "Accept": (
                "application/vnd.pypi.simple.v1+json, "
                "application/vnd.pypi.simple.v1+html;q=0.2, "
                "text/html;q=0.01"
            )
        }

    async def test_get_files_reads_html_listing(self) -> None:
        body = (
            b"<!DOCTYPE html>\n<html>\n  <body>\n"
            b'    <a href="pkg-1.0-py3-none-any.whl">pkg-1.0-py3-none-any.whl</a>\n'
            b"  </body>\n</html>\n"
        )
        transport = QueueTransport(
            [Response(body, headers={"Content-Type": "text/html"})]
        )

        async with AsyncSimpleClient(transport, "https://pypi.org/simple/") as client:
            files = (await client.get_listing("pkg")).files

        assert [file.url for file in files] == [
            "https://pypi.org/simple/pkg/pkg-1.0-py3-none-any.whl"
        ]

    @requires_int_limit
    async def test_get_files_oversized_int_raises_clean(self) -> None:
        """A ``size`` too long to convert must not escape as a raw ValueError."""
        oversized = "9" * ((get_int_max_str_digits() or 4300) + 1)
        listing = {
            "meta": {"api-version": "1.1"},
            "name": "pkg",
            "files": [
                {
                    "filename": "pkg-1.0-py3-none-any.whl",
                    "url": "https://files.example.com/pkg-1.0-py3-none-any.whl",
                    "size": "PLACEHOLDER",
                },
            ],
        }

        # json.dumps hits the same limit writing the int out, so splice it in.
        body = json.dumps(listing).replace('"PLACEHOLDER"', oversized).encode()
        transport = QueueTransport([Response(body)])

        async with AsyncSimpleClient(transport, "https://pypi.org/simple/") as client:
            with pytest.raises(
                MalformedSimpleResponseError, match="malformed Simple-API"
            ) as caught:
                await client.get_listing("pkg")

        assert isinstance(caught.value, HttpError)

    async def test_get_files_over_nested_raises_clean(self) -> None:
        """A body past the JSON decoder's recursion guard must not escape raw."""
        body = b"[[[]]]"
        transport = QueueTransport([Response(body)])

        async with AsyncSimpleClient(transport, "https://pypi.org/simple/") as client:
            with (
                patch.object(json, "loads", side_effect=RecursionError) as decode,
                pytest.raises(
                    MalformedSimpleResponseError, match="nested too deeply to decode"
                ),
            ):
                await client.get_listing("pkg")

        decode.assert_called_once_with(body)

    async def test_get_files_404_returns_empty(self) -> None:
        transport = QueueTransport([Response(b"not found", status=404)])

        async with AsyncSimpleClient(transport, "https://pypi.org/simple/") as client:
            listing = await client.get_listing("absent")

        assert listing.files == []

    async def test_get_metadata_text(self) -> None:
        transport = QueueTransport([Response(b"Metadata-Version: 2.1\n")])

        async with AsyncSimpleClient(transport) as client:
            result = await client.get_metadata_text("https://example.com/pkg.metadata")

        assert result == "Metadata-Version: 2.1\n"


SDIST_BODY = build_tarball(
    [
        ("demo-1.0/PKG-INFO", b"Metadata-Version: 2.2\nName: demo\nVersion: 1.0\n"),
        ("demo-1.0/pyproject.toml", b"[project]\nname = 'demo'\n"),
    ]
)
SDIST_SHA256 = hashlib.sha256(SDIST_BODY).hexdigest()

TRANSPORTS = [
    pytest.param(Urllib3AsyncTransport, id="urllib3"),
    pytest.param(lambda: HttpxAsyncTransport(http2=False), id="httpx"),
    pytest.param(lambda: Httpx2AsyncTransport(http2=False), id="httpx2"),
]


class TestArtifactContentEncoding:
    """An artifact body is hashed as served, so it is never content-decoded."""

    @pytest.mark.parametrize("make_transport", TRANSPORTS)
    async def test_download_returns_the_served_bytes(
        self, make_transport: Callable[[], AsyncHttpTransport]
    ) -> None:
        with _artifact_stub_index(SDIST_BODY) as server:
            url = f"http://127.0.0.1:{server.server_port}/demo-1.0.tar.gz"

            async with AsyncSimpleClient(make_transport()) as client:
                data = await client.download(url)

        assert data == SDIST_BODY
        assert hashlib.sha256(data).hexdigest() == SDIST_SHA256
        assert server.accept_encoding == ["identity"]

    @pytest.mark.parametrize("make_transport", TRANSPORTS)
    async def test_sdist_files_clear_the_published_hash(
        self, make_transport: Callable[[], AsyncHttpTransport]
    ) -> None:
        with _artifact_stub_index(SDIST_BODY) as server:
            url = f"http://127.0.0.1:{server.server_port}/demo-1.0.tar.gz"

            async with CachedAsyncSimpleClient(make_transport(), NullCache()) as client:
                pkg_info, pyproject = await client.get_sdist_files(
                    "demo", "1.0", url, (("sha256", SDIST_SHA256),)
                )

        assert pkg_info is not None
        assert "Name: demo" in pkg_info
        assert pyproject == "[project]\nname = 'demo'\n"
        assert server.accept_encoding == ["identity"]

    @pytest.mark.parametrize("make_transport", TRANSPORTS)
    async def test_sdist_archive_clears_the_published_hash(
        self, make_transport: Callable[[], AsyncHttpTransport]
    ) -> None:
        with _artifact_stub_index(SDIST_BODY) as server:
            url = f"http://127.0.0.1:{server.server_port}/demo-1.0.tar.gz"

            async with CachedAsyncSimpleClient(make_transport(), NullCache()) as client:
                result = await client.get_sdist_archive(
                    "demo", "1.0", url, (("sha256", SDIST_SHA256),)
                )

        assert result == SDIST_BODY
        assert server.accept_encoding == ["identity"]


class TestUnfollowedRedirectAcrossBackends:
    """An unfollowed 300 response has the same meaning to all three backends.

    ``raise_for_status`` is the 4xx/5xx line, so it clears the 300 on every
    backend. The body-reading calls reject it.
    """

    @pytest.mark.parametrize("make_transport", TRANSPORTS)
    async def test_raise_for_status_clears_a_300(
        self, make_transport: Callable[[], AsyncHttpTransport]
    ) -> None:
        with _stub_index([300]) as index:
            url = f"http://127.0.0.1:{index.server_port}/pkg/"

            async with aclosing(make_transport()) as transport:
                response = await transport.get(url)

        assert response.status_code == 300
        response.raise_for_status()

    @pytest.mark.parametrize("make_transport", TRANSPORTS)
    async def test_metadata_sidecar_300_raises(
        self, make_transport: Callable[[], AsyncHttpTransport]
    ) -> None:
        with _stub_index([300]) as index:
            url = f"http://127.0.0.1:{index.server_port}/demo-1.0.whl.metadata"

            async with CachedAsyncSimpleClient(make_transport(), NullCache()) as client:
                with pytest.raises(HttpError, match="300"):
                    await client.get_metadata_text("demo", "1.0", url)


class TestUserAgentAcrossBackends:
    """All three backends send the same User-Agent."""

    @pytest.mark.parametrize("make_transport", TRANSPORTS)
    async def test_get_sends_the_user_agent(
        self, make_transport: Callable[[], AsyncHttpTransport]
    ) -> None:
        with _user_agent_stub_index() as index:
            url = f"http://127.0.0.1:{index.server_port}/simple/pkg/"

            async with aclosing(make_transport()) as transport:
                await transport.get(url)

        assert index.user_agents == [USER_AGENT]

    @pytest.mark.parametrize("make_transport", TRANSPORTS)
    @pytest.mark.parametrize(
        ("headers", "user_agent"),
        [
            (IDENTITY_HEADERS, USER_AGENT),
            ({"user-agent": "my-client", "accept-encoding": "identity"}, "my-client"),
        ],
    )
    async def test_header_overrides_reach_the_server_once(
        self,
        make_transport: Callable[[], AsyncHttpTransport],
        headers: dict[str, str],
        user_agent: str,
    ) -> None:
        with _user_agent_stub_index() as index:
            url = f"http://127.0.0.1:{index.server_port}/files/pkg-1.0.whl"

            async with aclosing(make_transport()) as transport:
                await transport.get(url, headers=headers)

        assert index.user_agents == [user_agent]
        assert index.encodings == ["identity"]


class TestInformationalResponseAcrossBackends:
    """All three backends read past a 1xx and serve the final response.

    RFC 9110 section 15.2: a client must parse one or more 1xx responses
    received before the final response, even when it expects none.
    """

    @pytest.mark.parametrize(
        "informational",
        [
            pytest.param([103], id="early-hints"),
            pytest.param([102], id="processing"),
            pytest.param([103, 103], id="two-early-hints"),
        ],
    )
    @pytest.mark.parametrize("make_transport", TRANSPORTS)
    async def test_get_returns_the_status_after_the_1xx(
        self,
        make_transport: Callable[[], AsyncHttpTransport],
        informational: list[int],
    ) -> None:
        with _early_hints_index(informational) as index:
            url = f"http://127.0.0.1:{index.server_port}/simple/pkg/"

            async with aclosing(make_transport()) as transport:
                response = await transport.get(url)

        assert response.status_code == 200
        assert response.content == EARLY_HINTS_LISTING

    @pytest.mark.parametrize("make_transport", TRANSPORTS)
    async def test_early_hints_do_not_fail_the_listing(
        self, make_transport: Callable[[], AsyncHttpTransport]
    ) -> None:
        with _early_hints_index([103]) as index:
            root = f"http://127.0.0.1:{index.server_port}/simple/"

            async with AsyncSimpleClient(make_transport(), root) as client:
                (wheel,) = (await client.get_listing("pkg")).files

        assert wheel.filename == "pkg-1.0-py3-none-any.whl"


RELATIVE_LISTING = (
    b'{"meta": {"api-version": "1.1"}, "name": "pkg", "files": ['
    b'{"filename": "pkg-1.0-py3-none-any.whl", "url": "pkg-1.0-py3-none-any.whl", '
    b'"hashes": {"sha256": "' + b"0" * 64 + b'"}, "core-metadata": true}]}'
)


class TestMovedProjectPage:
    """A relative file URL resolves against the page the index redirected to.

    RFC 3986 section 5.1.3: the base is the URL the representation was
    retrieved from, which after a redirect is the target rather than the
    requested URL.
    """

    @pytest.mark.parametrize("make_transport", TRANSPORTS)
    async def test_relative_file_url_resolves_against_the_redirect_target(
        self, make_transport: Callable[[], AsyncHttpTransport]
    ) -> None:
        with _moved_index(
            {"/simple/pkg/": "/pypi/simple/pkg/"}, RELATIVE_LISTING
        ) as index:
            root = f"http://127.0.0.1:{index.server_port}"

            async with AsyncSimpleClient(make_transport(), f"{root}/simple/") as client:
                (wheel,) = (await client.get_listing("pkg")).files

            assert index.seen == ["/simple/pkg/", "/pypi/simple/pkg/"]

        assert isinstance(wheel, WheelFile)
        assert wheel.url == f"{root}/pypi/simple/pkg/pkg-1.0-py3-none-any.whl"
        assert wheel.metadata_url == f"{wheel.url}.metadata"

    @pytest.mark.parametrize("make_transport", TRANSPORTS)
    async def test_relative_location_resolves_against_the_hop_that_served_it(
        self, make_transport: Callable[[], AsyncHttpTransport]
    ) -> None:
        """The second hop's ``Location`` is relative to the first hop's target."""
        with _moved_index(
            {"/simple/pkg/": "/pypi/simple/", "/pypi/simple/": "pkg/"},
            RELATIVE_LISTING,
        ) as index:
            root = f"http://127.0.0.1:{index.server_port}"

            async with AsyncSimpleClient(make_transport(), f"{root}/simple/") as client:
                (wheel,) = (await client.get_listing("pkg")).files

        assert wheel.url == f"{root}/pypi/simple/pkg/pkg-1.0-py3-none-any.whl"

    @pytest.mark.parametrize("make_transport", TRANSPORTS)
    def test_redirect_target_survives_a_warm_cache_hit(
        self, make_transport: Callable[[], AsyncHttpTransport], tmp_path: Path
    ) -> None:
        with _moved_index(
            {"/simple/pkg/": "/pypi/simple/pkg/"}, RELATIVE_LISTING
        ) as index:
            root = f"http://127.0.0.1:{index.server_port}"
            index_url = f"{root}/simple/"

            async def read_listing() -> list[WheelFile | SdistFile]:
                cache = OnDiskCache(tmp_path, index_url)
                async with CachedAsyncSimpleClient(
                    make_transport(), cache, index_url
                ) as client:
                    return (await client.get_listing("pkg")).files

            # Reopen the on-disk cache in a fresh loop for the warm read.
            (cold,) = asyncio.run(read_listing())
            (warm,) = asyncio.run(read_listing())

            assert index.seen == ["/simple/pkg/", "/pypi/simple/pkg/"]

        assert warm.url == cold.url
        assert warm.url == f"{root}/pypi/simple/pkg/pkg-1.0-py3-none-any.whl"


class TestRetriedProjectPage:
    """A retried status is not a redirect, so it leaves the base alone.

    urllib3 puts a status, connect, or read retry in the same history as a
    redirect, recorded with the request path rather than an absolute URL.
    """

    @pytest.mark.parametrize("make_transport", TRANSPORTS)
    async def test_relative_file_url_survives_a_retried_status(
        self, make_transport: Callable[[], AsyncHttpTransport]
    ) -> None:
        with _moved_index({}, RELATIVE_LISTING, transient=[503]) as index:
            root = f"http://127.0.0.1:{index.server_port}"

            async with AsyncSimpleClient(make_transport(), f"{root}/simple/") as client:
                (wheel,) = (await client.get_listing("pkg")).files

            assert index.seen == ["/simple/pkg/", "/simple/pkg/"]

        assert isinstance(wheel, WheelFile)
        assert wheel.url == f"{root}/simple/pkg/pkg-1.0-py3-none-any.whl"
        assert wheel.metadata_url == f"{wheel.url}.metadata"

    @pytest.mark.parametrize("make_transport", TRANSPORTS)
    async def test_status_retried_after_a_redirect_keeps_the_redirect_target(
        self, make_transport: Callable[[], AsyncHttpTransport]
    ) -> None:
        with _moved_index(
            {"/simple/pkg/": "/pypi/simple/pkg/"}, RELATIVE_LISTING, transient=[503]
        ) as index:
            root = f"http://127.0.0.1:{index.server_port}"

            async with AsyncSimpleClient(make_transport(), f"{root}/simple/") as client:
                (wheel,) = (await client.get_listing("pkg")).files

            # Each backend can resume at a different point in the redirect chain.
            assert index.transient == []
            assert index.seen[-1] == "/pypi/simple/pkg/"

        assert wheel.url == f"{root}/pypi/simple/pkg/pkg-1.0-py3-none-any.whl"
