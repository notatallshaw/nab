"""Read evidence tracks only a synchronous, unchanged cache view."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import pytest

from nab_index.cache import (
    CachePolicy,
    LockResultCache,
    OnDiskCache,
    capture_cache_reads,
    verify_cache_reads,
)

if TYPE_CHECKING:
    from pathlib import Path

INDEX = "https://cache.test/simple/"
METADATA = "https://cache.test/pkg.whl.metadata"
MISSING = "https://cache.test/missing.whl.metadata"


def test_cache_read_evidence_detects_changed_presence(tmp_path: Path) -> None:
    cache = OnDiskCache(tmp_path, INDEX)
    now = int(time.time())
    cache.put_simple("pkg", b"listing", CachePolicy(now, 100, None))
    cache.put_metadata("pkg", METADATA, "original")

    with capture_cache_reads(tmp_path) as evidence:
        assert cache.get_simple_policy("pkg") is not None
        assert cache.get_metadata("pkg", METADATA) == "original"
        assert cache.get_metadata("missing", MISSING) is None

    assert evidence.reusable
    assert verify_cache_reads(tmp_path, evidence.records) == (now, now + 100)
    cache.put_metadata("missing", MISSING, "new")
    assert verify_cache_reads(tmp_path, evidence.records) is None


def test_a_listing_invalidates_evidence_of_a_404(tmp_path: Path) -> None:
    cache = OnDiskCache(tmp_path, INDEX)
    now = int(time.time())
    cache.put_negative("pkg", CachePolicy(now, 60, None))

    with capture_cache_reads(tmp_path) as evidence:
        assert cache.get_negative("pkg") is not None

    assert verify_cache_reads(tmp_path, evidence.records) == (now, now + 60)

    cache.put_simple("pkg", b"listing", CachePolicy(now, 60, None))
    assert verify_cache_reads(tmp_path, evidence.records) is None


def test_replay_rejects_missing_records_in_retired_buckets(tmp_path: Path) -> None:
    cache = OnDiskCache(tmp_path, INDEX)
    cache.put_simple("pkg", b"listing", CachePolicy(int(time.time()), 100, None))

    with capture_cache_reads(tmp_path) as evidence:
        assert cache.get_simple_policy("pkg") is not None

    evidence.records["metadata-v1/pkg/missing.metadata"] = None
    assert verify_cache_reads(tmp_path, evidence.records) is None


def test_cache_read_evidence_declines_expired_or_corrupt_records(
    tmp_path: Path,
) -> None:
    cache = OnDiskCache(tmp_path, INDEX)
    now = int(time.time())
    cache.put_simple("pkg", b"listing", CachePolicy(now - 100, 1, None))
    cache.put_metadata("pkg", METADATA, "original")
    with capture_cache_reads(tmp_path) as expired:
        assert cache.get_simple_policy("pkg") is not None
    assert verify_cache_reads(tmp_path, expired.records) is None

    cache.put_simple("pkg", b"listing", CachePolicy(now, 100, None))
    with capture_cache_reads(tmp_path) as good:
        assert cache.get_simple_policy("pkg") is not None
        assert cache.get_metadata("pkg", METADATA) == "original"

    (record,) = tmp_path.rglob("*.metadata")
    record.write_bytes(record.read_bytes() + b"corrupt")
    assert verify_cache_reads(tmp_path, good.records) is None

    with capture_cache_reads(tmp_path) as corrupt:
        assert cache.get_metadata("pkg", METADATA) is None
    assert not corrupt.reusable


def test_cache_read_evidence_declines_writes(tmp_path: Path) -> None:
    cache = OnDiskCache(tmp_path, INDEX)
    cache.put_metadata("pkg", METADATA, "original")

    with capture_cache_reads(tmp_path) as evidence:
        assert cache.get_metadata("pkg", METADATA) == "original"
        cache.put_metadata("pkg", METADATA, "replacement")

    assert not evidence.reusable


def test_cache_read_evidence_declines_a_replaced_record(tmp_path: Path) -> None:
    cache = OnDiskCache(tmp_path / "original", INDEX)
    other = OnDiskCache(tmp_path / "other", INDEX)
    cache.put_metadata("pkg", METADATA, "original")
    other.put_metadata("pkg", METADATA, "other")
    (record,) = (tmp_path / "original").rglob("*.metadata")
    (replacement,) = (tmp_path / "other").rglob("*.metadata")

    with capture_cache_reads(tmp_path / "original") as evidence:
        assert cache.get_metadata("pkg", METADATA) == "original"
        replacement.replace(record)
        assert cache.get_metadata("pkg", METADATA) == "other"

    assert not evidence.reusable
    record.unlink()
    assert verify_cache_reads(tmp_path / "original", evidence.records) is None


def test_cache_read_evidence_declines_an_unreadable_record(tmp_path: Path) -> None:
    cache = OnDiskCache(tmp_path, INDEX)
    cache.put_metadata("pkg", METADATA, "original")
    (record,) = tmp_path.rglob("*.metadata")
    with capture_cache_reads(tmp_path) as readable:
        assert cache.get_metadata("pkg", METADATA) == "original"

    record.unlink()
    record.mkdir()
    assert verify_cache_reads(tmp_path, readable.records) is None
    with capture_cache_reads(tmp_path) as unreadable:
        assert cache.get_metadata("pkg", METADATA) is None
    assert not unreadable.reusable


def test_cache_read_evidence_declines_reads_outside_its_scope(tmp_path: Path) -> None:
    cache = OnDiskCache(tmp_path, INDEX)
    cache.put_metadata("pkg", METADATA, "original")

    with capture_cache_reads(tmp_path / "other") as evidence:
        assert cache.get_metadata("pkg", METADATA) == "original"
        assert cache.get_metadata("pkg", METADATA) == "original"

    assert not evidence.reusable


@pytest.mark.parametrize(
    "relative", ["", "../above", "/absolute", "metadata-v2/../above"]
)
def test_cache_read_evidence_refuses_paths_outside_the_cache(
    tmp_path: Path, relative: str
) -> None:
    assert verify_cache_reads(tmp_path, {relative: None}) is None


def test_saved_result_is_verified_and_cleared_with_the_cache(tmp_path: Path) -> None:
    cache = OnDiskCache(tmp_path, INDEX)
    result = LockResultCache(tmp_path, tmp_path / "pylock.toml")
    result.write(b"lock and evidence")

    (entry,) = cache.iter_cache_entries()
    assert result.read() == b"lock and evidence"
    assert cache.read_cache_entry(entry) is None

    entry.write_bytes(entry.read_bytes() + b"corruption")
    assert result.read() is None
    assert cache.read_cache_entry(entry) is not None

    assert cache.clear_cache() == ["lock-results-v1"]
    assert result.read() is None
