"""Prepared filters stay bound to their original index page and target."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

import pytest
from packaging.version import Version

from nab_index.cache import CachePolicy, OnDiskCache
from nab_index.cache._parsed_listing import encode
from nab_index.cache.prepared_listing import PreparedListingCache, corruption_reason
from nab_index.simple.snapshot import (
    FileFilterCounts,
    FileFilterKey,
    FileFilterResult,
)
from nab_provider.testing import make_wheel

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from nab_index.simple.files import DistFile

URL = "https://example.com/simple/pkg/"
KEY = FileFilterKey(
    "3.12", "tag-set", "wheel-only", "prefer-wheel", allow_zip=False, release=None
)


def _window(files: Sequence[DistFile], wanted: int) -> list[DistFile]:
    return list(files[-wanted:])


def _source(cache: OnDiskCache, files: list[DistFile], url: str = URL) -> None:
    digest = cache.put_simple("pkg", repr(files).encode(), CachePolicy(0, 0, None, url))
    assert digest is not None
    cache.put_simple_parsed("pkg", encode(files, digest, page_url=url))


def _prime(cache: OnDiskCache) -> None:
    files: list[DistFile] = [make_wheel("1.0"), make_wheel("2")]
    _source(cache, files)
    manager = PreparedListingCache(cache, 1, _window)
    page = manager.read("pkg", offline=True)
    assert page is not None
    first, second = page.snapshot.complete()
    # The canonical pin can have fewer release components than the filename.
    page.snapshot.remember(
        KEY,
        FileFilterResult(
            ((Version("2"), second), (Version("1"), first)),
            FileFilterCounts(2, 2, 0, 0, 0, 0, 0, 0, 0),
            (),
        ),
    )
    manager.flush()


def test_filters_and_prefetch_share_artifacts_and_keep_canonical_pins(
    tmp_path: Path,
) -> None:
    cache = OnDiskCache(tmp_path, "https://example.com/simple/")
    _prime(cache)
    manager = PreparedListingCache(cache, 1, _window)
    page = manager.read("pkg", offline=True)
    assert page is not None

    view = page.snapshot.lookup(KEY)
    assert view is not None
    newest, older = view.files
    assert page.prefetch[0] is newest[1]
    assert str(older[0]) == "1"
    assert older[1].version == "1.0"
    assert [f.version for f in page.snapshot.complete()] == ["1.0", "2"]
    record = cache.get_file_filters("pkg")
    assert record is not None
    assert corruption_reason(record) is None


def test_filter_without_cutoff_field_rebuilds_from_parsed_page(tmp_path: Path) -> None:
    cache = OnDiskCache(tmp_path, "https://example.com/simple/")
    _prime(cache)
    record = cache.get_file_filters("pkg")
    assert record is not None
    head, pool = record.split(b"\n", 1)
    header = json.loads(head)
    for scope, *_ in header[-1]:
        scope.pop()
    cache.put_file_filters("pkg", json.dumps(header).encode() + b"\n" + pool)

    page = PreparedListingCache(cache, 1, _window).read("pkg", offline=True)
    assert page is not None

    assert page.snapshot.lookup(KEY) is None
    assert [file.version for file in page.snapshot.complete()] == ["1.0", "2"]


def test_an_unreadable_source_cannot_supply_a_complete_page(tmp_path: Path) -> None:
    cache = OnDiskCache(tmp_path, "https://example.com/simple/")
    _prime(cache)
    encoded = cache.get_file_filters("pkg")
    assert encoded is not None
    head, pool = encoded.split(b"\n", 1)
    header = json.loads(head)
    source = b"malformed parsed page"
    header[1][2] = hashlib.sha256(source).hexdigest()
    cache.put_simple_parsed("pkg", source)
    cache.put_file_filters("pkg", json.dumps(header).encode() + b"\n" + pool)

    page = PreparedListingCache(cache, 1, _window).read("pkg", offline=True)
    assert page is not None
    with pytest.raises(ValueError, match="invalid parsed listing"):
        page.snapshot.complete()


@pytest.mark.parametrize("change", ["source", "window", "page_url"])
def test_new_page_or_window_recomputes_filter(tmp_path: Path, change: str) -> None:
    cache = OnDiskCache(tmp_path, "https://example.com/simple/")
    _prime(cache)
    if change == "source":
        _source(cache, [make_wheel("3")])
    if change == "page_url":
        _source(cache, [make_wheel("1.0"), make_wheel("2")], URL + "redirect")
    manager = PreparedListingCache(cache, 2 if change == "window" else 1, _window)

    page = manager.read("pkg", offline=True)
    assert page is not None
    assert page.snapshot.lookup(KEY) is None


@pytest.mark.parametrize("change", ["body", "url"])
def test_revalidation_uses_the_page_confirmed_by_the_index(
    tmp_path: Path, change: str
) -> None:
    cache = OnDiskCache(tmp_path, "https://example.com/simple/")
    _prime(cache)
    confirmed = cache.get_simple_policy("pkg")
    assert confirmed is not None

    # Another fetch replaces the cached page while this request is in flight.
    if change == "body":
        _source(cache, [make_wheel("3")])
    else:
        _source(cache, [make_wheel("1.0"), make_wheel("2")], URL + "redirect")

    manager = PreparedListingCache(cache, 1, _window)
    assert manager.read_confirmed("pkg", confirmed) is None


def test_stale_absent_and_corrupt_canonical_pages_decline(tmp_path: Path) -> None:
    cache = OnDiskCache(tmp_path, "https://example.com/simple/")
    manager = PreparedListingCache(cache, 1, _window)
    assert manager.read("pkg", offline=True) is None
    assert manager.read_confirmed("pkg", CachePolicy(0, 0, None)) is None

    cache.put_simple("pkg", b"body", CachePolicy(0, 0, None, URL))
    assert manager.read("pkg", offline=True) is None
    cache.put_simple_parsed("pkg", b"broken canonical page")
    assert manager.read("pkg", offline=True) is None

    _source(cache, [])
    assert manager.read("pkg", offline=True) is None
    _source(cache, [make_wheel("1")])
    assert manager.read("pkg", offline=False) is None
    (path,) = (p for p in cache.iter_cache_entries() if p.suffix == ".parsed")
    path.write_bytes(b"incomplete cache record")
    assert manager.read("pkg", offline=True) is None


@pytest.mark.parametrize(
    "damage",
    ["wrong-shape", "digest", "flag", "release", "count", "slot", "alias", "pool"],
)
def test_malformed_views_fall_back_to_the_complete_listing(
    tmp_path: Path, damage: str
) -> None:
    cache = OnDiskCache(tmp_path, "https://example.com/simple/")
    _prime(cache)
    record = cache.get_file_filters("pkg")
    assert record is not None
    head, pool = record.split(b"\n", 1)
    header = json.loads(head)
    if damage == "wrong-shape":
        header = {}
    elif damage == "digest":
        header[1][0] = "not a digest"
    elif damage == "flag":
        header[-1][0][0][4] = 1
    elif damage == "release":
        header[-1][0][0][5] = 0
    elif damage == "count":
        header[-1][0][2][0] = -1
    elif damage == "slot":
        header[-1][0][1][0] = len(pool)
    elif damage == "alias":
        header[-2][0][1] = "123"
    else:
        pool = b"unreadable"
    damaged = json.dumps(header).encode() + b"\n" + pool
    cache.put_file_filters("pkg", damaged)

    (path,) = (p for p in cache.iter_cache_entries() if p.suffix == ".filters")
    assert cache.read_cache_entry(path) is not None
    page = PreparedListingCache(cache, 1, _window).read("pkg", offline=True)
    assert page is not None
    assert page.snapshot.lookup(KEY) is None
    assert len(page.snapshot.complete()) == 2


def test_older_filter_format_is_a_cache_miss(tmp_path: Path) -> None:
    cache = OnDiskCache(tmp_path, "https://example.com/simple/")
    _prime(cache)
    encoded = cache.get_file_filters("pkg")
    assert encoded is not None
    head, pool = encoded.split(b"\n", 1)
    header = json.loads(head)
    header[0][0] -= 1
    old = json.dumps(header).encode() + b"\n" + pool
    cache.put_file_filters("pkg", old)

    assert corruption_reason(old) is None
    page = PreparedListingCache(cache, 1, _window).read("pkg", offline=True)
    assert page is not None
    assert page.snapshot.lookup(KEY) is None


def test_replaced_parsed_blob_invalidates_views_for_the_same_http_policy(
    tmp_path: Path,
) -> None:
    cache = OnDiskCache(tmp_path, "https://example.com/simple/")
    _prime(cache)
    policy = cache.get_simple_policy("pkg")
    assert policy is not None
    assert policy.body_digest is not None
    updated = make_wheel("3")
    cache.put_simple_parsed(
        "pkg", encode([updated], policy.body_digest, page_url=policy.page_url)
    )

    page = PreparedListingCache(cache, 1, _window).read("pkg", offline=True)
    assert page is not None
    assert page.snapshot.lookup(KEY) is None
    assert page.snapshot.complete() == [updated]


def test_replacing_filters_retains_only_observed_contexts(tmp_path: Path) -> None:
    cache = OnDiskCache(tmp_path, "https://example.com/simple/")
    _prime(cache)
    manager = PreparedListingCache(cache, 1, _window)
    page = manager.read("pkg", offline=True)
    assert page is not None
    saved = page.snapshot.lookup(KEY)
    assert saved is not None

    other = KEY._replace(allow_zip=True)
    page.snapshot.remember(other, saved)
    manager.flush()
    later = manager.read("pkg", offline=True)
    assert later is not None
    assert later.snapshot.lookup(other) == saved
    latest = other._replace(python_version="3.13")
    later.snapshot.remember(latest, saved)
    manager.flush()

    final = manager.read("pkg", offline=True)
    assert final is not None
    assert final.snapshot.lookup(KEY) is None
    assert final.snapshot.lookup(other) == saved
    assert final.snapshot.lookup(latest) == saved


def _save_selection(cache: OnDiskCache, count: int) -> None:
    _source(cache, [make_wheel(str(i)) for i in range(21)])
    manager = PreparedListingCache(cache, 1, _window)
    page = manager.read("pkg", offline=True)
    assert page is not None
    files = page.snapshot.complete()
    admitted = tuple((Version(f.version), f) for f in reversed(files[-count:]))
    page.snapshot.remember(
        KEY,
        FileFilterResult(
            admitted, FileFilterCounts(21, 21, 0, 0, 21 - count, 0, 0, 0, 0), ()
        ),
    )
    manager.flush()


@pytest.mark.parametrize("count", [19, 20, 21])
def test_selection_preserves_order_and_shares_a_dense_page(
    tmp_path: Path, count: int
) -> None:
    cache = OnDiskCache(tmp_path, URL)
    _save_selection(cache, count)

    record = cache.get_file_filters("pkg")
    assert record is not None
    assert corruption_reason(record) is None
    page = PreparedListingCache(cache, 1, _window).read("pkg", offline=True)
    assert page is not None
    saved = page.snapshot.lookup(KEY)
    assert saved is not None

    assert [str(v) for v, _ in saved.files] == [
        str(i) for i in range(20, 20 - count, -1)
    ]
    assert saved.counters.excluded_by_python == 21 - count
    assert page.prefetch[0] is saved.files[0][1]
    if count >= 20:
        assert page.snapshot.complete()[-1] is page.prefetch[0]
        assert page.prefetch[0].filename.encode() not in record
    else:
        assert page.snapshot.loaded_files() is None

    assert len(page.snapshot.complete()) == 21


@pytest.mark.parametrize("damage", ["prefetch", "selection", "aliases", "size"])
def test_invalid_source_reference_recomputes_the_selection(
    tmp_path: Path, damage: str
) -> None:
    cache = OnDiskCache(tmp_path, URL)
    _save_selection(cache, 21)
    record = cache.get_file_filters("pkg")
    assert record is not None
    head, pool = record.split(b"\n", 1)
    header = json.loads(head)
    if damage == "prefetch":
        header[3][0] = 21
    elif damage == "selection":
        header[-1][0][1][0] = 21
    elif damage == "aliases":
        header[-2] = [[1, "1"]]
    else:
        pool = b"22"

    damaged = json.dumps(header).encode() + b"\n" + pool
    cache.put_file_filters("pkg", damaged)
    page = PreparedListingCache(cache, 1, _window).read("pkg", offline=True)

    assert page is not None
    assert page.snapshot.lookup(KEY) is None
    assert len(page.snapshot.complete()) == 21
    if damage != "size":
        assert corruption_reason(damaged) is not None


def test_saved_subset_can_be_reused_with_a_new_complete_view(tmp_path: Path) -> None:
    cache = OnDiskCache(tmp_path, URL)
    _save_selection(cache, 2)
    manager = PreparedListingCache(cache, 1, _window)
    page = manager.read("pkg", offline=True)
    assert page is not None
    earlier = page.snapshot.lookup(KEY)
    assert earlier is not None
    files = page.snapshot.complete()
    other = KEY._replace(python_version="3.13")
    result = FileFilterResult(
        tuple((Version(f.version), f) for f in files),
        FileFilterCounts(21, 21, 0, 0, 0, 0, 0, 0, 0),
        (),
    )

    page.snapshot.remember(other, result)
    manager.flush()
    restored = manager.read("pkg", offline=True)

    assert restored is not None
    assert restored.snapshot.lookup(KEY) == earlier
    assert restored.snapshot.lookup(other) == result


def test_adjacent_filters_share_only_validated_file_positions(tmp_path: Path) -> None:
    cache = OnDiskCache(tmp_path, URL)
    _save_selection(cache, 2)
    manager = PreparedListingCache(cache, 1, _window)
    page = manager.read("pkg", offline=True)
    assert page is not None
    first = page.snapshot.lookup(KEY)
    assert first is not None
    other = KEY._replace(python_version="3.13")
    page.snapshot.remember(other, first)
    manager.flush()

    restored = manager.read("pkg", offline=True)
    assert restored is not None
    left = restored.snapshot.lookup(KEY)
    right = restored.snapshot.lookup(other)
    assert left is not None
    assert right is not None
    assert left.files is right.files

    # A forged position with the same numeric value must invalidate the record.
    record = cache.get_file_filters("pkg")
    assert record is not None
    header, pool = record.split(b"\n", 1)
    fields = json.loads(header)
    positions = fields[-1][1][1]
    positions[0] = float(positions[0])
    cache.put_file_filters("pkg", json.dumps(fields).encode() + b"\n" + pool)

    recovered = manager.read("pkg", offline=True)
    assert recovered is not None
    assert recovered.snapshot.lookup(other) is None
    assert len(recovered.snapshot.complete()) == 21
