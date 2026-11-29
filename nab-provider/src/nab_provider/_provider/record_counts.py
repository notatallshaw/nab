"""Weighted counts over a fixed listing's distinct versions."""

from __future__ import annotations

from bisect import bisect_left
from itertools import accumulate
from typing import TYPE_CHECKING, Any

from packaging.ranges import VersionRange

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from packaging.version import Version

_VersionKey = tuple[Any, ...]


class RecordCounter:
    """Count records per version over one listing."""

    __slots__ = ("_counts", "_index", "versions")

    def __init__(self, versions: Sequence[Version], counts: dict[Version, int]) -> None:
        """Keep the distinct versions and their positive record counts."""
        self.versions = versions
        self._counts = counts
        self._index: tuple[list[_VersionKey], list[int] | None] | None = None

    def count(self, version_range: VersionRange) -> int:
        """Count matching records, including prereleases."""
        if (
            type(version_range) is VersionRange
            and not version_range._admit  # noqa: SLF001
            and not version_range._reject  # noqa: SLF001
        ):
            return self._count_bounds(version_range)

        counts = self._counts
        return sum(
            counts[version]
            for version in version_range.filter(self.versions, prereleases=True)
        )

    def _count_bounds(self, version_range: VersionRange) -> int:
        """Sum weights within packaging's half-open version-key intervals."""
        bounds = version_range._bounds  # noqa: SLF001
        if not bounds:
            return 0

        lower, upper = bounds[0]
        if lower.version is None and upper.version is None:
            return sum(self._counts.values())

        index = self._index
        if index is None:
            index = self._build_index()
            self._index = index

        keys, prefix = index
        size = len(keys)
        total = 0
        for lower, upper in bounds:
            low = 0 if lower.version is None else bisect_left(keys, lower.filter_key())
            high = (
                size if upper.version is None else bisect_left(keys, upper.filter_key())
            )
            if high > low:
                total += high - low if prefix is None else prefix[high] - prefix[low]
        return total

    def _build_index(self) -> tuple[list[_VersionKey], list[int] | None]:
        """Sort keys and build cumulative weights only for multi-record versions."""
        counts = self._counts
        # Native listings group counts newest first. Reversal preserves key and
        # weight alignment and lets the sort reuse the existing ascending run.
        keys = [
            version._key_cache or version._key  # noqa: SLF001
            for version in reversed(counts)
        ]
        if len(keys) == sum(counts.values()):
            keys.sort()
            return keys, None

        ordered = sorted(keys)
        weights: Iterator[int] = reversed(counts.values())
        if keys != ordered:
            weights = (count for _, count in sorted(zip(keys, weights, strict=True)))
        return ordered, [0, *accumulate(weights)]
