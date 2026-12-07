"""First-request transport creation through real cache and request paths."""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING

import pytest

from nab_index._compat import override
from nab_index.cache import CachePolicy, OnDiskCache
from nab_index.http.transport import DeferredHttpTransport
from nab_index.simple.cached import CachedAsyncSimpleClient
from nab_provider.fetch_port import PrefetchSettings
from nab_test_support.http import FixtureResponse

if TYPE_CHECKING:
    from pathlib import Path

    from nab_index.http.transport import HttpResponse

_INDEX = "https://example.invalid/simple/"
_BODY = json.dumps(
    {
        "meta": {"api-version": "1.0"},
        "files": [
            {
                "filename": "foo-1.0-py3-none-any.whl",
                "url": "https://example.invalid/foo.whl",
                "hashes": {},
            }
        ],
    }
).encode()


class RecordingTransport:
    """Return one HTTP response while recording requests and resource closure."""

    def __init__(self, response: FixtureResponse) -> None:
        self.response = response
        self.requests: list[tuple[str, dict[str, str] | None]] = []
        self.closes = 0
        self.creations = 0

    def create(self) -> RecordingTransport:
        self.creations += 1
        return self

    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> HttpResponse:
        self.requests.append((url, headers))
        await asyncio.sleep(0)
        return self.response

    async def aclose(self) -> None:
        self.closes += 1


class FailingTransport(RecordingTransport):
    """Fail the request after the transport has been created."""

    @override
    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> HttpResponse:
        raise OSError("request failed")


def test_close_before_first_request_leaves_the_factory_unused() -> None:
    inner = RecordingTransport(FixtureResponse(200, {}, b"", _INDEX))
    transport = DeferredHttpTransport(inner.create, PrefetchSettings())

    assert transport.close_without_loop()
    asyncio.run(transport.aclose())

    assert inner.creations == 0
    assert inner.closes == 0


@pytest.mark.parametrize("cache_state", ["fresh", "stale", "missing"])
def test_cache_state_controls_client_creation(tmp_path: Path, cache_state: str) -> None:
    cache = OnDiskCache(tmp_path, _INDEX)
    if cache_state != "missing":
        cache.put_simple(
            "foo",
            _BODY,
            CachePolicy(
                int(time.time()) - 60,
                3600 if cache_state == "fresh" else 0,
                '"v1"',
                page_url=_INDEX + "foo/",
            ),
        )
    response = FixtureResponse(
        304 if cache_state == "stale" else 200,
        content=b"" if cache_state == "stale" else _BODY,
        headers={
            "cache-control": "max-age=3600",
            "content-type": "application/vnd.pypi.simple.v1+json",
        },
        url=_INDEX + "foo/",
    )
    inner = RecordingTransport(response)

    async def read_and_close() -> None:
        client = CachedAsyncSimpleClient(
            DeferredHttpTransport(inner.create, PrefetchSettings()), cache, _INDEX
        )
        async with client:
            files = (await client.get_listing("foo")).files
            assert [file.filename for file in files] == ["foo-1.0-py3-none-any.whl"]

    asyncio.run(read_and_close())

    if cache_state == "fresh":
        assert inner.creations == 0
        assert inner.requests == []
        assert inner.closes == 0
    else:
        assert inner.creations == 1
        assert len(inner.requests) == 1
        assert inner.closes == 1
        if cache_state == "stale":
            assert inner.requests[0][1] is not None
            assert inner.requests[0][1]["If-None-Match"] == '"v1"'


def test_concurrent_first_requests_share_one_client() -> None:
    inner = RecordingTransport(FixtureResponse(200, {}, b"", _INDEX))

    async def fetch_and_close() -> None:
        transport = DeferredHttpTransport(inner.create, PrefetchSettings())
        await asyncio.gather(
            transport.get(_INDEX + "a/"),
            transport.get(_INDEX + "b/", headers={"accept": "text/plain"}),
        )
        assert not transport.close_without_loop()
        assert inner.closes == 0
        await transport.aclose()

    asyncio.run(fetch_and_close())

    assert inner.creations == 1

    assert len(inner.requests) == 2
    assert dict(inner.requests) == {
        _INDEX + "a/": None,
        _INDEX + "b/": {"accept": "text/plain"},
    }
    assert inner.closes == 1


def test_request_failure_still_closes_created_client(tmp_path: Path) -> None:
    inner = FailingTransport(FixtureResponse(200, {}, b"", _INDEX))
    transport = DeferredHttpTransport(inner.create, PrefetchSettings())
    client = CachedAsyncSimpleClient(transport, OnDiskCache(tmp_path, _INDEX), _INDEX)

    async def read_and_close() -> None:
        async with client:
            await client.get_listing("foo")

    with pytest.raises(OSError, match="request failed"):
        asyncio.run(read_and_close())

    assert inner.creations == 1
    assert inner.closes == 1
