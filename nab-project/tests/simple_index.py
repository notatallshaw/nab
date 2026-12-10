"""Serve a Simple API response through the public index client."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import respx

from nab_index.http.httpx import HttpxAsyncTransport
from nab_index.simple.client import AsyncSimpleClient
from nab_provider.index.files import SdistFile, WheelFile

if TYPE_CHECKING:
    from collections.abc import Mapping


def read_listing(
    data: Mapping[str, object], package: str
) -> list[WheelFile | SdistFile]:
    """Read distribution records from an in-memory listing response."""
    return asyncio.run(_read_listing(data, package))


async def _read_listing(
    data: Mapping[str, object], package: str
) -> list[WheelFile | SdistFile]:
    index = "https://example.com/simple/"
    with respx.mock() as router:
        router.get(f"{index}{package}/").respond(json=data)
        async with AsyncSimpleClient(HttpxAsyncTransport(), index) as client:
            return (await client.get_listing(package)).files
