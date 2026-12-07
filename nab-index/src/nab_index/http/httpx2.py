"""httpx2-based async HTTP transport for nab-index."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_index.http._httpx",
    "nab_index.http._optional",
    "nab_index.http._response",
    "nab_index.http._retry_limits",
    "nab_index.http.transport",
    "ssl",
    "truststore",
)

import ssl
from typing import TYPE_CHECKING

import truststore

from ._httpx import get_with_retries
from ._optional import require_backend
from ._response import HttpxResponse
from ._retry_limits import MAX_REDIRECTS
from .transport import prefetch_settings_for_backend

if TYPE_CHECKING:
    import httpx2

__all__ = [
    "Httpx2AsyncTransport",
]


class Httpx2AsyncTransport:
    """Async HTTP transport using httpx2.

    HTTP/2 is enabled by default for connection multiplexing.
    """

    def __init__(self, *, http2: bool = True) -> None:
        """Check optional package availability and defer the client until a request."""
        require_backend("httpx2", http2=http2)
        self.prefetch_settings = prefetch_settings_for_backend("httpx2")
        self._http2 = http2
        self._client: httpx2.AsyncClient | None = None
        self._closed = False

    def _client_for_request(self) -> httpx2.AsyncClient:
        """Return the reusable client, refusing requests after close."""
        if self._closed:
            msg = "HTTP transport is closed"
            raise RuntimeError(msg)

        client = self._client
        if client is None:
            import httpx2  # noqa: PLC0415 - defer the optional client until a request

            client = httpx2.AsyncClient(
                http2=self._http2,
                # Simple API URLs may redirect to mirrors or a canonical project name.
                follow_redirects=True,
                max_redirects=MAX_REDIRECTS,
                verify=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
            )
            self._client = client

        return client

    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> HttpxResponse:
        """Get a response, retrying transient network and decoding failures."""
        import httpx2  # noqa: PLC0415 - use the optional library's request errors

        response, content = await get_with_retries(
            self._client_for_request,
            url,
            headers=headers,
            request_error=httpx2.HTTPError,
            terminal_errors=(httpx2.TooManyRedirects, httpx2.UnsupportedProtocol),
        )
        return HttpxResponse(response, content)

    async def aclose(self) -> None:
        """Close an existing client without constructing an unused one."""
        self._closed = True
        client = self._client
        if client is not None:
            await client.aclose()

    def close_without_loop(self) -> bool:
        """Close synchronously only when no client has been constructed."""
        if self._client is not None:
            return False

        self._closed = True
        return True
