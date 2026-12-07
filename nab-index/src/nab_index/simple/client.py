"""Fetch Simple API listings, sidecar metadata and raw artifacts."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_index.http.transport",
    "nab_index.simple._records",
    "nab_index.simple._response",
    "nab_provider.records",
    "nab_provider.serialization",
)

from typing import TYPE_CHECKING

from nab_provider.records import DEFAULT_INDEX_URL
from nab_provider.serialization import SimpleSerialization

from ..http.transport import IDENTITY_HEADERS, raise_unless_ok
from ._records import parse_files
from ._response import (
    HTTP_NOT_FOUND,
    decode_listing_json,
    listing_body,
    listing_url,
    simple_accept_header,
)

if TYPE_CHECKING:
    from typing_extensions import Self

    from nab_provider.records import SdistFile, WheelFile

    from ..http.transport import AsyncHttpTransport

__all__ = ["AsyncSimpleClient"]


class AsyncSimpleClient:
    """Async PyPI Simple API client.

    Uses an :class:`AsyncHttpTransport` for HTTP, so any async HTTP
    library can be plugged in.
    """

    def __init__(
        self,
        transport: AsyncHttpTransport,
        index_url: str | None = None,
    ) -> None:
        """Create a client with the given async HTTP transport."""
        self._transport = transport
        base_url = DEFAULT_INDEX_URL if index_url is None else index_url
        self._index_url = base_url.rstrip("/") + "/"

    async def aclose(self) -> None:
        """Close the underlying transport."""
        await self._transport.aclose()

    async def __aenter__(self) -> Self:
        """Enter the async context manager."""
        return self

    async def __aexit__(self, *args: object) -> None:
        """Exit the async context manager and close the transport."""
        await self.aclose()

    async def get_files(self, package: str) -> list[WheelFile | SdistFile]:
        """Fetch all distribution files for a package.

        A malformed project page raises
        :class:`~nab_provider.errors.MalformedSimpleResponseError`.
        """
        url = listing_url(self._index_url, package)
        accept = simple_accept_header(SimpleSerialization.NEGOTIATE)
        response = await self._transport.get(url, headers={"Accept": accept})
        if response.status_code == HTTP_NOT_FOUND:
            return []

        raise_unless_ok(response, url)
        body = listing_body(
            response, self._index_url, package, SimpleSerialization.NEGOTIATE
        )

        data = decode_listing_json(body, self._index_url, package)
        return parse_files(data, self._index_url, package, page_url=response.url)

    async def get_metadata_text(self, metadata_url: str) -> str:
        """Fetch metadata text from a known PEP 658/714 metadata URL."""
        response = await self._transport.get(metadata_url)
        raise_unless_ok(response, metadata_url)
        return response.text

    async def download(self, url: str) -> bytes:
        """Fetch a distribution artefact (wheel or sdist) as raw bytes."""
        response = await self._transport.get(url, headers=IDENTITY_HEADERS)
        raise_unless_ok(response, url)
        return response.content
