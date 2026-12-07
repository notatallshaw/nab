"""Tests for nab_index.simple.routing.MultiIndexClient."""

from __future__ import annotations

import json
from asyncio import run
from typing import TYPE_CHECKING

import pytest
from packaging.utils import canonicalize_name

from nab_index.cache import (
    CachePolicy,
    OfflineError,
    OnDiskCache,
)
from nab_index.cache.prepared_listing import PreparedListing, PreparedListingCache
from nab_index.simple.cached import CachedAsyncSimpleClient
from nab_index.simple.local import LocalIndexClient
from nab_index.simple.routing import MultiIndexClient
from nab_provider.fetch_port import RangeMetadataResult, RangeOutcome
from nab_provider.index.config import IndexConfig
from nab_provider.index.files import SdistFile, WheelFile
from nab_provider.index.listing import ListingResult
from nab_provider.testing import make_wheel

if TYPE_CHECKING:
    from pathlib import Path
    from typing import NoReturn


def _write_installer_listing(root: Path) -> None:
    page = root / "foo" / "index.html"
    page.parent.mkdir(parents=True)
    page.write_text('<a href="foo-1.0.exe">installer</a>', encoding="utf-8")


class FakeClient:
    """Stand-in for CachedAsyncSimpleClient / LocalIndexClient."""

    def __init__(self, listing: dict[str, list[WheelFile | SdistFile]]) -> None:
        self.listing = listing
        self.listing_calls: list[str] = []
        self.metadata_calls: list[tuple[str, str, str]] = []
        self.sdist_calls: list[tuple[str, str, str]] = []
        self.archive_calls: list[tuple[str, str, str]] = []
        self.archive_payload = b""
        self.range_calls: list[tuple[str, str, str]] = []
        self.close_count = 0

    @property
    def closed(self) -> bool:
        return self.close_count > 0

    async def get_listing(self, package: str) -> ListingResult:
        self.listing_calls.append(package)
        return ListingResult(list(self.listing.get(canonicalize_name(package), [])))

    async def get_metadata_text(
        self,
        package: str,
        version: str,
        metadata_url: str,
        metadata_hash: tuple[str, str] | None = None,
    ) -> str:
        self.metadata_calls.append((package, version, metadata_url))
        return f"meta:{package}:{version}"

    async def get_sdist_files(
        self,
        package: str,
        version: str,
        sdist_url: str,
        sdist_hashes: tuple[tuple[str, str], ...] = (),
    ) -> tuple[str | None, str | None]:
        self.sdist_calls.append((package, version, sdist_url))
        return (None, None)

    async def get_sdist_archive(
        self,
        package: str,
        version: str,
        sdist_url: str,
        sdist_hashes: tuple[tuple[str, str], ...] = (),
    ) -> bytes:
        self.archive_calls.append((package, version, sdist_url))
        return self.archive_payload

    async def get_range_metadata(
        self,
        package: str,
        version: str,
        wheel_url: str,
        canonical_name: str,
        wheel_hashes: tuple[tuple[str, str], ...] = (),
    ) -> RangeMetadataResult:
        self.range_calls.append((package, version, wheel_url))
        return RangeMetadataResult(f"range:{package}:{version}", RangeOutcome.PARTIAL)

    async def aclose(self) -> None:
        self.close_count += 1


class _NoNetworkTransport:
    """Transport that fails the test on any request."""

    async def get(self, url: str, *, headers: dict[str, str] | None = None) -> NoReturn:
        msg = f"unexpected network call: {url}"
        raise AssertionError(msg)

    async def aclose(self) -> None:
        return None


def _offline_client(tmp_path: Path, name: str) -> CachedAsyncSimpleClient:
    """Real cached client in offline mode with a cold on-disk cache."""
    url = f"https://{name}.example/simple/"
    cache = OnDiskCache(tmp_path / name, url)
    return CachedAsyncSimpleClient(_NoNetworkTransport(), cache, url, offline=True)


class TestIndexConfig:
    def test_construction(self) -> None:
        cfg = IndexConfig(name="pypi", url="https://pypi.org/simple/")
        assert cfg.name == "pypi"
        assert cfg.url == "https://pypi.org/simple/"


class TestNormaliseName:
    def test_canonical_dashes(self) -> None:
        assert canonicalize_name("Foo_Bar.Baz") == "foo-bar-baz"

    def test_collapses_consecutive_separators(self) -> None:
        assert canonicalize_name("foo___bar") == "foo-bar"


class TestPresenceBased:
    def test_first_index_hit_short_circuits(self) -> None:
        first = FakeClient({"foo": [make_wheel(package="foo", has_metadata=False)]})
        second = FakeClient(
            {"foo": [make_wheel("2.0", package="foo", has_metadata=False)]}
        )
        client = MultiIndexClient(
            {"a": first, "b": second},
            ["a", "b"],
            {},
        )
        result = run(client.get_listing("foo")).files
        assert len(result) == 1
        assert result[0].version == "1.0"
        # Second was not consulted
        assert second.listing_calls == []

    def test_first_miss_falls_through(self) -> None:
        first = FakeClient({})
        second = FakeClient({"foo": [make_wheel(package="foo", has_metadata=False)]})
        client = MultiIndexClient(
            {"a": first, "b": second},
            ["a", "b"],
            {},
        )
        result = run(client.get_listing("foo")).files
        assert len(result) == 1
        assert first.listing_calls == ["foo"]
        assert second.listing_calls == ["foo"]

    def test_all_miss_returns_empty(self) -> None:
        first = FakeClient({})
        second = FakeClient({})
        client = MultiIndexClient(
            {"a": first, "b": second},
            ["a", "b"],
            {},
        )
        assert run(client.get_listing("foo")).files == []

    def test_package_added_to_a_later_index_after_a_miss(self, tmp_path: Path) -> None:
        first = tmp_path / "first"
        second = tmp_path / "second"
        first.mkdir()
        second.mkdir()
        clients = {
            "first": LocalIndexClient(first.as_uri()),
            "second": LocalIndexClient(second.as_uri()),
        }
        router = MultiIndexClient(clients, ["first", "second"], {})

        assert run(router.get_listing("demo")).files == []
        wheel = second / "demo-1-py3-none-any.whl"
        wheel.touch()
        assert [file.url for file in run(router.get_listing("demo")).files] == [
            wheel.as_uri()
        ]
        assert router.route_for("demo") == "second"

    def test_empty_search_reports_an_unreadable_page(self, tmp_path: Path) -> None:
        first = tmp_path / "first"
        first.mkdir()
        second = tmp_path / "second"
        _write_installer_listing(second)
        client = MultiIndexClient(
            {
                "first": LocalIndexClient(first.as_uri()),
                "second": LocalIndexClient(second.as_uri()),
            },
            ["first", "second"],
            {},
        )

        listing = run(client.get_listing("foo"))

        assert listing.files == []
        assert listing.diagnostics.unreadable_only

    def test_cached_route_reports_only_the_page_it_reads(self, tmp_path: Path) -> None:
        first = tmp_path / "first"
        _write_installer_listing(first)
        second = tmp_path / "second"
        second.mkdir()
        wheel = second / "foo-1.0-py3-none-any.whl"
        wheel.touch()
        client = MultiIndexClient(
            {
                "first": LocalIndexClient(first.as_uri()),
                "second": LocalIndexClient(second.as_uri()),
            },
            ["first", "second"],
            {},
        )

        listing = run(client.get_listing("foo"))
        assert [file.filename for file in listing.files] == [wheel.name]
        assert listing.diagnostics.unreadable_only
        assert client.route_for("foo") == "second"

        wheel.unlink()
        empty = run(client.get_listing("foo"))

        assert empty.files == []
        assert not empty.diagnostics.unreadable_only
        assert not empty.diagnostics.no_usable_file

    def test_route_cache_subsequent_calls(self) -> None:
        first = FakeClient({})
        second = FakeClient({"foo": [make_wheel(package="foo", has_metadata=False)]})
        client = MultiIndexClient(
            {"a": first, "b": second},
            ["a", "b"],
            {},
        )
        run(client.get_listing("foo"))
        # Second call hits the cached route
        run(client.get_listing("foo"))
        assert first.listing_calls == ["foo"]
        assert second.listing_calls == ["foo", "foo"]


class TestOfflinePresenceWalk:
    """A cold offline index must not mask later indexes in the walk."""

    def test_cold_offline_index_falls_through_to_local(self, tmp_path: Path) -> None:
        wheelhouse = tmp_path / "wheelhouse"
        wheelhouse.mkdir()
        (wheelhouse / "foo-1.0-py3-none-any.whl").write_bytes(b"")

        client = MultiIndexClient(
            {
                "pypi": _offline_client(tmp_path, "pypi"),
                "local": LocalIndexClient(wheelhouse.as_uri()),
            },
            ["pypi", "local"],
            {},
        )

        files = run(client.get_listing("foo")).files
        assert [f.filename for f in files] == ["foo-1.0-py3-none-any.whl"]
        assert client.route_for("foo") == "local"

    def test_cold_offline_all_indexes_raises(self, tmp_path: Path) -> None:
        client = MultiIndexClient(
            {
                "a": _offline_client(tmp_path, "a"),
                "b": _offline_client(tmp_path, "b"),
            },
            ["a", "b"],
            {},
        )

        with pytest.raises(OfflineError):
            run(client.get_listing("foo"))
        assert client.route_for("foo") is None

    def test_unanswered_index_is_consulted_on_retry(self, tmp_path: Path) -> None:
        index_url = "https://cold.example/simple/"
        cache = OnDiskCache(tmp_path / "cache", index_url)
        cold = CachedAsyncSimpleClient(
            _NoNetworkTransport(), cache, index_url, offline=True
        )
        local = LocalIndexClient(tmp_path.as_uri())
        client = MultiIndexClient({"local": local, "cold": cold}, ["local", "cold"], {})

        for name in ("demo_pkg", "DEMO.PKG"):
            with pytest.raises(OfflineError):
                run(client.get_listing(name))
            assert client.route_for(name) is None

        wheel = make_wheel(package="demo_pkg", has_metadata=False)
        listing = {"files": [{"filename": wheel.filename, "url": wheel.url}]}
        cache.put_simple(
            "demo-pkg",
            json.dumps(listing).encode(),
            CachePolicy(fetched_at=0, max_age=0, etag=None),
        )
        files = run(client.get_listing("demo-pkg")).files
        assert [file.url for file in files] == [wheel.url]
        assert client.route_for("demo_pkg") == "cold"

    def test_override_pin_to_cold_offline_index_raises(self, tmp_path: Path) -> None:
        wheelhouse = tmp_path / "wheelhouse"
        wheelhouse.mkdir()
        (wheelhouse / "foo-1.0-py3-none-any.whl").write_bytes(b"")

        client = MultiIndexClient(
            {
                "pypi": _offline_client(tmp_path, "pypi"),
                "local": LocalIndexClient(wheelhouse.as_uri()),
            },
            ["pypi", "local"],
            {"foo": "pypi"},
        )

        with pytest.raises(OfflineError):
            run(client.get_listing("foo"))


class TestOverrides:
    def test_override_wins(self) -> None:
        pypi = FakeClient(
            {"foo": [make_wheel("1.0", package="foo", has_metadata=False)]}
        )
        torch = FakeClient(
            {"foo": [make_wheel("9.9", package="foo", has_metadata=False)]}
        )
        client = MultiIndexClient(
            {"pypi": pypi, "torch": torch},
            ["pypi", "torch"],
            {"foo": "torch"},
        )
        result = run(client.get_listing("foo")).files
        assert result[0].version == "9.9"
        assert pypi.listing_calls == []
        assert torch.listing_calls == ["foo"]

    def test_override_strict_no_fall_through(self) -> None:
        pypi = FakeClient(
            {"foo": [make_wheel("1.0", package="foo", has_metadata=False)]}
        )
        torch = FakeClient({})  # missing the package
        client = MultiIndexClient(
            {"pypi": pypi, "torch": torch},
            ["pypi", "torch"],
            {"foo": "torch"},
        )
        # Strict pin - nothing returned even though pypi has it
        assert run(client.get_listing("foo")).files == []
        assert pypi.listing_calls == []

    def test_canonical_name_match_in_overrides(self) -> None:
        pypi = FakeClient({})
        other = FakeClient(
            {"foo-bar": [make_wheel(package="foo-bar", has_metadata=False)]}
        )
        client = MultiIndexClient(
            {"pypi": pypi, "other": other},
            ["pypi", "other"],
            {"FOO_BAR": "other"},
        )
        result = run(client.get_listing("Foo.Bar")).files
        assert len(result) == 1


class TestMetadataRouting:
    def test_metadata_goes_to_routed_client(self) -> None:
        first = FakeClient({})
        second = FakeClient({"foo": [make_wheel(package="foo", has_metadata=False)]})
        client = MultiIndexClient(
            {"a": first, "b": second},
            ["a", "b"],
            {},
        )
        run(client.get_listing("foo"))
        text = run(client.get_metadata_text("foo", "1.0", "https://x/m.metadata"))
        assert text == "meta:foo:1.0"
        assert second.metadata_calls == [("foo", "1.0", "https://x/m.metadata")]
        assert first.metadata_calls == []

    def test_sdist_goes_to_routed_client(self) -> None:
        first = FakeClient({})
        second = FakeClient({"foo": [make_wheel(package="foo", has_metadata=False)]})
        client = MultiIndexClient(
            {"a": first, "b": second},
            ["a", "b"],
            {},
        )
        run(client.get_listing("foo"))
        run(client.get_sdist_files("foo", "1.0", "https://x/s.tar.gz"))
        assert second.sdist_calls == [("foo", "1.0", "https://x/s.tar.gz")]

    def test_metadata_without_prior_get_files_uses_first(self) -> None:
        first = FakeClient({})
        second = FakeClient({})
        client = MultiIndexClient(
            {"a": first, "b": second},
            ["a", "b"],
            {},
        )
        run(client.get_metadata_text("foo", "1.0", "https://x/m.metadata"))
        assert first.metadata_calls == [("foo", "1.0", "https://x/m.metadata")]

    def test_range_metadata_goes_to_routed_client(self) -> None:
        first = FakeClient({})
        second = FakeClient({"foo": [make_wheel(package="foo", has_metadata=False)]})
        client = MultiIndexClient(
            {"a": first, "b": second},
            ["a", "b"],
            {},
        )
        run(client.get_listing("foo"))
        result = run(
            client.get_range_metadata(
                "foo",
                "1.0",
                "https://x/foo-1.0-py3-none-any.whl",
                canonicalize_name("foo"),
            )
        )
        assert result.text == "range:foo:1.0"
        assert result.outcome is RangeOutcome.PARTIAL
        assert second.range_calls == [
            ("foo", "1.0", "https://x/foo-1.0-py3-none-any.whl")
        ]
        assert first.range_calls == []

    def test_range_metadata_without_prior_get_files_uses_first(self) -> None:
        first = FakeClient({})
        second = FakeClient({})
        client = MultiIndexClient(
            {"a": first, "b": second},
            ["a", "b"],
            {},
        )
        run(
            client.get_range_metadata(
                "foo", "1.0", "https://x/foo.whl", canonicalize_name("foo")
            )
        )
        assert first.range_calls == [("foo", "1.0", "https://x/foo.whl")]


class TestAClose:
    def test_closes_all_owned_clients(self) -> None:
        a = FakeClient({})
        b = FakeClient({})
        c = FakeClient({})
        client = MultiIndexClient(
            {"a": a, "b": b, "c": c},
            ["a", "b", "c"],
            {},
        )
        run(client.aclose())
        assert a.closed
        assert b.closed
        assert c.closed

    def test_dedup_repeat_close(self) -> None:
        # A client shared under two names must close exactly once.
        shared = FakeClient({})
        client = MultiIndexClient(
            {"a": shared, "alias": shared},
            ["a"],
            {},
        )
        run(client.aclose())
        assert shared.close_count == 1

    def test_async_with(self) -> None:
        a = FakeClient({})
        client = MultiIndexClient({"a": a}, ["a"], {})

        async def go() -> bool:
            async with client as ctx:
                return ctx is client

        assert run(go())
        assert a.closed


class TestValidation:
    def test_empty_order_raises(self) -> None:
        with pytest.raises(ValueError, match="at least one"):
            MultiIndexClient({"a": FakeClient({})}, [], {})

    def test_unknown_order_name_raises(self) -> None:
        with pytest.raises(ValueError, match="unknown index names"):
            MultiIndexClient({"a": FakeClient({})}, ["nonexistent"], {})

    def test_unknown_override_target_raises(self) -> None:
        with pytest.raises(ValueError, match="unknown index names"):
            MultiIndexClient(
                {"a": FakeClient({})},
                ["a"],
                {"foo": "no-such-index"},
            )


def test_cached_route_uses_only_its_named_filter_cache(tmp_path: Path) -> None:
    url = "https://second.example/simple/"
    cache = OnDiskCache(tmp_path / "second", url)
    filename = "foo-2-py3-none-any.whl"
    body = json.dumps({"files": [{"filename": filename, "url": filename}]}).encode()
    cache.put_simple("foo", body, CachePolicy(0, 0, None, url + "foo/"))
    filters = PreparedListingCache(cache, 0, lambda _files, _wanted: [])
    router = MultiIndexClient(
        {name: _offline_client(tmp_path, name) for name in ("first", "second")},
        ["first", "second"],
        {},
    )

    listing = run(router.get_listing("foo"))
    assert [file.filename for file in listing.files] == [filename]
    assert router.route_for("foo") == "second"
    assert run(router.get_listing("foo", file_filters={"first": filters})) == listing

    prepared = run(router.get_listing("foo", file_filters={"second": filters}))
    assert isinstance(prepared, PreparedListing)
    assert prepared.snapshot.complete() == listing.files


def test_zip_only_first_index_owns_package(tmp_path: Path) -> None:
    """Artifact admission policy does not change first-index ownership."""
    (tmp_path / "foo-1.0.zip").write_bytes(b"")
    first = LocalIndexClient(tmp_path.as_uri())
    second = FakeClient({"foo": [make_wheel(package="foo")]})
    client = MultiIndexClient(
        {"first": first, "second": second}, ["first", "second"], {}
    )

    files = run(client.get_listing("foo")).files

    assert [file.filename for file in files] == ["foo-1.0.zip"]
    assert isinstance(files[0], SdistFile)
    assert second.listing_calls == []


def test_get_sdist_archive_forwards_to_routed_client() -> None:
    empty = FakeClient({})
    holder = FakeClient({"foo": [make_wheel(package="foo", has_metadata=False)]})
    holder.archive_payload = b"ARCHIVE"
    client = MultiIndexClient({"a": empty, "b": holder}, ["a", "b"], {})

    # The archive request follows the index selected by the listing.
    run(client.get_listing("foo"))
    data = run(client.get_sdist_archive("foo", "1.0", "https://x/s.tar.gz"))

    assert data == b"ARCHIVE"
    assert holder.archive_calls == [("foo", "1.0", "https://x/s.tar.gz")]
    assert empty.archive_calls == []
