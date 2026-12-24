"""Operation-scoped candidate preparation without metadata or solver state."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_provider._provider.listings.record_counts",
    "nab_provider.index.files",
    "nab_provider.targets.tags",
)

import sys
from itertools import compress
from operator import is_
from typing import TYPE_CHECKING

from packaging.ranges import VersionRange

from ...index.files import WheelFile
from ...targets.tags import parse_wheel_tag_set
from .record_counts import RecordCounter

if TYPE_CHECKING:
    from collections.abc import Sequence

    from packaging.tags import Tag
    from packaging.version import Version

    from ...index.files import DistFile
    from ...index.snapshot import FileFilterResult
    from ...targets.tags import TagSet


_GROUP_CODEPOINT_MAX = sys.maxunicode


def same_rows(
    rows: Sequence[tuple[Version, DistFile]],
    other: Sequence[tuple[Version, DistFile]],
) -> bool:
    """Match row objects in order without invoking record equality."""
    return len(rows) == len(other) and all(map(is_, rows, other))


def version_counts(rows: Sequence[tuple[Version, DistFile]]) -> dict[Version, int]:
    """Count files in first-seen version order."""
    counts: dict[Version, int] = {}
    for version, _ in rows:
        counts[version] = counts.get(version, 0) + 1
    return counts


class CandidateView:
    """One exact tag-admission projection of a prepared listing."""

    __slots__ = (
        "_groups",
        "_last_matching",
        "_record_counter",
        "distributions",
        "empty_versions",
        "tag_exclusions",
    )

    _record_counter: RecordCounter | None
    _last_matching: tuple[VersionRange, int] | None

    def __init__(
        self,
        distributions: Sequence[tuple[Version, DistFile]],
        tag_exclusions: Sequence[tuple[Version, int]],
        empty_versions: int,
    ) -> None:
        """Retain one projection and initialize its derived count views."""
        self.distributions = tuple(distributions)
        self.tag_exclusions = tuple(tag_exclusions)
        self.empty_versions = empty_versions
        self._record_counter = None
        self._last_matching = None
        self._groups: tuple[frozenset[Tag] | None, ...] | None = None

    def wheels_fit(self, tags: TagSet, saved: FileFilterResult) -> bool:
        """Check the current target once per distinct group of wheel tags."""
        if self.distributions is not saved.files:
            return saved.wheels_fit(tags)

        if self._groups is None:
            self._groups = tuple(
                dict.fromkeys(
                    parse_wheel_tag_set(file.filename)
                    for _, file in self.distributions
                    if isinstance(file, WheelFile)
                )
            )

        return all(
            group is not None and tags.accepts_tags(group) for group in self._groups
        )

    def record_counter(self) -> RecordCounter:
        """Share the tally between priority queries and version selection."""
        if self._record_counter is None:
            counts = version_counts(self.distributions)
            self._record_counter = RecordCounter(counts.keys(), counts)
        return self._record_counter

    def count_matching(self, version_range: VersionRange) -> int:
        """Count the view's records, reusing its last exact range query."""
        # A subclass can override filter while comparing equal to a native range.
        if type(version_range) is not VersionRange:
            return self.record_counter().count(version_range)

        previous = self._last_matching
        if previous is not None and version_range == previous[0]:
            return previous[1]

        count = self.record_counter().count(version_range)
        self._last_matching = (version_range, count)
        return count


class CandidatePreparation:
    """Group a fixed pre-tag listing once, then project actual target tags."""

    __slots__ = ("_codes", "_groups", "_rows", "_runs", "_views")

    def __init__(self, distributions: Sequence[tuple[Version, DistFile]]) -> None:
        """Classify the cache-owned snapshot without evaluating metadata."""
        rows = tuple(distributions)
        groups: dict[frozenset[Tag] | None, int] = {}
        group_ids: list[int] = []
        for pair in rows:
            _, dist = pair
            if isinstance(dist, WheelFile):
                group = groups.setdefault(
                    parse_wheel_tag_set(dist.filename), len(groups) + 1
                )
                group_ids.append(group)
            else:
                group_ids.append(0)

        self._groups = tuple(groups)
        self._rows = rows
        # One code point per group; retain integer IDs beyond Unicode's capacity.
        self._codes = (
            "".join(map(chr, group_ids))
            if len(groups) <= _GROUP_CODEPOINT_MAX
            else tuple(group_ids)
        )
        self._runs: tuple[tuple[Version, int, int], ...] | None = None
        self._views: dict[tuple[bool, ...], CandidateView] = {}

    def matches_records(
        self, distributions: Sequence[tuple[Version, DistFile]]
    ) -> bool:
        """Match the same row objects in order, without record equality callbacks."""
        return same_rows(distributions, self._rows)

    def for_tags(self, tags: TagSet) -> CandidateView:
        """Reuse a view only when every tag group has the same admission answer."""
        signature = tuple(
            group is not None and tags.accepts_tags(group) for group in self._groups
        )
        view = self._views.get(signature)
        if view is None:
            view = self._project(signature)
            self._views[signature] = view
        return view

    def _version_runs(self) -> tuple[tuple[Version, int, int], ...]:
        """Cache version-object runs in a nonempty snapshot with rejected rows."""
        if self._runs is None:
            runs: list[tuple[Version, int, int]] = []
            previous = self._rows[0][0]
            start = 0
            for index, (version, _) in enumerate(self._rows):
                if version is not previous:
                    runs.append((previous, start, index))
                    previous, start = version, index
            runs.append((previous, start, len(self._rows)))
            self._runs = tuple(runs)
        return self._runs

    def _project(self, accepted: tuple[bool, ...]) -> CandidateView:
        """Project original rows and retain the same diagnostic deltas."""
        if all(accepted):
            return CandidateView(self._rows, [], 0)

        # Code zero keeps sdists without consulting wheel tags.
        if isinstance(self._codes, str):
            table = {index + 1: int(value) for index, value in enumerate(accepted)}
            table[0] = 1
            mask = self._codes.translate(table).encode("ascii")
        else:
            mask = bytes(group == 0 or accepted[group - 1] for group in self._codes)

        result = tuple(compress(self._rows, mask))

        exclusions: list[tuple[Version, int]] = []
        rejected: set[Version] = set()
        kept: set[Version] = set()
        for version, start, stop in self._version_runs():
            accepted_count = mask.count(b"\1", start, stop)
            refused_count = stop - start - accepted_count
            if accepted_count:
                kept.add(version)
            if refused_count:
                rejected.add(version)
                if exclusions and exclusions[-1][0] is version:
                    exclusions[-1] = (version, exclusions[-1][1] + refused_count)
                else:
                    exclusions.append((version, refused_count))

        return CandidateView(result, exclusions, len(rejected - kept))
