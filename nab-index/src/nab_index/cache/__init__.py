"""On-disk index, metadata, and build cache interfaces."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_index.cache._backend",
    "nab_index.cache._policy",
    "nab_index.cache._records",
    "nab_index.cache._store",
)

from ._backend import CacheBackend, NullCache
from ._policy import CachePolicy, is_sendable_etag
from ._records import (
    CacheReadEvidence,
    capture_cache_reads,
    invalidate_cache_reads,
    verify_cache_reads,
)
from ._store import (
    ARCHIVE_BUCKET,
    UNPACKED_WHEEL_BUCKET,
    VCS_BUCKET,
    BuildWheelCache,
    LockResultCache,
    OfflineError,
    OnDiskCache,
    is_recognized_bucket,
)

__all__ = [
    "ARCHIVE_BUCKET",
    "UNPACKED_WHEEL_BUCKET",
    "VCS_BUCKET",
    "BuildWheelCache",
    "CacheBackend",
    "CachePolicy",
    "CacheReadEvidence",
    "LockResultCache",
    "NullCache",
    "OfflineError",
    "OnDiskCache",
    "capture_cache_reads",
    "invalidate_cache_reads",
    "is_recognized_bucket",
    "is_sendable_etag",
    "verify_cache_reads",
]
