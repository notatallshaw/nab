"""urllib3-based async HTTP transport for nab-index.

urllib3 is sync. To present an async surface we run each request
in a worker thread via ``asyncio.to_thread``. This is useful for
benchmarking against the natively-async backends, and for cases
where users already have urllib3 in their environment.
"""

from __future__ import annotations

__lazy_modules__ = (
    "asyncio",
    "base64",
    "nab_index.errors",
    "nab_index.http._wire",
    "nab_index.http.transport",
    "nab_index.urls",
    "ssl",
    "time",
    "urllib.parse",
)

import asyncio
import http.client
import ssl
import threading
import time
from base64 import b64encode
from typing import TYPE_CHECKING, Any, Final, cast
from urllib.parse import unquote, urljoin, urlsplit

import truststore
import urllib3
import urllib3.connection

from .._compat import override
from ..errors import HttpError
from ..urls import url_for_diagnostic
from ._response import ResponseBody
from ._retry import (
    BACKOFF_FACTOR,
    BACKOFF_JITTER,
    is_certificate_error,
    next_delay,
    retry_after_seconds,
)
from ._retry_limits import MAX_REDIRECTS, MAX_RETRIES, RETRY_STATUSES
from ._wire import (
    ContentDecodingError,
    accepts_gzip,
    decode_body,
    merge_request_headers,
    raise_for_error_status,
    request_failure,
)
from .transport import IDENTITY_HEADERS, prefetch_settings_for_backend

if TYPE_CHECKING:
    from collections.abc import Mapping
    from io import BufferedReader

    from urllib3.util.retry import RequestHistory

__all__ = [
    "Urllib3AsyncTransport",
]


# urllib3's default read timeout is None, so bound it against a stalled index.
_DEFAULT_TIMEOUT_SECONDS = 5.0


class _BoundedRetry(urllib3.Retry):
    """Cap Retry-After delays and ignore malformed values."""

    @override
    def is_exhausted(self) -> bool:
        history: tuple[RequestHistory, ...] = self.history
        return super().is_exhausted() or (
            bool(history) and is_certificate_error(history[-1].error)
        )

    @override
    def get_retry_after(self, response: urllib3.BaseHTTPResponse) -> float | None:
        value = response.headers.get("Retry-After")
        return None if value is None else retry_after_seconds(value)


GET_RETRY = _BoundedRetry(
    # A shared total would count redirects against the transient budget.
    total=None,
    connect=MAX_RETRIES,
    read=MAX_RETRIES,
    status=MAX_RETRIES,
    other=MAX_RETRIES,
    redirect=MAX_REDIRECTS,
    status_forcelist=RETRY_STATUSES,
    backoff_factor=BACKOFF_FACTOR,
    backoff_jitter=BACKOFF_JITTER,
    # Return the final HTTP status to the caller when retries run out.
    raise_on_status=False,
)


class _SSLContext(truststore.SSLContext):
    """truststore SSLContext that answers urllib3-future's cert probe.

    urllib3-future removed the ``ssl_context is None`` guard from
    ``ssl_wrap_socket`` in commit ``23d13d6`` (Jun 2025) and now calls
    ``context.cert_store_stats()`` whenever no ``ca_certs`` is supplied;
    truststore's ``cert_store_stats`` raises ``NotImplementedError`` by
    design (``sethmlarson/truststore`` commit ``63dc9e1``, Feb 2023).
    Returning a non-empty count tells urllib3-future the context already
    has trust roots, which is true: truststore delegates verification to
    the OS framework. Upstream ``urllib3`` 2.x is unaffected because PR
    1566 (Apr 2019) left the guard in place. Drop this subclass once
    urllib3-future restores the guard.
    """

    @override
    def cert_store_stats(self) -> dict[str, int]:
        return {"x509_ca": 1, "x509": 1, "crl": 0}


# RFC 9110 section 15.2: a status below 200 is informational, and the client
# keeps reading for the final response behind it.
_FINAL_STATUS_MIN: Final = 200


class _HeaderReader:
    """Reject EOF while the stdlib parser reads status and header lines."""

    def __init__(self, reader: BufferedReader) -> None:
        self._reader = reader

    def readline(self, limit: int = -1) -> bytes:
        line = self._reader.readline(limit)
        if not line:
            raise http.client.IncompleteRead(line)

        return line

    def close(self) -> None:
        self._reader.close()


class _FinalStatusResponse(http.client.HTTPResponse):
    """``http.client`` response that reads past 1xx informational responses.

    ``begin`` skips a ``100 Continue`` and stops at every other status, so a
    ``103 Early Hints`` (RFC 8297) becomes the response and the real one is
    never parsed. ``begin`` returns early once ``headers`` is set, so clearing
    it back to ``None`` re-enters the parse for the next status.
    """

    @override
    def begin(self) -> None:
        reader = self.fp
        # begin() uses only readline() and close() on its buffered stream.
        guarded_reader = cast("BufferedReader", _HeaderReader(reader))
        self.fp = guarded_reader
        try:
            super().begin()
            while self.status < _FINAL_STATUS_MIN:
                self.headers = None  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
                super().begin()
        except BaseException:
            if self.fp is guarded_reader:
                self.fp = reader
            raise
        else:
            self.fp = reader


# urllib3 picks its pool class from the manager and its connection class from
# the pool, so reaching the response class means subclassing both.
class _HTTPConnection(urllib3.connection.HTTPConnection):
    response_class: type[http.client.HTTPResponse] = _FinalStatusResponse


class _HTTPSConnection(urllib3.connection.HTTPSConnection):
    response_class: type[http.client.HTTPResponse] = _FinalStatusResponse


# urllib3's concrete connections use Final socket options, while the pool's
# connection protocol declares the member as mutable.
class _HTTPConnectionPool(urllib3.HTTPConnectionPool):
    ConnectionCls: type[Any] = _HTTPConnection


class _HTTPSConnectionPool(urllib3.HTTPSConnectionPool):
    ConnectionCls: type[Any] = _HTTPSConnection


def _authorization_headers(url: str, headers: dict[str, str]) -> dict[str, str]:
    """Supply URL credentials when there is no explicit Authorization header."""
    if "@" not in url or any(name.lower() == "authorization" for name in headers):
        return headers

    parts = urlsplit(url)
    if not parts.username and not parts.password:
        return headers

    credentials = f"{unquote(parts.username or '')}:{unquote(parts.password or '')}"
    token = b64encode(credentials.encode()).decode("ascii")
    return {**headers, "Authorization": f"Basic {token}"}


def _final_url(response: urllib3.BaseHTTPResponse, requested_url: str) -> str:
    """Return the absolute URL ``response`` was retrieved from.

    urllib3 records status, connect, and read retries in the same history as
    redirects, and records them with the request path alone, so only a hop
    carrying a ``Location`` moves the URL. A ``Location`` is reported verbatim
    and may be relative, so each is resolved against the URL that served it
    (RFC 3986 section 5.1.3).
    """
    history = response.retries.history if response.retries is not None else ()

    url = requested_url
    for hop in history:
        if hop.redirect_location:
            url = urljoin(hop.url or url, hop.redirect_location)
    return url


class _Urllib3Response(ResponseBody):
    """Adapter that gives a urllib3 response the HttpResponse shape.

    The transport reads the raw body, decodes it when the request accepts
    gzip, and passes the resulting bytes to this adapter.
    """

    __slots__ = ("_requested_url", "_response")

    def __init__(
        self, response: urllib3.BaseHTTPResponse, content: bytes, requested_url: str
    ) -> None:
        super().__init__(content)
        self._response = response
        self._requested_url = requested_url

    @property
    def status_code(self) -> int:
        return self._response.status

    @property
    def url(self) -> str:
        return _final_url(self._response, self._requested_url)

    @property
    def headers(self) -> Mapping[str, str]:
        return self._response.headers

    def raise_for_status(self) -> None:
        raise_for_error_status(self._response.status, self.url)


class _ThreadState(threading.local):
    """Hold the pool belonging to the current executor thread."""

    pool: urllib3.PoolManager | None = None


class Urllib3AsyncTransport:
    """Async HTTP transport using urllib3 (sync) wrapped in to_thread.

    Each ``get`` runs the underlying sync request on the asyncio default
    executor.  A separate :class:`~urllib3.PoolManager` (and truststore
    SSLContext) is kept per worker thread: truststore toggles the
    context's ``verify_mode`` to ``CERT_NONE`` for the duration of each
    ``wrap_socket`` (truststore#209), so sharing one context across the
    executor threads races that toggle and trips spurious
    ``InsecureRequestWarning``s.  One context per thread means no two
    threads ever touch the same context; connections are still reused
    within each thread.
    """

    def __init__(
        self,
        *,
        num_pools: int = 10,
        maxsize: int = 50,
        timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        """Create a transport."""
        self.prefetch_settings = prefetch_settings_for_backend("urllib3")
        self._num_pools = num_pools
        self._maxsize = maxsize
        self._timeout = timeout
        self._local = _ThreadState()
        self._pools: set[urllib3.PoolManager] = set()
        self._pools_lock = threading.Lock()

    def _pool(self) -> urllib3.PoolManager:
        """Return this worker thread's pool, creating it on first use."""
        pool = self._local.pool
        if pool is None:
            pool = urllib3.PoolManager(
                num_pools=self._num_pools,
                maxsize=self._maxsize,
                ssl_context=_SSLContext(ssl.PROTOCOL_TLS_CLIENT),
            )

            # ty infers exact class objects for urllib3's default map,
            # even though PoolManager accepts subclasses of each pool.
            classes: dict[
                str,
                type[urllib3.HTTPConnectionPool | urllib3.HTTPSConnectionPool],
            ] = {
                "http": _HTTPConnectionPool,
                "https": _HTTPSConnectionPool,
            }
            pool.pool_classes_by_scheme = classes  # ty: ignore[invalid-assignment]

            with self._pools_lock:
                self._local.pool = pool
                self._pools.add(pool)
        return pool

    def _request(self, url: str, headers: dict[str, str]) -> _Urllib3Response:
        """Issue the GET on this worker thread, retrying a truncated body.

        The body is fetched raw, and decoded with ``decode_body`` when the
        request asked for gzip. urllib3's retries cover connection errors and
        statuses, not a body that decodes short, so that case is retried here
        on the same schedule.
        """
        # PoolManager strips the request's authorization on cross-origin redirects.
        headers = _authorization_headers(url, headers)
        pool = self._pool()
        decode = accepts_gzip(headers)
        failures = 0

        while True:
            response = pool.request(
                "GET",
                url,
                headers=headers,
                timeout=self._timeout,
                retries=GET_RETRY,
                decode_content=False,
            )

            if not decode:
                return _Urllib3Response(response, response.data, url)

            try:
                content = decode_body(
                    response.data, response.headers.get("Content-Encoding")
                )
            except ContentDecodingError:
                failures += 1
                if failures > MAX_RETRIES:
                    raise

                time.sleep(next_delay(failures))
                continue

            return _Urllib3Response(response, content, url)

    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> _Urllib3Response:
        """Send a GET request, off-loaded to a worker thread.

        ``headers`` overrides the default gzip and user-agent fields. Pass
        :data:`~nab_index.http.transport.IDENTITY_HEADERS` to read the original
        bytes. The request carries the merged fields because urllib3 replaces
        the pool's headers whenever it receives request headers.
        """
        request_headers = merge_request_headers(headers)
        try:
            return await asyncio.to_thread(self._request, url, request_headers)
        except Exception as exc:
            # A malformed IPv6 host in a redirect's Location makes urllib3's
            # urljoin re-parse raise a bare ValueError, outside its HTTPError
            # hierarchy.
            raise request_failure(url, exc) from exc

    def _bounded_request(
        self, url: str, headers: dict[str, str], limit: int
    ) -> _Urllib3Response:
        with self._pool().request(
            "GET",
            url,
            headers=_authorization_headers(url, headers),
            timeout=self._timeout,
            retries=GET_RETRY,
            preload_content=False,
            decode_content=False,
        ) as response:
            content = response.read(limit + 1, decode_content=False)
            if len(content) > limit:
                msg = f"Response exceeds {limit} bytes for {url_for_diagnostic(url)}"
                raise HttpError(msg)

            return _Urllib3Response(response, content, url)

    async def get_bounded(
        self, url: str, limit: int, *, headers: dict[str, str] | None = None
    ) -> _Urllib3Response:
        """Reject an identity-encoded response longer than `limit` bytes."""
        request_headers = merge_request_headers({**(headers or {}), **IDENTITY_HEADERS})
        try:
            return await asyncio.to_thread(
                self._bounded_request, url, request_headers, limit
            )
        except Exception as exc:
            raise request_failure(url, exc) from exc

    async def aclose(self) -> None:
        """Release this run's pools so a later run starts with fresh connections."""
        with self._pools_lock:
            pools = self._pools.copy()
            self._local = _ThreadState()

        for pool in pools:
            await asyncio.to_thread(pool.clear)

        # Keep failed cleanups available for retry and leave newly created pools alone.
        with self._pools_lock:
            self._pools.difference_update(pools)
