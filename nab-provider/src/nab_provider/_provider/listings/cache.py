"""Share prepared listing filters between compatible targets of one resolve."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_provider._provider.listings.candidate_views",
    "nab_provider._provider.listings.filtering",
)

from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from typing import TYPE_CHECKING

from .candidate_views import CandidatePreparation, CandidateView
from .filtering import parsed_version

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence

    from packaging.version import Version

    from ...index.files import DistFile
    from ...index.snapshot import FileFilterKey, FileFilterResult, ListingSnapshot
    from ...provider import Provider
    from ...stats import ProviderStats
    from ...targets.tags import TagSet
    from .diagnostics import BaseListingDiagnosis
    from .filtering import SharedListing

__all__ = ["ListingFilterCache", "get_listing_index"]


class _ReleaseSnapshot:
    """Keep release groups and their filters bound to one source listing."""

    __slots__ = ("files", "filters", "releases")

    def __init__(self, files: Sequence[DistFile]) -> None:
        self.files = files
        self.releases: dict[Version, list[DistFile]] = {}
        self.filters: dict[Version, ListingFilterCache] = {}

        # Group versions 1 and 1.0 together, retaining every artifact.
        for dist in files:
            version = parsed_version(dist.version)
            if version is not None:
                self.releases.setdefault(version, []).append(dist)


class _ListingFilters:
    """Prepared data for one package page and the index that supplied it."""

    __slots__ = (
        "diagnosed",
        "files",
        "filtered",
        "index_name",
        "prepared",
        "releases",
        "tagged",
    )

    def __init__(
        self, files: Sequence[DistFile] | None = None, index_name: str | None = None
    ) -> None:
        self.files = files
        self.index_name = index_name
        self.filtered: dict[
            str | None, tuple[list[tuple[Version, DistFile]], tuple[int, ...]]
        ] = {}
        self.prepared: tuple[SharedListing, tuple[int, ...]] | None = None
        self.diagnosed: dict[str | None, BaseListingDiagnosis] = {}
        self.tagged: dict[str | None, CandidatePreparation] = {}
        self.releases: _ReleaseSnapshot | None = None


# A nested read or a second thread can publish another page before tag ranking.
_listing_read: ContextVar[tuple[Provider, str, _ListingFilters] | None] = ContextVar(
    "listing_read", default=None
)


def get_listing_index(provider: Provider, package: str) -> str | None:
    """Read the index of the bound page, or the current page outside a read."""
    active = _listing_read.get()
    if active is not None:
        owner, name, page = active
        if owner is provider and name == package:
            return page.index_name

    return provider.coordinator.index.get_listing_index(package)


class ListingFilterCache:
    """Reuse the parts of filtering a listing that agree across targets.

    The cache belongs to providers sharing one coordinator and policy config.
    Each package page keeps these results:

    - Version parsing and distribution and cutoff checks across Python versions.
    - The pre-tag result for each Python version, shared by its platforms.
    - Candidate views for targets whose wheel tags admit the same files.

    A single-Python resolve skips the intermediate preparation pass. Each
    target still records the filter counters for its own view.
    """

    def __init__(self, pythons: int = 1, *, target_count: int = 1) -> None:
        """Share Python preparation and, for multiple targets, candidate views."""
        self.shares_pythons = pythons > 1
        self.shares_targets = target_count > 1

        self._pythons = pythons
        self._target_count = target_count

        self._pages: dict[str, _ListingFilters] = {}
        self._saved_views: dict[str, CandidateView] = {}

    def lookup_saved(
        self, package: str, source: ListingSnapshot, key: FileFilterKey, tags: TagSet
    ) -> tuple[FileFilterResult, CandidateView] | None:
        """Restore the current filter and reuse preparation for identical rows."""
        previous = self._saved_views.get(package)
        accepts = None if previous is None else partial(previous.wheels_fit, tags)
        saved = source.lookup(key, tags=tags, accepts=accepts)
        if saved is None:
            return None

        empty_versions = saved.counters.excluded_versions_no_compatible_wheel
        if (
            previous is not None
            and previous.empty_versions == empty_versions
            and previous.tag_exclusions is saved.tag_exclusions
            and previous.distributions is saved.files
        ):
            return saved, previous

        # Keep at most one projection per package. The next platform can have
        # a different wheel ranking even when it admits all the same files.
        view = CandidateView(saved.files, saved.tag_exclusions, empty_versions)
        self._saved_views[package] = view
        return saved, view

    @contextmanager
    def reading(
        self, provider: Provider, package: str, files: Sequence[DistFile]
    ) -> Generator[None, None, None]:
        """Use one page's data for every filter until the read finishes."""
        index_name = provider.coordinator.index.get_listing_index(package)
        page = self._pages.get(package)
        if page is None or page.files is not files or page.index_name != index_name:
            page = self._pages[package] = _ListingFilters(files, index_name)

        token = _listing_read.set((provider, package, page))
        try:
            yield
        finally:
            _listing_read.reset(token)

    def _page(self, package: str) -> _ListingFilters:
        active = _listing_read.get()
        if active is not None:
            provider, name, bound = active
            if name == package and provider.listing_filter_cache is self:
                return bound

        # The cache methods can also be called directly, outside a provider read.
        page = self._pages.get(package)
        if page is None:
            page = self._pages[package] = _ListingFilters()
        return page

    def selected_release(
        self, package: str, files: Sequence[DistFile], version: Version
    ) -> tuple[Sequence[DistFile], ListingFilterCache]:
        """Return a complete release and a filter bound to this exact snapshot."""
        # Replacing a listing invalidates its release groups and prepared views.
        page = self._page(package)
        snapshot = page.releases
        if snapshot is None or snapshot.files is not files:
            snapshot = _ReleaseSnapshot(files)
            page.releases = snapshot

        # Restricted preparation must stay separate from ordinary search.
        cache = snapshot.filters.get(version)
        if cache is None:
            cache = ListingFilterCache(self._pythons, target_count=self._target_count)
            snapshot.filters[version] = cache

        return snapshot.releases.get(version, ()), cache

    def filtered(
        self,
        package: str,
        python_version: str | None,
        stats: ProviderStats,
        compute: Callable[[], list[tuple[Version, DistFile]]],
    ) -> list[tuple[Version, DistFile]]:
        """Return the filter result for ``package``, running ``compute`` once.

        A memo hit replays the counters the filter raised onto ``stats``, so
        every target still reports the files it would have walked.
        """
        entries = self._page(package).filtered
        entry = entries.get(python_version)
        if entry is not None:
            result, delta = entry
            stats.replay(delta)
            return list(result)

        before = stats.snapshot()
        result = compute()

        entries[python_version] = (list(result), stats.increments_since(before))
        return result

    def tagged(
        self, package: str, python_version: str | None, tags: TagSet
    ) -> CandidateView:
        """Project the cache-owned base snapshot through this target's tags."""
        page = self._page(package)
        by_python = page.tagged
        prepared = by_python.get(python_version)
        if prepared is None:
            records = page.filtered[python_version][0]
            previous = next(reversed(by_python.values()), None)
            prepared = (
                previous
                if previous is not None and previous.matches_records(records)
                else CandidatePreparation(records)
            )
            by_python[python_version] = prepared
        return prepared.for_tags(tags)

    def prepared(
        self,
        package: str,
        stats: ProviderStats,
        compute: Callable[[], SharedListing],
    ) -> SharedListing:
        """Return the Python-invariant filter half, running ``compute`` once.

        Keyed by package alone, so every Python of a matrix shares one
        result.  A hit replays that pass's counters onto ``stats`` the way
        :meth:`filtered` does, and the caller must treat the result as
        read-only, since the other Pythons hold it too.
        """
        page = self._page(package)
        entry = page.prepared
        if entry is not None:
            result, delta = entry
            stats.replay(delta)
            return result

        before = stats.snapshot()
        result = compute()

        page.prepared = (result, stats.increments_since(before))
        return result

    def diagnosed(
        self,
        package: str,
        python_version: str | None,
        compute: Callable[[], BaseListingDiagnosis],
    ) -> BaseListingDiagnosis:
        """Return the diagnosis walk's base pass, running ``compute`` once.

        The diagnosis uses the same listing, policy and target Python as
        :meth:`filtered`. All platforms for that Python share the result.

        The walk's caller restores the counters after a cache miss. Treat
        the shared result as read-only.
        """
        entries = self._page(package).diagnosed
        entry = entries.get(python_version)
        if entry is None:
            entry = compute()
            entries[python_version] = entry
        return entry
