"""Counters for provider work and for replaying shared listing filters."""

from __future__ import annotations

import operator

from nab_candidates.records import Record

from .index.snapshot import FileFilterCounts

__all__ = ["ProviderStats"]


class ProviderStats(Record):
    """Counters describing what the provider did during a resolve.

    Complements :class:`nab_resolver.resolver.ResolverStats` by tracking the
    PyPI/wheel layer (listing fetches, metadata reads, filter rejections).
    Used by benchmarks to measure prefetch and look-ahead wins.
    """

    __match_args__ = (
        "listings_fetched",
        "metadata_fetched",
        "sdist_pkg_info_fetched",
        "wheel_metadata_range_fetched",
        "wheel_metadata_range_full_body",
        "wheel_metadata_range_unsupported",
        "wheel_metadata_range_missing",
        "distributions_seen",
        "wheels_seen",
        "sdists_seen",
        "excluded_by_python",
        "excluded_by_time",
        "excluded_by_dist_policy",
        "excluded_by_build_policy",
        "excluded_zip_sdists",
        "excluded_by_wheel_tags",
        "excluded_versions_no_compatible_wheel",
        "sdist_pyproject_fallbacks",
        "get_dependencies_calls",
        "choose_version_calls",
        "prioritize_calls",
        "look_ahead_rejections",
    )

    listings_fetched: int
    metadata_fetched: int
    sdist_pkg_info_fetched: int
    wheel_metadata_range_fetched: int
    wheel_metadata_range_full_body: int
    wheel_metadata_range_unsupported: int
    wheel_metadata_range_missing: int
    distributions_seen: int
    wheels_seen: int
    sdists_seen: int
    excluded_by_python: int
    excluded_by_time: int
    excluded_by_dist_policy: int
    excluded_by_build_policy: int
    excluded_zip_sdists: int
    excluded_by_wheel_tags: int
    excluded_versions_no_compatible_wheel: int
    sdist_pyproject_fallbacks: int
    get_dependencies_calls: int
    choose_version_calls: int
    prioritize_calls: int
    look_ahead_rejections: int

    def __init__(  # noqa: PLR0913 - One argument per record field.
        self,
        *,
        listings_fetched: int = 0,
        metadata_fetched: int = 0,
        sdist_pkg_info_fetched: int = 0,
        wheel_metadata_range_fetched: int = 0,
        wheel_metadata_range_full_body: int = 0,
        wheel_metadata_range_unsupported: int = 0,
        wheel_metadata_range_missing: int = 0,
        distributions_seen: int = 0,
        wheels_seen: int = 0,
        sdists_seen: int = 0,
        excluded_by_python: int = 0,
        excluded_by_time: int = 0,
        excluded_by_dist_policy: int = 0,
        excluded_by_build_policy: int = 0,
        excluded_zip_sdists: int = 0,
        excluded_by_wheel_tags: int = 0,
        excluded_versions_no_compatible_wheel: int = 0,
        sdist_pyproject_fallbacks: int = 0,
        get_dependencies_calls: int = 0,
        choose_version_calls: int = 0,
        prioritize_calls: int = 0,
        look_ahead_rejections: int = 0,
    ) -> None:
        """Initialize the counters for one resolution."""
        self.listings_fetched = listings_fetched
        self.metadata_fetched = metadata_fetched
        self.sdist_pkg_info_fetched = sdist_pkg_info_fetched
        self.wheel_metadata_range_fetched = wheel_metadata_range_fetched
        self.wheel_metadata_range_full_body = wheel_metadata_range_full_body
        self.wheel_metadata_range_unsupported = wheel_metadata_range_unsupported
        self.wheel_metadata_range_missing = wheel_metadata_range_missing
        self.distributions_seen = distributions_seen
        self.wheels_seen = wheels_seen
        self.sdists_seen = sdists_seen
        self.excluded_by_python = excluded_by_python
        self.excluded_by_time = excluded_by_time
        self.excluded_by_dist_policy = excluded_by_dist_policy
        self.excluded_by_build_policy = excluded_by_build_policy
        self.excluded_zip_sdists = excluded_zip_sdists
        self.excluded_by_wheel_tags = excluded_by_wheel_tags
        self.excluded_versions_no_compatible_wheel = (
            excluded_versions_no_compatible_wheel
        )
        self.sdist_pyproject_fallbacks = sdist_pyproject_fallbacks
        self.get_dependencies_calls = get_dependencies_calls
        self.choose_version_calls = choose_version_calls
        self.prioritize_calls = prioritize_calls
        self.look_ahead_rejections = look_ahead_rejections

    def snapshot(self) -> tuple[int, ...]:
        """Save the current values before running a listing pass."""
        # Replay and restore consume these fields in __match_args__ order.
        return (
            self.listings_fetched,
            self.metadata_fetched,
            self.sdist_pkg_info_fetched,
            self.wheel_metadata_range_fetched,
            self.wheel_metadata_range_full_body,
            self.wheel_metadata_range_unsupported,
            self.wheel_metadata_range_missing,
            self.distributions_seen,
            self.wheels_seen,
            self.sdists_seen,
            self.excluded_by_python,
            self.excluded_by_time,
            self.excluded_by_dist_policy,
            self.excluded_by_build_policy,
            self.excluded_zip_sdists,
            self.excluded_by_wheel_tags,
            self.excluded_versions_no_compatible_wheel,
            self.sdist_pyproject_fallbacks,
            self.get_dependencies_calls,
            self.choose_version_calls,
            self.prioritize_calls,
            self.look_ahead_rejections,
        )

    def increments_since(self, before: tuple[int, ...]) -> tuple[int, ...]:
        """Return the counter changes attributable to the intervening work."""
        return tuple(map(operator.sub, self.snapshot(), before))

    def replay(self, increments: tuple[int, ...]) -> None:
        """Attribute a shared listing pass to the target using its result."""
        self._add_counts(ProviderStats.__match_args__, increments)

    def restore(self, before: tuple[int, ...]) -> None:
        """Discard the work of walking a listing for a diagnostic."""
        for name, count in zip(ProviderStats.__match_args__, before, strict=True):
            setattr(self, name, count)

    def accumulate_into(self, total: ProviderStats) -> None:
        """Include a temporary provider's work in the provider that owns the search."""
        total.replay(self.snapshot())

    def snapshot_file_filter(self) -> tuple[int, ...]:
        """Save the counters that a reused artifact view must reproduce."""
        # Keep this order aligned with the fields replay_file_filter reads.
        return (
            self.distributions_seen,
            self.wheels_seen,
            self.sdists_seen,
            self.excluded_by_dist_policy,
            self.excluded_by_python,
            self.excluded_by_time,
            self.excluded_zip_sdists,
            self.excluded_by_wheel_tags,
            self.excluded_versions_no_compatible_wheel,
        )

    def file_filter_increments_since(self, before: tuple[int, ...]) -> FileFilterCounts:
        """Capture the counters to store with a prepared artifact view."""
        after = self.snapshot_file_filter()
        return FileFilterCounts(
            *(new - old for old, new in zip(before, after, strict=True))
        )

    def replay_file_filter(self, counts: FileFilterCounts) -> None:
        """Apply the counters stored with a prepared artifact view."""
        self._add_counts(FileFilterCounts._fields, counts)

    def _add_counts(self, fields: tuple[str, ...], counts: tuple[int, ...]) -> None:
        for name, count in zip(fields, counts, strict=True):
            if count:
                setattr(self, name, getattr(self, name) + count)
