"""Select Simple API indexes, routes and cache namespaces for one fetch scope."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_index.cache",
    "nab_index.file_urls",
    "nab_provider.index.config",
    "nab_resolver.diagnostics",
)

from typing import TYPE_CHECKING

from nab_index.cache import NullCache, OnDiskCache
from nab_index.file_urls import is_file_url
from nab_provider.index.config import (
    DEFAULT_INDEX_NAME,
    DEFAULT_INDEX_URL,
    IndexConfig,
    SimpleSerialization,
)
from nab_resolver.diagnostics import DiagnosticMessage, Suggestion

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from nab_index.cache import CacheBackend

    from ..inputs import ResolveInputs


def index_routes(inputs: ResolveInputs) -> dict[str, str]:
    """Map each package with an index rule to its named index."""
    return {
        override.name: override.index
        for override in inputs.package_overrides
        if override.index is not None
    }


def index_cache_floors(inputs: ResolveInputs) -> dict[str, int]:
    """Project per-index cache-freshness floors, keyed by index name."""
    return {
        name: override.assume_fresh_seconds
        for name, override in inputs.index_overrides.items()
        if override.assume_fresh_seconds is not None
    }


def resolve_indexes(indexes: list[IndexConfig] | None) -> list[IndexConfig]:
    """Copy the declared indexes or supply PyPI."""
    if indexes is None:
        return [IndexConfig(DEFAULT_INDEX_NAME, DEFAULT_INDEX_URL)]

    if not indexes:
        msg = "indexes must contain at least one IndexConfig"
        raise ValueError(msg)

    names = [idx.name for idx in indexes]
    if len(names) != len(set(names)):
        duplicates = sorted({n for n in names if names.count(n) > 1})
        msg = f"duplicate index names: {duplicates}"
        raise ValueError(msg)

    return list(indexes)


def coordinator_caches(
    indexes: Sequence[IndexConfig],
    *,
    cache_backend: CacheBackend | None,
    cache_dir: Path | None,
) -> tuple[CacheBackend, dict[str, OnDiskCache]]:
    """Return the caller's backend and one disk store per remote index."""
    if cache_backend is not None and len(indexes) > 1:
        report = DiagnosticMessage(
            "explicit cache_backend is incompatible with more than one index",
            suggestions=(
                Suggestion("pass cache_dir so each index gets its own cache."),
            ),
        )
        raise ValueError(report)

    if cache_backend is not None and any(
        idx.serialization is not SimpleSerialization.NEGOTIATE for idx in indexes
    ):
        report = DiagnosticMessage(
            ("explicit cache_backend is incompatible with a pinned serialization"),
            suggestions=(
                Suggestion(
                    "pass cache_dir so the pinned index gets a cache of its own."
                ),
            ),
        )
        raise ValueError(report)

    stores = {}
    if cache_dir is not None:
        for index in indexes:
            if not is_file_url(index.url):
                stores[index.name] = OnDiskCache(
                    cache_dir, index.url, serialization=index.serialization
                )

    if cache_backend is not None:
        return cache_backend, stores

    return stores.get(indexes[0].name, NullCache()), stores
