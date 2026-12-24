"""Weighted counts over a fixed listing's distinct versions."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from itertools import accumulate
from typing import TYPE_CHECKING

from packaging.ranges import VersionRange

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator

    from packaging.version import Version


class RecordCounter:
    """Count records per version over one listing."""

    __slots__ = ("_counts", "_index", "versions")

    def __init__(
        self, versions: Collection[Version], counts: dict[Version, int]
    ) -> None:
        """Keep the distinct versions and their positive record counts."""
        self.versions = versions
        self._counts = counts
        self._index: tuple[list[Version], list[int] | None] | None = None

    def copy_counts(self) -> dict[Version, int]:
        """Return an independent tally in first-seen version order."""
        return self._counts.copy()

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
        """Sum weights within packaging's version intervals."""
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

        versions, prefix = index
        size = len(versions)
        total = 0
        for lower, upper in bounds:
            start = bisect_left if lower.inclusive else bisect_right
            stop = bisect_right if upper.inclusive else bisect_left
            low = 0 if lower.version is None else start(versions, lower.version)
            high = size if upper.version is None else stop(versions, upper.version)
            if high > low:
                total += high - low if prefix is None else prefix[high] - prefix[low]
        return total

    def _build_index(self) -> tuple[list[Version], list[int] | None]:
        """Sort versions and build cumulative weights for multi-record versions."""
        counts = self._counts
        # Native listings group counts newest first. Reversal preserves version and
        # weight alignment and lets the sort reuse the existing ascending run.
        versions = list(reversed(counts))
        if len(versions) == sum(counts.values()):
            versions.sort()
            return versions, None

        ordered = sorted(versions)
        weights: Iterator[int] = reversed(counts.values())
        if versions != ordered:
            weights = (
                count for _, count in sorted(zip(versions, weights, strict=True))
            )
        return ordered, [0, *accumulate(weights)]
