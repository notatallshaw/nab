"""HTTP transport abstractions for nab-index.

Defines minimal protocols for async HTTP GET requests.
Implementations can use any async HTTP library (httpx, or urllib3
wrapped in to_thread, etc.).
"""

from __future__ import annotations

__lazy_modules__ = (
    "gzip",
    "nab_index.retry_limits",
    "nab_index.urls",
    "nab_provider.errors",
    "nab_provider.fetch_port",
    "zlib",
)

import gzip
import zlib
from typing import TYPE_CHECKING, Final, Protocol, runtime_checkable

from nab_provider.errors import HttpError, UnserveableUrlError
from nab_provider.fetch_port import PrefetchSettings

from ._json_decode import JsonValue
from ._version import __version__
from .retry_limits import RETRY_STATUSES
from .urls import url_for_diagnostic

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "DEFAULT_HEADERS",
    "IDENTITY_HEADERS",
    "USER_AGENT",
    "AsyncHttpTransport",
    "ContentDecodingError",
    "HttpError",
    "HttpResponse",
    "IdleClosableTransport",
    "JsonValue",
    "TunedHttpTransport",
    "UnserveableUrlError",
    "accepts_gzip",
    "decode_body",
    "merge_request_headers",
    "prefetch_settings_for_backend",
    "raise_for_error_status",
    "raise_unless_ok",
    "request_failure",
]

# The name PyPI's API guidelines ask a client to send.
USER_AGENT: Final[str] = f"nab-index/{__version__}"

# Sent on every request unless the caller overrides an entry.
DEFAULT_HEADERS: Final[dict[str, str]] = {
    "Accept-Encoding": "gzip",
    "User-Agent": USER_AGENT,
}

# For a caller that needs the body exactly as stored, undecoded.
IDENTITY_HEADERS: Final[dict[str, str]] = {"Accept-Encoding": "identity"}

_HTTP_BAD_REQUEST: Final = 400
_HTTP_SERVER_ERROR: Final = 500
_CONTENT_STATUSES: Final[frozenset[int]] = frozenset({200, 203})

# RFC 9110 8.4.1.3: "x-gzip" is the same coding as "gzip".
_GZIP_CODINGS: Final[frozenset[str]] = frozenset({"gzip", "x-gzip"})


class ContentDecodingError(Exception):
    """A response body did not decode as its Content-Encoding promised."""


def merge_request_headers(overrides: Mapping[str, str] | None) -> dict[str, str]:
    """Merge HTTP fields case-insensitively, keeping each caller-supplied name."""
    if not overrides:
        return dict(DEFAULT_HEADERS)

    fields = {name.lower(): (name, value) for name, value in DEFAULT_HEADERS.items()}
    for name, value in overrides.items():
        fields[name.lower()] = (name, value)
    return dict(fields.values())


def _quality(params: str) -> float:
    """Return an Accept-Encoding entry's ``q`` value, 1.0 when it carries none.

    A ``q`` that does not parse reads as a refusal.
    """
    for param in params.split(";"):
        key, _, value = param.partition("=")
        if key.strip().lower() == "q":
            try:
                return float(value)
            except ValueError:
                return 0.0
    return 1.0


def accepts_gzip(request_headers: Mapping[str, str]) -> bool:
    """Whether ``request_headers`` asked the server for gzip.

    A static file server derives Content-Encoding from the filename, so it
    serves a ``.tar.gz`` as its own untouched bytes under
    ``Content-Encoding: gzip``. Decoding that yields a bare tar, which no
    published digest covers, so only a coding the request asked for may be
    undone.
    """
    folded = {name.lower(): value for name, value in request_headers.items()}
    gzip_listed = False
    wildcard_allowed = False
    for entry in folded.get("accept-encoding", "").split(","):
        name, _, params = entry.partition(";")
        coding = name.strip().lower()
        if coding in _GZIP_CODINGS:
            gzip_listed = True
            if _quality(params) > 0:
                return True
        elif coding == "*" and _quality(params) > 0:
            wildcard_allowed = True

    # An explicit refusal overrides the wildcard in either order (RFC 9110 §12.5.3).
    return wildcard_allowed and not gzip_listed


def decode_body(body: bytes, content_encoding: str | None) -> bytes:
    """Return ``body`` decoded per ``content_encoding``.

    Transports fetch bodies undecoded and decode them here: the HTTP
    libraries' own gzip decoders accept a stream cut before its trailer
    and hand back a silent prefix under a 200, while :func:`gzip.decompress`
    checks the trailer (CRC and length) and turns the truncation into
    :class:`ContentDecodingError`.

    Only gzip is handled, the one coding the transports advertise; any
    other coding passes through untouched. An empty body also passes
    through: a bodiless response (a 304) may still carry the
    representation's Content-Encoding.
    """
    if not body or content_encoding is None:
        return body
    if content_encoding.strip().lower() not in _GZIP_CODINGS:
        return body
    try:
        return gzip.decompress(body)
    except (EOFError, zlib.error, gzip.BadGzipFile) as exc:
        msg = f"gzip response body is truncated or corrupt: {exc}"
        raise ContentDecodingError(msg) from exc


class HttpResponse(Protocol):
    """Minimal HTTP response shape, shared by sync and async transports."""

    @property
    def status_code(self) -> int:
        """HTTP status code (e.g. 200, 304, 404)."""
        ...

    @property
    def url(self) -> str:
        """Absolute URL the body was retrieved from, after any redirect.

        RFC 3986 section 5.1.3: this, not the requested URL, is the base a
        relative URL inside the body resolves against.
        """
        ...

    @property
    def headers(self) -> Mapping[str, str]:
        """Response headers, case-insensitive lookup by lowercased key."""
        ...

    @property
    def content(self) -> bytes:
        """Response body as bytes."""
        ...

    @property
    def text(self) -> str:
        """Response body as text."""
        ...

    def json(self) -> JsonValue:
        """Response body parsed as JSON."""
        ...

    def raise_for_status(self) -> None:
        """Raise :class:`HttpError` for 4xx/5xx responses.

        The body remains readable; see :func:`raise_unless_ok`.
        """
        ...


class AsyncHttpTransport(Protocol):
    """Minimal async HTTP transport for Simple API access.

    Implementations are responsible for connection pooling and
    HTTP version negotiation. Concurrency limits are managed by
    the caller (e.g. via asyncio.Semaphore).
    """

    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> HttpResponse:
        """Send a GET request and return the response.

        An implementation must not decode a coding ``headers`` did not ask
        for; see :func:`accepts_gzip`.

        Raises :class:`HttpError` on a connection or transport failure.
        """
        ...

    async def aclose(self) -> None:
        """Release resources."""
        ...


@runtime_checkable
class IdleClosableTransport(AsyncHttpTransport, Protocol):
    """A transport that can close before creating asynchronous resources."""

    def close_without_loop(self) -> bool:
        """Close synchronously, or return False without changing active resources."""
        ...


@runtime_checkable
class TunedHttpTransport(AsyncHttpTransport, Protocol):
    """An HTTP transport that recommends speculative metadata windows."""

    @property
    def prefetch_settings(self) -> PrefetchSettings:
        """The recommended windows, below explicit caller overrides."""
        ...


def prefetch_settings_for_backend(backend: str) -> PrefetchSettings:
    """Return a fresh set of recommendations for a built-in HTTP backend."""
    if backend == "httpx2":
        return PrefetchSettings(lookahead_versions=0)
    if backend == "httpx":
        return PrefetchSettings(lookahead_versions=32)
    if backend == "urllib3":
        return PrefetchSettings(lookahead_versions=16)
    msg = f"Unknown HTTP backend: {backend}"
    raise ValueError(msg)


def raise_for_error_status(status: int, url: str) -> None:
    """Raise :class:`HttpError` for a 4xx/5xx ``status``.

    A client error outside :data:`~nab_index.retry_limits.RETRY_STATUSES`
    raises the :class:`UnserveableUrlError` subclass: the retry policy calls
    those the index's answer rather than a blip, so they name the URL, not the
    moment.
    """
    if status < _HTTP_BAD_REQUEST:
        return

    msg = f"HTTP {status} for {url_for_diagnostic(url)}"
    if status < _HTTP_SERVER_ERROR and status not in RETRY_STATUSES:
        raise UnserveableUrlError(msg)
    raise HttpError(msg)


def raise_unless_ok(response: HttpResponse, url: str) -> None:
    """Raise :class:`HttpError` unless ``response`` carries the requested content.

    :meth:`HttpResponse.raise_for_status` clears everything under 400, but a
    204 has no content (RFC 9110 section 15.3.5) and a 3xx a transport did not
    follow names another resource (section 15.4). A 203 passes with the 200:
    its body is the representation a transforming proxy rewrote (section
    15.3.4).
    """
    response.raise_for_status()
    if response.status_code not in _CONTENT_STATUSES:
        msg = (
            f"HTTP {response.status_code} for {url_for_diagnostic(url)} "
            "is not the requested content"
        )
        raise HttpError(msg)


def request_failure(url: str, cause: Exception) -> HttpError:
    """Report a failed GET without credentials from the requested URL."""
    display_url = url_for_diagnostic(url)
    detail = str(cause)

    # Some backends repeat the requested URL in the exception detail.
    if url and display_url != url:
        detail = detail.replace(url, display_url)

    return HttpError(f"GET {display_url} failed: {detail}")
