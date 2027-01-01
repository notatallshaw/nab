"""Tests for FetchCoordinator with mocked HTTP."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import sys
import tarfile
import threading
import time
import zipfile
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from types import CoroutineType
from typing import TYPE_CHECKING, NoReturn
from unittest.mock import AsyncMock, patch

import httpx
import httpx2
import pytest
import respx
from packaging.specifiers import SpecifierSet
from packaging.version import Version

from nab_index.cache import CachePolicy, NullCache, OfflineError, OnDiskCache
from nab_index.cache._parsed_listing import encode as encode_parsed
from nab_index.http.httpx import HttpxAsyncTransport
from nab_index.http.httpx2 import Httpx2AsyncTransport
from nab_index.http.transport import AsyncHttpTransport, HttpResponse
from nab_index.http.urllib3 import Urllib3AsyncTransport
from nab_index.simple.cached import CachedAsyncSimpleClient, SdistArchiveHold
from nab_index.simple.local import LocalIndexClient
from nab_project._compat import override
from nab_project.build_policy import builds_remote_sdists
from nab_project.fetch import _requests as fetch_requests
from nab_project.fetch.coordinator import (
    _WARM_SYNC_MIN_BLOB_BYTES,
    FetchCoordinator,
    WarmSyncStats,
    _FetchSlots,
)
from nab_project.inputs import ResolveInputs
from nab_project.resolve import resolve_for_targets
from nab_provider.errors import (
    HttpError,
    IndexAccessError,
    MalformedSimpleResponseError,
    MetadataHashMismatchError,
    SdistHashMismatchError,
)
from nab_provider.fetch_port import RangeOutcome
from nab_provider.index.config import IndexConfig, SimpleSerialization
from nab_provider.index.files import SdistFile, WheelFile
from nab_provider.index.listing import ListingDiagnostics, ListingResult
from nab_provider.index.snapshot import ListingSnapshot
from nab_provider.index.store import (
    InMemoryIndex,
    sdist_artifact_key,
)
from nab_provider.metadata import WheelMetadata
from nab_provider.overrides import IndexOverride
from nab_provider.policy import BuildPolicy, DistPolicy
from nab_provider.provider import ListingFilterCache, Provider
from nab_provider.sources.model import LocalSource, SourceMaterialization, SourceRequest
from nab_provider.targets.model import ResolveTarget
from nab_provider.targets.tags import PlatformSpec
from nab_provider.testing import make_metadata, make_sdist, make_wheel, pkg_override
from nab_provider.yanked.files import mark_yanked
from nab_test_support.archives import build_tarball
from nab_test_support.http import FixtureResponse

if TYPE_CHECKING:
    from collections.abc import Generator
    from typing import Concatenate, ParamSpec

    from nab_index.simple.json_values import JsonObject
    from nab_index.simple.routing import IndexClient

    _CoordinatorSettings = ParamSpec("_CoordinatorSettings")


async def _take_slot(
    slots: _FetchSlots, request: fetch_requests.FetchRequest, order: list[str]
) -> None:
    async with slots.slot(request):
        order.append(request.package)
        await asyncio.sleep(0)


def test_required_archives_pass_waiting_listings_in_submission_order() -> None:
    async def run() -> list[str]:
        slots = _FetchSlots(1)
        order: list[str] = []
        requests = [
            fetch_requests.Listing("one"),
            fetch_requests.SdistMetadata("source", "1", "https://example.org/s"),
            fetch_requests.Listing("two"),
            fetch_requests.DirectArchive("archive", "1", "https://example.org/a"),
        ]
        async with slots.slot(fetch_requests.Listing("active")):
            tasks = [asyncio.create_task(_take_slot(slots, r, order)) for r in requests]
            await asyncio.sleep(0)
            assert not order

        await asyncio.gather(*tasks)
        return order

    assert asyncio.run(run()) == ["source", "archive", "one", "two"]


@pytest.mark.parametrize("before_release", [True, False])
def test_cancelled_archive_does_not_lose_a_fetch_slot(*, before_release: bool) -> None:
    async def run() -> None:
        slots = _FetchSlots(1)
        order: list[str] = []
        archive = fetch_requests.SdistArchive("source", "1", "https://example.org/s")

        async with slots.slot(fetch_requests.Listing("active")):
            pending = asyncio.create_task(_take_slot(slots, archive, order))
            next_read = asyncio.create_task(
                _take_slot(slots, fetch_requests.Listing("next"), order)
            )
            await asyncio.sleep(0)
            if before_release:
                pending.cancel()

        # No task has resumed yet, even if the slot has changed hands.
        if not before_release:
            pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        await asyncio.wait_for(next_read, timeout=5)
        assert order == ["next"]

    asyncio.run(run())


def _using_httpx(
    create: Callable[
        Concatenate[AsyncHttpTransport, _CoordinatorSettings], FetchCoordinator
    ],
) -> Callable[_CoordinatorSettings, FetchCoordinator]:
    """Supply a fresh transport to each test and keep the coordinator's options."""

    def build(
        *args: _CoordinatorSettings.args, **kwargs: _CoordinatorSettings.kwargs
    ) -> FetchCoordinator:
        coord = create(HttpxAsyncTransport(), *args, **kwargs)
        # Tests of synchronous cache hits opt into the size threshold separately.
        coord._warm_sync_min_blob_bytes = 0
        return coord

    return build


_coord = _using_httpx(FetchCoordinator)


@contextmanager
def _submissions(
    coord: FetchCoordinator,
) -> Generator[list[fetch_requests.QueueItem], None, None]:
    """Keep each submitted item and still send it to the real worker."""
    submit = coord._submit
    items: list[fetch_requests.QueueItem] = []

    def record(item: fetch_requests.QueueItem) -> None:
        items.append(item)
        submit(item)

    with patch.object(coord, "_submit", record):
        yield items


def _submitted_listings(
    items: Sequence[fetch_requests.QueueItem],
) -> list[fetch_requests.Listing]:
    return [item for item in items if isinstance(item, fetch_requests.Listing)]


@pytest.fixture
def worker_errors(monkeypatch: pytest.MonkeyPatch) -> list[BaseException | None]:
    """Capture exceptions that escape the worker for tests of abnormal shutdown."""
    errors: list[BaseException | None] = []

    def collect(args: threading.ExceptHookArgs) -> None:
        errors.append(args.exc_value)

    monkeypatch.setattr(threading, "excepthook", collect)
    return errors


def _prefetched_metadata(
    coord: FetchCoordinator, package: str, version: str, sidecar: str
) -> str | None:
    """Wait for the speculative fetch without submitting another request."""
    deadline = time.monotonic() + 5
    while not coord.index.has_metadata(package, version, sidecar):
        if time.monotonic() >= deadline:
            break
        time.sleep(0.01)
    return coord.index.get_metadata(package, version, sidecar)


class _FetcherDeath(BaseException):
    """A BaseException that is not an Exception, as asyncio.CancelledError is."""


class _FailingTransport:
    """Transport whose operations raise the given BaseException."""

    def __init__(self, failure: type[BaseException]) -> None:
        self._failure = failure

    async def get(self, url: str, *, headers: dict[str, str] | None = None) -> NoReturn:
        raise self._failure

    async def aclose(self) -> NoReturn:
        raise self._failure


LISTING_JSON: JsonObject = {
    "meta": {"api-version": "1.0"},
    "name": "testpkg",
    "files": [
        {
            "filename": "testpkg-1.0-py3-none-any.whl",
            "url": "https://files.example.com/testpkg-1.0-py3-none-any.whl",
            "requires-python": ">=3.8",
            "dist-info-metadata": {"sha256": "abc"},
        },
        {
            "filename": "testpkg-2.0-py3-none-any.whl",
            "url": "https://files.example.com/testpkg-2.0-py3-none-any.whl",
            "requires-python": ">=3.8",
            "dist-info-metadata": {"sha256": "def"},
        },
    ],
}

METADATA_TEXT = make_metadata("testpkg", "1.0")
_PYPI = "https://pypi.org/simple/"

_SDIST_URL = "https://files.example.com/pkg-1.0.tar.gz"
_SDIST_KEY = sdist_artifact_key("1.0", _SDIST_URL)
_PKG_INFO = make_metadata("pkg", "1.0")
_PYPROJECT = b'[project]\nname = "pkg"\n'


def _sdist_bytes(metadata: str = _PKG_INFO, *, pyproject: bytes | None = None) -> bytes:
    members = [("pkg-1.0/PKG-INFO", metadata.encode())]
    if pyproject is not None:
        members.append(("pkg-1.0/pyproject.toml", pyproject))
    return build_tarball(members)


class ShutdownObserver(FetchCoordinator):
    """Expose when the real shutdown call has posted the stop marker."""

    def __init__(self, *, max_concurrency: int = 3) -> None:
        super().__init__(HttpxAsyncTransport(), max_concurrency=max_concurrency)
        self.stop_posted = threading.Event()

    @override
    def _submit(self, item: fetch_requests.QueueItem) -> None:
        super()._submit(item)
        if item is None:
            self.stop_posted.set()


class TestFetchCoordinator:
    def test_context_manager(self) -> None:
        with _coord() as coord:
            assert coord._started
        assert not coord._started

    def test_start_idempotent(self) -> None:
        coord = _coord()
        coord.start()
        thread1 = coord._thread
        coord.start()
        assert coord._thread is thread1
        coord.shutdown()

    @respx.mock
    def test_restart_after_shutdown_serves_requests(self) -> None:
        """A coordinator restarted after shutdown serves new requests."""

        class ReusableTransport(HttpxAsyncTransport):
            """Survives the per-run client aclose so both runs can fetch."""

            @override
            async def aclose(self) -> None:
                pass

        respx.get(url__regex=r".*").mock(return_value=httpx.Response(200, text="ok"))
        coord = FetchCoordinator(transport=ReusableTransport())
        with coord:
            event = coord.request_metadata("first", "1.0", "https://f.com/first")
            assert event.wait(timeout=5)
        with coord:
            event = coord.request_metadata("second", "1.0", "https://f.com/second")
            assert event.wait(timeout=5)
        assert coord.index.get_metadata("second", "1.0", "https://f.com/second") == "ok"

    @pytest.mark.parametrize("retry_shutdown", [False, True])
    def test_restart_waits_for_transport_cleanup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, retry_shutdown: bool
    ) -> None:
        closing = threading.Event()
        release = threading.Event()
        workers: set[threading.Thread] = set()

        class SlowClose(Urllib3AsyncTransport):
            @override
            async def aclose(self) -> None:
                workers.add(threading.current_thread())
                closing.set()
                assert release.wait(5)
                await super().aclose()

        cache = OnDiskCache(tmp_path, _PYPI)
        _warm_parsed(cache, "pkg", [make_wheel("1")])
        coord = FetchCoordinator(
            SlowClose(), cache_dir=tmp_path, offline=True, cache_file_filters=True
        )
        try:
            with monkeypatch.context() as patch:
                patch.setattr(
                    "nab_project.fetch.coordinator._COORDINATOR_JOIN_TIMEOUT_SECONDS", 0
                )
                with coord:
                    versions = _file_filter_provider(coord).fetch_versions("pkg")
                    assert [v for v, _ in versions] == [Version("1")]

            assert closing.wait(5)
            assert cache.get_file_filters("pkg") is None
            with pytest.raises(RuntimeError, match="still shutting down"):
                coord.start()
            release.set()
            if retry_shutdown:
                coord.shutdown()
            else:
                (first,) = workers
                first.join(timeout=5)
                assert not first.is_alive()
            coord.start()
        finally:
            release.set()
            coord.shutdown()

        assert len(workers) == 2
        assert all(not worker.is_alive() for worker in workers)

    def test_restart_after_a_cleanup_error_serves_a_new_request(
        self, tmp_path: Path
    ) -> None:
        class TransientClose(Urllib3AsyncTransport):
            failed = False

            @override
            async def aclose(self) -> None:
                if not self.failed:
                    self.failed = True
                    raise OSError("temporary close failure")
                await super().aclose()

        index = tmp_path / "pkg"
        index.mkdir()
        (index / "index.html").write_text(
            '<a href="pkg-1-py3-none-any.whl">pkg-1-py3-none-any.whl</a>'
        )
        coord = FetchCoordinator(
            TransientClose(), indexes=[IndexConfig("local", tmp_path.as_uri())]
        )
        coord.start()
        coord.shutdown()
        with pytest.raises(RuntimeError, match="temporary close failure"):
            coord.request_listing("pkg")

        with coord:
            assert coord.request_listing("pkg").wait(5)
            files = coord.index.get_listing("pkg")
            assert files is not None
            assert [file.version for file in files] == ["1"]

    @respx.mock
    def test_request_listing(self) -> None:
        respx.get("https://pypi.org/simple/testpkg/").mock(
            return_value=httpx.Response(200, json=LISTING_JSON)
        )
        with _coord() as coord:
            event = coord.request_listing("testpkg")
            assert event.wait(timeout=5)
            listing = coord.index.get_listing("testpkg")
            assert listing is not None
            assert len(listing) >= 2

    @respx.mock
    def test_on_fetch_callback_fires_per_listing(self) -> None:
        respx.get("https://pypi.org/simple/testpkg/").mock(
            return_value=httpx.Response(200, json=LISTING_JSON)
        )
        calls: list[int] = []
        with _coord(on_fetch=lambda: calls.append(1)) as coord:
            event = coord.request_listing("testpkg")
            assert event.wait(timeout=5)
        assert calls == [1]

    @pytest.mark.parametrize("failure", [RuntimeError, OfflineError])
    def test_listing_survives_a_failure_raised_after_it_is_stored(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, failure: type[Exception]
    ) -> None:
        package = tmp_path / "testpkg"
        package.mkdir()
        (package / "index.html").write_text(
            '<a href="testpkg-1.0-py3-none-any.whl">testpkg-1.0-py3-none-any.whl</a>',
            encoding="utf-8",
        )

        def on_fetch() -> None:
            msg = "progress sink closed"
            raise failure(msg)

        with FetchCoordinator(
            HttpxAsyncTransport(),
            indexes=[IndexConfig("local", tmp_path.as_uri())],
            on_fetch=on_fetch,
        ) as coord:
            waiter = coord.request_listing("testpkg")

        assert waiter.is_set()
        listing = coord.index.get_listing("testpkg")
        assert listing is not None
        assert [file.version for file in listing] == ["1.0"]
        assert not coord.index.is_offline_listing_miss("testpkg")
        assert coord.index.get_listing_error("testpkg") is None
        assert "progress sink closed" in caplog.text

    @respx.mock
    def test_request_listing_cached(self) -> None:
        with _coord() as coord:
            coord.index.store_listing(
                "cached",
                [make_wheel("1.0", package="cached", has_metadata=False)],
            )
            event = coord.request_listing("cached")
            assert event.is_set()

    @respx.mock
    def test_request_listing_deduplicates(self) -> None:
        """A request whose key is already pending reuses that pending.

        Pre-creating the pending makes the dedup path fire without
        racing the fetcher thread: the listing is not yet cached, so
        the cached early-return is skipped, but ``get_or_create_pending``
        reports the key already exists and no fetch is submitted.
        """
        route = respx.get("https://pypi.org/simple/testpkg/").mock(
            return_value=httpx.Response(200, json=LISTING_JSON)
        )
        with _coord() as coord:
            claimed, _ = coord.index.get_or_create_pending(("listing", "testpkg"))
            event = coord.request_listing("testpkg")
            assert event is claimed
            assert route.call_count == 0

    @respx.mock
    def test_request_metadata(self) -> None:
        respx.get("https://files.example.com/testpkg-1.0.whl.metadata").mock(
            return_value=httpx.Response(200, text=METADATA_TEXT)
        )
        with _coord() as coord:
            event = coord.request_metadata(
                "testpkg", "1.0", "https://files.example.com/testpkg-1.0.whl.metadata"
            )
            assert event.wait(timeout=5)
            text = coord.index.get_metadata(
                "testpkg", "1.0", "https://files.example.com/testpkg-1.0.whl.metadata"
            )
            assert text == METADATA_TEXT

    @respx.mock
    def test_request_metadata_cached(self) -> None:
        with _coord() as coord:
            coord.index.store_metadata("pkg", "2.0", "cached")
            event = coord.request_metadata("pkg", "2.0", "https://example.com/m")
            assert event.is_set()

    @respx.mock
    def test_request_metadata_batch(self) -> None:
        respx.get("https://f.com/a.metadata").mock(
            return_value=httpx.Response(200, text="meta-a")
        )
        respx.get("https://f.com/b.metadata").mock(
            return_value=httpx.Response(200, text="meta-b")
        )
        with _coord() as coord:
            results = coord.request_metadata_batch(
                [
                    ("pkg-a", "1.0", "https://f.com/a.metadata", None),
                    ("pkg-b", "2.0", "https://f.com/b.metadata", None),
                ]
            )
            assert len(results) == 2
            for _pkg, _ver, event in results:
                assert event.wait(timeout=5)
            a_meta = coord.index.get_metadata(
                "pkg-a", "1.0", "https://f.com/a.metadata"
            )
            b_meta = coord.index.get_metadata(
                "pkg-b", "2.0", "https://f.com/b.metadata"
            )
            assert a_meta == "meta-a"
            assert b_meta == "meta-b"

    @respx.mock
    def test_batch_skips_cached(self) -> None:
        with _coord() as coord:
            coord.index.store_metadata("cached", "1.0", "already")
            results = coord.request_metadata_batch(
                [
                    ("cached", "1.0", "https://f.com/c.metadata", None),
                ]
            )
            assert len(results) == 1
            _pkg, _ver, event = results[0]
            assert event.is_set()

    @respx.mock
    def test_listing_triggers_metadata_prefetch(self) -> None:
        metadata_body = "Metadata-Version: 2.1\n"
        digest = hashlib.sha256(metadata_body.encode()).hexdigest()
        listing = {
            "meta": {"api-version": "1.0"},
            "name": "pkg",
            # Oldest-first; the prefetch takes the newest wheel.
            "files": [
                {
                    "filename": "pkg-1.0-py3-none-any.whl",
                    "url": "https://f.com/pkg-1.0-py3-none-any.whl",
                    "dist-info-metadata": {"sha256": digest},
                },
                {
                    "filename": "pkg-2.0-py3-none-any.whl",
                    "url": "https://f.com/pkg-2.0-py3-none-any.whl",
                    "dist-info-metadata": {"sha256": digest},
                },
                {
                    "filename": "pkg-3.0-py3-none-any.whl",
                    "url": "https://f.com/pkg-3.0-py3-none-any.whl",
                    "dist-info-metadata": {"sha256": digest},
                },
            ],
        }
        respx.get("https://pypi.org/simple/pkg/").mock(
            return_value=httpx.Response(200, json=listing)
        )
        respx.get(url__regex=r".*\.whl\.metadata$").mock(
            return_value=httpx.Response(200, text=metadata_body)
        )
        with _coord() as coord:
            assert coord.request_listing("pkg").wait(timeout=5)
            sidecar = "https://f.com/pkg-3.0-py3-none-any.whl.metadata"
            assert _prefetched_metadata(coord, "pkg", "3.0", sidecar) == metadata_body

    @respx.mock
    def test_listing_prefetch_derives_urls_only_for_submitted_wheels(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The sidecar URL is derived only for the wheels the prefetch submits."""
        listing = {
            "meta": {"api-version": "1.0"},
            "name": "pkg",
            "files": [
                {
                    "filename": f"pkg-{n}.0-py3-none-any.whl",
                    "url": f"https://f.com/pkg-{n}.0-py3-none-any.whl",
                    "core-metadata": True,
                }
                for n in range(1, 16)
            ],
        }
        respx.get("https://pypi.org/simple/pkg/").mock(
            return_value=httpx.Response(200, json=listing)
        )
        metadata_body = "Metadata-Version: 2.1\n"
        respx.get(url__regex=r".*\.whl\.metadata$").mock(
            return_value=httpx.Response(200, text=metadata_body)
        )

        derived: list[str] = []
        original = WheelFile.metadata_url.fget
        assert original is not None

        def counting(wheel: WheelFile) -> str | None:
            derived.append(wheel.filename)
            return original(wheel)

        monkeypatch.setattr(WheelFile, "metadata_url", property(counting))

        sidecar = "https://f.com/pkg-15.0-py3-none-any.whl.metadata"
        with _coord() as coord:
            assert coord.request_listing("pkg").wait(timeout=5)
            assert _prefetched_metadata(coord, "pkg", "15.0", sidecar) == metadata_body

        # Only the newest version's wheel, not all 15.
        assert derived == ["pkg-15.0-py3-none-any.whl"]

    def test_prefetch_after_listing_enqueues_the_newest_version(self) -> None:
        """Choose the first sidecar of the newest version with metadata."""
        files: list[WheelFile | SdistFile] = [
            make_wheel(f"{n}.0", metadata_hash=("sha256", f"h{n}.0"))
            for n in range(1, 16)
        ]
        # Skip a second build, a wheel without a sidecar and an sdist.
        files.extend(
            [
                make_wheel(
                    "15.0", tag="1-py3-none-any", metadata_hash=("sha256", "h15.0-1")
                ),
                make_wheel("16.0", has_metadata=False),
                make_sdist("17.0"),
            ]
        )

        with (
            FetchCoordinator(_RaiseOnGetTransport(), offline=True) as coord,
            _submissions(coord) as calls,
        ):
            coord._prefetch_metadata_after_listing("pkg", files)

        assert calls == [
            fetch_requests.SidecarMetadata(
                "pkg",
                "15.0",
                "https://example.com/pkg-15.0-py3-none-any.whl.metadata",
                ("sha256", "h15.0"),
            )
        ]

    def test_prefetch_after_listing_skips_a_wheel_released_mid_walk(self) -> None:
        """A release clears the URL before it clears the sidecar hash."""
        half_released = make_wheel(url="", metadata_hash=("sha256", "h1"))

        with (
            FetchCoordinator(_RaiseOnGetTransport(), offline=True) as coord,
            _submissions(coord) as calls,
        ):
            coord._prefetch_metadata_after_listing("pkg", [half_released])

        assert not calls

    @respx.mock
    def test_listing_entry_with_unsplittable_url_is_dropped(self) -> None:
        """Only the entry whose URL urllib cannot split is dropped."""
        listing = {
            "meta": {"api-version": "1.0"},
            "name": "pkg",
            "files": [
                {
                    "filename": "pkg-1.0-py3-none-any.whl",
                    "url": "https://[2001:db8::1/pkg-1.0-py3-none-any.whl",
                    "core-metadata": True,
                },
                *(
                    {
                        "filename": f"pkg-{n}.0-py3-none-any.whl",
                        "url": f"https://f.com/pkg-{n}.0-py3-none-any.whl",
                        "core-metadata": True,
                    }
                    for n in (2, 3)
                ),
            ],
        }

        respx.get("https://pypi.org/simple/pkg/").mock(
            return_value=httpx.Response(200, json=listing)
        )
        respx.get(url__regex=r".*\.whl\.metadata$").mock(
            return_value=httpx.Response(200, text="Metadata-Version: 2.1\n")
        )

        with _coord() as coord:
            assert coord.request_listing("pkg").wait(timeout=5)

        # Read after the fetcher thread joins, so the prefetch that follows
        # store_listing has finished.
        files = coord.index.get_listing("pkg")
        assert files is not None
        assert [f.version for f in files] == ["2.0", "3.0"]
        assert coord.index.get_listing_error("pkg") is None

        newest = "https://f.com/pkg-3.0-py3-none-any.whl.metadata"
        _, newest_prefetched = coord.index.get_or_create_pending(
            ("metadata", "pkg", "3.0", newest)
        )
        assert newest_prefetched

        older = "https://f.com/pkg-2.0-py3-none-any.whl.metadata"
        _, older_prefetched = coord.index.get_or_create_pending(
            ("metadata", "pkg", "2.0", older)
        )
        assert not older_prefetched

    @respx.mock
    def test_fetch_error_logged_not_raised(self) -> None:
        # Use a terminal server error so this test exercises the coordinator.
        respx.get("https://pypi.org/simple/bad/").mock(return_value=httpx.Response(501))
        with _coord() as coord:
            event = coord.request_listing("bad")
            assert event.wait(timeout=2)
            assert not coord._crashed

    @pytest.mark.parametrize("kind", ["listing", "metadata", "sdist", "sdist-archive"])
    @respx.mock
    def test_fetch_failure_warns_with_cause_and_no_traceback(
        self, kind: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A failed fetch warns with its cause and no traceback."""
        respx.get(url__regex=r".*").mock(return_value=httpx.Response(501))
        files = "https://files.example.com/bad-1.0"

        with (
            caplog.at_level(logging.DEBUG, logger="nab_project.fetch.coordinator"),
            _coord() as coord,
        ):
            if kind == "listing":
                done = coord.request_listing("bad")
            elif kind == "metadata":
                done = coord.request_metadata("bad", "1.0", files + ".whl.metadata")
            elif kind == "sdist":
                done = coord.request_sdist("bad", "1.0", files + ".tar.gz")
            else:
                done = coord.request_sdist_archive("bad", "1.0", files + ".tar.gz")
            assert done.wait(timeout=5)

        (failure,) = [
            record
            for record in caplog.records
            if record.name == "nab_project.fetch.coordinator"
            and record.msg.startswith("Fetch failed")
        ]
        assert failure.levelno == logging.WARNING
        assert failure.exc_info is None
        message = failure.getMessage()
        assert f"Fetch failed: {kind} " in message
        assert "501" in message

    @respx.mock
    def test_listing_transport_error_not_masked_as_empty(self) -> None:
        """A 5xx on a listing fetch stores an error, not an empty listing.
        A genuine 404 (no candidates) is distinct and handled inside get_listing.
        """
        respx.get("https://pypi.org/simple/bad/").mock(return_value=httpx.Response(501))
        with _coord() as coord:
            event = coord.request_listing("bad")
            assert event.wait(timeout=5)
            assert not coord._crashed
            assert coord.index.get_listing("bad") is None
            assert coord.index.get_listing_error("bad") is not None

    @respx.mock
    def test_sdist_fetch_failure_records_error(self) -> None:
        """A 5xx on an sdist records an error, not an archive without PKG-INFO."""
        respx.get("https://files.example.com/broken.tar.gz").mock(
            return_value=httpx.Response(501)
        )
        with _coord() as coord:
            event = coord.request_sdist(
                "broken", "1.0", "https://files.example.com/broken.tar.gz"
            )
            assert event.wait(timeout=5)
            assert not coord._crashed
            assert (
                coord.index.get_metadata(
                    "broken",
                    sdist_artifact_key(
                        "1.0", "https://files.example.com/broken.tar.gz"
                    ),
                )
                is None
            )
            error = coord.index.get_metadata_error(
                "broken",
                sdist_artifact_key("1.0", "https://files.example.com/broken.tar.gz"),
            )
            assert isinstance(error, HttpError)

    @respx.mock
    def test_metadata_fetch_failure_records_error(self) -> None:
        """A 5xx on a sidecar records an error, not an absent sidecar."""
        sidecar = "https://files.example.com/broken-1.0.whl.metadata"
        respx.get(sidecar).mock(return_value=httpx.Response(501))
        with _coord() as coord:
            event = coord.request_metadata("broken", "1.0", sidecar)
            assert event.wait(timeout=5)
            assert not coord._crashed
            assert coord.index.get_metadata("broken", "1.0") is None
            error = coord.index.get_metadata_error("broken", "1.0", sidecar)
            assert isinstance(error, HttpError)

    @respx.mock
    def test_late_sidecar_failure_keeps_stored_sdist_pkg_info(self) -> None:
        """A sidecar fetch failing after the sdist stored PKG-INFO keeps it."""
        metadata = make_metadata("pkg", "1.0", metadata_version="2.2")
        url = "https://files.example.com/pkg-1.0.whl.metadata"
        respx.get(_SDIST_URL).respond(content=_sdist_bytes(metadata))
        respx.get(url).respond(404)

        with _coord() as coord:
            assert coord.request_sdist("pkg", "1.0", _SDIST_URL).wait(timeout=5)

            # Fail the sidecar request after the archive metadata has landed.
            claimed, _ = coord.index.get_or_create_pending(
                ("metadata", "pkg", "1.0", url)
            )
            coord._submit(fetch_requests.SidecarMetadata("pkg", "1.0", url))
            assert claimed.wait(timeout=5)

            assert not coord._crashed
            assert coord.index.get_metadata("pkg", _SDIST_KEY) == metadata
            assert coord.index.metadata_from_sdist("pkg", _SDIST_KEY)

    @respx.mock
    def test_metadata_hash_mismatch_records_integrity_error(self) -> None:
        """A PEP 658 sidecar that fails its published hash is recorded as an
        integrity error, not stored as a None (no-metadata) result."""
        good = b"Metadata-Version: 2.1\nName: tampered\n"
        good_digest = hashlib.sha256(good).hexdigest()
        tampered = b"Metadata-Version: 2.1\nName: evil\n"
        respx.get("https://files.example.com/tampered-1.0.whl.metadata").mock(
            return_value=httpx.Response(200, content=tampered)
        )
        with _coord() as coord:
            event = coord.request_metadata(
                "tampered",
                "1.0",
                "https://files.example.com/tampered-1.0.whl.metadata",
                ("sha256", good_digest),
            )
            assert event.wait(timeout=5)
            assert not coord._crashed
            sidecar = "https://files.example.com/tampered-1.0.whl.metadata"
            assert coord.index.get_metadata("tampered", "1.0", sidecar) is None
            error = coord.index.get_metadata_error("tampered", "1.0", sidecar)
            assert isinstance(error, MetadataHashMismatchError)

    def test_crashed_raises(self) -> None:
        coord = _coord()
        coord._record_crash(ValueError("boom"))
        with pytest.raises(RuntimeError, match="crashed: boom"):
            coord.request_listing("foo")

    @respx.mock
    def test_dispatch_single_and_batch(self) -> None:
        """Dispatch a single fetch and a batch through the same coordinator."""
        respx.get(url__regex=r".*").mock(return_value=httpx.Response(200, text="ok"))
        with _coord() as coord:
            e1 = coord.request_metadata("a", "1", "https://f.com/a")
            results = coord.request_metadata_batch(
                [
                    ("b", "1", "https://f.com/b", None),
                    ("c", "1", "https://f.com/c", None),
                ]
            )
            assert e1.wait(timeout=5)
            for _, _, ev in results:
                assert ev.wait(timeout=5)
            assert coord.index.get_metadata("a", "1", "https://f.com/a") == "ok"
            assert coord.index.get_metadata("b", "1", "https://f.com/b") == "ok"
            assert coord.index.get_metadata("c", "1", "https://f.com/c") == "ok"

    def test_shutdown_when_never_started(self) -> None:
        """shutdown() is a no-op when the coordinator was never started."""
        coord = _coord()
        assert coord._thread is None
        coord.shutdown()  # should not raise
        assert coord._thread is None

    def test_shutdown_with_thread_but_no_queue(self) -> None:
        """shutdown() handles thread set but queue not yet initialized."""
        coord = _coord()
        # Simulate the window between thread creation and queue setup.
        dummy = threading.Thread()
        dummy.start()
        dummy.join()
        coord._thread = dummy
        coord._async_q = None
        coord._loop = None
        coord.shutdown()
        assert coord._thread is None

    def test_shutdown_resets_loop_state(self) -> None:
        """shutdown() drops the closed loop so a later start() rewires it."""
        coord = _coord()
        coord.start()
        coord.shutdown()
        assert coord._loop is None
        assert coord._async_q is None
        assert not coord._queue_ready.is_set()

    def test_run_loop_exception_sets_crashed(self) -> None:
        """If _async_fetcher raises, _run_loop catches it and sets _crashed."""
        coord = _coord()

        with patch.object(
            coord, "_async_fetcher", AsyncMock(side_effect=RuntimeError("boom"))
        ):
            coord._run_loop()

        assert coord._crashed is True

    @pytest.mark.timeout(30)
    @pytest.mark.parametrize("failure", [_FetcherDeath, KeyboardInterrupt])
    def test_run_loop_records_a_base_exception_and_reraises(
        self, worker_errors: list[BaseException | None], failure: type[BaseException]
    ) -> None:
        """A BaseException out of the loop is recorded, then ends the thread."""
        coord = FetchCoordinator(transport=_FailingTransport(failure))

        coord.start()
        coord.shutdown()

        assert coord._crashed
        assert isinstance(coord._crash_error, failure)
        assert worker_errors == [coord._crash_error]
        with pytest.raises(RuntimeError, match="Fetcher thread crashed"):
            coord.request_listing("foo")

    def test_shutdown_completes_after_startup_crash(self) -> None:
        """shutdown() returns when the fetcher crashed at startup."""
        transport = HttpxAsyncTransport(http2=False)
        coord = FetchCoordinator(transport, index_routes={"foo": "missing"})

        with patch.object(transport, "aclose", wraps=transport.aclose) as close:
            coord.start()
            assert coord._thread is not None
            coord._thread.join(timeout=5)
            assert coord._crashed

            coord.shutdown()

        assert coord._thread is None
        assert not coord._started
        assert coord._loop is None
        assert coord._async_q is None
        close.assert_awaited_once()

    def test_startup_crash_surfaces_from_with_block(self) -> None:
        """The with form raises the crash error, not a teardown error."""

        def request_from_crashed_fetcher() -> None:
            routes = {"foo": "missing"}
            with _coord(index_routes=routes) as coord:
                assert coord._thread is not None
                coord._thread.join(timeout=5)
                coord.request_listing("foo")

        with pytest.raises(RuntimeError, match="crashed"):
            request_from_crashed_fetcher()

    def test_start_holds_until_client_is_built(self) -> None:
        """start() does not return while the index client is still being built."""
        building = threading.Event()
        release = threading.Event()
        started = threading.Event()

        class _BlockingBuildCoordinator(FetchCoordinator):
            @override
            def _build_client(self) -> NoReturn:
                building.set()
                assert release.wait(timeout=5)
                msg = "index client build failed"
                raise ValueError(msg)

        coord = _BlockingBuildCoordinator(transport=HttpxAsyncTransport())

        def _start() -> None:
            coord.start()
            started.set()

        starter = threading.Thread(target=_start)
        starter.start()

        try:
            assert building.wait(timeout=5)
            assert not coord._queue_ready.is_set()

            release.set()
            assert started.wait(timeout=5)
            assert coord._crashed
            assert coord._async_q is None
            with pytest.raises(RuntimeError, match="index client build failed"):
                coord.request_listing("foo")
        finally:
            release.set()
            starter.join(timeout=5)
            coord.shutdown()

    def test_non_local_file_index_error_names_the_url(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A rejected index URL reaches the caller in the crash error."""
        monkeypatch.setattr(sys, "platform", "linux")
        coord = _coord(indexes=[IndexConfig("local", "file://wheels")])
        try:
            coord.start()
            assert coord._crashed
            with pytest.raises(RuntimeError, match="file://wheels"):
                coord.request_listing("foo")
        finally:
            coord.shutdown()

    def _dead_loop_coord(self) -> FetchCoordinator:
        """Return a coordinator with a stopped loop and cleared crash flag."""
        coord = _coord(index_routes={"foo": "missing"})
        coord.start()
        assert coord._thread is not None
        coord._thread.join(timeout=5)
        coord._crashed = False
        return coord

    def test_refused_listing_submit_releases_waiter(self) -> None:
        """A listing request refused by a closed loop fails instead of hanging."""
        coord = self._dead_loop_coord()
        event = coord.request_listing("foo")
        assert event.is_set()
        assert isinstance(coord.index.get_listing_error("foo"), RuntimeError)

    def test_refused_submit_releases_all_request_kinds(self) -> None:
        """Refused metadata, sdist, archive, and batch requests all fail loudly."""
        coord = self._dead_loop_coord()
        meta = coord.request_metadata("a", "1.0", "https://f.com/a")
        sdist = coord.request_sdist("b", "1.0", "https://f.com/b.tar.gz")
        archive = coord.request_sdist_archive("c", "1.0", "https://f.com/c.tar.gz")
        batch = coord.request_metadata_batch([("d", "1.0", "https://f.com/d", None)])

        assert meta.is_set()
        assert sdist.is_set()
        assert archive.is_set()
        assert batch[0][2].is_set()

        meta_error = coord.index.get_metadata_error("a", "1.0", "https://f.com/a")
        batch_error = coord.index.get_metadata_error("d", "1.0", "https://f.com/d")
        assert isinstance(meta_error, RuntimeError)
        assert isinstance(
            coord.index.get_metadata_error(
                "b", sdist_artifact_key("1.0", "https://f.com/b.tar.gz")
            ),
            RuntimeError,
        )
        assert isinstance(
            coord.index.get_sdist_archive_error(
                "c", sdist_artifact_key("1.0", "https://f.com/c.tar.gz")
            ),
            RuntimeError,
        )
        assert isinstance(batch_error, RuntimeError)

    def test_submit_to_closed_loop_releases_waiter(self) -> None:
        """A request reaching the loop after it closed fails instead of hanging."""

        class _DispatchFailureCoordinator(FetchCoordinator):
            @override
            def _dispatch(
                self,
                item: fetch_requests.Submission,
                client: IndexClient,
                slots: _FetchSlots,
                tasks: set[asyncio.Task[None]],
            ) -> NoReturn:
                msg = "dispatch failed"
                raise RuntimeError(msg)

        coord = _DispatchFailureCoordinator(transport=HttpxAsyncTransport())
        coord.start()
        coord.request_listing("foo")

        assert coord._thread is not None
        coord._thread.join(timeout=5)
        assert coord._crashed
        assert coord._loop is not None

        # Clear the flag so the next request gets past _check_alive to _submit.
        coord._crashed = False
        event = coord.request_listing("bar")
        assert event.is_set()
        assert isinstance(coord.index.get_listing_error("bar"), RuntimeError)

        coord.shutdown()

    def test_fetch_callback_can_stop_worker_and_finish_metadata(
        self, tmp_path: Path
    ) -> None:
        package = tmp_path / "testpkg"
        package.mkdir()
        wheel = "testpkg-1.0-py3-none-any.whl"
        (package / "index.html").write_text(
            f'<a href="{wheel}" data-core-metadata="true">{wheel}</a>',
            encoding="utf-8",
        )
        sidecar = package / f"{wheel}.metadata"
        sidecar.write_bytes(METADATA_TEXT.encode("utf-8"))
        callback_finished = threading.Event()

        def on_fetch() -> None:
            coord.shutdown()
            callback_finished.set()

        coord = FetchCoordinator(
            HttpxAsyncTransport(),
            indexes=[IndexConfig("local", tmp_path.as_uri())],
            on_fetch=on_fetch,
        )
        with coord:
            assert coord.request_listing("testpkg").wait(5)
            assert callback_finished.wait(5)
            assert coord.request_listing("late").wait(5)

        assert isinstance(coord.index.get_listing_error("late"), RuntimeError)
        assert (
            coord.index.get_metadata("testpkg", "1.0", sidecar.as_uri())
            == METADATA_TEXT
        )

    @respx.mock
    def test_shutdown_drains_metadata_from_an_accepted_listing(self) -> None:
        listing_started = threading.Event()
        late_submission = threading.Event()
        wheel = make_wheel("2.0")
        listing = {"filename": wheel.filename, "url": wheel.url, "core-metadata": True}

        async def serve_listing(_request: httpx.Request) -> httpx.Response:
            listing_started.set()
            # Let the worker process the stop marker while the listing is in flight.
            assert await asyncio.to_thread(late_submission.wait, 5)
            return httpx.Response(200, json={"files": [listing]})

        respx.get("https://pypi.org/simple/pkg/").mock(side_effect=serve_listing)
        url = wheel.url + ".metadata"
        metadata = respx.get(url).mock(
            return_value=httpx.Response(200, text="metadata")
        )

        coord = ShutdownObserver()

        def submit_after_stop() -> threading.Event:
            assert coord.stop_posted.wait(5)
            try:
                return coord.request_listing("late")
            finally:
                late_submission.set()

        with ThreadPoolExecutor(max_workers=1) as callers:
            with coord:
                listing_done = coord.request_listing("pkg")
                assert listing_started.wait(5)
                late = callers.submit(submit_after_stop)

            assert listing_done.is_set()
            assert late.result().is_set()

        assert isinstance(coord.index.get_listing_error("late"), RuntimeError)
        assert metadata.call_count == 1
        assert coord.index.get_metadata("pkg", "2.0", url) == "metadata"

    @respx.mock
    def test_shutdown_closes_after_the_final_reply(self) -> None:
        serving = threading.Event()
        coord = ShutdownObserver()
        url = "https://files.example.com/pkg.whl.metadata"

        async def reply(_request: httpx.Request) -> httpx.Response:
            serving.set()
            assert coord.stop_posted.wait(5)
            # Deliver the reply between posting the stop marker and consuming it.
            await asyncio.sleep(0)
            return httpx.Response(200, text="metadata")

        respx.get(url).mock(side_effect=reply)
        with coord:
            worker = coord._thread
            assert worker is not None
            done = coord.request_metadata("pkg", "1", url)
            assert serving.wait(5)

        assert done.is_set()
        assert coord.index.get_metadata("pkg", "1", url) == "metadata"
        assert not worker.is_alive()

    @pytest.mark.parametrize("max_concurrency", [1, 3])
    @respx.mock
    def test_shutdown_drains_all_accepted_metadata_requests(
        self, max_concurrency: int
    ) -> None:
        requests = {f"pkg{i}": f"https://files.example.com/pkg{i}" for i in range(3)}
        serving = threading.Event()
        received: set[str] = set()
        coord = ShutdownObserver(max_concurrency=max_concurrency)

        async def reply(request: httpx.Request) -> httpx.Response:
            received.add(str(request.url))
            if len(received) == max_concurrency:
                serving.set()
            # Give the worker a turn to consume the stop marker before replying.
            assert await asyncio.to_thread(coord.stop_posted.wait, 5)
            await asyncio.sleep(0)
            return httpx.Response(200, text=request.url.path)

        for url in requests.values():
            respx.get(url).mock(side_effect=reply)

        with coord:
            waiters = {
                name: coord.request_metadata(name, "1.0", url)
                for name, url in requests.items()
            }
            assert serving.wait(5)

        for name, url in requests.items():
            assert waiters[name].is_set()
            assert coord.index.get_metadata(name, "1.0", url) == f"/{name}"

    @respx.mock
    def test_request_metadata_deduplicates(self) -> None:
        """Second request_metadata for the same key reuses the pending."""
        respx.get(url__regex=r".*").mock(return_value=httpx.Response(200, text="meta"))
        with _coord() as coord:
            claimed, _ = coord.index.get_or_create_pending(
                ("metadata", "pkg", "1.0", "https://f.com/m")
            )
            event = coord.request_metadata("pkg", "1.0", "https://f.com/m")

            # Deduplicating means handing back the pending's own event. Nothing
            # was submitted for it, so nothing ever sets it.
            assert event is claimed
            assert not event.is_set()

    @pytest.mark.parametrize("verify", [False, True], ids=["no-hash", "sha256"])
    @respx.mock
    def test_request_sdist(self, *, verify: bool) -> None:
        """Store the extracted PKG-INFO with or without a published hash."""
        body = _sdist_bytes()
        hashes = (("sha256", hashlib.sha256(body).hexdigest()),) if verify else ()
        respx.get(_SDIST_URL).respond(content=body)

        with _coord() as coord:
            event = coord.request_sdist("pkg", "1.0", _SDIST_URL, hashes)
            assert event.wait(timeout=5)

            assert coord.index.get_metadata("pkg", _SDIST_KEY) == _PKG_INFO
            assert coord.index.get_metadata_error("pkg", _SDIST_KEY) is None

    @respx.mock
    def test_request_sdist_hash_mismatch_records_error(self) -> None:
        body = _sdist_bytes(make_metadata("evil", "1.0"))
        respx.get(_SDIST_URL).respond(content=body)

        with _coord() as coord:
            event = coord.request_sdist(
                "pkg", "1.0", _SDIST_URL, (("sha256", "0" * 64),)
            )
            assert event.wait(timeout=5)

            assert not coord._crashed
            assert coord.index.get_metadata("pkg", _SDIST_KEY) is None
            assert isinstance(
                coord.index.get_metadata_error("pkg", _SDIST_KEY),
                SdistHashMismatchError,
            )

    @respx.mock
    def test_request_sdist_stores_pyproject(self) -> None:
        respx.get(_SDIST_URL).respond(content=_sdist_bytes(pyproject=_PYPROJECT))

        with _coord() as coord:
            assert coord.request_sdist("pkg", "1.0", _SDIST_URL).wait(timeout=5)

            assert coord.index.get_sdist_pyproject("pkg", _SDIST_KEY) == {
                "project": {"name": "pkg"}
            }

    @respx.mock
    def test_request_sdist_pyproject_stored_before_event(self) -> None:
        """The coupled pyproject.toml is visible before the sdist event fires.

        A waiter released by the sdist event reads the pyproject slot
        with no further synchronisation, so both artifacts from the one
        download must be stored before the event is set.
        """
        respx.get(_SDIST_URL).respond(content=_sdist_bytes(pyproject=_PYPROJECT))
        pyproject_at_event: list[Mapping[str, object] | None] = []

        class RecordingIndex(InMemoryIndex):
            @override
            def store_sdist_metadata(
                self, package: str, version: str, data: str | None
            ) -> None:
                pyproject_at_event.append(self.get_sdist_pyproject(package, version))
                super().store_sdist_metadata(package, version, data)

        with _coord() as coord:
            coord.index = RecordingIndex()
            assert coord.request_sdist("pkg", "1.0", _SDIST_URL).wait(timeout=5)

        assert pyproject_at_event == [{"project": {"name": "pkg"}}]

    @respx.mock
    def test_request_listing_serving_index_stored_before_event(self) -> None:
        """The serving index is visible before the listing event fires.

        A waiter released by the listing event reads ``serving_index``
        with no further synchronisation to apply per-index policy to the
        listing filter, so the serving index must be recorded before the
        event is set (mirrors the sdist pyproject store-before-fire
        ordering).
        """
        respx.get("https://pypi.org/simple/testpkg/").mock(
            return_value=httpx.Response(200, json=LISTING_JSON)
        )

        serving_at_event: list[str | None] = []
        empty_diagnostics = ListingDiagnostics()

        class RecordingIndex(InMemoryIndex):
            @override
            def store_listing(
                self,
                package: str,
                data: Sequence[WheelFile | SdistFile] | ListingSnapshot,
                *,
                offline_miss: bool = False,
                diagnostics: ListingDiagnostics = empty_diagnostics,
                has_yanked_files: bool | None = None,
            ) -> None:
                serving_at_event.append(self.get_listing_index(package))
                super().store_listing(
                    package,
                    data,
                    offline_miss=offline_miss,
                    has_yanked_files=has_yanked_files,
                    diagnostics=diagnostics,
                )

        with _coord() as coord:
            coord.index = RecordingIndex()
            event = coord.request_listing("testpkg")
            assert event.wait(timeout=5)
        assert serving_at_event == ["pypi"]

    @respx.mock
    def test_request_sdist_deduplicates(self) -> None:
        with _coord() as coord, _submissions(coord) as calls:
            claimed, _ = coord.index.get_or_create_pending(("sdist", "pkg", _SDIST_KEY))
            event = coord.request_sdist("pkg", "1.0", _SDIST_URL)

            assert event is claimed
            assert not event.is_set()
            assert not calls

    @pytest.mark.parametrize("verify", [False, True], ids=["no-hash", "sha256"])
    @respx.mock
    def test_request_sdist_archive_stores_bytes(self, *, verify: bool) -> None:
        body = b"archive-bytes"
        hashes = (("sha256", hashlib.sha256(body).hexdigest()),) if verify else ()
        respx.get(_SDIST_URL).respond(content=body)

        with _coord() as coord:
            event = coord.request_sdist_archive("pkg", "1.0", _SDIST_URL, hashes)
            assert event.wait(timeout=5)

            assert coord.index.get_sdist_archive("pkg", _SDIST_KEY) == body
            assert coord.index.get_sdist_archive_error("pkg", _SDIST_KEY) is None

    @respx.mock
    def test_request_sdist_archive_hash_mismatch_records_error(self) -> None:
        respx.get(_SDIST_URL).respond(content=b"tampered")

        with _coord() as coord:
            event = coord.request_sdist_archive(
                "pkg", "1.0", _SDIST_URL, (("sha256", "0" * 64),)
            )
            assert event.wait(timeout=5)

            assert not coord._crashed
            assert coord.index.get_sdist_archive("pkg", _SDIST_KEY) is None
            assert isinstance(
                coord.index.get_sdist_archive_error("pkg", _SDIST_KEY),
                SdistHashMismatchError,
            )

    @respx.mock
    def test_cached_build_checks_a_previously_fetched_archive(
        self, tmp_path: Path
    ) -> None:
        respx.get(_SDIST_URL).mock(
            return_value=httpx.Response(200, content=b"previous archive")
        )

        with _coord(cache_dir=tmp_path, build_config=ResolveInputs()) as coord:
            coord.index.store_listing_index("pkg", "pypi")
            assert coord.request_sdist_archive("pkg", "1.0", _SDIST_URL).wait(timeout=5)
            new_digest = hashlib.sha256(b"updated archive").hexdigest()

            with pytest.raises(SdistHashMismatchError):
                coord.build_sdist_metadata(
                    "pkg",
                    "1.0",
                    _SDIST_URL,
                    (("sha256", new_digest),),
                    cache_built_metadata=True,
                )

    @respx.mock
    def test_request_sdist_archive_deduplicates(self) -> None:
        with _coord() as coord, _submissions(coord) as calls:
            claimed, _ = coord.index.get_or_create_pending(
                ("sdist-archive", "pkg", _SDIST_KEY)
            )
            event = coord.request_sdist_archive("pkg", "1.0", _SDIST_URL)

            assert event is claimed
            assert not event.is_set()
            assert not calls

    @respx.mock
    def test_request_sdist_archive_404_records_error(self) -> None:
        respx.get(_SDIST_URL).respond(404)

        with _coord() as coord:
            assert coord.request_sdist_archive("pkg", "1.0", _SDIST_URL).wait(timeout=5)

            assert coord.index.get_sdist_archive("pkg", _SDIST_KEY) is None
            assert isinstance(
                coord.index.get_sdist_archive_error("pkg", _SDIST_KEY), HttpError
            )

    def test_overlapping_source_requests_keep_their_own_results(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        versions = ("1", "2")
        for version in versions:
            tree = tmp_path / version
            tree.mkdir()
            (tree / "pyproject.toml").write_text(
                f'[project]\nname = "shared"\nversion = "{version}"\n', encoding="utf-8"
            )

        with _coord(start_on_demand=True) as coordinator:
            materialize = coordinator.materialize_source
            both_complete = threading.Barrier(2)

            def synchronized(request: SourceRequest) -> SourceMaterialization:
                result = materialize(request)
                both_complete.wait(timeout=10)
                return result

            monkeypatch.setattr(coordinator, "materialize_source", synchronized)

            def resolve_source(version: str) -> tuple[Version, Path | None]:
                provider = Provider(
                    coordinator,
                    local_sources=[LocalSource("shared", str(tmp_path / version))],
                )
                (entry,) = provider.fetch_versions("shared")
                return entry[0], entry[1].local_path

            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(resolve_source, versions))

        assert results == [
            (Version(version), tmp_path / version) for version in versions
        ]

    @respx.mock
    @pytest.mark.skipif(
        not hasattr(tarfile, "data_filter"),
        reason="sdist extraction requires the tar data filter (PEP 706)",
    )
    @pytest.mark.parametrize("expected_transport", [None, HttpxAsyncTransport])
    def test_build_sdist_metadata_builds_the_downloaded_sdist(
        self,
        monkeypatch: pytest.MonkeyPatch,
        expected_transport: Callable[[], AsyncHttpTransport] | None,
    ) -> None:
        """The build backend receives the extracted project and the run settings."""
        body = b'[project]\nname = "pkg"\nversion = "1.0"\n'
        archive = build_tarball([("pkg-1.0/pyproject.toml", body)])
        respx.get(_SDIST_URL).respond(content=archive)

        built = WheelMetadata(
            name="pkg",
            version=Version("1.0"),
            requires_python=None,
            requires_dist=[],
            provides_extra=[],
        )
        expected_config = ResolveInputs()
        projects: list[bytes] = []

        def build(
            source_dir: Path,
            *,
            config: ResolveInputs,
            offline: bool,
            transport_factory: Callable[[], AsyncHttpTransport] | None,
        ) -> WheelMetadata:
            projects.append((source_dir / "pyproject.toml").read_bytes())
            assert config is expected_config
            assert not offline
            assert transport_factory is expected_transport
            return built

        monkeypatch.setattr("nab_project.build_backend.extract_metadata", build)
        with _coord(
            build_config=expected_config, build_transport_factory=expected_transport
        ) as coord:
            result = coord.build_sdist_metadata("pkg", "1.0", _SDIST_URL, ())

        assert result is built
        assert projects == [body]

    def test_request_direct_archive_deduplicates(self, tmp_path: Path) -> None:
        """A direct archive already in flight hands back its pending event."""
        archive = tmp_path / "pkg-1.0.tar.gz"
        archive.write_bytes(b"archive")
        with _coord() as coord:
            claimed, _ = coord.index.get_or_create_pending(
                ("sdist-archive", "pkg", "digest")
            )
            event = coord.request_direct_archive("pkg", "digest", archive.as_uri())

            assert event is claimed
            assert coord.index.get_sdist_archive("pkg", "digest") is None

    def test_offline_direct_archive_records_the_offline_error(self) -> None:
        """An offline miss on a declared archive is recorded as an error.

        An index artifact recorded absent lets the resolver skip that version;
        a declared archive is the package's only candidate, so there is no
        version to skip to.
        """
        with _coord(offline=True) as coord:
            event = coord.request_direct_archive("pkg", "digest", _SDIST_URL)
            assert event.wait(timeout=5)
            assert coord.index.get_sdist_archive("pkg", "digest") is None
            error = coord.index.get_sdist_archive_error("pkg", "digest")
            assert isinstance(error, OfflineError)

    @pytest.mark.parametrize("http_indexes", [0, 1, 2])
    def test_coordinator_closes_its_transport_once(
        self, tmp_path: Path, http_indexes: int
    ) -> None:
        class RecordingTransport(Urllib3AsyncTransport):
            closes = 0

            @override
            async def aclose(self) -> None:
                self.closes += 1
                await super().aclose()

        transport = RecordingTransport()
        indexes = [IndexConfig("local", tmp_path.as_uri())]
        indexes.extend(
            IndexConfig(f"remote-{i}", f"https://example.com/{i}/")
            for i in range(http_indexes)
        )

        with FetchCoordinator(transport, indexes=indexes):
            pass

        assert transport.closes == 1

    @respx.mock
    def test_worker_exit_wakes_active_and_queued_requests(
        self, worker_errors: list[BaseException | None]
    ) -> None:
        entered = threading.Event()
        release = threading.Event()
        completed, active, queued = (
            f"https://files.example.com/{name}" for name in ("done", "active", "queued")
        )

        async def stop(_request: httpx.Request) -> NoReturn:
            entered.set()
            assert release.wait(5)
            raise SystemExit("worker stopped")

        respx.get(active).mock(side_effect=stop)
        coord = _coord()
        coord.start()
        try:
            first = coord.request_metadata("active", "1", active)
            assert entered.wait(5)
            second = coord.request_metadata("queued", "1", queued)
            assert coord.request_metadata("queued", "1", queued) is second

            # An index result can already be published when shutdown catches the batch.
            published = coord.request_metadata("done", "1", completed)
            coord.index.store_metadata("done", "1", "metadata", metadata_url=completed)
            assert published.is_set()
            release.set()

            for package, url, event in (
                ("active", active, first),
                ("queued", queued, second),
            ):
                assert event.wait(5)
                error = coord.index.get_metadata_error(package, "1", url)
                assert isinstance(error, IndexAccessError)
                assert "worker stopped" in str(error)
        finally:
            release.set()
            coord.shutdown()

        assert len(worker_errors) == 1
        assert isinstance(worker_errors[0], SystemExit)
        assert coord.index.get_metadata("done", "1", completed) == "metadata"

    def test_crash_between_claiming_and_submitting_a_range_read(self) -> None:
        coord = _coord()
        url = "https://files.example.com/p.whl"
        event, _ = coord.index.get_or_create_pending(("range", "p", "1", url))
        coord._record_crash(SystemExit("worker stopped"))

        coord._submit(fetch_requests.RangeMetadata("p", "1", url, waiter=event))

        assert event.is_set()
        error = coord.index.get_metadata_error("p", "1", url)
        assert isinstance(error, IndexAccessError)
        assert "worker stopped" in str(error)

    def test_worker_exit_during_task_creation_closes_the_handler(
        self, monkeypatch: pytest.MonkeyPatch, worker_errors: list[BaseException | None]
    ) -> None:
        rejected: list[CoroutineType[object, None, None]] = []

        def stop(handler: CoroutineType[object, None, None]) -> NoReturn:
            rejected.append(handler)
            raise SystemExit("scheduler stopped")

        with _coord() as coord, monkeypatch.context() as patch:
            patch.setattr(asyncio, "create_task", stop)
            assert coord.request_listing("pkg").wait(5)

        assert len(worker_errors) == 1
        assert isinstance(worker_errors[0], SystemExit)
        assert len(rejected) == 1

        # Python 3.12.0 keeps the frame of a closed, unstarted coroutine.
        with pytest.raises(
            RuntimeError, match="cannot reuse already awaited coroutine"
        ):
            rejected[0].send(None)
        error = coord.index.get_listing_error("pkg")
        assert isinstance(error, IndexAccessError)
        assert "scheduler stopped" in str(error)

    def test_task_scheduling_failure_completes_its_request_and_continues(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first = (tmp_path / "a-1-py3-none-any.whl.metadata").as_uri()
        sidecar = tmp_path / "b-1-py3-none-any.whl.metadata"
        sidecar.write_text("metadata")
        second = sidecar.as_uri()
        create_task = asyncio.create_task

        def refuse_once(_handler: CoroutineType[object, None, None]) -> NoReturn:
            monkeypatch.setattr(asyncio, "create_task", create_task)
            raise RuntimeError("scheduler busy")

        with _coord(indexes=[IndexConfig("local", tmp_path.as_uri())]) as coord:
            monkeypatch.setattr(asyncio, "create_task", refuse_once)
            a, b = coord.request_metadata_batch(
                [("a", "1", first, None), ("b", "1", second, None)]
            )

            assert a[2].wait(5)
            error = coord.index.get_metadata_error("a", "1", first)
            assert isinstance(error, RuntimeError)
            assert str(error) == "scheduler busy"
            assert b[2].wait(5)
            assert coord.index.get_metadata("b", "1", second) == "metadata"

    @respx.mock
    def test_cancelled_metadata_wakes_its_waiter_and_finishes_the_batch(self) -> None:
        cancelled = "https://files.example.com/a.whl.metadata"
        available = "https://files.example.com/b.whl.metadata"

        async def cancel(_request: httpx.Request) -> NoReturn:
            raise asyncio.CancelledError

        respx.get(cancelled).mock(side_effect=cancel)
        respx.get(available).mock(return_value=httpx.Response(200, text="metadata"))
        with _coord() as coord:
            first, second = coord.request_metadata_batch(
                [("a", "1", cancelled, None), ("b", "1", available, None)]
            )
            assert first[2].wait(5)
            assert second[2].wait(5)
            assert isinstance(
                coord.index.get_metadata_error("a", "1", cancelled), IndexAccessError
            )
            assert coord.index.get_metadata("b", "1", available) == "metadata"

    @respx.mock
    def test_request_metadata_batch_deduplicates(self) -> None:
        """Batch request skips items with existing pending."""
        respx.get(url__regex=r".*").mock(return_value=httpx.Response(200, text="meta"))
        with _coord() as coord:
            claimed, _ = coord.index.get_or_create_pending(
                ("metadata", "a", "1.0", "https://f.com/a")
            )
            results = coord.request_metadata_batch(
                [
                    ("a", "1.0", "https://f.com/a", None),
                    ("b", "1.0", "https://f.com/b", None),
                ]
            )
            events = {package: event for package, _version, event in results}

            assert events["a"] is claimed
            assert not events["a"].is_set()

            # The second item still needs a fetch.
            assert events["b"].wait(timeout=5)
            assert coord.index.get_metadata("b", "1.0", "https://f.com/b") == "meta"


class TestFetchCoordinatorCache:
    @respx.mock
    def test_cache_dir_persists_listing(self, tmp_path: Path) -> None:
        """When cache_dir is set, a listing fetch writes to disk."""
        respx.get("https://pypi.org/simple/cached/").mock(
            return_value=httpx.Response(200, json=LISTING_JSON, headers={"etag": "v1"})
        )
        with FetchCoordinator(
            transport=HttpxAsyncTransport(),
            cache_dir=tmp_path,
        ) as coord:
            event = coord.request_listing("cached")
            assert event.wait(timeout=5)
        # Disk cache populated.
        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        assert cache.get_simple("cached") is not None

    @respx.mock
    def test_offline_with_warm_cache_no_network(self, tmp_path: Path) -> None:
        """Offline mode reads from disk without hitting the transport."""
        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        cache.put_simple(
            "testpkg",
            json.dumps(LISTING_JSON).encode(),
            CachePolicy(fetched_at=0, max_age=1, etag="x"),
        )
        # No respx route registered: any HTTP call would fail.
        with FetchCoordinator(
            transport=HttpxAsyncTransport(),
            cache_dir=tmp_path,
            offline=True,
        ) as coord:
            event = coord.request_listing("testpkg")
            assert event.wait(timeout=5)
            listing = coord.index.get_listing("testpkg")
            assert listing is not None
            assert len(listing) == 2

    @respx.mock
    def test_offline_with_cold_cache_records_empty(self, tmp_path: Path) -> None:
        """Offline + cache miss: handler records empty listing, not crash."""
        with FetchCoordinator(
            transport=HttpxAsyncTransport(),
            cache_dir=tmp_path,
            offline=True,
        ) as coord:
            event = coord.request_listing("missing")
            assert event.wait(timeout=5)
            listing = coord.index.get_listing("missing")
            # Empty list, not None: the handler caught OfflineError and
            # stored an empty listing so the resolver can proceed.
            assert listing == []
            assert coord.index.is_offline_listing_miss("missing")
        assert not coord._crashed

    @respx.mock
    def test_warm_cache_keeps_sibling_wheels_apart(self, tmp_path: Path) -> None:
        """One wheel's METADATA is never served for a sibling wheel of that version.

        A run whose compatible wheel differs from an earlier run's must fetch
        its own sidecar.
        """
        linux_url = "https://f.example/foo-1.0-cp311-manylinux_2_17_x86_64.whl.metadata"
        win_url = "https://f.example/foo-1.0-cp311-win_amd64.whl.metadata"
        linux_body = (
            b"Metadata-Version: 2.1\nName: foo\nRequires-Dist: linux-only-dep\n"
        )
        win_body = (
            b"Metadata-Version: 2.1\nName: foo\nRequires-Dist: windows-only-dep\n"
        )
        linux_route = respx.get(linux_url).mock(
            return_value=httpx.Response(200, content=linux_body)
        )
        win_route = respx.get(win_url).mock(
            return_value=httpx.Response(200, content=win_body)
        )
        linux_hash = ("sha256", hashlib.sha256(linux_body).hexdigest())
        win_hash = ("sha256", hashlib.sha256(win_body).hexdigest())

        with _coord(cache_dir=tmp_path) as coord:
            assert coord.request_metadata("foo", "1.0", linux_url, linux_hash).wait(
                timeout=5
            )
            linux_text = coord.index.get_metadata("foo", "1.0", linux_url)
            assert linux_text == linux_body.decode()

        # A later run over the same cache dir, in an environment whose
        # compatible wheel is the win_amd64 one.
        with _coord(cache_dir=tmp_path) as coord:
            assert coord.request_metadata("foo", "1.0", win_url, win_hash).wait(
                timeout=5
            )
            assert coord.index.get_metadata_error("foo", "1.0", win_url) is None
            assert coord.index.get_metadata("foo", "1.0", win_url) == win_body.decode()

        assert linux_route.call_count == 1
        assert win_route.call_count == 1

    @respx.mock
    def test_offline_with_cold_cache_records_absent_artifacts(
        self, tmp_path: Path
    ) -> None:
        """Offline with a cache miss records the artifact absent, not as an error.

        Offline is the one failure the resolver works around: it resolves from
        what the cache holds, so an uncached artifact is skipped.  Each
        metadata rung marks the skip alongside the empty slot.
        """
        with FetchCoordinator(
            transport=HttpxAsyncTransport(),
            cache_dir=tmp_path,
            offline=True,
        ) as coord:
            meta = coord.request_metadata(
                "pkg", "1.0", "https://files.example.com/pkg-1.0.whl.metadata"
            )
            sdist = coord.request_sdist(
                "pkg", "2.0", "https://files.example.com/pkg-2.0.tar.gz"
            )
            archive = coord.request_sdist_archive(
                "pkg", "3.0", "https://files.example.com/pkg-3.0.tar.gz"
            )
            assert meta.wait(timeout=5)
            assert sdist.wait(timeout=5)
            assert archive.wait(timeout=5)

            assert coord.index.get_metadata("pkg", "1.0") is None
            assert coord.index.get_metadata_error("pkg", "1.0") is None
            assert (
                coord.index.get_metadata(
                    "pkg",
                    sdist_artifact_key(
                        "2.0", "https://files.example.com/pkg-2.0.tar.gz"
                    ),
                )
                is None
            )
            assert (
                coord.index.get_metadata_error(
                    "pkg",
                    sdist_artifact_key(
                        "2.0", "https://files.example.com/pkg-2.0.tar.gz"
                    ),
                )
                is None
            )
            assert (
                coord.index.get_sdist_archive(
                    "pkg",
                    sdist_artifact_key(
                        "3.0", "https://files.example.com/pkg-3.0.tar.gz"
                    ),
                )
                is None
            )
            assert (
                coord.index.get_sdist_archive_error(
                    "pkg",
                    sdist_artifact_key(
                        "3.0", "https://files.example.com/pkg-3.0.tar.gz"
                    ),
                )
                is None
            )
            assert coord.index.is_offline_metadata_miss(
                "pkg", "1.0", "https://files.example.com/pkg-1.0.whl.metadata"
            )
            assert coord.index.is_offline_metadata_miss(
                "pkg", "2.0", "https://files.example.com/pkg-2.0.tar.gz"
            )
        assert not coord._crashed

    @respx.mock
    def test_offline_with_cold_cache_logs_at_debug(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Offline + cache miss is an expected result, so it stays at debug."""

        with (
            caplog.at_level(logging.DEBUG, logger="nab_project.fetch.coordinator"),
            FetchCoordinator(
                transport=HttpxAsyncTransport(),
                cache_dir=tmp_path,
                offline=True,
            ) as coord,
        ):
            event = coord.request_listing("missing")
            assert event.wait(timeout=5)
            assert coord.index.get_listing("missing") == []

        failures = [
            r
            for r in caplog.records
            if r.name == "nab_project.fetch.coordinator"
            and r.msg.startswith("Fetch failed")
        ]
        assert len(failures) == 1
        assert failures[0].levelno == logging.DEBUG
        assert failures[0].exc_info is None

    def test_explicit_cache_backend_is_stored_without_cache_dir(self) -> None:
        backend = NullCache()
        coord = FetchCoordinator(_RaiseOnGetTransport(), cache_backend=backend)

        assert coord._cache is backend

    def test_no_cache_dir_uses_null_cache(self) -> None:
        coord = FetchCoordinator(_RaiseOnGetTransport())

        assert isinstance(coord._cache, NullCache)


class TestMultiIndexCoordinator:
    """Tests for FetchCoordinator with multiple indexes + overrides."""

    @pytest.mark.parametrize("pinned", [False, True])
    @pytest.mark.parametrize("status", [200, 404])
    @respx.mock
    def test_record_serving_index_and_skip_other_indexes_on_a_pin(
        self, tmp_path: Path, status: int, *, pinned: bool
    ) -> None:
        secondary = "https://torch.example/cpu/"
        respx.get(f"{_PYPI}numpy/").respond(
            content=self._single_wheel_page("numpy", "1.0")
        )
        primary = respx.get(f"{_PYPI}torch/")
        if status == 404:
            primary.respond(404)
        elif pinned:
            # A pin must bypass even a primary index that offers a newer release.
            primary.respond(content=self._single_wheel_page("torch", "3.0"))
        else:
            primary.respond(
                json={"meta": {"api-version": "1.0"}, "name": "torch", "files": []}
            )
        fallback = respx.get(f"{secondary}torch/").respond(
            content=self._single_wheel_page("torch", "2.0")
        )

        with _coord(
            cache_dir=tmp_path,
            indexes=[IndexConfig("pypi", _PYPI), IndexConfig("torch-cpu", secondary)],
            index_routes={"torch": "torch-cpu"} if pinned else None,
        ) as coord:
            assert self._versions_from_index(coord, "numpy") == ["1.0"]
            assert self._versions_from_index(coord, "torch") == ["2.0"]

            listing = coord.index.get_listing("torch")
            assert listing is not None
            assert [file.filename for file in listing] == ["torch-2.0-py3-none-any.whl"]
            assert coord.index.get_listing_index("numpy") == "pypi"
            assert coord.index.get_listing_index("torch") == "torch-cpu"
            assert coord.index.pinned_listing_index("numpy") is None
            assert coord.index.pinned_listing_index("torch") == (
                "torch-cpu" if pinned else None
            )

        assert primary.call_count == (0 if pinned else 1)
        assert fallback.call_count == 1

    def test_explicit_cache_backend_with_multi_index_raises(self) -> None:
        """cache_backend + multi-index is a config error."""
        with pytest.raises(ValueError, match="more than one"):
            FetchCoordinator(
                _RaiseOnGetTransport(),
                cache_backend=NullCache(),
                indexes=[
                    IndexConfig("pypi", "https://pypi.org/simple/"),
                    IndexConfig("alt", "https://x/"),
                ],
            )

    def test_explicit_cache_backend_with_a_pin_raises(self) -> None:
        """cache_backend + a pinned serialization is a config error."""
        with pytest.raises(ValueError, match="pinned serialization"):
            FetchCoordinator(
                _RaiseOnGetTransport(),
                cache_backend=NullCache(),
                indexes=[
                    IndexConfig(
                        "art",
                        "https://art.example/",
                        serialization=SimpleSerialization.JSON,
                    )
                ],
            )

    @pytest.mark.parametrize("limit", [0, -1])
    def test_nonpositive_concurrency_rejected_at_construction(self, limit: int) -> None:
        with pytest.raises(ValueError, match="max_concurrency"):
            FetchCoordinator(_RaiseOnGetTransport(), max_concurrency=limit)

    def test_default_indexes_is_pypi(self) -> None:
        coord = FetchCoordinator(_RaiseOnGetTransport())

        assert [index.url for index in coord.indexes] == [_PYPI]
        assert isinstance(coord._build_client(), CachedAsyncSimpleClient)

    def test_duplicate_index_names_raises(self) -> None:
        """Duplicate index names are a config error."""
        with pytest.raises(ValueError, match="duplicate index names"):
            FetchCoordinator(
                _RaiseOnGetTransport(),
                indexes=[
                    IndexConfig("pypi", "https://pypi.org/simple/"),
                    IndexConfig("pypi", "https://other/"),
                ],
            )

    def test_empty_indexes_raises(self) -> None:
        """Empty indexes list is a config error."""
        with pytest.raises(ValueError, match="at least one"):
            FetchCoordinator(_RaiseOnGetTransport(), indexes=[])

    @respx.mock
    def test_offline_cold_remote_falls_through_to_local(self, tmp_path: Path) -> None:
        """Offline + cold cache on the remote index still serves local files."""
        wheelhouse = tmp_path / "wheelhouse"
        wheelhouse.mkdir()
        (wheelhouse / "foo-1.0-py3-none-any.whl").write_bytes(b"")

        with _coord(
            cache_dir=tmp_path / "cache",
            offline=True,
            indexes=[
                IndexConfig("pypi", "https://pypi.org/simple/"),
                IndexConfig("local", wheelhouse.as_uri()),
            ],
        ) as coord:
            assert coord.request_listing("foo").wait(timeout=5)
            listing = coord.index.get_listing("foo")
            assert listing is not None
            assert [f.filename for f in listing] == ["foo-1.0-py3-none-any.whl"]
            assert coord.index.get_listing_error("foo") is None
            assert coord.index.get_listing_index("foo") == "local"

    def test_local_listing_stores_metadata_for_the_only_wheel(
        self, tmp_path: Path
    ) -> None:
        wheel = tmp_path / "widget-1.0-py3-none-any.whl"
        wheel.write_bytes(_build_range_wheel())
        indexes = [IndexConfig("local", tmp_path.as_uri())]

        with _coord(indexes=indexes) as coord:
            assert coord.request_listing("widget").wait(timeout=5)

            index = coord.index
            assert (
                index.get_metadata("widget", "1.0", wheel.as_uri())
                == _RANGE_META_HEADERS
            )
            assert index.get_metadata("widget", "1.0") is None

    def test_local_zip_sdist_reaches_the_store(self, tmp_path: Path) -> None:
        """A ZIP sdist reaches the policy layer alongside the wheel."""
        wheelhouse = tmp_path / "wheelhouse"
        wheelhouse.mkdir()
        (wheelhouse / "foo-1.0-py3-none-any.whl").write_bytes(b"")
        (wheelhouse / "foo-1.0.zip").write_bytes(b"")

        with _coord(indexes=[IndexConfig("local", wheelhouse.as_uri())]) as coord:
            assert coord.request_listing("foo").wait(timeout=5)
            listing = coord.index.get_listing("foo")
            assert listing is not None
            assert {f.filename for f in listing} == {
                "foo-1.0-py3-none-any.whl",
                "foo-1.0.zip",
            }
            assert not coord.index.listing_diagnostics("foo").unreadable_only

    @respx.mock
    def test_zip_with_an_unsupported_url_is_stored_as_unreachable(self) -> None:
        respx.get("https://pypi.org/simple/foo/").mock(
            return_value=httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "filename": "foo-1.0.zip",
                            "url": "https://[invalid/foo-1.0.zip",
                        }
                    ]
                },
            )
        )
        with _coord() as coord:
            assert coord.request_listing("foo").wait(timeout=5)
            assert coord.index.get_listing("foo") == []
            assert coord.index.listing_diagnostics("foo").unreachable_only
            assert not coord.index.listing_diagnostics("foo").unreadable_only

    def test_local_index_without_authority(self, tmp_path: Path) -> None:
        """A file:/path index URL without an authority is still a local index."""
        wheelhouse = tmp_path / "wheelhouse"
        wheelhouse.mkdir()
        (wheelhouse / "foo-1.0-py3-none-any.whl").write_bytes(b"")
        url = wheelhouse.as_uri().replace("file://", "file:", 1)
        assert not url.startswith("file://")

        coord = FetchCoordinator(
            _RaiseOnGetTransport(), indexes=[IndexConfig("local", url)]
        )
        assert isinstance(coord._build_client(), LocalIndexClient)

        with coord:
            assert coord.request_listing("foo").wait(timeout=5)
            listing = coord.index.get_listing("foo")
            assert coord.index.get_listing_error("foo") is None
            assert listing is not None
            assert [f.filename for f in listing] == ["foo-1.0-py3-none-any.whl"]

    def test_local_index_with_relative_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A relative ``file:`` index URL lists a flat wheelhouse."""
        wheelhouse = tmp_path / "wheelhouse"
        wheelhouse.mkdir()
        wheel = wheelhouse / "foo-1.0-py3-none-any.whl"
        wheel.write_bytes(b"")
        monkeypatch.chdir(tmp_path)

        with _coord(indexes=[IndexConfig("local", "file:wheelhouse")]) as coord:
            assert coord.request_listing("foo").wait(timeout=5)
            listing = coord.index.get_listing("foo")
            assert coord.index.get_listing_error("foo") is None
            assert listing is not None
            assert [f.url for f in listing] == [wheel.as_uri()]

    def test_unparseable_index_url_is_not_local(self, tmp_path: Path) -> None:
        """An index URL urlsplit cannot parse falls through to the remote client."""
        wheelhouse = tmp_path / "wheelhouse"
        wheelhouse.mkdir()
        (wheelhouse / "foo-1.0-py3-none-any.whl").write_bytes(b"")

        with _coord(
            indexes=[
                IndexConfig("local", wheelhouse.as_uri()),
                # An unterminated IPv6 bracket has been a urlsplit ValueError
                # for far longer than a bracketed IPv4 address, which only
                # started raising after the oldest 3.10 nab supports.
                IndexConfig("bad", "https://[::1/simple/"),
            ],
        ) as coord:
            assert coord.request_listing("foo").wait(timeout=5)
            assert coord.index.get_listing_error("foo") is None
            assert coord.index.get_listing_index("foo") == "local"

    def test_single_index_short_circuit(self, tmp_path: Path) -> None:
        """A single index without overrides uses the client directly."""
        coord = FetchCoordinator(
            _RaiseOnGetTransport(),
            cache_dir=tmp_path,
            indexes=[IndexConfig("custom", "https://custom.example/")],
        )

        assert isinstance(coord._build_client(), CachedAsyncSimpleClient)

    @staticmethod
    def _single_wheel_page(package: str, version: str) -> bytes:
        filename = f"{package}-{version}-py3-none-any.whl"
        return json.dumps(
            {
                "meta": {"api-version": "1.0"},
                "name": package,
                "files": [
                    {"filename": filename, "url": f"https://files.example/{filename}"}
                ],
            }
        ).encode()

    @staticmethod
    def _versions_from_index(coord: FetchCoordinator, package: str) -> list[str]:
        assert coord.request_listing(package).wait(timeout=5)
        assert coord.index.get_listing_error(package) is None
        files = coord.index.get_listing(package)
        assert files is not None
        return [file.version for file in files]

    @pytest.mark.parametrize("mixed_indexes", [False, True])
    @respx.mock
    def test_pins_reach_listing_requests_and_caches(
        self, tmp_path: Path, *, mixed_indexes: bool
    ) -> None:
        json_type = "application/vnd.pypi.simple.v1+json"
        html_type = "application/vnd.pypi.simple.v1+html"
        pages = [
            (
                IndexConfig(
                    "json",
                    "https://json.example/simple/",
                    serialization=SimpleSerialization.JSON,
                ),
                "foo",
                self._single_wheel_page("foo", "1.0"),
                json_type,
                json_type,
            ),
        ]
        if mixed_indexes:
            pages.append(
                (
                    IndexConfig(
                        "html",
                        "https://html.example/simple/",
                        serialization=SimpleSerialization.HTML,
                    ),
                    "bar",
                    b'<a href="https://files.example/bar-1.0-py3-none-any.whl">bar-1.0</a>',
                    html_type,
                    f"{html_type}, text/html;q=0.01",
                )
            )

        for index, package, body, content_type, accept in pages:
            respx.get(index.url + package + "/", headers={"Accept": accept}).respond(
                200,
                content=body,
                headers={"Content-Type": content_type, "Cache-Control": "max-age=3600"},
            )

        with _coord(
            cache_dir=tmp_path,
            indexes=[index for index, *_ in pages],
            index_routes={package: index.name for index, package, *_ in pages}
            if mixed_indexes
            else None,
        ) as coord:
            for _index, package, *_ in pages:
                assert self._versions_from_index(coord, package) == ["1.0"]

        for index, package, *_ in pages:
            pinned = OnDiskCache(tmp_path, index.url, serialization=index.serialization)
            entry = pinned.get_simple(package)
            assert entry is not None
            stored = json.loads(entry[0])
            assert [file["filename"] for file in stored["files"]] == [
                f"{package}-1.0-py3-none-any.whl"
            ]
            assert OnDiskCache(tmp_path, index.url).get_simple(package) is None

    def test_override_targets_unknown_index_raises(self, tmp_path: Path) -> None:
        """Override referencing an undeclared index is rejected."""
        coord = FetchCoordinator(
            _RaiseOnGetTransport(),
            cache_dir=tmp_path,
            indexes=[IndexConfig("pypi", _PYPI)],
            index_routes={"torch": "no-such-index"},
        )

        with pytest.raises(ValueError, match="unknown index names"):
            coord._build_client()

    @pytest.mark.parametrize(
        ("floors", "expected"),
        [({"custom": 3600}, "1.0"), ({"other": 3600}, "2.0"), ({}, "2.0")],
    )
    @respx.mock
    def test_cache_floor_single_index(
        self, tmp_path: Path, floors: dict[str, int], expected: str
    ) -> None:
        index = IndexConfig("custom", "https://custom.example/simple/")
        cache = OnDiskCache(tmp_path, index.url)
        cache.put_simple(
            "foo",
            self._single_wheel_page("foo", "1.0"),
            CachePolicy(fetched_at=int(time.time()), max_age=0, etag=None),
        )
        remote = respx.get(index.url + "foo/").respond(
            200, content=self._single_wheel_page("foo", "2.0")
        )

        with _coord(
            cache_dir=tmp_path, indexes=[index], index_cache_floors=floors
        ) as coord:
            assert self._versions_from_index(coord, "foo") == [expected]

        assert remote.call_count == (0 if expected == "1.0" else 1)

    @respx.mock
    def test_cache_floor_multi_index(self, tmp_path: Path) -> None:
        pypi = IndexConfig("pypi", "https://pypi.org/simple/")
        other = IndexConfig("other", "https://other.example/simple/")
        stale = CachePolicy(fetched_at=int(time.time()), max_age=0, etag=None)
        for index, package in ((pypi, "foo"), (other, "bar")):
            OnDiskCache(tmp_path, index.url).put_simple(
                package, self._single_wheel_page(package, "1.0"), stale
            )
        refreshed = respx.get(other.url + "bar/").respond(
            200, content=self._single_wheel_page("bar", "2.0")
        )

        with _coord(
            cache_dir=tmp_path,
            indexes=[pypi, other],
            index_routes={"bar": other.name},
            index_cache_floors={"pypi": 3600},
        ) as coord:
            assert self._versions_from_index(coord, "foo") == ["1.0"]
            assert self._versions_from_index(coord, "bar") == ["2.0"]

        assert refreshed.call_count == 1

    @pytest.mark.parametrize("floor", [None, 3600])
    def test_routed_local_index_keeps_serving_with_a_cache_floor(
        self, tmp_path: Path, floor: int | None
    ) -> None:
        wheelhouse = tmp_path / "wheelhouse"
        wheelhouse.mkdir()
        (wheelhouse / "foo-1.0-py3-none-any.whl").touch()

        with _coord(
            cache_dir=tmp_path,
            indexes=[
                IndexConfig("pypi", "https://pypi.org/simple/"),
                IndexConfig("local", wheelhouse.as_uri()),
            ],
            index_routes={"Foo": "local"},
            index_cache_floors={} if floor is None else {"local": floor},
            offline=True,
        ) as coord:
            assert self._versions_from_index(coord, "foo") == ["1.0"]
            assert coord.index.pinned_listing_index("foo") == "local"

    @pytest.mark.parametrize("multiple_indexes", [False, True])
    def test_parsed_cache_stats_report_index_work(
        self, tmp_path: Path, *, multiple_indexes: bool
    ) -> None:
        indexes = [IndexConfig("first", "https://first.example/simple/")]
        packages = ["foo"]
        if multiple_indexes:
            indexes.append(IndexConfig("second", "https://second.example/simple/"))
            packages.append("bar")

        for index, package in zip(indexes, packages, strict=True):
            _warm_parsed(
                OnDiskCache(tmp_path, index.url),
                package,
                [make_wheel("1.0", package=package, has_metadata=False)],
                blob=package == "bar",
            )

        with _coord(
            cache_dir=tmp_path,
            indexes=indexes,
            index_routes={"bar": "second"} if multiple_indexes else None,
            offline=True,
        ) as coord:
            for package in packages:
                assert self._versions_from_index(coord, package) == ["1.0"]

            stats = coord.parsed_cache_stats
            assert (stats.hit, stats.miss, stats.rebuild) == (
                int(multiple_indexes),
                1,
                0,
            )


_SIBLING_LINUX = "foo-1.0-cp311-cp311-manylinux_2_17_x86_64.whl"
_SIBLING_WIN = "foo-1.0-cp311-cp311-win_amd64.whl"
_SIBLING_LINUX_BODY = b"Metadata-Version: 2.1\nName: foo\nRequires-Dist: linux-dep\n"
_SIBLING_WIN_BODY = b"Metadata-Version: 2.1\nName: foo\nRequires-Dist: windows-dep\n"


def _sibling_wheel_listing() -> JsonObject:
    """A listing whose one version has more sidecar wheels than the prefetch takes.

    Ordered so the prefetch window would cut past the first wheel if it counted
    wheels rather than versions.
    """
    fillers = [f"foo-1.0-cp3{n}-cp3{n}-macosx_11_0_arm64.whl" for n in range(3, 3 + 9)]
    names = [_SIBLING_LINUX, "foo-1.0-py3-none-any.whl", _SIBLING_WIN, *fillers]
    return {
        "meta": {"api-version": "1.0"},
        "name": "foo",
        "files": [
            {
                "filename": name,
                "url": f"https://f.example/{name}",
                "core-metadata": True,
            }
            for name in names
        ],
    }


class TestSiblingWheelMetadata:
    """The metadata a version's slot holds belongs to the wheel that was asked for."""

    def _routes(self) -> tuple[respx.Route, respx.Route]:
        linux = respx.get(f"https://f.example/{_SIBLING_LINUX}.metadata").mock(
            return_value=httpx.Response(200, content=_SIBLING_LINUX_BODY)
        )
        win = respx.get(f"https://f.example/{_SIBLING_WIN}.metadata").mock(
            return_value=httpx.Response(200, content=_SIBLING_WIN_BODY)
        )
        respx.get("https://pypi.org/simple/foo/").mock(
            return_value=httpx.Response(200, json=_sibling_wheel_listing())
        )
        respx.get(url__regex=r".*\.whl\.metadata$").mock(
            return_value=httpx.Response(200, content=b"Metadata-Version: 2.1\n")
        )
        return linux, win

    def _assert_linux_prefetched(self, coord: FetchCoordinator) -> None:
        sidecar = f"https://f.example/{_SIBLING_LINUX}.metadata"
        assert (
            _prefetched_metadata(coord, "foo", "1.0", sidecar)
            == _SIBLING_LINUX_BODY.decode()
        )

    @respx.mock
    def test_listing_prefetch_takes_the_wheel_the_provider_will_pick(self) -> None:
        """The prefetch fetches one wheel per version: the first with a sidecar."""
        linux, win = self._routes()
        with _coord() as coord:
            assert coord.request_listing("foo").wait(timeout=5)
            self._assert_linux_prefetched(coord)
        assert linux.call_count == 1
        assert win.call_count == 0

    @respx.mock
    def test_sibling_wheel_is_not_served_from_a_prefetched_listing(
        self, tmp_path: Path
    ) -> None:
        """A run whose compatible wheel is not the prefetched one gets its own.

        The listing prefetch has already filled the version's slot, and a
        second run over the warm cache dir refills it with no network at all,
        so nothing but the artifact identity keeps the two wheels apart.
        """
        linux, win = self._routes()
        with _coord(cache_dir=tmp_path) as coord:
            assert coord.request_listing("foo").wait(timeout=5)
            self._assert_linux_prefetched(coord)

        win_hash = ("sha256", hashlib.sha256(_SIBLING_WIN_BODY).hexdigest())
        win_url = f"https://f.example/{_SIBLING_WIN}.metadata"
        with _coord(cache_dir=tmp_path) as coord:
            assert coord.request_listing("foo").wait(timeout=5)
            self._assert_linux_prefetched(coord)
            assert coord.request_metadata("foo", "1.0", win_url, win_hash).wait(
                timeout=5
            )
            assert coord.index.get_metadata_error("foo", "1.0", win_url) is None
            win_text = coord.index.get_metadata("foo", "1.0", win_url)
            assert win_text == _SIBLING_WIN_BODY.decode()

        assert linux.call_count == 1
        assert win.call_count == 1


_RANGE_META = b"Metadata-Version: 2.1\nName: widget\nVersion: 1.0\n\nBody.\n"
_RANGE_META_HEADERS = "Metadata-Version: 2.1\nName: widget\nVersion: 1.0\n\n"
_RANGE_URL = "https://files.example.org/packages/widget-1.0-py3-none-any.whl"


def _build_range_wheel(
    *,
    dist_info: str | None = "widget-1.0.dist-info",
    metadata: bytes | None = _RANGE_META,
) -> bytes:
    """Build a small wheel zip in memory for range-reader round trips."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("widget/__init__.py", b"value = 1\n")
        if dist_info is not None:
            if metadata is not None:
                zf.writestr(f"{dist_info}/METADATA", metadata)
            zf.writestr(f"{dist_info}/WHEEL", b"Wheel-Version: 1.0\n")
    return buf.getvalue()


def _parse_range(value: str) -> tuple[str, int, int]:
    body = value.removeprefix("bytes=")
    if body.startswith("-"):
        return ("suffix", int(body[1:]), 0)
    start, _, end = body.partition("-")
    return ("absolute", int(start), int(end))


_range_response = partial(FixtureResponse, url=_RANGE_URL)


class FakeRangeTransport:
    """Serve wheel bytes over ranges per a named server-quirk mode."""

    def __init__(self, mode: str, wheel_bytes: bytes) -> None:
        self.mode = mode
        self.wheel = wheel_bytes
        self.total = len(wheel_bytes)
        self.requests: list[str] = []

    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> FixtureResponse:
        await asyncio.sleep(0)
        range_header = (headers or {})["Range"]
        self.requests.append(range_header)

        response = self._respond(range_header)
        response.url = url
        return response

    async def aclose(self) -> None:
        return None

    def _partial(self, start: int, end: int, *, gzip: bool = False) -> FixtureResponse:
        end = min(end, self.total - 1)
        data = self.wheel[start : end + 1]
        headers = {"content-range": f"bytes {start}-{end}/{self.total}"}
        if gzip:
            headers["content-encoding"] = "gzip"
        return _range_response(206, headers, data)

    def _respond(self, rng: str) -> FixtureResponse:
        kind, a, b = _parse_range(rng)
        if self.mode == "well_behaved":
            if kind == "suffix":
                return self._partial(max(0, self.total - a), self.total - 1)
            return self._partial(a, b)
        if self.mode == "gzip_range":
            if kind == "suffix":
                return self._partial(max(0, self.total - a), self.total - 1, gzip=True)
            return self._partial(a, b, gzip=True)
        if self.mode == "ignore_range":
            return _range_response(200, {}, self.wheel)
        if self.mode == "error_500":
            return _range_response(500, {}, b"")

        msg = f"unknown mode {self.mode}"
        raise AssertionError(msg)


_RANGE_URL_A = "https://files.example.org/packages/widget-1.0-cp312-linux.whl"
_RANGE_URL_B = "https://files.example.org/packages/widget-1.0-cp312-macos.whl"


def _crashed_range_coord() -> FetchCoordinator:
    """Return a coordinator with a stopped loop and cleared crash flag."""
    coord = _coord(index_routes={"foo": "missing"})
    coord.start()
    assert coord._thread is not None
    coord._thread.join(timeout=5)
    coord._crashed = False
    return coord


class TestRangeMetadataCoordinator:
    @respx.mock
    def test_range_fallback_is_shared_between_index_routes(self) -> None:
        indexes = [
            IndexConfig("primary", "https://pypi.org/simple/"),
            IndexConfig("secondary", "https://other.example/simple/"),
        ]
        routes = {"widget": "primary", "gadget": "secondary"}
        widget_url = _RANGE_URL
        gadget_url = widget_url.replace("widget", "gadget")
        for name, index, url in zip(
            ("widget", "gadget"), indexes, (widget_url, gadget_url), strict=True
        ):
            respx.get(f"{index.url}{name}/").respond(
                json={
                    "meta": {"api-version": "1.0"},
                    "name": name,
                    "files": [{"filename": url.rsplit("/", 1)[1], "url": url}],
                },
                headers={"content-type": "application/vnd.pypi.simple.v1+json"},
            )

        widget_download = respx.get(widget_url).mock(
            side_effect=[
                httpx.Response(403),
                httpx.Response(403),
                httpx.Response(200, content=_build_range_wheel()),
            ]
        )
        gadget_download = respx.get(gadget_url).respond(
            content=_build_range_wheel(
                dist_info="gadget-1.0.dist-info",
                metadata=_RANGE_META.replace(b"widget", b"gadget"),
            )
        )

        with FetchCoordinator(
            transport=HttpxAsyncTransport(), indexes=indexes, index_routes=routes
        ) as coord:
            for name, url in (("widget", widget_url), ("gadget", gadget_url)):
                assert coord.request_listing(name).wait(timeout=5)
                assert coord.request_range_metadata(name, "1.0", url).wait(timeout=5)
                assert coord.index.has_metadata(name, "1.0", url)

        assert widget_download.call_count == 3
        assert gadget_download.call_count == 1
        assert "Range" not in gadget_download.calls.last.request.headers

    def test_single_flight_one_enqueue(self) -> None:
        """A second request for a read still in flight shares its event."""
        release = threading.Event()

        class _HeldRangeTransport(FakeRangeTransport):
            """Hold every range read until the test releases it."""

            @override
            async def get(
                self, url: str, *, headers: dict[str, str] | None = None
            ) -> FixtureResponse:
                assert await asyncio.to_thread(release.wait, 5)
                return await super().get(url, headers=headers)

        transport = _HeldRangeTransport("well_behaved", _build_range_wheel())
        with (
            FetchCoordinator(transport=transport) as coord,
            _submissions(coord) as calls,
        ):
            e1 = coord.request_range_metadata("widget", "1.0", _RANGE_URL)
            e2 = coord.request_range_metadata("widget", "1.0", _RANGE_URL)
            assert e1 is e2

            release.set()
            assert e1.wait(timeout=5)
            assert calls == [
                fetch_requests.RangeMetadata("widget", "1.0", _RANGE_URL),
            ]
            assert (
                coord.index.get_metadata("widget", "1.0", _RANGE_URL)
                == _RANGE_META_HEADERS
            )

    def test_distinct_wheel_urls_enqueue_separately(self) -> None:
        transport = FakeRangeTransport("well_behaved", _build_range_wheel())
        other_url = _RANGE_URL.replace("py3-none-any", "cp312-cp312-macosx")
        with (
            FetchCoordinator(transport=transport) as coord,
            _submissions(coord) as calls,
        ):
            e1 = coord.request_range_metadata("widget", "1.0", _RANGE_URL)
            e2 = coord.request_range_metadata("widget", "1.0", other_url)
            assert e1 is not e2
            assert e1.wait(timeout=5)
            assert e2.wait(timeout=5)
            assert calls == [
                fetch_requests.RangeMetadata("widget", "1.0", _RANGE_URL),
                fetch_requests.RangeMetadata("widget", "1.0", other_url),
            ]

    @pytest.mark.parametrize(
        ("mode", "capacity", "prefetched"),
        [
            ("well_behaved", 4, True),
            ("well_behaved", 1, False),
            ("ignore_range", 4, False),
        ],
    )
    def test_required_wheel_prefetch_follows_real_range_support(
        self, mode: str, capacity: int, prefetched: bool
    ) -> None:
        transport = FakeRangeTransport(mode, _build_range_wheel())
        first = _RANGE_URL + "?first"
        second = _RANGE_URL + "?second"
        queued = _RANGE_URL + "?queued"
        stale = _RANGE_URL + "?stale"
        other = queued.replace("https://", "http://")

        with FetchCoordinator(transport=transport, max_concurrency=capacity) as coord:
            coord.prefetch_required_wheel("widget", "1", stale, ())
            coord.set_metadata_prefetch_filters({})
            coord.prefetch_required_wheel("widget", "1", queued, ())
            coord.prefetch_required_wheel("widget", "1", other, ())
            assert not transport.requests

            assert coord.request_range_metadata("widget", "1", first).wait(timeout=5)
            assert coord.request_range_metadata("widget", "1", second).wait(timeout=5)

        assert coord.index.has_metadata("widget", "1", queued) is prefetched
        assert not coord.index.has_metadata("widget", "1", stale)
        assert not coord.index.has_metadata("widget", "1", other)

    @pytest.mark.parametrize("new_mode", ["ignore_range", "error_500"])
    def test_changed_range_response_stops_prefetch(self, new_mode: str) -> None:
        transport = FakeRangeTransport("well_behaved", _build_range_wheel())
        first = _RANGE_URL + "?first"
        queued = _RANGE_URL + "?queued"
        with FetchCoordinator(transport=transport) as coord:
            assert coord.request_range_metadata("widget", "1", first).wait(timeout=5)
            transport.mode = new_mode
            changed = coord.request_range_metadata("widget", "1", _RANGE_URL)
            assert changed.wait(timeout=5)

            coord.prefetch_required_wheel("widget", "1", queued, ())
            assert coord.request_range_metadata("widget", "1", first).wait(timeout=5)

        assert not coord.index.has_metadata("widget", "1", queued)

    def test_cached_range_does_not_establish_network_support(
        self, tmp_path: Path
    ) -> None:
        transport = FakeRangeTransport("well_behaved", _build_range_wheel())
        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        cached = _RANGE_URL + "?cached"
        queued = _RANGE_URL + "?queued"
        cache.put_metadata("widget", cached, _RANGE_META_HEADERS)

        with FetchCoordinator(transport=transport, cache_dir=tmp_path) as coord:
            coord.prefetch_required_wheel("widget", "1", queued, ())
            assert coord.request_range_metadata("widget", "1", cached).wait(timeout=5)
            assert coord.request_range_metadata("widget", "1", cached).wait(timeout=5)

        assert not transport.requests
        assert not coord.index.has_metadata("widget", "1", queued)

    def test_handler_stores_text(self) -> None:
        transport = FakeRangeTransport("well_behaved", _build_range_wheel())
        with FetchCoordinator(transport=transport) as coord:
            event = coord.request_range_metadata("widget", "1.0", _RANGE_URL)
            assert event.wait(timeout=5)
            assert (
                coord.index.get_metadata("widget", "1.0", _RANGE_URL)
                == _RANGE_META_HEADERS
            )
            assert not coord.index.metadata_from_sdist("widget", "1.0")
            assert coord.index.get_range_outcome("widget", "1.0", _RANGE_URL) in (
                RangeOutcome.PARTIAL,
                RangeOutcome.FULL_BODY,
            )

    def test_handler_stores_absent_on_missing(self) -> None:
        transport = FakeRangeTransport(
            "well_behaved", _build_range_wheel(dist_info=None)
        )
        with FetchCoordinator(transport=transport) as coord:
            event = coord.request_range_metadata("widget", "1.0", _RANGE_URL)
            assert event.wait(timeout=5)
            assert coord.index.get_metadata("widget", "1.0", _RANGE_URL) is None
            assert coord.index.get_metadata_error("widget", "1.0", _RANGE_URL) is None
            assert (
                coord.index.get_range_outcome("widget", "1.0", _RANGE_URL)
                is RangeOutcome.MISSING
            )

    def test_handler_stores_absent_on_unsupported(self) -> None:
        transport = FakeRangeTransport("gzip_range", _build_range_wheel())
        with FetchCoordinator(transport=transport) as coord:
            event = coord.request_range_metadata("widget", "1.0", _RANGE_URL)
            assert event.wait(timeout=5)
            assert coord.index.get_metadata("widget", "1.0", _RANGE_URL) is None
            assert (
                coord.index.get_range_outcome("widget", "1.0", _RANGE_URL)
                is RangeOutcome.UNSUPPORTED
            )

    def test_handler_stores_error_on_bad_utf8(self) -> None:
        transport = FakeRangeTransport(
            "well_behaved", _build_range_wheel(metadata=b"\xff\xfe not utf-8")
        )
        with FetchCoordinator(transport=transport) as coord:
            event = coord.request_range_metadata("widget", "1.0", _RANGE_URL)
            assert event.wait(timeout=5)
            assert coord.index.get_metadata("widget", "1.0", _RANGE_URL) is None
            error = coord.index.get_metadata_error("widget", "1.0", _RANGE_URL)
            assert isinstance(error, MalformedSimpleResponseError)

    def test_handler_stores_error_on_transport_failure(self) -> None:
        transport = FakeRangeTransport("error_500", _build_range_wheel())
        with FetchCoordinator(transport=transport) as coord:
            event = coord.request_range_metadata("widget", "1.0", _RANGE_URL)
            assert event.wait(timeout=5)
            assert coord.index.get_metadata("widget", "1.0", _RANGE_URL) is None
            error = coord.index.get_metadata_error("widget", "1.0", _RANGE_URL)
            assert isinstance(error, HttpError)

    def test_offline_cold_stores_absent(self) -> None:
        transport = FakeRangeTransport("well_behaved", _build_range_wheel())
        with FetchCoordinator(transport=transport, offline=True) as coord:
            event = coord.request_range_metadata("widget", "1.0", _RANGE_URL)
            assert event.wait(timeout=5)
            assert coord.index.get_metadata("widget", "1.0", _RANGE_URL) is None
            assert coord.index.get_metadata_error("widget", "1.0", _RANGE_URL) is None
            assert transport.requests == []
        assert not coord._crashed

    def test_refused_request_releases_waiter(self) -> None:
        coord = _crashed_range_coord()
        event = coord.request_range_metadata("widget", "1.0", _RANGE_URL)
        assert event.is_set()
        assert coord.index.get_metadata("widget", "1.0", _RANGE_URL) is None
        assert coord.index.get_metadata_error("widget", "1.0", _RANGE_URL) is None


class _RaiseOnGetTransport:
    """Fail if a local cache probe tries to fetch a page."""

    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> HttpResponse:
        msg = f"unexpected network fetch: {url}"
        raise HttpError(msg)

    async def aclose(self) -> None:
        return None


def _listing_page(files: Sequence[WheelFile | SdistFile]) -> bytes:
    """Bind the parsed fixtures to the actual files in the cached response."""
    entries = [
        {
            "filename": file.filename,
            "url": file.url,
            "requires-python": file.requires_python,
            "upload-time": file.upload_time,
            "yanked": file.yanked,
            "core-metadata": isinstance(file, WheelFile) and file.has_metadata,
        }
        for file in files
    ]
    return json.dumps({"files": entries}).encode()


def _warm_parsed(
    cache: OnDiskCache,
    package: str,
    files: Sequence[WheelFile | SdistFile],
    *,
    fresh: bool = True,
    blob: bool = True,
    digest_override: str | None = None,
) -> None:
    """Cache one listing, optionally leaving the parsed entry missing or stale."""
    now = int(time.time())
    if fresh:
        policy = CachePolicy(fetched_at=now, max_age=3600, etag="x")
    else:
        policy = CachePolicy(fetched_at=now - 10_000, max_age=1, etag="x")

    digest = cache.put_simple(package, _listing_page(files), policy)
    assert digest is not None
    if blob:
        bound = digest if digest_override is None else digest_override
        cache.put_simple_parsed(package, encode_parsed(list(files), bound))


def _file_filter_provider(
    coord: FetchCoordinator, python: str = "3.12", platform: str = "linux_x86_64"
) -> Provider:
    return Provider(
        coord,
        target=ResolveTarget.for_declared(
            python_version=python, spec=PlatformSpec(platform)
        ),
        listing_filter_cache=ListingFilterCache(target_count=2),
        defer_yanked=True,
        assume_consistent_metadata=True,
        dist_policy=DistPolicy.WHEEL_ONLY,
    )


def _cached_filter_choices(
    cache_dir: Path,
    indexes: list[IndexConfig],
    *,
    index_routes: Mapping[str, str] | None = None,
) -> tuple[str | None, list[Version], bool]:
    with _coord(
        indexes=indexes,
        index_routes=index_routes,
        cache_dir=cache_dir,
        offline=True,
        cache_file_filters=True,
    ) as coord:
        versions = _file_filter_provider(coord).fetch_versions("pkg")
        source = coord.index.listing_source("pkg")
        assert isinstance(source, ListingSnapshot)
        return (
            coord.index.get_listing_index("pkg"),
            [version for version, _ in versions],
            source.changed,
        )


def test_cached_filters_follow_index_priority_and_package_pins(tmp_path: Path) -> None:
    first = IndexConfig("first", _PYPI)
    second = IndexConfig("second", "https://other.example/simple/")
    indexes = [first, second]
    _warm_parsed(OnDiskCache(tmp_path, second.url), "pkg", [make_wheel("2")])

    assert _cached_filter_choices(tmp_path, indexes) == ("second", [Version("2")], True)
    assert _cached_filter_choices(tmp_path, indexes) == (
        "second",
        [Version("2")],
        False,
    )

    # The first index now has the package, even though Linux cannot use its wheel.
    _warm_parsed(
        OnDiskCache(tmp_path, first.url),
        "pkg",
        [make_wheel("1", tag="cp312-cp312-win_amd64")],
    )
    assert _cached_filter_choices(tmp_path, indexes) == ("first", [], True)
    assert _cached_filter_choices(tmp_path, indexes) == ("first", [], False)

    assert _cached_filter_choices(
        tmp_path, indexes, index_routes={"pkg": second.name}
    ) == ("second", [Version("2")], False)


def test_prepared_routed_page_keeps_reports_from_skipped_indexes(
    tmp_path: Path,
) -> None:
    first = IndexConfig("first", _PYPI)
    second = IndexConfig("second", "https://other.example/simple/")
    raw = json.dumps(
        {"files": [{"filename": "pkg-3.zip", "url": "https://[bad"}]}
    ).encode()
    OnDiskCache(tmp_path, first.url).put_simple("pkg", raw, CachePolicy(0, 0, None))
    _warm_parsed(OnDiskCache(tmp_path, second.url), "pkg", [make_wheel("2")])

    with _coord(
        indexes=[first, second],
        cache_dir=tmp_path,
        offline=True,
        cache_file_filters=True,
    ) as coord:
        assert [v for v, _ in _file_filter_provider(coord).fetch_versions("pkg")] == [
            Version("2")
        ]
        assert isinstance(coord.index.listing_source("pkg"), ListingSnapshot)
        assert coord.index.listing_diagnostics("pkg").unreachable_only


@pytest.mark.parametrize("speculative", [False, True])
def test_saved_filter_preserves_target_rejections_and_the_raw_page(
    tmp_path: Path, *, speculative: bool
) -> None:
    cache = OnDiskCache(tmp_path, _PYPI)
    files = [
        make_wheel("1.0"),
        make_wheel("1", tag="py2.py3-none-any"),
        make_wheel("2", tag="cp312-cp312-win_amd64"),
        make_wheel("2", tag="cp310-cp310-win32"),
        make_wheel("3", requires_python=">=3.15"),
        mark_yanked(make_wheel("4"), reason="withdrawn"),
    ]
    _warm_parsed(cache, "pkg", files)
    for first in (True, False):
        with FetchCoordinator(
            _RaiseOnGetTransport(),
            cache_dir=tmp_path,
            offline=True,
            cache_file_filters=True,
        ) as coord:
            coord._warm_sync_min_blob_bytes = 0
            assert coord.request_listing("pkg", speculative=speculative).wait(5)
            provider = _file_filter_provider(coord)
            source = coord.index.listing_source("pkg")
            assert isinstance(source, ListingSnapshot)

            choices = provider.fetch_versions("pkg")
            assert [str(version) for version, _ in choices] == ["4", "1", "1"]
            assert provider.yanked_versions == {("pkg", Version("4"))}
            assert source.changed is first
            assert provider.consistent_metadata_contexts is not None
            assert provider.consistent_metadata_contexts[
                "pkg"
            ] is coord.index.consistent_metadata_context("pkg", source)
            assert provider.stats.distributions_seen == len(files)
            assert provider.stats.excluded_by_wheel_tags == 2
            assert provider.stats.excluded_by_python == 1
            assert provider.tag_excluded_wheels_by_version == {("pkg", Version("2")): 2}

            assert (
                provider.choose_version("pkg", SpecifierSet("==2").to_range()) is None
            )
            reason = provider.get_no_versions_reason("pkg")
            assert reason is not None
            assert "2 wheels rejected" in "\n".join(reason.lines(verbose=True))
            assert coord.index.get_listing("pkg") == files

    with FetchCoordinator(
        _RaiseOnGetTransport(),
        cache_dir=tmp_path,
        offline=True,
        cache_file_filters=True,
    ) as coord:
        provider = _file_filter_provider(coord, platform="windows_amd64")
        assert Version("2") in {v for v, _ in provider.fetch_versions("pkg")}
        source = coord.index.listing_source("pkg")
        assert isinstance(source, ListingSnapshot)
        assert source.changed

    with _coord(cache_dir=tmp_path, offline=True, cache_file_filters=True) as coord:
        provider = _file_filter_provider(coord)
        assert [str(v) for v, _ in provider.fetch_versions("pkg")] == ["4", "1", "1"]
        source = coord.index.listing_source("pkg")
        assert isinstance(source, ListingSnapshot)
        assert not source.changed
        assert provider.tag_excluded_wheels_by_version == {("pkg", Version("2")): 2}


@pytest.mark.parametrize("status", [200, 304])
@respx.mock
def test_revalidated_page_reuses_saved_target_filter(
    tmp_path: Path, status: int
) -> None:
    cache = OnDiskCache(tmp_path, _PYPI)
    url = _PYPI + "pkg/"
    files = [
        make_wheel("1", has_metadata=False),
        make_wheel("2", tag="cp312-cp312-win_amd64", has_metadata=False),
    ]
    body = json.dumps(
        {"files": [{"filename": file.filename, "url": file.url} for file in files]}
    ).encode()
    digest = cache.put_simple("pkg", body, CachePolicy(0, 0, "v1", url))
    assert digest is not None
    cache.put_simple_parsed("pkg", encode_parsed(list(files), digest, page_url=url))

    with _coord(cache_dir=tmp_path, offline=True, cache_file_filters=True) as coord:
        assert [v for v, _ in _file_filter_provider(coord).fetch_versions("pkg")] == [
            Version("1")
        ]

    response = httpx.Response(
        status, content=body if status == 200 else b"", headers={"etag": "v2"}
    )
    route = respx.get(url).mock(return_value=response)
    fetched: list[int] = []
    with _coord(
        cache_dir=tmp_path, cache_file_filters=True, on_fetch=lambda: fetched.append(1)
    ) as coord:
        provider = _file_filter_provider(coord)
        assert [v for v, _ in provider.fetch_versions("pkg")] == [Version("1")]
        source = coord.index.listing_source("pkg")
        assert isinstance(source, ListingSnapshot)
        assert not source.changed
        assert source.complete() == files

    assert route.calls.last.request.headers["If-None-Match"] == "v1"
    assert fetched == [1]


def test_restricted_filter_cannot_hide_an_alternative_from_an_ordinary_solve(
    tmp_path: Path,
) -> None:
    cache = OnDiskCache(tmp_path, _PYPI)
    _warm_parsed(cache, "pkg", [make_wheel("1"), make_wheel("2")])
    for preferred in (True, True, False):
        with FetchCoordinator(
            _RaiseOnGetTransport(),
            cache_dir=tmp_path,
            offline=True,
            cache_file_filters=True,
        ) as coord:
            provider = _file_filter_provider(coord)
            if preferred:
                provider.prepare_preferred_releases({"pkg": Version("1")})

            versions = [v for v, _ in provider.fetch_versions("pkg")]
            assert versions == (
                [Version("1")] if preferred else [Version("2"), Version("1")]
            )


def test_single_target_rechecks_the_upload_cutoff_on_a_saved_page(
    tmp_path: Path,
) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text('[project]\nname = "project"\ndependencies = ["pkg"]\n')
    cache_dir = tmp_path / "cache"
    cache = OnDiskCache(cache_dir, _PYPI)
    files = [
        make_wheel("1", upload_time="2025-01-01T00:00:00Z"),
        make_wheel("2", upload_time="2025-02-01T00:00:00Z"),
    ]
    _warm_parsed(cache, "pkg", files)
    for wheel in files:
        assert wheel.metadata_url is not None
        cache.put_metadata(
            "pkg", wheel.metadata_url, make_metadata("pkg", wheel.version)
        )

    # The February release arrived exactly at the first cutoff.
    for month, expected in [(2, "1"), (3, "2"), (2, "1")]:
        result = resolve_for_targets(
            project,
            _RaiseOnGetTransport(),
            targets=[ResolveTarget.for_host()],
            inputs=ResolveInputs(
                uploaded_prior_to=datetime(2025, month, 1, tzinfo=timezone.utc)
            ),
            offline=True,
            cache_dir=cache_dir,
        )

        result.raise_for_failure()
        assert result.target_results[0].pins == {"pkg": Version(expected)}
        assert cache.get_file_filters("pkg") is not None


class TestWarmSyncListingPath:
    """Synchronous cache hits for ``request_listing``."""

    def test_eligibility_gate_single_index_ondisk(self, tmp_path: Path) -> None:
        coord = FetchCoordinator(_RaiseOnGetTransport(), cache_dir=tmp_path)

        assert coord._sync_listing_enabled

    def test_eligibility_off_for_null_cache(self) -> None:
        coord = FetchCoordinator(_RaiseOnGetTransport())

        assert not coord._sync_listing_enabled

    def test_eligibility_off_for_multi_index(self, tmp_path: Path) -> None:
        coord = FetchCoordinator(
            _RaiseOnGetTransport(),
            cache_dir=tmp_path,
            indexes=[
                IndexConfig("pypi", _PYPI),
                IndexConfig("alt", "https://alt.example/"),
            ],
        )

        assert not coord._sync_listing_enabled

    @pytest.mark.parametrize("bare", [False, True])
    def test_eligibility_off_for_file_index(
        self, tmp_path: Path, *, bare: bool
    ) -> None:
        """Both RFC 8089 forms identify a local index."""
        wheelhouse = tmp_path / "wheelhouse"
        wheelhouse.mkdir()
        url = f"file:{wheelhouse}" if bare else wheelhouse.as_uri()
        coord = FetchCoordinator(
            _RaiseOnGetTransport(),
            cache_dir=tmp_path / "cache",
            indexes=[IndexConfig("local", url)],
        )

        assert not coord._sync_listing_enabled

    @pytest.mark.parametrize("pinned", [False, True])
    def test_probe_only_reads_the_requested_serialization(
        self, tmp_path: Path, *, pinned: bool
    ) -> None:
        cfg = IndexConfig("pypi", _PYPI, serialization=SimpleSerialization.HTML)
        form = cfg.serialization if pinned else SimpleSerialization.NEGOTIATE
        cache = OnDiskCache(tmp_path, _PYPI, serialization=form)
        file = make_sdist()
        _warm_parsed(cache, "pkg", [file])

        coord = FetchCoordinator(
            _RaiseOnGetTransport(), cache_dir=tmp_path, indexes=[cfg]
        )

        expected = ListingResult([file]) if pinned else None
        assert coord._sync_listing_enabled
        assert coord._try_listing_sync("pkg") == expected

    def test_eligibility_off_for_routed(self, tmp_path: Path) -> None:
        coord = FetchCoordinator(
            _RaiseOnGetTransport(), cache_dir=tmp_path, index_routes={"pkg": "pypi"}
        )

        assert not coord._sync_listing_enabled

    @respx.mock
    def test_warm_hit_serves_without_listing_fetch(self, tmp_path: Path) -> None:
        """A fresh hit skips the listing queue and still starts prefetch."""
        cache = OnDiskCache(tmp_path, _PYPI)
        files = [make_sdist(), make_sdist("2.0")]
        _warm_parsed(cache, "pkg", files)

        with (
            _coord(cache_dir=tmp_path) as coord,
            _submissions(coord) as calls,
            patch.object(coord, "_prefetch_metadata_after_listing") as prefetch,
        ):
            event = coord.request_listing("pkg")

            assert event.is_set()
            assert coord.index.get_listing("pkg") == files
            assert coord.index.get_listing_index("pkg") == "pypi"
            assert _submitted_listings(calls) == []
            assert coord.warm_sync_stats.listing_hits == 1
            assert coord.warm_sync_stats.listing_declines == 0

            # The worker completes prefetch after publishing the listing.
            coord.shutdown()
            prefetch.assert_called_once_with("pkg", files, None)

    @respx.mock
    def test_warm_hit_fires_progress_hook(self, tmp_path: Path) -> None:
        """A sync hit ticks ``on_fetch`` once, matching the async path's count."""
        cache = OnDiskCache(tmp_path, _PYPI)
        _warm_parsed(cache, "pkg", [make_sdist()])

        ticks: list[int] = []
        with _coord(cache_dir=tmp_path, on_fetch=lambda: ticks.append(1)) as coord:
            assert coord.request_listing("pkg").is_set()

        assert ticks == [1]
        assert coord.warm_sync_stats.listing_hits == 1

    @respx.mock
    def test_warm_hit_no_network(self, tmp_path: Path) -> None:
        """A warm hit touches no transport at all."""
        cache = OnDiskCache(tmp_path, _PYPI)
        files = [make_sdist()]
        _warm_parsed(cache, "pkg", files)

        coord = FetchCoordinator(
            transport=_RaiseOnGetTransport(),
            cache_dir=tmp_path,
        )
        coord._warm_sync_min_blob_bytes = 0
        with coord:
            event = coord.request_listing("pkg")
            assert event.is_set()
            assert coord.index.get_listing("pkg") == files
            assert not coord._crashed

    @respx.mock
    def test_preexisting_pending_joins_without_probe(self, tmp_path: Path) -> None:
        """A pending key joins the event without probing, storing, or submitting."""
        cache = OnDiskCache(tmp_path, _PYPI)
        _warm_parsed(cache, "pkg", [make_sdist()])

        with (
            _coord(cache_dir=tmp_path) as coord,
            _submissions(coord) as calls,
            patch.object(coord, "_try_listing_sync") as probe,
        ):
            claimed, _ = coord.index.get_or_create_pending(("listing", "pkg"))

            event = coord.request_listing("pkg")

            assert event is claimed
            probe.assert_not_called()
            assert _submitted_listings(calls) == []
            assert coord.index.get_listing("pkg") is None
            assert coord.warm_sync_stats.listing_hits == 0
            assert coord.warm_sync_stats.listing_declines == 0

    @respx.mock
    def test_decline_stale_online(self, tmp_path: Path) -> None:
        """A stale entry online declines to async and revalidates."""
        respx.get(f"{_PYPI}pkg/").mock(
            return_value=httpx.Response(200, json=LISTING_JSON, headers={"etag": "v2"})
        )
        cache = OnDiskCache(tmp_path, _PYPI)
        _warm_parsed(cache, "pkg", [make_sdist()], fresh=False)

        with _coord(cache_dir=tmp_path) as coord, _submissions(coord) as calls:
            assert coord.request_listing("pkg").wait(timeout=5)

            assert coord.index.get_listing("pkg") is not None
            assert len(_submitted_listings(calls)) == 1
            assert coord.warm_sync_stats.declined_stale_online == 1
            assert coord.warm_sync_stats.listing_declines == 1
            assert coord.warm_sync_stats.listing_hits == 0

    @respx.mock
    @pytest.mark.parametrize("prepare", [False, True])
    def test_decline_no_policy_cold(self, tmp_path: Path, *, prepare: bool) -> None:
        """A cold cache has no policy: decline to async fetch."""
        respx.get(f"{_PYPI}pkg/").mock(
            return_value=httpx.Response(200, json=LISTING_JSON)
        )
        with (
            _coord(cache_dir=tmp_path, cache_file_filters=prepare) as coord,
            _submissions(coord) as calls,
        ):
            assert coord.request_listing("pkg").wait(timeout=5)

            assert coord.index.get_listing("pkg") is not None
            assert len(_submitted_listings(calls)) == 1
            assert coord.warm_sync_stats.declined_no_policy == 1
            assert coord.warm_sync_stats.listing_declines == 1

    @pytest.mark.parametrize("blob", [False, True], ids=["missing", "wrong-digest"])
    @respx.mock
    def test_rebuild_unusable_parsed_listing_from_the_cached_page(
        self, tmp_path: Path, *, blob: bool
    ) -> None:
        cache = OnDiskCache(tmp_path, _PYPI)
        files = [make_sdist()]
        _warm_parsed(cache, "pkg", files, blob=blob, digest_override="0" * 64)

        with _coord(cache_dir=tmp_path) as coord, _submissions(coord) as calls:
            assert coord.request_listing("pkg").wait(timeout=5)

            assert coord.index.get_listing("pkg") == files
            assert _submitted_listings(calls) == [fetch_requests.Listing("pkg")]
            assert coord.warm_sync_stats.declined_no_blob == 1
            assert coord.warm_sync_stats.listing_declines == 1
            assert not coord._crashed

    def test_gate_default_threshold(self, tmp_path: Path) -> None:
        coord = FetchCoordinator(_RaiseOnGetTransport(), cache_dir=tmp_path)

        assert coord._warm_sync_min_blob_bytes == _WARM_SYNC_MIN_BLOB_BYTES

    def test_gate_admits_when_sync_disabled(self) -> None:
        """The overlap check defers to the separate eligibility condition."""
        coord = FetchCoordinator(_RaiseOnGetTransport())

        assert not coord._sync_listing_enabled
        assert coord._overlap_gate_admits("pkg")

    @respx.mock
    def test_gate_declines_small_blob_to_async(self, tmp_path: Path) -> None:
        """A parsed blob below the threshold declines to the async path."""
        cache = OnDiskCache(tmp_path, _PYPI)
        _warm_parsed(cache, "pkg", [make_sdist()])

        size = cache.get_simple_parsed_size("pkg")
        assert size is not None

        with _coord(cache_dir=tmp_path) as coord, _submissions(coord) as calls:
            coord._warm_sync_min_blob_bytes = size + 1
            assert coord.request_listing("pkg").wait(timeout=5)

            assert coord.index.get_listing("pkg") is not None
            assert len(_submitted_listings(calls)) == 1
            assert coord.warm_sync_stats.listing_hits == 0
            assert coord.warm_sync_stats.declined_small_blob == 1
            assert coord.warm_sync_stats.listing_declines == 1

    @respx.mock
    def test_gate_admits_blob_at_threshold(self, tmp_path: Path) -> None:
        """A parsed blob at or above the threshold serves inline."""
        cache = OnDiskCache(tmp_path, _PYPI)
        files = [make_sdist()]
        _warm_parsed(cache, "pkg", files)
        size = cache.get_simple_parsed_size("pkg")
        assert size is not None

        with _coord(cache_dir=tmp_path) as coord, _submissions(coord) as calls:
            coord._warm_sync_min_blob_bytes = size
            event = coord.request_listing("pkg")

            assert event.is_set()
            assert coord.index.get_listing("pkg") == files
            assert _submitted_listings(calls) == []
            assert coord.warm_sync_stats.listing_hits == 1
            assert coord.warm_sync_stats.declined_small_blob == 0

    @respx.mock
    def test_gate_admits_when_blob_size_unknown(self, tmp_path: Path) -> None:
        """A missing blob passes the size check before _try declines."""
        cache = OnDiskCache(tmp_path, _PYPI)
        _warm_parsed(cache, "pkg", [make_sdist()], blob=False)
        assert cache.get_simple_parsed_size("pkg") is None

        with _coord(cache_dir=tmp_path) as coord:
            coord._warm_sync_min_blob_bytes = _WARM_SYNC_MIN_BLOB_BYTES
            assert coord.request_listing("pkg").wait(timeout=5)

            assert coord.warm_sync_stats.declined_small_blob == 0
            assert coord.warm_sync_stats.declined_no_blob == 1
            assert coord.warm_sync_stats.listing_declines == 1

    @respx.mock
    def test_decline_multi_index(self, tmp_path: Path) -> None:
        """A multi-index config is ineligible; it declines to async."""
        respx.get(f"{_PYPI}pkg/").mock(
            return_value=httpx.Response(200, json=LISTING_JSON)
        )
        cache = OnDiskCache(tmp_path, _PYPI)
        _warm_parsed(cache, "pkg", [make_sdist()])

        with (
            _coord(
                cache_dir=tmp_path,
                indexes=[
                    IndexConfig("pypi", _PYPI),
                    IndexConfig("alt", "https://alt.example/"),
                ],
            ) as coord,
            _submissions(coord) as calls,
        ):
            assert coord.request_listing("pkg").wait(timeout=5)

            assert len(_submitted_listings(calls)) == 1
            assert coord.warm_sync_stats.declined_ineligible == 1
            assert coord.warm_sync_stats.listing_declines == 1

    @respx.mock
    def test_decline_file_index(self, tmp_path: Path) -> None:
        """A file:// index is ineligible; it declines to the local async path."""
        wheelhouse = tmp_path / "wheelhouse"
        wheelhouse.mkdir()
        with (
            _coord(
                cache_dir=tmp_path / "cache",
                indexes=[IndexConfig("local", wheelhouse.as_uri())],
            ) as coord,
            _submissions(coord) as calls,
        ):
            assert coord.request_listing("pkg").wait(timeout=5)

            assert len(_submitted_listings(calls)) == 1
            assert coord.warm_sync_stats.declined_ineligible == 1

    @respx.mock
    def test_decline_null_cache(self) -> None:
        """No cache dir means a NullCache: ineligible, declines to async."""
        respx.get(f"{_PYPI}pkg/").mock(
            return_value=httpx.Response(200, json=LISTING_JSON)
        )
        with _coord() as coord, _submissions(coord) as calls:
            assert coord.request_listing("pkg").wait(timeout=5)

            assert coord.index.get_listing("pkg") is not None
            assert len(_submitted_listings(calls)) == 1
            assert coord.warm_sync_stats.declined_ineligible == 1

    @respx.mock
    def test_decline_offline_cold_stores_empty(self, tmp_path: Path) -> None:
        """Offline with a cold cache declines (no policy) and records empty."""
        with (
            _coord(cache_dir=tmp_path, offline=True) as coord,
            _submissions(coord) as calls,
        ):
            assert coord.request_listing("missing").wait(timeout=5)

            assert coord.index.get_listing("missing") == []
            assert len(_submitted_listings(calls)) == 1
            assert coord.warm_sync_stats.declined_no_policy == 1
            assert not coord._crashed

    def test_start_resets_stats(self, tmp_path: Path) -> None:
        """``start`` zeroes the warm-sync counters for a reused coordinator."""
        coord = _coord(cache_dir=tmp_path)
        with coord:
            coord._warm_sync_stats.listing_hits = 7
            coord._warm_sync_stats.declined_no_blob = 3

        with coord:
            assert coord.warm_sync_stats == WarmSyncStats()

    @respx.mock
    def test_speculative_skips_probe_and_routes_async(self, tmp_path: Path) -> None:
        """A speculative call skips the sync probe and dispatches async.

        The fetcher can read and parse a speculative listing while the resolver
        works. Only blocking callers serve the warm cache inline.
        """
        cache = OnDiskCache(tmp_path, _PYPI)
        _warm_parsed(cache, "pkg", [make_sdist()])

        with (
            _coord(cache_dir=tmp_path) as coord,
            _submissions(coord) as calls,
            patch.object(coord, "_try_listing_sync") as probe,
        ):
            assert coord.request_listing("pkg", speculative=True).wait(timeout=5)

            probe.assert_not_called()
            assert len(_submitted_listings(calls)) == 1
            assert coord.warm_sync_stats.listing_hits == 0
            assert coord.warm_sync_stats.listing_declines == 0

    @respx.mock
    def test_default_call_serves_synchronously(self, tmp_path: Path) -> None:
        """The default (critical-path) call still serves the warm cache inline."""
        cache = OnDiskCache(tmp_path, _PYPI)
        files = [make_sdist()]
        _warm_parsed(cache, "pkg", files)

        with _coord(cache_dir=tmp_path) as coord, _submissions(coord) as calls:
            event = coord.request_listing("pkg")

            assert event.is_set()
            assert coord.index.get_listing("pkg") == files
            assert _submitted_listings(calls) == []
            assert coord.warm_sync_stats.listing_hits == 1

    def test_warm_hit_stores_the_all_yanked_report(self, tmp_path: Path) -> None:
        cache = OnDiskCache(tmp_path, _PYPI)
        file = mark_yanked(make_sdist(), reason="withdrawn")
        _warm_parsed(cache, "pkg", [file])

        with _coord(cache_dir=tmp_path) as coord:
            assert coord.request_listing("pkg").is_set()
            assert coord.warm_sync_stats.listing_hits == 1
            assert coord.index.listing_diagnostics("pkg").all_yanked

    @pytest.mark.timeout(30)
    def test_skew_reader_never_serves_torn_pair(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Each hit must match the exact response policy the reader observed."""
        cache = OnDiskCache(tmp_path, _PYPI)
        policy = CachePolicy(fetched_at=int(time.time()), max_age=3600, etag="x")
        pages: dict[bytes, bytes] = {}
        expected: dict[str, ListingResult] = {}
        for version in ("1.0", "2.0"):
            file = make_sdist(version)
            body = _listing_page([file])
            digest = cache.put_simple("pkg", body, policy)
            assert digest is not None
            pages[body] = encode_parsed([file], digest)
            expected[digest] = ListingResult([file])

        stop = threading.Event()

        def writer() -> int:
            writes = 0
            while not stop.is_set():
                for body, parsed in pages.items():
                    if cache.put_simple("pkg", body, policy) is None:
                        continue

                    try:
                        cache.put_simple_parsed("pkg", parsed)
                    except PermissionError:
                        # Windows can refuse replacement while a reader holds the file.
                        if sys.platform != "win32":
                            raise
                    else:
                        writes += 1
            return writes

        # Rereading the policy after a hit could see an unrelated update.
        read_policy = cache.get_response_policy
        policies: list[CachePolicy | None] = []

        def observe(package: str) -> tuple[CachePolicy | None, CachePolicy | None]:
            pair = read_policy(package)
            policies.append(pair[0])
            return pair

        with (
            _coord(cache_backend=cache) as coord,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            # The policy still names the second page. Try both blobs before racing.
            first, second = pages
            cache.put_simple_parsed("pkg", pages[first])
            assert coord._try_listing_sync("pkg") is None
            cache.put_simple_parsed("pkg", pages[second])
            assert coord._try_listing_sync("pkg") == ListingResult([make_sdist("2.0")])

            monkeypatch.setattr(cache, "get_response_policy", observe)
            writing = pool.submit(writer)
            try:
                for _ in range(3000):
                    listing = coord._try_listing_sync("pkg")
                    observed = policies.pop()
                    if listing is not None:
                        assert observed is not None
                        assert observed.body_digest is not None
                        assert listing == expected[observed.body_digest]
            finally:
                stop.set()
                writes = writing.result(timeout=5)

            assert writes > 0


class TestWarmSyncTailOffload:
    """Listing callbacks and metadata prefetch run on the fetcher loop."""

    @respx.mock
    def test_sync_hit_runs_tail_off_the_caller_thread(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The newest-version selection walk executes on the fetcher thread only."""
        cache = OnDiskCache(tmp_path, _PYPI)
        files = [make_wheel(), make_wheel("2.0")]
        _warm_parsed(cache, "pkg", files)

        with _coord(cache_dir=tmp_path) as coord, _submissions(coord) as calls:
            assert coord._thread is not None
            fetcher_ident = coord._thread.ident
            caller_ident = threading.get_ident()

            tail_idents: list[int] = []
            done = threading.Event()
            original = coord._prefetch_metadata_after_listing

            def _record(
                package: str,
                records: Sequence[WheelFile | SdistFile],
                metadata_filter: Callable[[str], bool] | None = None,
            ) -> None:
                tail_idents.append(threading.get_ident())
                original(package, records, metadata_filter)
                done.set()

            monkeypatch.setattr(coord, "_prefetch_metadata_after_listing", _record)

            meta_idents: list[int] = []

            def _spy_meta(
                package: str,
                version: str,
                url: str,
                metadata_hash: tuple[str, str] | None,
            ) -> threading.Event:
                meta_idents.append(threading.get_ident())
                ev = threading.Event()
                ev.set()
                return ev

            monkeypatch.setattr(coord, "request_metadata", _spy_meta)

            event = coord.request_listing("pkg")

            assert event.is_set()
            assert coord.index.get_listing("pkg") == files
            assert _submitted_listings(calls) == []
            assert done.wait(timeout=5)

            assert tail_idents == [fetcher_ident]
            assert fetcher_ident != caller_ident
            assert meta_idents
            assert all(ident == fetcher_ident for ident in meta_idents)
            assert caller_ident not in meta_idents

    @respx.mock
    def test_offloaded_tail_prefetches_metadata(self, tmp_path: Path) -> None:
        """The offloaded tail enqueues and fetches the newest version's metadata."""
        metadata = make_metadata("pkg", "2.0")
        sidecar = "https://example.com/pkg-2.0-py3-none-any.whl.metadata"
        respx.get(sidecar).respond(text=metadata)
        cache = OnDiskCache(tmp_path, _PYPI)
        _warm_parsed(cache, "pkg", [make_wheel(), make_wheel("2.0")])

        with _coord(cache_dir=tmp_path) as coord, _submissions(coord) as calls:
            assert coord.request_listing("pkg").is_set()
            assert _prefetched_metadata(coord, "pkg", "2.0", sidecar) == metadata

            assert calls == [fetch_requests.SidecarMetadata("pkg", "2.0", sidecar)]

    def test_dead_loop_runs_tail_inline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without a live loop the caller runs the tail inline."""
        cache = OnDiskCache(tmp_path, _PYPI)
        files = [make_sdist()]
        _warm_parsed(cache, "pkg", files)

        # An unstarted coordinator has no loop, so _post_to_loop declines.
        coord = FetchCoordinator(_RaiseOnGetTransport(), cache_dir=tmp_path)
        coord._warm_sync_min_blob_bytes = 0
        caller_ident = threading.get_ident()
        idents: list[int] = []

        def record(
            package: str,
            files: Sequence[WheelFile | SdistFile],
            metadata_filter: Callable[[str], bool] | None,
        ) -> None:
            idents.append(threading.get_ident())

        monkeypatch.setattr(coord, "_prefetch_metadata_after_listing", record)
        event = coord.request_listing("pkg")

        assert event.is_set()
        assert coord.index.get_listing("pkg") == files
        assert idents == [caller_ident]
        assert coord.warm_sync_stats.listing_hits == 1
        assert not coord._crashed

    def test_post_to_loop_false_on_closed_loop(self, tmp_path: Path) -> None:
        """A closed loop makes call_soon_threadsafe raise; the post declines."""
        coord = _coord(cache_dir=tmp_path)
        loop = asyncio.new_event_loop()
        loop.close()
        coord._loop = loop
        try:
            assert coord._post_to_loop(lambda: None) is False
        finally:
            coord._loop = None
            coord.shutdown()

    @respx.mock
    def test_offloaded_tail_exception_logged_and_listing_survives(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A raising tail logs WARNING and leaves the served listing intact."""
        cache = OnDiskCache(tmp_path, _PYPI)
        files = [make_sdist()]
        _warm_parsed(cache, "pkg", files)

        ran = threading.Event()

        def _boom(
            package: str,
            records: Sequence[WheelFile | SdistFile],
            metadata_filter: Callable[[str], bool] | None = None,
        ) -> None:
            ran.set()
            raise RuntimeError("boom")

        with _coord(cache_dir=tmp_path) as coord:
            monkeypatch.setattr(coord, "_prefetch_metadata_after_listing", _boom)
            with caplog.at_level(logging.WARNING):
                event = coord.request_listing("pkg")
                assert ran.wait(timeout=5)
                coord.shutdown()

            assert event.is_set()
            assert coord.index.get_listing("pkg") == files

        assert any(
            "listing prefetch tail failed" in record.getMessage()
            for record in caplog.records
        )


class TestSdistArchiveHolding:
    """Which resolves hold an sdist archive after reading its PKG-INFO."""

    @pytest.mark.parametrize(
        ("config", "holds"),
        [
            (None, False),
            (ResolveInputs(), False),
            (ResolveInputs(build_policy=BuildPolicy.BUILD_REMOTE), True),
            (
                ResolveInputs(
                    package_overrides=(
                        pkg_override("foo", build_policy=BuildPolicy.BUILD_REMOTE),
                    )
                ),
                True,
            ),
            (
                ResolveInputs(
                    index_overrides={
                        "pypi": IndexOverride(build_policy=BuildPolicy.BUILD_REMOTE)
                    }
                ),
                True,
            ),
            (
                ResolveInputs(
                    package_overrides=(
                        pkg_override("foo", build_policy=BuildPolicy.NEVER),
                    )
                ),
                False,
            ),
        ],
    )
    def test_build_remote_anywhere_in_the_config_holds(
        self, config: ResolveInputs | None, holds: bool
    ) -> None:
        assert builds_remote_sdists(config) is holds

    def _publish_with_held_archive(
        self, pyproject: str | None, config: ResolveInputs | None
    ) -> tuple[FetchCoordinator, SdistArchiveHold]:
        """Publish the metadata while the archive is held for a possible build."""
        coord = FetchCoordinator(_RaiseOnGetTransport(), build_config=config)
        hold = SdistArchiveHold()
        hold.put("pkg", _SDIST_KEY, b"archive bytes")
        coord._sdist_archive_hold = hold if coord._holds_sdist_archives else None

        coord._publish_sdist_files("pkg", _SDIST_KEY, _PKG_INFO, pyproject)
        return coord, hold

    def test_a_static_pyproject_releases_the_archive(self) -> None:
        """A pyproject that declares the deps means the version never builds."""
        config = ResolveInputs(build_policy=BuildPolicy.BUILD_REMOTE)
        coord, hold = self._publish_with_held_archive(
            '[project]\nname = "pkg"\ndependencies = []\n', config
        )

        assert hold.take("pkg", _SDIST_KEY) is None
        assert coord.index.get_sdist_pyproject("pkg", _SDIST_KEY) is not None

    @pytest.mark.parametrize("field", ["dependencies", "requires-python"])
    def test_a_dynamic_pyproject_keeps_the_archive(self, field: str) -> None:
        """Keep the source bytes when the backend supplies resolution metadata."""
        config = ResolveInputs(build_policy=BuildPolicy.BUILD_REMOTE)
        _, hold = self._publish_with_held_archive(
            f'[project]\nname = "pkg"\ndynamic = ["{field}"]\n', config
        )

        assert hold.take("pkg", _SDIST_KEY) == b"archive bytes"

    def test_an_sdist_without_a_pyproject_keeps_the_archive(self) -> None:
        config = ResolveInputs(build_policy=BuildPolicy.BUILD_REMOTE)
        _, hold = self._publish_with_held_archive(None, config)

        assert hold.take("pkg", _SDIST_KEY) == b"archive bytes"

    def test_an_unparseable_pyproject_keeps_the_archive_and_the_pkg_info(self) -> None:
        """A pyproject that will not parse reads as one the sdist never shipped.

        The source here starts with a UTF-8 BOM, which tomli rejects.
        """
        config = ResolveInputs(build_policy=BuildPolicy.BUILD_REMOTE)
        coord, hold = self._publish_with_held_archive(
            '\ufeff[project]\nname = "pkg"\ndependencies = []\n', config
        )

        assert hold.take("pkg", _SDIST_KEY) == b"archive bytes"
        assert coord.index.get_sdist_pyproject("pkg", _SDIST_KEY) is None
        assert coord.index.get_metadata("pkg", _SDIST_KEY) == _PKG_INFO

    def test_a_resolve_that_holds_nothing_still_stores_the_pyproject(self) -> None:
        """The release is skipped when there is no hold to release from."""
        coord, hold = self._publish_with_held_archive(
            '[project]\nname = "pkg"\ndependencies = []\n', None
        )

        assert coord._sdist_archive_hold is None
        assert hold.take("pkg", _SDIST_KEY) == b"archive bytes"
        assert coord.index.get_sdist_pyproject("pkg", _SDIST_KEY) is not None

    @pytest.mark.parametrize(
        ("config", "downloads"),
        [
            (ResolveInputs(build_policy=BuildPolicy.BUILD_REMOTE), 1),
            (
                ResolveInputs(
                    index_overrides={
                        "pypi": IndexOverride(build_policy=BuildPolicy.BUILD_REMOTE)
                    }
                ),
                1,
            ),
            (None, 2),
        ],
    )
    @respx.mock
    def test_only_a_remote_build_reuses_the_download(
        self, config: ResolveInputs | None, downloads: int
    ) -> None:
        archive = _sdist_bytes()
        route = respx.get(_SDIST_URL).respond(content=archive)

        with _coord(build_config=config) as coord:
            assert coord.request_sdist("pkg", "1.0", _SDIST_URL).wait(timeout=5)
            assert coord.request_sdist_archive("pkg", "1.0", _SDIST_URL).wait(timeout=5)

            assert coord.index.get_sdist_archive("pkg", _SDIST_KEY) == archive
            assert route.call_count == downloads

    @pytest.mark.parametrize(
        ("selector", "keep"),
        [
            ("pkg==1", True),
            ("pkg==2", False),
            ("other==1", False),
        ],
    )
    @respx.mock
    def test_package_build_rules_limit_held_archives(
        self, selector: str, keep: bool
    ) -> None:
        config = ResolveInputs(
            package_overrides=(
                pkg_override(selector, build_policy=BuildPolicy.BUILD_REMOTE),
            )
        )
        archive = _sdist_bytes()
        respx.get(_SDIST_URL).respond(content=archive)

        with _coord(build_config=config) as coord:
            assert coord.request_sdist("pkg", "1.0", _SDIST_URL).wait(timeout=5)

            assert coord.index.get_metadata("pkg", _SDIST_KEY) == _PKG_INFO
            hold = coord._sdist_archive_hold
            assert hold is not None
            assert hold.take("pkg", _SDIST_KEY) == (archive if keep else None)

    def test_the_fetcher_loop_drops_what_it_still_holds(self) -> None:
        """Nothing takes from the hold once the loop is gone."""
        config = ResolveInputs(build_policy=BuildPolicy.BUILD_REMOTE)
        coord = _coord(build_config=config)
        coord.start()

        hold = coord._sdist_archive_hold
        assert hold is not None
        hold.put("pkg", "1.0", b"archive bytes")

        coord.shutdown()

        assert hold.take("pkg", "1.0") is None

    def test_the_hold_is_as_wide_as_the_fetcher(self) -> None:
        """A run's hold is sized by ``max_concurrency``, not by its own default."""
        config = ResolveInputs(build_policy=BuildPolicy.BUILD_REMOTE)

        with _coord(build_config=config, max_concurrency=3) as coord:
            hold = coord._sdist_archive_hold
            assert hold is not None

            for minor in range(4):
                hold.put("pkg", f"1.{minor}", b"archive bytes")

            assert hold.take("pkg", "1.0") is None

            for minor in (1, 2, 3):
                assert hold.take("pkg", f"1.{minor}") == b"archive bytes"


class TestSyncMetadata:
    """An owned disk cache may fulfill the pending before the async queue."""

    @pytest.mark.parametrize("batch", [False, True])
    @pytest.mark.parametrize("offline", [False, True])
    def test_warm_hit_sets_its_url_pending(
        self, tmp_path: Path, batch: bool, offline: bool
    ) -> None:
        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        url = "https://f.com/pkg-1.0.whl.metadata"
        cache.put_metadata("pkg", url, "cached text")
        coord = _coord(cache_backend=cache, offline=offline)
        if batch:
            event = coord.request_metadata_batch([("pkg", "1.0", url, None)])[0][2]
        else:
            event = coord.request_metadata("pkg", "1.0", url)

        assert event.is_set()
        assert coord.index.get_metadata("pkg", "1.0", url) == "cached text"
        assert coord.index.get_metadata("pkg", "1.0", url + "other") is None

    @pytest.mark.parametrize("batch", [False, True])
    def test_existing_pending_joins_without_reading(
        self, tmp_path: Path, batch: bool
    ) -> None:
        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        url = "https://f.com/pkg-1.0.whl.metadata"
        cache.put_metadata("pkg", url, "cached text")
        coord = _coord(cache_backend=cache)
        pending, existed = coord.index.get_or_create_pending(
            ("metadata", "pkg", "1.0", url)
        )

        assert not existed

        if batch:
            event = coord.request_metadata_batch([("pkg", "1.0", url, None)])[0][2]
        else:
            event = coord.request_metadata("pkg", "1.0", url)

        assert event is pending
        assert not pending.is_set()
        assert coord.index.get_metadata("pkg", "1.0", url) is None

    def test_conflicting_backend_does_not_serve_inline(self, tmp_path: Path) -> None:
        cache = OnDiskCache(tmp_path / "different", "https://pypi.org/simple/")
        url = "https://f.com/pkg-1.0.whl.metadata"
        cache.put_metadata("pkg", url, "wrong cache")
        coord = _coord(cache_backend=cache, cache_dir=tmp_path / "actual")
        event = coord.request_metadata("pkg", "1.0", url)

        assert event.is_set()
        assert coord.index.get_metadata("pkg", "1.0", url) is None

    @pytest.mark.parametrize("batch", [False, True])
    @respx.mock
    def test_custom_cache_reads_stay_on_fetcher(
        self, tmp_path: Path, batch: bool
    ) -> None:
        reads: list[str] = []

        class ThreadCache(OnDiskCache):
            @override
            def get_metadata(self, package: str, metadata_url: str) -> str | None:
                reads.append(threading.current_thread().name)
                return super().get_metadata(package, metadata_url)

        cache = ThreadCache(tmp_path, "https://pypi.org/simple/")
        url = "https://f.com/pkg.whl.metadata"
        cache.put_metadata("pkg", url, "cached text")
        with _coord(cache_backend=cache) as coord:
            if batch:
                event = coord.request_metadata_batch([("pkg", "1.0", url, None)])[0][2]
            else:
                event = coord.request_metadata("pkg", "1.0", url)
            assert event.wait(5)
            assert coord.index.get_metadata("pkg", "1.0", url) == "cached text"

        assert reads == ["nab-fetcher"]

    @respx.mock
    def test_mixed_batch_submits_only_misses(self, tmp_path: Path) -> None:
        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        warm_url = "https://f.com/warm.whl.metadata"
        cold_url = "https://f.com/cold.whl.metadata"
        cache.put_metadata("pkg", warm_url, "warm text")
        route = respx.get(cold_url).respond(200, text="cold text")
        with _coord(cache_backend=cache) as coord, _submissions(coord) as calls:
            results = coord.request_metadata_batch(
                [
                    ("pkg", "1.0", warm_url, None),
                    ("pkg", "1.0", cold_url, None),
                    ("pkg", "1.0", cold_url, None),
                ]
            )
            assert results[0][2].is_set()
            assert results[1][2] is results[2][2]
            assert results[1][2].wait(5)
            assert coord.index.get_metadata("pkg", "1.0", warm_url) == "warm text"
            assert coord.index.get_metadata("pkg", "1.0", cold_url) == "cold text"
            assert calls == [[fetch_requests.SidecarMetadata("pkg", "1.0", cold_url)]]
            assert route.call_count == 1

    @pytest.mark.parametrize("batch", [False, True])
    @respx.mock
    def test_corrupt_entry_falls_through_to_fetch(
        self, tmp_path: Path, batch: bool
    ) -> None:
        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        url = "https://f.com/pkg.whl.metadata"
        cache.put_metadata("pkg", url, "old text")
        (record,) = (path for path in tmp_path.rglob("*") if path.is_file())
        record.write_bytes(b"\xff")
        route = respx.get(url).respond(200, text="fresh text")
        with _coord(cache_backend=cache) as coord:
            if batch:
                event = coord.request_metadata_batch([("pkg", "1.0", url, None)])[0][2]
            else:
                event = coord.request_metadata("pkg", "1.0", url)
            assert event.wait(5)
            assert coord.index.get_metadata("pkg", "1.0", url) == "fresh text"

        assert route.call_count == 1
        assert cache.get_metadata("pkg", url) == "fresh text"

    @pytest.mark.parametrize("batch", [False, True])
    @respx.mock
    def test_offline_miss_records_absence(self, tmp_path: Path, batch: bool) -> None:
        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        url = "https://f.com/pkg.whl.metadata"
        with _coord(cache_backend=cache, offline=True) as coord:
            if batch:
                event = coord.request_metadata_batch([("pkg", "1.0", url, None)])[0][2]
            else:
                event = coord.request_metadata("pkg", "1.0", url)
            assert event.wait(5)
            assert coord.index.get_metadata("pkg", "1.0", url) is None
            assert coord.index.is_offline_metadata_miss("pkg", "1.0", url)
            assert coord.index.get_metadata_error("pkg", "1.0", url) is None

    @pytest.mark.parametrize("batch", [False, True])
    def test_routed_request_does_not_probe_default_index(
        self, tmp_path: Path, batch: bool
    ) -> None:
        first = IndexConfig("first", "https://first.example/simple/")
        second = IndexConfig("second", "https://second.example/simple/")
        cache = OnDiskCache(tmp_path, first.url)
        url = "https://f.com/pkg.whl.metadata"
        cache.put_metadata("pkg", url, "wrong index")
        coord = _coord(
            cache_dir=tmp_path,
            indexes=[first, second],
            index_routes={"pkg": "second"},
        )
        if batch:
            event = coord.request_metadata_batch([("pkg", "1.0", url, None)])[0][2]
        else:
            event = coord.request_metadata("pkg", "1.0", url)

        assert event.is_set()
        assert coord.index.get_metadata("pkg", "1.0", url) is None


@pytest.fixture
def cache_first_network(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Attach real HTTPX2 clients to a recorded Simple API response boundary."""
    client_type = httpx2.AsyncClient
    requests: list[str] = []

    def response(request: httpx2.Request) -> httpx2.Response:
        requests.append(str(request.url))
        if request.url.path.endswith("/missing/"):
            status, body, content_type = 404, b"", "text/plain"
        elif request.url.path.endswith(".metadata"):
            status = 200
            body = b"Metadata-Version: 2.2\nName: pkg\nVersion: 1.0\n\n"
            content_type = "text/plain"
        else:
            status = 200
            body = json.dumps(LISTING_JSON).encode()
            content_type = "application/vnd.pypi.simple.v1+json"
        return httpx2.Response(
            status,
            stream=httpx2.ByteStream(body),
            headers={"Cache-Control": "max-age=3600", "Content-Type": content_type},
        )

    monkeypatch.setattr(
        httpx2,
        "AsyncClient",
        partial(client_type, transport=httpx2.MockTransport(response)),
    )
    return requests


@pytest.fixture
def fetcher_starts(monkeypatch: pytest.MonkeyPatch) -> list[threading.Thread]:
    """Count real fetcher-thread starts while preserving thread execution."""
    original = threading.Thread.start
    started: list[threading.Thread] = []

    def start(thread: threading.Thread) -> None:
        if thread.name == "nab-fetcher":
            started.append(thread)
        original(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    return started


class TestCacheFirst:
    @pytest.mark.parametrize(("fresh", "offline"), [(True, False), (False, True)])
    def test_cached_404_needs_no_worker(
        self,
        tmp_path: Path,
        cache_first_network: list[str],
        fetcher_starts: list[threading.Thread],
        *,
        fresh: bool,
        offline: bool,
    ) -> None:
        cache = OnDiskCache(tmp_path, _PYPI)
        cache.put_negative(
            "gone", CachePolicy(int(time.time()), 600 if fresh else 0, None)
        )

        with FetchCoordinator(
            Httpx2AsyncTransport(),
            cache_dir=tmp_path,
            cache_file_filters=True,
            offline=offline,
            start_on_demand=True,
        ) as coord:
            assert coord.request_listing("gone").wait(5)
            assert coord.index.get_listing("gone") == []
            assert not coord.index.is_offline_listing_miss("gone")
            assert coord.index.get_listing_index("gone") == "pypi"

        assert not fetcher_starts
        assert not cache_first_network

    def test_explicit_backend_404_cannot_hide_the_worker_listing(
        self, tmp_path: Path, cache_first_network: list[str]
    ) -> None:
        backend = OnDiskCache(tmp_path / "explicit", _PYPI)
        backend.put_negative("pkg", CachePolicy(int(time.time()), 600, None))
        directory = tmp_path / "worker"
        files = [make_sdist()]
        _warm_parsed(OnDiskCache(directory, _PYPI), "pkg", files)

        with FetchCoordinator(
            Httpx2AsyncTransport(), cache_dir=directory, cache_backend=backend
        ) as coord:
            assert coord.request_listing("pkg").wait(5)
            assert coord.index.get_listing("pkg") == files

        assert not cache_first_network

    def test_cached_sdist_pair_needs_no_worker(
        self,
        tmp_path: Path,
        cache_first_network: list[str],
        fetcher_starts: list[threading.Thread],
    ) -> None:
        cache = OnDiskCache(tmp_path, _PYPI)
        pyproject = '[project]\nname = "pkg"\ndependencies = ["idna"]\n'
        cache.put_sdist_files("pkg", _SDIST_KEY, _PKG_INFO, pyproject)

        with FetchCoordinator(
            Httpx2AsyncTransport(), cache_backend=cache, start_on_demand=True
        ) as coord:
            event = coord.request_sdist("pkg", "1.0", _SDIST_URL)

            assert event.is_set()
            assert coord.index.get_metadata("pkg", _SDIST_KEY) == _PKG_INFO
            assert coord.index.get_sdist_pyproject("pkg", _SDIST_KEY) == {
                "project": {"name": "pkg", "dependencies": ["idna"]}
            }
            assert coord.request_sdist("pkg", "1.0", _SDIST_URL).is_set()

        assert not fetcher_starts
        assert not cache_first_network

    def test_missing_sdist_metadata_starts_a_worker(
        self,
        tmp_path: Path,
        cache_first_network: list[str],
        fetcher_starts: list[threading.Thread],
    ) -> None:
        cache = OnDiskCache(tmp_path, _PYPI)

        with FetchCoordinator(
            Httpx2AsyncTransport(),
            cache_backend=cache,
            offline=True,
            start_on_demand=True,
        ) as coord:
            event = coord.request_sdist("pkg", "1.0", _SDIST_URL)

            assert event.wait(timeout=5)
            assert len(fetcher_starts) == 1
        assert not cache_first_network

    @pytest.mark.parametrize(("fresh", "offline"), [(True, False), (False, True)])
    def test_cached_speculation_needs_no_worker(
        self,
        tmp_path: Path,
        cache_first_network: list[str],
        fetcher_starts: list[threading.Thread],
        *,
        fresh: bool,
        offline: bool,
    ) -> None:
        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        files = [make_sdist()]
        _warm_parsed(cache, "pkg", files, fresh=fresh)
        transport = Httpx2AsyncTransport()
        coord = FetchCoordinator(
            transport, cache_backend=cache, offline=offline, start_on_demand=True
        )
        with coord:
            assert coord.request_listing("pkg", speculative=True).is_set()
            assert coord.index.get_listing("pkg") == files
            assert coord.warm_sync_stats.listing_hits == 1

        assert not fetcher_starts
        assert not cache_first_network

        with pytest.raises(HttpError):
            asyncio.run(transport.get("https://example.com/closed"))

        assert not cache_first_network

    def test_cached_metadata_and_tail_remain_inline(
        self,
        tmp_path: Path,
        cache_first_network: list[str],
        fetcher_starts: list[threading.Thread],
    ) -> None:
        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        wheel = make_wheel()
        _warm_parsed(cache, "pkg", [wheel])
        url = wheel.metadata_url
        assert url is not None
        cache.put_metadata("pkg", url, "cached metadata")
        fetched: list[None] = []
        coord = FetchCoordinator(
            Httpx2AsyncTransport(),
            cache_backend=cache,
            on_fetch=lambda: fetched.append(None),
            start_on_demand=True,
        )
        with coord:
            assert coord.request_listing("pkg", speculative=True).is_set()
            assert coord.request_metadata("pkg", "1.0", url).is_set()
            assert coord.index.get_metadata("pkg", "1.0", url) == "cached metadata"

        assert len(fetched) == 1
        assert not fetcher_starts
        assert not cache_first_network

    @pytest.mark.parametrize("condition", ["missing", "digest", "garbage", "stale"])
    def test_unusable_cache_starts_the_original_worker(
        self,
        tmp_path: Path,
        cache_first_network: list[str],
        fetcher_starts: list[threading.Thread],
        condition: str,
    ) -> None:
        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        _warm_parsed(
            cache,
            "pkg",
            [make_sdist()],
            fresh=condition != "stale",
            blob=condition != "missing",
            digest_override="0" * 64 if condition == "digest" else None,
        )
        if condition == "garbage":
            cache.put_simple_parsed("pkg", b"broken parsed snapshot")

        coord = FetchCoordinator(
            Httpx2AsyncTransport(), cache_backend=cache, start_on_demand=True
        )
        with coord:
            assert coord.request_listing("pkg", speculative=True).wait(5)
            assert coord.index.get_listing("pkg") is not None

        assert len(fetcher_starts) == 1
        assert bool(cache_first_network) == (condition == "stale")

    def test_later_miss_preserves_earlier_warm_counters(
        self,
        tmp_path: Path,
        cache_first_network: list[str],
        fetcher_starts: list[threading.Thread],
    ) -> None:
        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        _warm_parsed(cache, "pkg", [make_sdist()])
        coord = FetchCoordinator(
            Httpx2AsyncTransport(), cache_backend=cache, start_on_demand=True
        )
        with coord:
            assert coord.request_listing("pkg").is_set()
            assert not fetcher_starts
            missing = coord.request_listing("missing")

        assert missing.is_set()
        assert coord.warm_sync_stats.listing_hits == 1
        assert len(fetcher_starts) == 1
        assert cache_first_network == ["https://pypi.org/simple/missing/"]

    def test_explicit_start_keeps_its_readiness_contract(
        self, tmp_path: Path, fetcher_starts: list[threading.Thread]
    ) -> None:
        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        coord = FetchCoordinator(
            Httpx2AsyncTransport(), cache_backend=cache, start_on_demand=True
        )
        with coord:
            coord.start()
            coord.start()
            assert coord._loop is not None
            assert coord._queue_ready.is_set()

        assert len(fetcher_starts) == 1

    def test_normal_context_still_starts_eagerly(
        self, tmp_path: Path, fetcher_starts: list[threading.Thread]
    ) -> None:
        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        coord = FetchCoordinator(Httpx2AsyncTransport(), cache_backend=cache)
        with coord:
            assert len(fetcher_starts) == 1
            assert coord._loop is not None

        assert coord._thread is None

    @pytest.mark.parametrize(
        "make_transport",
        [HttpxAsyncTransport, Urllib3AsyncTransport, _RaiseOnGetTransport],
    )
    def test_other_transports_retain_the_original_lifecycle(
        self,
        tmp_path: Path,
        fetcher_starts: list[threading.Thread],
        make_transport: Callable[[], AsyncHttpTransport],
    ) -> None:
        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        coord = FetchCoordinator(
            make_transport(), cache_backend=cache, start_on_demand=True
        )
        with coord:
            assert len(fetcher_starts) == 1
            assert coord._loop is not None

    def test_preexisting_client_closes_on_a_worker(
        self,
        tmp_path: Path,
        cache_first_network: list[str],
        fetcher_starts: list[threading.Thread],
    ) -> None:
        transport = Httpx2AsyncTransport()
        asyncio.run(transport.get("https://example.com/simple/pkg/"))

        assert len(cache_first_network) == 1

        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        coord = FetchCoordinator(transport, cache_backend=cache, start_on_demand=True)
        with coord:
            assert not fetcher_starts

        assert len(fetcher_starts) == 1

        with pytest.raises(HttpError):
            asyncio.run(transport.get("https://example.com/closed"))

    def test_start_failure_releases_the_pending(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail(_thread: threading.Thread) -> NoReturn:
            msg = "thread creation failed"
            raise RuntimeError(msg)

        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        coord = FetchCoordinator(
            Httpx2AsyncTransport(), cache_backend=cache, start_on_demand=True
        )
        monkeypatch.setattr(threading.Thread, "start", fail)
        with coord, pytest.raises(RuntimeError):
            coord.request_listing("missing")
        event, existed = coord.index.get_or_create_pending(("listing", "missing"))

        assert existed
        assert event.is_set()
        assert coord.index.get_listing_error("missing") is not None
        assert coord._thread is None
        assert not coord._started

    def test_existing_pending_is_joined_without_cache_publication(
        self,
        tmp_path: Path,
        fetcher_starts: list[threading.Thread],
    ) -> None:
        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        files = [make_sdist()]
        _warm_parsed(cache, "pkg", files)
        coord = FetchCoordinator(
            Httpx2AsyncTransport(), cache_backend=cache, start_on_demand=True
        )
        pending, _ = coord.index.get_or_create_pending(("listing", "pkg"))
        with coord:
            assert coord.request_listing("pkg", speculative=True) is pending
            assert not pending.is_set()
            assert coord.warm_sync_stats.listing_hits == 0
            coord.index.store_listing("pkg", files)
            assert pending.is_set()

        assert not fetcher_starts

    def test_concurrent_misses_share_one_ready_worker(
        self, tmp_path: Path, fetcher_starts: list[threading.Thread]
    ) -> None:
        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        coord = FetchCoordinator(
            Httpx2AsyncTransport(),
            cache_backend=cache,
            offline=True,
            start_on_demand=True,
        )
        barrier = threading.Barrier(4)

        def request(package: str) -> threading.Event:
            barrier.wait(timeout=5)
            return coord.request_listing(package)

        packages = [f"missing{i}" for i in range(4)]
        with coord, ThreadPoolExecutor(max_workers=4) as executor:
            events = list(executor.map(request, packages))
            assert all(event.wait(5) for event in events)
            for package in packages:
                assert coord.index.get_listing(package) == []
                assert coord.index.is_offline_listing_miss(package)

        assert len(fetcher_starts) == 1

    def test_an_existing_worker_uses_the_ordinary_context(
        self, tmp_path: Path, fetcher_starts: list[threading.Thread]
    ) -> None:
        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        coord = FetchCoordinator(
            Httpx2AsyncTransport(), cache_backend=cache, start_on_demand=True
        )
        coord.start()
        with coord:
            assert coord._queue_ready.is_set()
            assert len(fetcher_starts) == 1

        assert coord._thread is None

    def test_nested_scope_retains_eager_context_closure(
        self, tmp_path: Path, fetcher_starts: list[threading.Thread]
    ) -> None:
        cache = OnDiskCache(tmp_path, "https://pypi.org/simple/")
        coord = FetchCoordinator(
            Httpx2AsyncTransport(), cache_backend=cache, start_on_demand=True
        )
        with coord:
            with coord:
                assert len(fetcher_starts) == 1
            assert coord._thread is None
            assert coord.request_listing("missing").is_set()
            assert isinstance(coord.index.get_listing_error("missing"), RuntimeError)

        assert len(fetcher_starts) == 1

    def test_a_null_cache_keeps_eager_startup(
        self, fetcher_starts: list[threading.Thread]
    ) -> None:
        coord = FetchCoordinator(
            Httpx2AsyncTransport(), cache_backend=NullCache(), start_on_demand=True
        )
        with coord:
            assert len(fetcher_starts) == 1

        assert coord._thread is None

    def test_worker_exit_signals_its_own_startup_event(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        coord = FetchCoordinator(Httpx2AsyncTransport(), start_on_demand=True)
        ready = coord._queue_ready
        later = threading.Event()

        def failed_run(coroutine: CoroutineType[object, None, None]) -> NoReturn:
            coroutine.close()
            coord._queue_ready = later
            msg = "event loop creation failed"
            raise RuntimeError(msg)

        monkeypatch.setattr(asyncio, "run", failed_run)
        coord._run_loop()

        assert ready.is_set()
        assert not later.is_set()
        assert coord._crashed

    def test_completed_join_does_not_clear_a_newer_worker(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        coord = FetchCoordinator(Httpx2AsyncTransport(), start_on_demand=True)
        previous = threading.Thread()
        current = threading.Thread()
        coord._thread = previous
        coord._started = True

        def joined(_thread: threading.Thread, timeout: float | None = None) -> None:
            assert timeout is not None
            coord._thread = current

        monkeypatch.setattr(threading.Thread, "join", joined)
        coord.shutdown()

        assert coord._thread is current
        assert coord._started
