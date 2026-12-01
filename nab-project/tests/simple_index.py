"""Serve a Simple API response through the public index client."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import respx

from nab_index.client import AsyncSimpleClient, SdistFile, WheelFile
from nab_index.httpx_async_transport import HttpxAsyncTransport

if TYPE_CHECKING:
    from nab_index.transport import JsonValue


def read_listing(data: JsonValue, package: str) -> list[WheelFile | SdistFile]:
    """Read distribution records from an in-memory listing response."""
    return asyncio.run(_read_listing(data, package))


async def _read_listing(data: JsonValue, package: str) -> list[WheelFile | SdistFile]:
    index = "https://example.com/simple/"
    with respx.mock() as router:
        router.get(f"{index}{package}/").respond(json=data)
        async with AsyncSimpleClient(HttpxAsyncTransport(), index) as client:
            return await client.get_files(package)
