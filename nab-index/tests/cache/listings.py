"""A shared Simple API response and its matching cache records."""

from __future__ import annotations

import json
import time
from pathlib import Path

from nab_index.cache import CacheBackend, CachePolicy, OnDiskCache
from nab_index.cache._parsed_listing import encode
from nab_index.http.transport import AsyncHttpTransport
from nab_index.simple._records import parse_files
from nab_index.simple.cached import CachedAsyncSimpleClient, ParsedCacheStats
from nab_index.simple.files import DistFile
from nab_index.simple.json_values import JsonObject
from nab_index.simple.listing import ListingResult

# Exercise both the constructor URL and the normalized URL used to resolve links.
INDEX = "https://pypi.org/simple"
BASE_URL = f"{INDEX}/"
PAGE_URL = f"{BASE_URL}pkg/"

ROWS: tuple[JsonObject, ...] = (
    {
        "filename": "pkg-1.0-py3-none-any.whl",
        "url": "https://files.example.com/pkg-1.0-py3-none-any.whl",
        "requires-python": ">=3.8",
        "core-metadata": {"sha256": "abc"},
        "hashes": {"sha256": "deadbeef"},
    },
    {
        "filename": "pkg-1.0.tar.gz",
        "url": "https://files.example.com/pkg-1.0.tar.gz",
        "hashes": {"sha256": "cafef00d"},
    },
)
LISTING: JsonObject = {
    "meta": {"api-version": "1.0"},
    "name": "pkg",
    "files": [*ROWS],
}
BODY = json.dumps(LISTING).encode()
PARSED = parse_files(LISTING, BASE_URL, "pkg")

_INSTALLER = {
    "meta": {"api-version": "1.0"},
    "name": "pkg",
    "files": [
        {
            "filename": "pkg-1.0.win32.exe",
            "url": "https://files.example.com/pkg-1.0.win32.exe",
            "hashes": {"sha256": "deadbeef"},
        }
    ],
}
INSTALLER_ONLY_BYTES = json.dumps(_INSTALLER).encode()


def make_cache(root: Path) -> OnDiskCache:
    """Open the cache for the listing's index."""
    return OnDiskCache(root, INDEX)


def warm_listing(
    cache: OnDiskCache, *, fresh: bool = True, body: bytes = BODY
) -> tuple[list[DistFile], str]:
    """Store the raw page, freshness policy and records bound to its digest."""
    policy = CachePolicy(
        fetched_at=int(time.time()) if fresh else 0,
        max_age=99999 if fresh else 0,
        etag="e",
        page_url=PAGE_URL,
    )
    digest = cache.put_simple("pkg", body, policy)
    assert digest is not None

    files = parse_files(json.loads(body), BASE_URL, "pkg")
    cache.put_simple_parsed("pkg", encode(files, digest, page_url=PAGE_URL))
    return files, digest


async def lookup(
    transport: AsyncHttpTransport,
    cache: CacheBackend,
    *,
    offline: bool = False,
    parsed_stats: ParsedCacheStats | None = None,
) -> ListingResult:
    """Read one page and finish pending writes in the same event loop."""
    async with CachedAsyncSimpleClient(
        transport, cache, INDEX, offline=offline, parsed_stats=parsed_stats
    ) as client:
        return await client.get_listing("pkg")
