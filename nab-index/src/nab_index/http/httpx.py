"""httpx-based async HTTP transport for nab-index."""

from __future__ import annotations

__lazy_modules__ = (
    "httpx",
    "nab_index.http._httpx",
    "nab_index.http._optional",
    "nab_index.http._response",
    "nab_index.http._retry_limits",
    "nab_index.http.transport",
    "ssl",
    "truststore",
)

import ssl

import httpx
import truststore

from ._httpx import get_with_retries
from ._optional import require_backend
from ._response import HttpxResponse
from ._retry_limits import MAX_REDIRECTS
from .transport import prefetch_settings_for_backend

__all__ = [
    "HttpxAsyncTransport",
]


class HttpxAsyncTransport:
    """Async HTTP transport using httpx.

    HTTP/2 is enabled by default for connection multiplexing.
    """

    def __init__(self, *, http2: bool = True) -> None:
        """Create a transport."""
        require_backend("httpx", http2=http2)
        self.prefetch_settings = prefetch_settings_for_backend("httpx")
        self._client = httpx.AsyncClient(
            http2=http2,
            # httpx defaults this off, unlike urllib3 and pip; the Simple
            # API relies on redirects (canonicalising URLs, mirrors, CDNs).
            follow_redirects=True,
            max_redirects=MAX_REDIRECTS,
            verify=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
        )

    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> HttpxResponse:
        """Get a response, retrying transient network and decoding failures."""
        response, content = await get_with_retries(
            lambda: self._client,
            url,
            headers=headers,
            request_error=httpx.HTTPError,
            terminal_errors=(httpx.TooManyRedirects, httpx.UnsupportedProtocol),
        )
        return HttpxResponse(response, content)

    async def aclose(self) -> None:
        """Close the underlying client."""
        await self._client.aclose()
