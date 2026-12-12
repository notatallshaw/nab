"""HTTP response and transport contracts for nab-index."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_index.urls",
    "nab_provider.errors",
    "nab_provider.fetch_port",
)

from typing import TYPE_CHECKING, Final, Protocol, runtime_checkable

from nab_provider.errors import HttpError as _HttpError
from nab_provider.fetch_port import PrefetchSettings

from ..urls import url_for_diagnostic

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

__all__ = [
    "IDENTITY_HEADERS",
    "AsyncHttpTransport",
    "DeferredHttpTransport",
    "HttpResponse",
    "IdleClosableTransport",
    "TunedHttpTransport",
    "prefetch_settings_for_backend",
    "raise_unless_ok",
]

# For a caller that needs the body exactly as stored, undecoded.
IDENTITY_HEADERS: Final[dict[str, str]] = {"Accept-Encoding": "identity"}

_CONTENT_STATUSES: Final[frozenset[int]] = frozenset({200, 203})


class HttpResponse(Protocol):
    """Minimal HTTP response shape, shared by sync and async transports."""

    @property
    def status_code(self) -> int:
        """HTTP status code (e.g. 200, 304, 404)."""
        ...

    @property
    def url(self) -> str:
        """Absolute URL the body was retrieved from, after any redirect.

        Resolve links in the body against this URL (RFC 3986, section 5.1.3).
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

    def raise_for_status(self) -> None:
        """Raise :class:`~nab_provider.errors.HttpError` for 4xx/5xx responses.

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

        Implementations decode only content codings that the request accepts.
        Connection and transport failures raise :class:`~nab_provider.errors.HttpError`.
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


class DeferredHttpTransport:
    """Create a transport on its first request.

    One caller event loop owns the transport. The factory runs synchronously
    before the first request yields, so concurrent requests share its result.
    """

    def __init__(
        self,
        create: Callable[[], AsyncHttpTransport],
        prefetch_settings: PrefetchSettings,
    ) -> None:
        """Keep the client factory and the caller's prefetch settings."""
        self._create = create
        self._transport: AsyncHttpTransport | None = None
        self.prefetch_settings = prefetch_settings

    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> HttpResponse:
        """Send a request, creating the transport if needed."""
        if self._transport is None:
            self._transport = self._create()
        return await self._transport.get(url, headers=headers)

    async def aclose(self) -> None:
        """Release resources if a request created the transport."""
        if self._transport is not None:
            await self._transport.aclose()

    def close_without_loop(self) -> bool:
        """Report whether there are resources that need asynchronous cleanup."""
        return self._transport is None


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


def raise_unless_ok(response: HttpResponse, url: str) -> None:
    """Require a response that carries the requested content.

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
        raise _HttpError(msg)
