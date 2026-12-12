"""Tests for the parsed-listing cache storage layer and write path.

Covers the ``body_digest`` policy field and its encode/decode, the
policy-only ``get_simple_policy`` read, the opaque-bytes
``get_simple_parsed``/``put_simple_parsed`` pair, and the ``.parsed`` branch
of ``read_cache_entry``, plus the write path that binds a parsed blob to
the body just stored: :meth:`OnDiskCache.put_simple` computes the digest,
and every :class:`CachedAsyncSimpleClient` write point emits a blob bound
to it (fetch and 200 revalidation) or carries the digest forward (304).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import threading
import time
from asyncio import run as _run
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import urllib3

from nab_index.cache import (
    CachePolicy,
    NullCache,
    OfflineError,
    OnDiskCache,
    is_recognized_bucket,
)
from nab_index.cache import _store as cache_module
from nab_index.cache._parsed_listing import corruption_reason, decode_listing, encode
from nab_index.cache._policy import decode_policy, encode_policy
from nab_index.cache._records import read_record, write_record
from nab_index.cache._store import CACHE_VERSION_SIMPLE, CACHE_VERSION_SIMPLE_PARSED
from nab_index.http.urllib3 import _Urllib3Response
from nab_index.simple._records import parse_files
from nab_index.simple.cached import CachedAsyncSimpleClient, ParsedCacheStats
from nab_provider.errors import IndexAccessError
from nab_provider.index.files import SdistFile, WheelFile
from nab_provider.index.listing import ListingResult

# Derived so a bucket-version bump does not need every path updated.
_SIMPLE_BUCKET = f"simple-{CACHE_VERSION_SIMPLE}"

_FRESH = CachePolicy(fetched_at=0, max_age=600, etag=None)


# Constructor form and the trailing-slash form the client normalizes to and
# feeds parse_files; the cache maps both to the "pypi" index dir.
_INDEX = "https://pypi.org/simple"
_INDEX_NORM = "https://pypi.org/simple/"
# The page a warm entry was fetched from, which its policy records.
_PAGE_URL = f"{_INDEX_NORM}pkg/"

_LISTING = {
    "meta": {"api-version": "1.0"},
    "name": "pkg",
    "files": [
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
    ],
}
_LISTING_BYTES = json.dumps(_LISTING).encode()

# A replacement listing at a new version, so a swapped body shows in the records.
_LISTING_V2_BYTES = json.dumps(
    {
        "meta": {"api-version": "1.0"},
        "name": "pkg",
        "files": [
            {
                "filename": "pkg-2.0-py3-none-any.whl",
                "url": "https://files.example.com/pkg-2.0-py3-none-any.whl",
                "hashes": {"sha256": "beef"},
            }
        ],
    }
).encode()


class _FakeResponse:
    def __init__(
        self,
        body: bytes,
        status: int = 200,
        headers: Mapping[str, str] | None = None,
        url: str = "",
    ) -> None:
        self.content = body
        self.status_code = status
        self.headers = headers or {}
        # Empty means the transport fills in the requested URL. Set it to
        # stand in for a page the index redirected to.
        self.url = url

    def raise_for_status(self) -> None:
        return None


class _FakeTransport:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self._responses = responses
        self.calls: list[tuple[str, dict[str, str] | None]] = []

    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> _FakeResponse:
        self.calls.append((url, headers))
        response = self._responses.pop(0)
        if not response.url:
            response.url = url
        return response

    async def aclose(self) -> None:
        return None


def _cache(root: Path) -> OnDiskCache:
    return OnDiskCache(root, "https://pypi.org/simple")


def test_failed_writers_do_not_wait_for_another_writers_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = _cache(tmp_path)
    parent = cache._parsed_path("pkg").parent
    parent.parent.mkdir(parents=True)
    parent.write_bytes(b"not a directory")
    client = CachedAsyncSimpleClient(_FakeTransport([]), cache, _INDEX_NORM)
    entered = threading.Event()
    release = threading.Event()
    reported = []

    def warning(message: str, *args: object) -> None:
        reported.append((message, args))
        entered.set()
        assert release.wait(timeout=10)

    monkeypatch.setattr("nab_index.simple.cached.logger.warning", warning)
    digest = hashlib.sha256(_LISTING_BYTES).hexdigest()

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(
            client._store_parsed, "pkg", digest, ListingResult(_PARSED)
        )
        try:
            assert entered.wait(timeout=5)
            second = workers.submit(
                client._store_parsed, "pkg", digest, ListingResult(_PARSED)
            )
            second.result(timeout=5)
            assert len(reported) == 1
        finally:
            release.set()
        first.result(timeout=5)


def test_cancelled_listing_write_finishes_before_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A blocked atomic write leaves the loop responsive and survives cancellation."""
    started = threading.Event()
    released = threading.Event()
    real_replace = os.replace
    loop_thread = threading.get_ident()

    def blocked_replace(source: Path, destination: Path) -> None:
        assert threading.get_ident() != loop_thread
        if not started.is_set():
            started.set()
            assert released.wait(timeout=5)
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", blocked_replace)
    cache = _cache(tmp_path)
    zip_page = b'{"files":[{"filename":"pkg-2.zip","url":"pkg-2.zip"}]}'
    transport = _FakeTransport([_FakeResponse(_LISTING_BYTES), _FakeResponse(zip_page)])
    client = CachedAsyncSimpleClient(transport, cache, _INDEX)

    async def exercise() -> None:
        request = asyncio.create_task(client.get_listing("pkg"))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            # Complete another lookup while the first page is still being written.
            files = (await client.get_listing("pkg")).files
            assert [file.filename for file in files] == ["pkg-2.zip"]
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request

            closing = asyncio.create_task(client.aclose())
            await asyncio.sleep(0)
            assert not closing.done()
        finally:
            released.set()

        await closing

    _run(exercise())

    stored = cache.get_simple("pkg")
    assert stored is not None
    body, policy = stored
    assert body == _LISTING_BYTES
    blob = cache.get_simple_parsed("pkg")
    assert blob is not None
    parsed = decode_listing(blob, policy)
    assert parsed is not None

    assert [file.filename for file in parsed.files] == [
        "pkg-1.0-py3-none-any.whl",
        "pkg-1.0.tar.gz",
    ]


def _decoded(blob: bytes | None, policy: CachePolicy) -> list[WheelFile | SdistFile]:
    """The records ``blob`` rehydrates to, asserting it decoded at all."""
    assert blob is not None
    parsed = decode_listing(blob, policy)
    assert parsed is not None
    return parsed.files


# A sha256 hex, the only body_digest shape decode_policy keeps.
_BODY_DIGEST = hashlib.sha256(b"body").hexdigest()

# Sha256 length but not hex, the case only is_hex_digest rejects.
_NOT_HEX_DIGEST = "z" * 64


class TestBodyDigestPolicy:
    def test_default_is_none(self) -> None:
        assert CachePolicy(fetched_at=0, max_age=1, etag=None).body_digest is None

    def test_round_trip_with_body_digest(self) -> None:
        policy = CachePolicy(
            fetched_at=10, max_age=20, etag="x", body_digest=_BODY_DIGEST
        )
        assert decode_policy(encode_policy(policy)) == policy

    def test_encode_omits_absent_body_digest(self) -> None:
        policy = CachePolicy(fetched_at=10, max_age=20, etag="x")
        assert "body_digest" not in json.loads(encode_policy(policy))

    def test_encode_includes_present_body_digest(self) -> None:
        policy = CachePolicy(fetched_at=10, max_age=20, etag=None, body_digest="ff00")
        assert json.loads(encode_policy(policy))["body_digest"] == "ff00"

    def test_decode_absent_body_digest_is_none(self) -> None:
        raw = json.dumps({"fetched_at": 1, "max_age": 2, "etag": None}).encode("utf-8")
        decoded = decode_policy(raw)
        assert decoded is not None
        assert decoded.body_digest is None

    @pytest.mark.parametrize(
        "cell",
        [
            "NaN",
            "5",
            "[1, 2]",
            '"not hex"',
            '""',
            '"00ff"',
            pytest.param(json.dumps(_NOT_HEX_DIGEST), id="right-length-not-hex"),
        ],
    )
    def test_decode_drops_non_sha256_hex_body_digest(self, cell: str) -> None:
        raw = f'{{"fetched_at": 1, "max_age": 2, "body_digest": {cell}}}'.encode()
        decoded = decode_policy(raw)
        assert decoded is not None
        assert decoded.body_digest is None

    def test_decode_keeps_sha256_hex_body_digest(self) -> None:
        raw = json.dumps(
            {"fetched_at": 1, "max_age": 2, "body_digest": _BODY_DIGEST}
        ).encode("utf-8")
        decoded = decode_policy(raw)
        assert decoded is not None
        assert decoded.body_digest == _BODY_DIGEST


class TestGetSimpleParsedBucket:
    def test_bucket_is_recognized(self) -> None:
        assert is_recognized_bucket(f"simple-parsed-{CACHE_VERSION_SIMPLE_PARSED}")

    def test_round_trip(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        cache.put_simple_parsed("foo", b"\x00blob\x01")
        assert cache.get_simple_parsed("foo") == b"\x00blob\x01"

    def test_written_under_parsed_bucket(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        cache.put_simple_parsed("foo", b"blob")
        expected = (
            tmp_path
            / f"simple-parsed-{CACHE_VERSION_SIMPLE_PARSED}"
            / "pypi"
            / "foo.parsed"
        )
        assert expected.is_file()
        assert cache.get_simple_parsed("foo") == b"blob"

    def test_miss_returns_none(self, tmp_path: Path) -> None:
        assert _cache(tmp_path).get_simple_parsed("absent") is None

    def test_reput_replaces(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        cache.put_simple_parsed("foo", b"old")
        cache.put_simple_parsed("foo", b"new")
        assert cache.get_simple_parsed("foo") == b"new"

    def test_partial_write_leaves_prior_blob(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache = _cache(tmp_path)
        cache.put_simple_parsed("foo", b"good")

        def fail_replace(*_a: object, **_k: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr("nab_index.atomic.os.replace", fail_replace)
        with pytest.raises(OSError, match="disk full"):
            cache.put_simple_parsed("foo", b"partial")
        assert cache.get_simple_parsed("foo") == b"good"
        parent = tmp_path / f"simple-parsed-{CACHE_VERSION_SIMPLE_PARSED}" / "pypi"
        assert [p.name for p in parent.iterdir()] == ["foo.parsed"]


class TestGetSimplePolicy:
    def test_hit_without_reading_body(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        body = b'{"files": []}'
        cache.put_simple("foo", body, CachePolicy(fetched_at=5, max_age=9, etag="t"))
        # The body is gone; a policy-only read must still hit, carrying the
        # digest put_simple stamped from the body.
        (tmp_path / _SIMPLE_BUCKET / "pypi" / "foo.json").unlink()
        got = cache.get_simple_policy("foo")
        assert got == CachePolicy(
            fetched_at=5,
            max_age=9,
            etag="t",
            body_digest=hashlib.sha256(body).hexdigest(),
        )

    def test_miss_returns_none(self, tmp_path: Path) -> None:
        assert _cache(tmp_path).get_simple_policy("absent") is None

    def test_corrupt_policy_misses_and_logs(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        cache = _cache(tmp_path)
        path = tmp_path / _SIMPLE_BUCKET / "pypi" / "foo.policy"
        path.parent.mkdir(parents=True)
        write_record(path, b"not json")
        with caplog.at_level(logging.WARNING):
            assert cache.get_simple_policy("foo") is None
        assert "Corrupt cache policy" in caplog.text


class TestReadCacheEntryParsed:
    def test_valid_parsed_is_clean(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        cache.put_simple_parsed("foo", encode(_PARSED, "a" * 64))
        path = (
            tmp_path
            / f"simple-parsed-{CACHE_VERSION_SIMPLE_PARSED}"
            / "pypi"
            / "foo.parsed"
        )
        assert cache.read_cache_entry(path) is None

    def test_structurally_corrupt_parsed(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        path = (
            tmp_path
            / f"simple-parsed-{CACHE_VERSION_SIMPLE_PARSED}"
            / "pypi"
            / "foo.parsed"
        )
        cache.put_simple_parsed("foo", b"{}")
        assert cache.read_cache_entry(path) == "unexpected top-level shape"


class TestNullCacheParsed:
    def test_get_simple_policy(self) -> None:
        assert NullCache().get_simple_policy("foo") is None

    def test_get_simple_parsed(self) -> None:
        assert NullCache().get_simple_parsed("foo") is None

    def test_get_simple_parsed_size(self) -> None:
        assert NullCache().get_simple_parsed_size("foo") is None

    def test_put_simple_parsed_noop(self) -> None:
        assert NullCache().put_simple_parsed("foo", b"blob") is None


class _CountingNullCache(NullCache):
    """A disabled cache that records whether a parsed blob was offered to it."""

    def __init__(self) -> None:
        self.parsed_writes = 0

    def put_simple_parsed(self, package: str, blob: bytes) -> None:
        """Count the discarded write."""
        del package, blob
        self.parsed_writes += 1


class TestPutSimpleDigest:
    def test_returns_and_stores_body_digest(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        body = b'{"files": []}'
        digest = cache.put_simple("foo", body, _FRESH)
        assert digest == hashlib.sha256(body).hexdigest()
        result = cache.get_simple("foo")
        assert result is not None
        _, policy = result
        assert policy.body_digest == digest

    def test_overrides_any_passed_digest(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        body = b'{"files": []}'
        stale = CachePolicy(fetched_at=0, max_age=600, etag=None, body_digest="stale")
        digest = cache.put_simple("foo", body, stale)
        assert digest == hashlib.sha256(body).hexdigest()

    def test_null_cache_returns_none(self) -> None:
        # Nothing was stored, so there is no body for a parsed blob to describe.
        assert NullCache().put_simple("foo", b"abc", _FRESH) is None

    def test_null_cache_fetch_writes_no_parsed_blob(self) -> None:
        cache = _CountingNullCache()
        transport = _FakeTransport([_FakeResponse(_LISTING_BYTES)])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        _run(client.get_listing("pkg"))

        assert cache.parsed_writes == 0


class _DroppingCache(OnDiskCache):
    """A store whose body write is refused, so ``put_simple`` hands back nothing.

    Models a cache root that cannot take the write (read-only, full disk).
    Reads keep answering from whatever landed before.
    """

    def put_simple(self, package: str, body: bytes, policy: CachePolicy) -> None:
        """Drop the write and report that nothing was stored."""
        del package, body, policy


class TestDroppedBodyWrite:
    """A body the store refused must leave no parsed blob claiming to describe it."""

    def test_cold_fetch_writes_no_parsed_blob(self, tmp_path: Path) -> None:
        cache = _DroppingCache(tmp_path, _INDEX)
        transport = _FakeTransport([_FakeResponse(_LISTING_BYTES)])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        files = _run(client.get_listing("pkg")).files

        assert files == _PARSED
        assert cache.get_simple_parsed("pkg") is None

    def test_revalidation_keeps_the_blob_bound_to_the_stored_body(
        self, tmp_path: Path
    ) -> None:
        warm = _cache(tmp_path)
        _warm_bound(warm, fresh=False)
        before = warm.get_simple_parsed("pkg")
        new_body = json.dumps({**_LISTING, "files": []}).encode()
        cache = _DroppingCache(tmp_path, _INDEX)
        transport = _FakeTransport([_FakeResponse(new_body, headers={"etag": "v2"})])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        _run(client.get_listing("pkg"))

        # The refused body never landed, so the old body, its policy, and the
        # blob bound to it stay coherent instead of being retired for a body
        # that is not there.
        assert cache.get_simple_parsed("pkg") == before
        result = cache.get_simple("pkg")
        assert result is not None
        body, policy = result
        assert body == _LISTING_BYTES
        assert decode_listing(before, policy) is not None


_UNREADABLE_LISTING_BYTES = json.dumps(
    {
        "meta": {"api-version": "1.0"},
        "name": "pkg",
        "files": [
            {
                "filename": "pkg-1.0.exe",
                "url": "https://files.example.com/pkg-1.0.exe",
                "hashes": {"sha256": "aa"},
            }
        ],
    }
).encode()


class TestWritePathParsedBlob:
    """The resolve-path write points bind a parsed blob to the stored body."""

    def test_listing_with_no_readable_files_writes_no_blob(
        self, tmp_path: Path
    ) -> None:
        # A blob holding no records is declined on read, so writing one would
        # rebuild and rewrite it on every warm resolve without ever serving it.
        cache = _cache(tmp_path)
        transport = _FakeTransport([_FakeResponse(_UNREADABLE_LISTING_BYTES)])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        assert _run(client.get_listing("pkg")).files == []
        assert cache.get_simple_parsed("pkg") is None

        stats = ParsedCacheStats()
        warm = CachedAsyncSimpleClient(
            _FakeTransport([]), cache, _INDEX, parsed_stats=stats
        )
        assert _run(warm.get_listing("pkg")).files == []
        assert cache.get_simple_parsed("pkg") is None
        assert (stats.hit, stats.miss, stats.rebuild) == (0, 1, 0)

    def test_fetch_writes_bound_parsed_blob(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        transport = _FakeTransport(
            [_FakeResponse(_LISTING_BYTES, headers={"etag": "v1"})]
        )
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        files = _run(client.get_listing("pkg")).files

        result = cache.get_simple("pkg")
        assert result is not None
        body, policy = result
        assert body == _LISTING_BYTES
        assert policy.body_digest == hashlib.sha256(_LISTING_BYTES).hexdigest()
        blob = cache.get_simple_parsed("pkg")
        assert blob is not None
        decoded = _decoded(blob, policy)
        assert decoded == files
        assert decoded == parse_files(json.loads(body), _INDEX_NORM, "pkg")

    def test_revalidate_200_writes_bound_parsed_blob(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        cache.put_simple(
            "pkg", b'{"files": []}', CachePolicy(fetched_at=0, max_age=0, etag="old")
        )
        transport = _FakeTransport(
            [_FakeResponse(_LISTING_BYTES, status=200, headers={"etag": "v2"})]
        )
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        files = _run(client.get_listing("pkg")).files

        result = cache.get_simple("pkg")
        assert result is not None
        body, policy = result
        assert body == _LISTING_BYTES
        assert policy.body_digest == hashlib.sha256(_LISTING_BYTES).hexdigest()
        blob = cache.get_simple_parsed("pkg")
        assert blob is not None
        assert _decoded(blob, policy) == files

    def test_revalidate_304_preserves_body_parsed_and_digest(
        self, tmp_path: Path
    ) -> None:
        cache = _cache(tmp_path)
        body = _LISTING_BYTES
        digest = cache.put_simple(
            "pkg",
            body,
            CachePolicy(fetched_at=0, max_age=0, etag="e1", page_url=_PAGE_URL),
        )
        old_files = parse_files(json.loads(body), _INDEX_NORM, "pkg")
        old_blob = encode(old_files, digest, page_url=_PAGE_URL)
        cache.put_simple_parsed("pkg", old_blob)
        transport = _FakeTransport(
            [_FakeResponse(b"", status=304, headers={"etag": "e1"})]
        )
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        files = _run(client.get_listing("pkg")).files

        result = cache.get_simple("pkg")
        assert result is not None
        new_body, policy = result
        assert new_body == body
        assert policy.body_digest == digest
        assert cache.get_simple_parsed("pkg") == old_blob
        assert _decoded(old_blob, policy) == files

    def test_revalidate_304_from_a_new_page_rebuilds_the_blob(
        self, tmp_path: Path
    ) -> None:
        """Relative entries in the refetched page use its new location."""
        cache = _cache(tmp_path)
        listing = dict(_LISTING)
        listing["files"] = [dict(row, url=row["filename"]) for row in _LISTING["files"]]
        body = json.dumps(listing).encode()
        digest = cache.put_simple(
            "pkg",
            body,
            CachePolicy(fetched_at=0, max_age=0, etag="e1", page_url=_PAGE_URL),
        )
        old_blob = encode(
            parse_files(listing, _INDEX_NORM, "pkg", page_url=_PAGE_URL),
            digest,
            page_url=_PAGE_URL,
        )
        cache.put_simple_parsed("pkg", old_blob)
        moved = "https://mirror.example/simple/pkg/"
        transport = _FakeTransport(
            [
                _FakeResponse(
                    b"",
                    status=304,
                    headers={"etag": "e1", "cache-control": "max-age=600"},
                    url=moved,
                ),
                _FakeResponse(
                    body,
                    headers={"etag": "e1", "cache-control": "max-age=600"},
                    url=moved,
                ),
            ]
        )
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        first = _run(client.get_listing("pkg")).files

        result = cache.get_simple("pkg")
        assert result is not None
        new_body, policy = result
        assert new_body == body
        assert policy.page_url == moved
        assert policy.body_digest == digest
        assert decode_listing(old_blob, policy) is None
        new_blob = cache.get_simple_parsed("pkg")
        assert new_blob is not None
        assert _decoded(new_blob, policy) == first
        second = _run(client.get_listing("pkg")).files
        assert all(record.url.startswith(moved) for record in [*first, *second])
        assert len(transport.calls) == 2


_SURROGATE_REQUIRES_PYTHON = ">=3.8\ud800"

# The escape is plain ASCII on the wire; json.loads is what makes it a surrogate.
_SURROGATE_LISTING_BYTES = json.dumps(
    {
        "meta": {"api-version": "1.0"},
        "name": "pkg",
        "files": [
            {
                "filename": "pkg-1.0-py3-none-any.whl",
                "url": "https://files.example.com/pkg-1.0-py3-none-any.whl",
                "requires-python": _SURROGATE_REQUIRES_PYTHON,
                "hashes": {"sha256": "cafef00d"},
            }
        ],
    }
).encode()


class TestSurrogateInListingString:
    def test_field_with_no_utf8_form_is_served_and_cached(self, tmp_path: Path) -> None:
        """A field with no UTF-8 form must not abort the fetch or the blob write.

        ``requires-python`` is kept verbatim, so a surrogate in it reaches the
        blob; the warm read proves the blob was written rather than rebuilt.
        """
        cache = _cache(tmp_path)
        transport = _FakeTransport([_FakeResponse(_SURROGATE_LISTING_BYTES)])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        files = _run(client.get_listing("pkg")).files

        assert [record.requires_python for record in files] == [
            _SURROGATE_REQUIRES_PYTHON
        ]

        stats = ParsedCacheStats()
        warm = CachedAsyncSimpleClient(
            _FakeTransport([]), cache, _INDEX, parsed_stats=stats
        )

        assert _run(warm.get_listing("pkg")).files == files
        assert (stats.hit, stats.miss, stats.rebuild) == (1, 0, 0)


_PARSED = parse_files(json.loads(_LISTING_BYTES), _INDEX_NORM, "pkg")

_JSON_PATH_PARTS = (_SIMPLE_BUCKET, "pypi", "pkg.json")
_POLICY_PATH_PARTS = (_SIMPLE_BUCKET, "pypi", "pkg.policy")


def _warm_bound(
    cache: OnDiskCache, *, fresh: bool = True, body: bytes = _LISTING_BYTES
) -> tuple[list, str]:
    """Warm a package's body, policy, and a parsed blob bound to that body."""
    policy = CachePolicy(
        fetched_at=int(time.time()) if fresh else 0,
        max_age=99999 if fresh else 0,
        etag="e",
        page_url=_PAGE_URL,
    )
    digest = cache.put_simple("pkg", body, policy)
    files = parse_files(json.loads(body), _INDEX_NORM, "pkg")
    cache.put_simple_parsed("pkg", encode(files, digest, page_url=_PAGE_URL))
    return files, digest


def _tamper_header(blob: bytes, index: int, value: object) -> bytes:
    header, rows = json.loads(blob)
    header[index] = value
    return json.dumps([header, rows]).encode()


def _tamper_rows(blob: bytes, value: object) -> bytes:
    header, _rows = json.loads(blob)
    return json.dumps([header, value]).encode()


def _tamper_policy_digest(root: Path, value: object) -> None:
    """Rewrite the stored policy's ``body_digest`` cell to ``value`` on disk."""
    path = root.joinpath(*_POLICY_PATH_PARTS)
    raw = read_record(path)
    assert raw is not None
    doc = json.loads(raw)
    doc["body_digest"] = value
    write_record(path, json.dumps(doc).encode("utf-8"))


class TestReadPathParsedHit:
    def test_hit_returns_without_reading_body_or_network(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        files, _ = _warm_bound(cache)
        # Delete the raw body: a hit must serve the parsed blob alone.
        tmp_path.joinpath(*_JSON_PATH_PARTS).unlink()
        transport = _FakeTransport([])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        got = _run(client.get_listing("pkg")).files

        assert got == files
        assert transport.calls == []

    def test_hit_does_not_rewrite_the_blob(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        _warm_bound(cache)
        before = cache.get_simple_parsed("pkg")
        transport = _FakeTransport([])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        _run(client.get_listing("pkg"))

        assert cache.get_simple_parsed("pkg") == before


@pytest.mark.parametrize("live_file", [None, "pkg-2.0-py3-none-any.whl", "pkg-2.exe"])
def test_raw_and_parsed_hits_report_withdrawals_from_the_whole_page(
    tmp_path: Path, live_file: str | None
) -> None:
    cache = _cache(tmp_path)
    wheel = "pkg-1.0-py3-none-any.whl"
    entries = [{"filename": wheel, "url": wheel, "yanked": True}]
    if live_file is not None:
        entries.append({"filename": live_file, "url": live_file})
    cache.put_simple("pkg", json.dumps({"files": entries}).encode(), _FRESH)
    stats = ParsedCacheStats()
    client = CachedAsyncSimpleClient(
        _FakeTransport([]), cache, _INDEX, offline=True, parsed_stats=stats
    )

    for _ in range(2):
        lookup = _run(client.get_listing("pkg"))
        files = lookup.files
        assert files[0].yanked
        assert lookup.diagnostics.all_yanked is (live_file is None)
    assert stats.hit == 1


class TestReadPathRebuild:
    def test_cold_parsed_miss_reparses_and_rebuilds(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        digest = cache.put_simple(
            "pkg",
            _LISTING_BYTES,
            CachePolicy(fetched_at=int(time.time()), max_age=99999, etag=None),
        )
        assert cache.get_simple_parsed("pkg") is None
        transport = _FakeTransport([])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        got = _run(client.get_listing("pkg")).files

        assert got == _PARSED
        assert transport.calls == []
        blob = cache.get_simple_parsed("pkg")
        assert blob is not None
        result = cache.get_simple("pkg")
        assert result is not None
        _, policy = result
        assert policy.body_digest == digest
        assert _decoded(blob, policy) == got

    def test_rebuild_on_digest_mismatch_no_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        cache = _cache(tmp_path)
        files, _ = _warm_bound(cache)
        # Rebind the blob to a foreign body digest so validation fails.
        cache.put_simple_parsed("pkg", encode(files, "f" * 64, page_url=_PAGE_URL))
        transport = _FakeTransport([])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        with caplog.at_level(logging.WARNING):
            got = _run(client.get_listing("pkg")).files

        assert got == files
        assert "Corrupt parsed-listing" not in caplog.text
        result = cache.get_simple("pkg")
        assert result is not None
        _, policy = result
        assert _decoded(cache.get_simple_parsed("pkg"), policy) == files

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("format", 99),
            ("codec", 99),
            ("key_scheme", 99),
        ],
    )
    def test_rebuild_on_header_mismatch_no_warning(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        field: str,
        value: object,
    ) -> None:
        cache = _cache(tmp_path)
        files, digest = _warm_bound(cache)
        index = ["format", "codec", "key_scheme"].index(field)
        tampered = _tamper_header(
            encode(files, digest, page_url=_PAGE_URL), index, value
        )
        cache.put_simple_parsed("pkg", tampered)
        transport = _FakeTransport([])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        with caplog.at_level(logging.WARNING):
            got = _run(client.get_listing("pkg")).files

        assert got == files
        assert "Corrupt parsed-listing" not in caplog.text
        result = cache.get_simple("pkg")
        assert result is not None
        _, policy = result
        # The rebuilt blob is now well-formed and hits.
        assert _decoded(cache.get_simple_parsed("pkg"), policy) == files

    @pytest.mark.parametrize("blob", [b"\xff\xfe not json", b"", b"\x00\x01\x02"])
    def test_garbage_blob_warns_and_reparses(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, blob: bytes
    ) -> None:
        cache = _cache(tmp_path)
        files, _ = _warm_bound(cache)
        cache.put_simple_parsed("pkg", blob)
        transport = _FakeTransport([])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        with caplog.at_level(logging.WARNING):
            got = _run(client.get_listing("pkg")).files

        assert got == files
        assert "Corrupt parsed-listing" in caplog.text
        result = cache.get_simple("pkg")
        assert result is not None
        _, policy = result
        assert _decoded(cache.get_simple_parsed("pkg"), policy) == files

    def test_over_nested_blob_warns_and_reparses(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        over_nested_json: bytes,
    ) -> None:
        cache = _cache(tmp_path)
        files, _ = _warm_bound(cache)
        cache.put_simple_parsed("pkg", over_nested_json)
        transport = _FakeTransport([])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        with caplog.at_level(logging.WARNING):
            got = _run(client.get_listing("pkg")).files

        assert got == files
        assert "Corrupt parsed-listing" in caplog.text
        assert "nested too deeply to decode" in caplog.text

    def test_truncated_blob_warns_and_reparses(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        cache = _cache(tmp_path)
        files, digest = _warm_bound(cache)
        good = encode(files, digest, page_url=_PAGE_URL)
        cache.put_simple_parsed("pkg", good[: len(good) // 2])
        transport = _FakeTransport([])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        with caplog.at_level(logging.WARNING):
            got = _run(client.get_listing("pkg")).files

        assert got == files
        assert "Corrupt parsed-listing" in caplog.text

    @pytest.mark.parametrize(
        "rows",
        ["not-a-list", [[]], [["short"]], [[0, "only-a-filename"]]],
    )
    def test_row_corrupt_blob_warns_and_reparses(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, rows: object
    ) -> None:
        # A blob whose header matches this build and digest but whose rows were
        # mangled on disk self-heals to a logged rebuild, never crashing.
        cache = _cache(tmp_path)
        files, digest = _warm_bound(cache)
        cache.put_simple_parsed(
            "pkg", _tamper_rows(encode(files, digest, page_url=_PAGE_URL), rows)
        )
        transport = _FakeTransport([])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        with caplog.at_level(logging.WARNING):
            got = _run(client.get_listing("pkg")).files

        assert got == files
        assert "Corrupt parsed-listing" in caplog.text
        result = cache.get_simple("pkg")
        assert result is not None
        _, policy = result
        assert _decoded(cache.get_simple_parsed("pkg"), policy) == files

    def test_policy_refresh_keeps_the_body_digest_for_a_parsed_rebuild(
        self, tmp_path: Path
    ) -> None:
        cache = _cache(tmp_path)
        digest = cache.put_simple(
            "pkg",
            _LISTING_BYTES,
            CachePolicy(fetched_at=0, max_age=0, etag=None),
        )
        # Refresh the stale entry without supplying a new body digest.
        cache.refresh_simple_policy(
            "pkg",
            CachePolicy(
                fetched_at=int(time.time()), max_age=99999, etag=None, body_digest=None
            ),
        )
        transport = _FakeTransport([])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        got = _run(client.get_listing("pkg")).files

        assert got == _PARSED
        # The rebuilt blob uses the digest of the original body.
        got_policy = cache.get_simple_policy("pkg")
        assert got_policy is not None
        assert got_policy.body_digest == digest
        assert _decoded(cache.get_simple_parsed("pkg"), got_policy) == _PARSED

    @pytest.mark.parametrize(
        "cell",
        [
            float("nan"),
            5,
            [1, 2],
            "not hex",
            "00ff",
            pytest.param(_NOT_HEX_DIGEST, id="right-length-not-hex"),
        ],
    )
    def test_unbound_policy_refetches_before_rebinding(
        self, tmp_path: Path, cell: object
    ) -> None:
        """An unbound policy cannot stamp an unverified body as fresh."""
        cache = _cache(tmp_path)
        files, digest = _warm_bound(cache)
        _tamper_policy_digest(tmp_path, cell)
        stats = ParsedCacheStats()
        transport = _FakeTransport([_FakeResponse(_LISTING_BYTES)])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX, parsed_stats=stats)

        # The first call refetches the unbound entry; the second reads its parsed hit.
        first = _run(client.get_listing("pkg")).files
        second = _run(client.get_listing("pkg")).files

        assert first == files
        assert second == files
        assert (stats.hit, stats.miss, stats.rebuild) == (1, 0, 1)
        assert len(transport.calls) == 1

        got_policy = cache.get_simple_policy("pkg")
        assert got_policy is not None
        assert got_policy.body_digest == digest
        assert _decoded(cache.get_simple_parsed("pkg"), got_policy) == files


class TestReadPathCorruptBody:
    def test_fresh_corrupt_body_refetches_online(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        cache.put_simple(
            "pkg",
            b"<html>not json",
            CachePolicy(fetched_at=int(time.time()), max_age=99999, etag=None),
        )
        transport = _FakeTransport(
            [_FakeResponse(_LISTING_BYTES, headers={"etag": "v1"})]
        )
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        got = _run(client.get_listing("pkg")).files

        assert got == _PARSED
        assert len(transport.calls) == 1

    def test_fresh_corrupt_body_offline_raises(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        cache.put_simple(
            "pkg", b"<html>not json", CachePolicy(fetched_at=0, max_age=1, etag=None)
        )
        transport = _FakeTransport([])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX, offline=True)

        with pytest.raises(OfflineError, match="pkg"):
            _run(client.get_listing("pkg"))
        assert transport.calls == []


class TestReadPathOffline:
    def test_old_rows_cannot_hide_an_incompatible_json_page(
        self, tmp_path: Path
    ) -> None:
        cache = _cache(tmp_path)
        body = json.dumps({**_LISTING, "meta": {"api-version": "2.0"}}).encode()
        digest = cache.put_simple("pkg", body, _FRESH)
        files = parse_files(_LISTING, _INDEX_NORM, "pkg")

        # Format 9 stored rows before Nab checked the page's API version.
        header, rows = json.loads(encode(files, digest))
        header[0] = 9
        cache.put_simple_parsed("pkg", json.dumps([header, rows]).encode())
        transport = _FakeTransport([])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX, offline=True)

        with pytest.raises(IndexAccessError, match="requires Simple API version 2.0"):
            _run(client.get_listing("pkg"))
        assert not transport.calls

    def test_offline_parsed_hit_without_body_or_network(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        files, _ = _warm_bound(cache, fresh=False)
        tmp_path.joinpath(*_JSON_PATH_PARTS).unlink()
        transport = _FakeTransport([])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX, offline=True)

        got = _run(client.get_listing("pkg")).files

        assert got == files
        assert transport.calls == []

    def test_offline_reparse_fallback_on_corrupt_blob(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        cache = _cache(tmp_path)
        files, _ = _warm_bound(cache, fresh=False)
        cache.put_simple_parsed("pkg", b"\xff garbage")
        transport = _FakeTransport([])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX, offline=True)

        with caplog.at_level(logging.WARNING):
            got = _run(client.get_listing("pkg")).files

        assert got == files
        assert transport.calls == []
        assert "Corrupt parsed-listing" in caplog.text

    def test_offline_policy_present_body_absent_raises(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        cache.put_simple(
            "pkg", _LISTING_BYTES, CachePolicy(fetched_at=0, max_age=1, etag=None)
        )
        # Body torn away, policy left behind and no parsed blob.
        tmp_path.joinpath(*_JSON_PATH_PARTS).unlink()
        transport = _FakeTransport([])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX, offline=True)

        with pytest.raises(OfflineError, match="pkg"):
            _run(client.get_listing("pkg"))
        assert transport.calls == []

    def test_offline_both_absent_raises(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        transport = _FakeTransport([])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX, offline=True)

        with pytest.raises(OfflineError, match="pkg"):
            _run(client.get_listing("pkg"))


class TestReadPathRevalidate:
    def test_stale_online_200_replaces_body_and_blob(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        _warm_bound(cache, fresh=False)
        transport = _FakeTransport(
            [_FakeResponse(_LISTING_V2_BYTES, status=200, headers={"etag": "v2"})]
        )
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        got = _run(client.get_listing("pkg")).files

        assert [f.version for f in got] == ["2.0"]
        result = cache.get_simple("pkg")
        assert result is not None
        body, policy = result
        assert body == _LISTING_V2_BYTES
        assert _decoded(cache.get_simple_parsed("pkg"), policy) == got

    def test_stale_online_200_revalidates_without_reading_the_body(
        self, tmp_path: Path
    ) -> None:
        cache = _cache(tmp_path)
        _warm_bound(cache, fresh=False)
        # The body is gone, so a read of it before revalidating would fetch
        # unconditionally instead of sending the ETag.
        tmp_path.joinpath(*_JSON_PATH_PARTS).unlink()
        transport = _FakeTransport(
            [_FakeResponse(_LISTING_V2_BYTES, status=200, headers={"etag": "v2"})]
        )
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        got = _run(client.get_listing("pkg")).files

        assert [f.version for f in got] == ["2.0"]

        assert len(transport.calls) == 1
        _, headers = transport.calls[0]
        assert headers is not None
        assert headers["If-None-Match"] == "e"

    def test_stale_online_304_reuses_blob(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        files, _ = _warm_bound(cache, fresh=False)
        before = cache.get_simple_parsed("pkg")
        transport = _FakeTransport(
            [_FakeResponse(b"", status=304, headers={"etag": "e"})]
        )
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        got = _run(client.get_listing("pkg")).files

        assert got == files
        assert cache.get_simple_parsed("pkg") == before
        result = cache.get_simple("pkg")
        assert result is not None
        _, policy = result
        assert _decoded(before, policy) == files

    def test_stale_online_304_serves_the_blob_without_the_body(
        self, tmp_path: Path
    ) -> None:
        cache = _cache(tmp_path)
        files, _ = _warm_bound(cache, fresh=False)
        # The body is gone: a 304 must be answered from the blob alone.
        tmp_path.joinpath(*_JSON_PATH_PARTS).unlink()
        transport = _FakeTransport(
            [_FakeResponse(b"", status=304, headers={"etag": "e"})]
        )
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        got = _run(client.get_listing("pkg")).files

        assert got == files
        assert len(transport.calls) == 1

    def test_stale_online_304_without_body_or_blob_refetches(
        self, tmp_path: Path
    ) -> None:
        cache = _cache(tmp_path)
        cache.put_simple(
            "pkg",
            _LISTING_BYTES,
            CachePolicy(fetched_at=0, max_age=0, etag="e", page_url=_PAGE_URL),
        )
        tmp_path.joinpath(*_JSON_PATH_PARTS).unlink()
        transport = _FakeTransport(
            [
                _FakeResponse(b"", status=304, headers={"etag": "e"}),
                _FakeResponse(_LISTING_BYTES, headers={"etag": "e2"}),
            ]
        )
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        got = _run(client.get_listing("pkg")).files

        assert [f.filename for f in got] == [f.filename for f in _PARSED]

        assert len(transport.calls) == 2

        # The second request is a full copy, not another conditional one.
        _, headers = transport.calls[1]
        assert headers is not None
        assert "If-None-Match" not in headers

        result = cache.get_simple("pkg")
        assert result is not None
        assert result[0] == _LISTING_BYTES

    def test_stale_online_304_with_corrupt_body_refetches(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        cache = _cache(tmp_path)
        cache.put_simple(
            "pkg",
            b"<html>not json",
            CachePolicy(fetched_at=0, max_age=0, etag="e", page_url=_PAGE_URL),
        )
        transport = _FakeTransport(
            [
                _FakeResponse(b"", status=304, headers={"etag": "e"}),
                _FakeResponse(_LISTING_BYTES, headers={"etag": "e2"}),
            ]
        )
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        with caplog.at_level(logging.WARNING):
            got = _run(client.get_listing("pkg")).files

        assert [f.filename for f in got] == [f.filename for f in _PARSED]
        assert len(transport.calls) == 2
        assert "Corrupt cached Simple-API body" in caplog.text

        result = cache.get_simple("pkg")
        assert result is not None
        assert result[0] == _LISTING_BYTES


class TestParsedCorruptionReason:
    def test_garbage_is_corrupt(self) -> None:
        assert corruption_reason(b"not json") is not None

    def test_truncated_is_corrupt(self) -> None:
        blob = encode(_PARSED, "a" * 64)
        assert corruption_reason(blob[: len(blob) // 2]) is not None

    def test_wrong_top_shape_is_corrupt(self) -> None:
        assert corruption_reason(json.dumps([1, 2, 3]).encode()) is not None

    def test_wrong_header_shape_is_corrupt(self) -> None:
        assert corruption_reason(json.dumps(["bad", "rows"]).encode()) is not None

    @pytest.mark.parametrize(
        "rows",
        ["not-a-list", [[]], [["short"]], [[0, "only-a-filename"]]],
    )
    def test_wrong_row_shape_is_corrupt(self, rows: object) -> None:
        tampered = _tamper_rows(encode(_PARSED, "a" * 64), rows)
        assert corruption_reason(tampered) is not None

    def test_well_formed_blob_is_clean(self) -> None:
        assert corruption_reason(encode(_PARSED, "a" * 64)) is None

    def test_header_value_mismatch_is_clean(self) -> None:
        # A build/digest mismatch is a benign self-heal, not corruption.
        tampered = _tamper_header(encode(_PARSED, "a" * 64), 0, 99)
        assert corruption_reason(tampered) is None

    def test_foreign_build_with_wrong_rows_is_clean(self) -> None:
        # A future build may bump the codec and write a row shape this build
        # never wrote; that is benign version skew, not on-disk corruption.
        tampered = _tamper_rows(_tamper_header(encode(_PARSED, "a" * 64), 1, 99), [])
        assert corruption_reason(tampered) is None


class TestParsedCacheStats:
    def test_default_is_zeroed(self) -> None:
        stats = ParsedCacheStats()
        assert (stats.hit, stats.miss, stats.rebuild) == (0, 0, 0)

    def test_warm_hit_counts_a_hit(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        _warm_bound(cache)
        stats = ParsedCacheStats()
        client = CachedAsyncSimpleClient(
            _FakeTransport([]), cache, _INDEX, parsed_stats=stats
        )

        _run(client.get_listing("pkg"))

        assert (stats.hit, stats.miss, stats.rebuild) == (1, 0, 0)

    def test_cold_parsed_miss_counts_a_miss(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        cache.put_simple(
            "pkg",
            _LISTING_BYTES,
            CachePolicy(fetched_at=int(time.time()), max_age=99999, etag=None),
        )
        stats = ParsedCacheStats()
        client = CachedAsyncSimpleClient(
            _FakeTransport([]), cache, _INDEX, parsed_stats=stats
        )

        _run(client.get_listing("pkg"))

        assert (stats.hit, stats.miss, stats.rebuild) == (0, 1, 0)

    def test_digest_mismatch_counts_a_rebuild(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        files, _ = _warm_bound(cache)
        cache.put_simple_parsed("pkg", encode(files, "f" * 64, page_url=_PAGE_URL))
        stats = ParsedCacheStats()
        client = CachedAsyncSimpleClient(
            _FakeTransport([]), cache, _INDEX, parsed_stats=stats
        )

        _run(client.get_listing("pkg"))

        assert (stats.hit, stats.miss, stats.rebuild) == (0, 0, 1)

    def test_corrupt_blob_counts_a_rebuild(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        _warm_bound(cache)
        cache.put_simple_parsed("pkg", b"not json")
        stats = ParsedCacheStats()
        client = CachedAsyncSimpleClient(
            _FakeTransport([]), cache, _INDEX, parsed_stats=stats
        )

        _run(client.get_listing("pkg"))

        assert (stats.hit, stats.miss, stats.rebuild) == (0, 0, 1)

    def test_passed_instance_is_the_one_incremented(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        _warm_bound(cache)
        stats = ParsedCacheStats(hit=5)
        client = CachedAsyncSimpleClient(
            _FakeTransport([]), cache, _INDEX, parsed_stats=stats
        )

        _run(client.get_listing("pkg"))

        assert stats.hit == 6

    def test_default_instance_when_none_passed(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        _warm_bound(cache)
        client = CachedAsyncSimpleClient(_FakeTransport([]), cache, _INDEX)

        # No stats injected: the client owns a private sink and still serves.
        got = _run(client.get_listing("pkg")).files

        assert [f.filename for f in got] == [
            "pkg-1.0-py3-none-any.whl",
            "pkg-1.0.tar.gz",
        ]


_INSTALLER_ONLY_LISTING = {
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
_INSTALLER_ONLY_BYTES = json.dumps(_INSTALLER_ONLY_LISTING).encode()


class TestReadPathEmptyListing:
    """A blob holding no records declines, so the raw body reclassifies it.

    A page of formats nab does not read parses to zero files, and only the raw
    body says whether that emptiness means "no such package" or "nothing nab
    reads". The blob carries records alone, so an empty rehydration goes back to
    the body rather than answering from the blob.
    """

    def test_empty_blob_reparses_and_keeps_the_format_report(
        self, tmp_path: Path
    ) -> None:
        cache = _cache(tmp_path)
        _warm_bound(cache, body=_INSTALLER_ONLY_BYTES)
        transport = _FakeTransport([])
        client = CachedAsyncSimpleClient(transport, cache, _INDEX)

        lookup = _run(client.get_listing("pkg"))
        got = lookup.files

        assert got == []
        assert transport.calls == []
        assert lookup.diagnostics.unreadable_only

    def test_empty_blob_counts_a_rebuild(self, tmp_path: Path) -> None:
        cache = _cache(tmp_path)
        _warm_bound(cache, body=_INSTALLER_ONLY_BYTES)
        stats = ParsedCacheStats()
        client = CachedAsyncSimpleClient(
            _FakeTransport([]), cache, _INDEX, parsed_stats=stats
        )

        _run(client.get_listing("pkg"))

        assert (stats.hit, stats.miss, stats.rebuild) == (0, 0, 1)

    def test_empty_blob_does_not_warn(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        cache = _cache(tmp_path)
        _warm_bound(cache, body=_INSTALLER_ONLY_BYTES)
        client = CachedAsyncSimpleClient(_FakeTransport([]), cache, _INDEX)

        with caplog.at_level(logging.WARNING):
            _run(client.get_listing("pkg"))

        assert "Corrupt parsed-listing" not in caplog.text


class LegacyListingCache(NullCache):
    """A seeded legacy backend that learns body binding from the client."""

    def __init__(self) -> None:
        self.policy = CachePolicy(int(time.time()), 99999, None)
        self.blob: bytes | None = None

    def get_simple_policy(self, package: str) -> CachePolicy:
        return self.policy

    def get_simple(self, package: str) -> tuple[bytes, CachePolicy]:
        return _LISTING_BYTES, self.policy

    def refresh_simple_policy(self, package: str, policy: CachePolicy) -> None:
        self.policy = policy

    def get_simple_parsed(self, package: str) -> bytes | None:
        return self.blob

    def put_simple_parsed(self, package: str, blob: bytes) -> None:
        self.blob = blob


def test_legacy_backend_without_body_binding_still_rebuilds_without_http() -> None:
    cache = LegacyListingCache()
    transport = _FakeTransport([])
    stats = ParsedCacheStats()
    client = CachedAsyncSimpleClient(transport, cache, _INDEX, parsed_stats=stats)

    first = _run(client.get_listing("pkg")).files
    second = _run(client.get_listing("pkg")).files

    assert first == second == _PARSED
    assert transport.calls == []
    assert cache.policy.body_digest == hashlib.sha256(_LISTING_BYTES).hexdigest()
    assert (stats.hit, stats.miss, stats.rebuild) == (1, 1, 0)


class _ListingResponseTransport:
    """Serve a real response after an optional competing cache write."""

    def __init__(
        self,
        body: bytes,
        *,
        headers: Mapping[str, str] | None = None,
        url: str = "",
        before_response: Callable[[], None] | None = None,
    ) -> None:
        self.body = body
        self.headers = headers
        self.url = url
        self.before_response = before_response

    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> _Urllib3Response:
        if self.before_response is not None:
            self.before_response()
        response = urllib3.HTTPResponse(
            body=self.body, status=200, headers=self.headers
        )
        return _Urllib3Response(response, self.body, self.url or url)

    async def aclose(self) -> None:
        pass


def _read_listing_and_close(
    client: CachedAsyncSimpleClient,
) -> list[WheelFile | SdistFile]:
    """Read one listing and drain its cache writes in the same event loop."""

    async def read() -> list[WheelFile | SdistFile]:
        async with client:
            return (await client.get_listing("pkg")).files

    return _run(read())


def _listing_record_writes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Count actual record publications without replacing their behavior."""
    writes: list[str] = []
    original = cache_module.write_record

    def write(path: Path, data: bytes) -> bytes:
        writes.append(path.suffix)
        return original(path, data)

    monkeypatch.setattr(cache_module, "write_record", write)
    return writes


def test_identical_200_refreshes_only_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verified unchanged listing keeps its raw and parsed records."""
    cache = _cache(tmp_path)
    expected, digest = _warm_bound(cache, fresh=False)
    raw_before = cache.get_simple("pkg")
    parsed_before = cache.get_simple_parsed("pkg")
    writes = _listing_record_writes(monkeypatch)
    stats = ParsedCacheStats()
    transport = _ListingResponseTransport(
        _LISTING_BYTES, headers={"etag": "new", "cache-control": "max-age=120"}
    )
    client = CachedAsyncSimpleClient(transport, cache, _INDEX, parsed_stats=stats)

    assert _read_listing_and_close(client) == expected
    assert writes == [".policy"]
    assert stats.hit == 1
    assert cache.get_simple_parsed("pkg") == parsed_before
    stored = cache.get_simple("pkg")
    assert stored is not None
    assert raw_before is not None
    assert stored[0] == raw_before[0]
    assert stored[1].body_digest == digest
    assert stored[1].etag == "new"
    assert stored[1].max_age == 120
    assert stored[1].page_url == _PAGE_URL


@pytest.mark.parametrize(
    "damage",
    [
        "raw-missing",
        "raw-corrupt",
        "parsed-missing",
        "parsed-corrupt",
        "parsed-binding",
        "page-binding",
        "policy-unbound",
    ],
)
def test_identical_200_repairs_invalid_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    """A matching response digest alone cannot excuse a damaged cache record."""
    cache = _cache(tmp_path)
    expected, digest = _warm_bound(cache, fresh=False)
    body_path, policy_path = cache._simple_paths("pkg")
    parsed_path = cache._parsed_path("pkg")
    if damage == "raw-missing":
        body_path.unlink()
    elif damage == "raw-corrupt":
        body_path.write_bytes(b"truncated")
    elif damage == "parsed-missing":
        parsed_path.unlink()
    elif damage == "parsed-corrupt":
        parsed_path.write_bytes(b"truncated")
    elif damage == "parsed-binding":
        cache.put_simple_parsed("pkg", encode(expected, "0" * 64, page_url=_PAGE_URL))
    elif damage == "page-binding":
        cache.put_simple_parsed(
            "pkg", encode(expected, digest, page_url="https://old.invalid/pkg/")
        )
    else:
        write_record(
            policy_path,
            encode_policy(
                CachePolicy(fetched_at=0, max_age=0, etag="old", page_url=_PAGE_URL)
            ),
        )
    writes = _listing_record_writes(monkeypatch)
    client = CachedAsyncSimpleClient(
        _ListingResponseTransport(_LISTING_BYTES), cache, _INDEX
    )

    assert _read_listing_and_close(client) == expected
    assert writes == [".json", ".policy", ".parsed"]
    stored = cache.get_simple("pkg")
    blob = cache.get_simple_parsed("pkg")
    assert stored is not None
    assert blob is not None
    assert stored[0] == _LISTING_BYTES
    assert decode_listing(blob, stored[1]) is not None


def test_identical_200_repairs_a_concurrently_replaced_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cache writer during the request cannot leave a different raw body bound."""
    cache = _cache(tmp_path)
    expected, _ = _warm_bound(cache, fresh=False)

    def replace_body() -> None:
        cache.put_simple(
            "pkg", _LISTING_V2_BYTES, CachePolicy(fetched_at=0, max_age=0, etag="raced")
        )

    writes = _listing_record_writes(monkeypatch)
    client = CachedAsyncSimpleClient(
        _ListingResponseTransport(_LISTING_BYTES, before_response=replace_body),
        cache,
        _INDEX,
    )

    assert _read_listing_and_close(client) == expected
    assert writes == [".json", ".policy", ".json", ".policy", ".parsed"]
    stored = cache.get_simple("pkg")
    assert stored is not None
    assert stored[0] == _LISTING_BYTES


def test_identical_200_redirect_rebuilds_relative_urls(tmp_path: Path) -> None:
    """Identical bytes at a new page still change relative artifact URLs."""
    body = json.dumps(
        {
            "meta": {"api-version": "1.0"},
            "name": "pkg",
            "files": [
                {
                    "filename": "pkg-1.0-py3-none-any.whl",
                    "url": "pkg-1.0-py3-none-any.whl",
                }
            ],
        }
    ).encode()
    cache = _cache(tmp_path)
    previous, _ = _warm_bound(cache, fresh=False, body=body)
    page_url = "https://pypi.org/moved/pkg/"
    client = CachedAsyncSimpleClient(
        _ListingResponseTransport(body, url=page_url), cache, _INDEX
    )

    files = _read_listing_and_close(client)
    assert files != previous
    assert files == parse_files(json.loads(body), _INDEX_NORM, "pkg", page_url=page_url)
    stored = cache.get_simple("pkg")
    blob = cache.get_simple_parsed("pkg")
    assert stored is not None
    assert blob is not None
    assert _decoded(blob, stored[1]) == files
