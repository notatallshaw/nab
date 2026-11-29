"""Index-backed provider for nab-resolver.

Fetches package metadata on demand through a
:class:`~nab_provider.fetch_port.FetchPort`, converting PEP 440/508 types
into nab-resolver Range types.
"""

from __future__ import annotations

__lazy_modules__ = (
    "bisect",
    "collections",
    "itertools",
    "nab_provider._provider.candidate_views",
    "nab_provider._provider.record_counts",
    "nab_provider.conflict_kind",
    "nab_provider.declarations",
    "nab_provider.environment",
    "nab_provider.errors",
    "nab_provider.extra_keys",
    "nab_provider.fetch_port",
    "nab_provider.metadata",
    "nab_provider.preference",
    "nab_provider.ranges",
    "nab_provider.records",
    "nab_provider.vcs_admission",
    "nab_provider.yank_candidates",
    "nab_resolver.diagnostics",
    "packaging.markers",
    "packaging.specifiers",
    "packaging.utils",
)

import bisect
import logging
import operator
from collections import defaultdict, deque
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from enum import Enum
from itertools import chain, islice
from types import MappingProxyType
from typing import TYPE_CHECKING, TypeVar, cast

from packaging.markers import prepare_environment
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

from nab_resolver import priority as decision_priority
from nab_resolver.diagnostics import DiagnosticMessage, Suggestion
from nab_resolver.root import ROOT
from nab_resolver.types import IncompatibilityCause

from ._provider import extras as _extras
from ._provider import listing as _listing
from ._provider import listing_diagnosis as _diagnosis
from ._provider import lookahead as _lookahead
from ._provider import metadata_resolver as _metadata_resolver
from ._provider import priority as _priority
from ._provider import sources as _sources
from ._provider.candidate_views import CandidatePreparation, CandidateView
from ._provider.record_counts import RecordCounter
from .conflict_kind import EMPTY_MEMBERSHIP_SETS
from .declarations import DependencyDeclaration
from .environment import host_environment
from .errors import (
    ForeignMetadataError,
    IncompatiblePythonError,
    IndexAccessError,
    InvalidUploadTimeError,
    MalformedSimpleResponseError,
    MetadataError,
    MetadataHashMismatchError,
    MissingExtraError,
    OverrideConflictError,
    SdistHashMismatchError,
    SiblingMetadataDivergenceError,
    SourceBuildPolicyError,
    SourceNameMismatchError,
    UnserveableUrlError,
    UnsupportedSdistError,
    WheelHashMismatchError,
    YankAdmissionRequiredError,
)
from .extra_keys import join_extra, split_extra
from .fetch_port import (
    MetadataArtifactHints,
    MetadataPrefetchAdmission,
    MetadataPrefetchDeferral,
    MetadataPrefetchHints,
)
from .metadata import WheelMetadata
from .policy import (
    ArchiveSource,
    BuildPolicy,
    DecisionOrder,
    DistPolicy,
    ExtrasMode,
    LocalSource,
    MetadataPolicy,
    ResolutionStrategy,
    SourceRequest,
    VcsSource,
)
from .preference import UnavailableMetadataError
from .ranges import VersionRange, narrow_over_listing, require_version_range
from .records import DistFile, SdistFile, WheelFile
from .store import FileFilterCounts, FileFilterKey, FileFilterResult, ListingSnapshot
from .value import Record, field_names
from .vcs_admission import (
    UnsupportedVcsError,
    VcsConfig,
    VcsPolicy,
)
from .yank_candidates import is_pin

if TYPE_CHECKING:
    from collections.abc import (
        Callable,
        Collection,
        Generator,
        Iterable,
        Iterator,
        Mapping,
        Sequence,
    )
    from contextlib import AbstractContextManager
    from datetime import datetime
    from pathlib import Path

    from packaging.markers import Marker
    from packaging.requirements import Requirement
    from packaging.version import Version

    from nab_resolver.types import Incompatibility, RangeProtocol

    from .diagnostics import Diagnostic
    from .fetch_port import FetchPort, Waitable
    from .overrides import IndexOverride, PackageOverride
    from .policy import ArchiveMaterializations
    from .ranges import DisplayNarrowing
    from .store import WheelMetadataContext
    from .tags import TagSet
    from .target import ResolveTarget

__all__ = [
    "ArchiveSource",
    "BuildPolicy",
    "DecisionOrder",
    "DistFile",
    "DistPolicy",
    "ExtrasMode",
    "ForeignMetadataError",
    "IncompatiblePythonError",
    "InvalidUploadTimeError",
    "ListingFilterCache",
    "LocalSource",
    "MetadataError",
    "MetadataPolicy",
    "MissingExtraError",
    "Provider",
    "ProviderStats",
    "ResolutionStrategy",
    "SiblingMetadataDivergenceError",
    "SourceNameMismatchError",
    "UnsupportedSdistError",
    "UnsupportedVcsError",
    "VcsConfig",
    "VcsPolicy",
    "VcsSource",
    "join_extra",
    "split_extra",
]


logger = logging.getLogger(__name__)

_PolicyValue = TypeVar("_PolicyValue")


def _candidate_errors(*additional: type[Exception]) -> tuple[type[Exception], ...]:
    """Return the errors that can rule out a probed candidate."""
    return (
        MetadataHashMismatchError,
        SdistHashMismatchError,
        WheelHashMismatchError,
        UnsupportedVcsError,
        InvalidUploadTimeError,
        OverrideConflictError,
        SiblingMetadataDivergenceError,
        NotImplementedError,
        MalformedSimpleResponseError,
        UnserveableUrlError,
        *additional,
    )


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


_STAT_FIELDS = field_names(ProviderStats)

# Every counter of a ProviderStats, in _STAT_FIELDS order.
_counters = operator.attrgetter(*_STAT_FIELDS)
_file_filter_counts = operator.attrgetter(*FileFilterCounts._fields)


def _replay(
    stats: ProviderStats, delta: tuple[int, ...], fields: tuple[str, ...] = _STAT_FIELDS
) -> None:
    """Add the counters a memoised pass raised to ``stats``."""
    for name, count in zip(fields, delta, strict=True):
        if count:
            setattr(stats, name, getattr(stats, name) + count)


def _dependency_declaration(
    parent_name: str, requirement: Requirement, parent_extras: Iterable[str]
) -> DependencyDeclaration:
    """Detach an active requirement and its matching parent extras from metadata."""
    return DependencyDeclaration(
        requirement_text=str(requirement),
        dependency_specifier=str(requirement.specifier),
        parent_name=canonicalize_name(parent_name),
        dependency_name=canonicalize_name(requirement.name),
        dependency_extras=tuple(
            sorted({canonicalize_name(extra) for extra in requirement.extras})
        ),
        requirement_condition=None
        if requirement.marker is None
        else str(requirement.marker),
        required_for_parent_extras=tuple(sorted(parent_extras)),
    )


def _since(before: tuple[int, ...], stats: ProviderStats) -> tuple[int, ...]:
    """Return how far each counter of ``stats`` rose since ``before``."""
    return tuple(map(operator.sub, _counters(stats), before))


def _restore(stats: ProviderStats, before: tuple[int, ...]) -> None:
    """Take back every counter a bracketed pass bumped on ``stats``."""
    _replay(stats, tuple(map(operator.sub, before, _counters(stats))))


class _ReleaseSnapshot:
    """Keep release groups and their filters bound to one source listing."""

    __slots__ = ("files", "filters", "releases")

    def __init__(self, files: Sequence[DistFile]) -> None:
        self.files = files
        self.releases: dict[Version, list[DistFile]] = {}
        self.filters: dict[Version, ListingFilterCache] = {}

        # Group versions 1 and 1.0 together, retaining every artifact.
        for dist in files:
            version = _listing.parsed_version(dist.version)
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
        self.prepared: tuple[_listing.SharedListing, tuple[int, ...]] | None = None
        self.diagnosed: dict[str | None, _diagnosis.BaseListingDiagnosis] = {}
        self.tagged: dict[str | None, CandidatePreparation] = {}
        self.releases: _ReleaseSnapshot | None = None


# A nested read or a second thread can publish another page before tag ranking.
_listing_read: ContextVar[tuple[Provider, str, _ListingFilters] | None] = ContextVar(
    "listing_read", default=None
)


class ListingFilterCache:
    """Base listing-filter results shared across the targets of one resolve.

    The pre-tag half of the listing filter (see
    :func:`nab_provider._provider.listing.base_distributions`) reads the
    listing's files, the policy config, and the target Python, and has no
    platform axis, so targets that differ only by platform recompute an
    identical list. Memoising it per (package, Python) shares that preparation.
    Multiple targets also share candidate views when their actual wheel-tag
    admission answers agree.
    Pre-tag snapshots with the same row objects in the same order also share
    tag preparation across Pythons.

    Most of that half reads no Python either: the version parse, the
    dist-policy exclusion and the upload cutoff reach the same answer for
    every Python of a matrix, and only the Requires-Python drop differs.
    When the resolve spans more than one Python, :attr:`shares_pythons` is
    set and :meth:`prepared` memoises that inner pass per package, so a
    three-Python matrix walks each listing's files once rather than three
    times.  The memo also holds the cutoff verdicts: the first target to
    get a file past Requires-Python takes its verdict and the rest read it
    back, while counting the drop stays per target.  A one-Python resolve
    has nothing to share and skips the split, since materialising the
    intermediate list would cost it a pass it does not get back.

    One instance is only valid across providers that share a coordinator
    and a policy config, as the targets of one resolve do.
    """

    def __init__(self, pythons: int = 1, *, target_count: int = 1) -> None:
        """Share Python preparation and, for multiple targets, candidate views."""
        self.shares_pythons = pythons > 1
        self.shares_targets = target_count > 1

        self._pythons = pythons
        self._target_count = target_count

        self._pages: dict[str, _ListingFilters] = {}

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
            _replay(stats, delta)
            return list(result)

        before = _counters(stats)
        result = compute()

        entries[python_version] = (list(result), _since(before, stats))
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
        compute: Callable[[], _listing.SharedListing],
    ) -> _listing.SharedListing:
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
            _replay(stats, delta)
            return result

        before = _counters(stats)
        result = compute()

        page.prepared = (result, _since(before, stats))
        return result

    def diagnosed(
        self,
        package: str,
        python_version: str | None,
        compute: Callable[[], _diagnosis.BaseListingDiagnosis],
    ) -> _diagnosis.BaseListingDiagnosis:
        """Return the diagnosis walk's base pass, running ``compute`` once.

        Keyed the way :meth:`filtered` is, because the rungs the walk shares
        with the filter's base pass read the same three inputs: the listing,
        the policy config and the target Python.  A matrix whose tuples
        differ only by platform therefore attributes each listing once per
        Python rather than once per failing tuple.

        No counters are replayed: the walk's caller brackets and restores
        every counter its predicates bump, so a hit and a miss leave the
        same totals behind.  The result is held by every target that shares
        the memo, so callers must treat it as read-only.
        """
        entries = self._page(package).diagnosed
        entry = entries.get(python_version)
        if entry is None:
            entry = compute()
            entries[python_version] = entry
        return entry


class _PreferredReleaseTrial:
    """Select the listing and cache to use while checking a saved model."""

    __slots__ = ("cache", "releases", "unchanged_only", "unrestricted_packages")

    def __init__(
        self,
        releases: dict[str, Version],
        cache: ListingFilterCache,
        *,
        unchanged_only: bool,
    ) -> None:
        self.releases = releases
        self.cache = cache
        self.unchanged_only = unchanged_only
        self.unrestricted_packages: set[str] = set()

    def select(
        self,
        provider: Provider,
        package: str,
        files: Sequence[DistFile],
        *,
        has_withdrawals: bool,
    ) -> tuple[Sequence[DistFile], ListingFilterCache | None]:
        """Keep alternatives available when a withdrawal or a forced change matters."""
        if self.needs_all_releases(provider, package, has_withdrawals=has_withdrawals):
            return files, self.cache

        preferred = self.releases.get(package)
        if preferred is None:
            # A complete preferred model cannot introduce an unknown package.
            return (), None

        release, restricted = self.cache.selected_release(package, files, preferred)
        if self.unchanged_only and any(file.yanked for file in release):
            return files, self.cache

        return release, restricted

    def needs_all_releases(
        self, provider: Provider, package: str, *, has_withdrawals: bool
    ) -> bool:
        """Keep alternatives available for a withdrawal or a forced change."""
        preferred = self.releases.get(package)
        withdrawals_matter = has_withdrawals and (
            not self.unchanged_only or (package, preferred) in provider.yanked_versions
        )
        if withdrawals_matter and not provider.has_overrides:
            required = provider.root_requirements.get(package)
            if (
                required is not None
                and preferred is not None
                and required.contains(preferred, prereleases=True)
            ):
                # Historical withdrawals outside the root cannot affect admission.
                withdrawals_matter = any(
                    name == package and required.contains(version, prereleases=True)
                    for name, version in provider.yanked_versions
                )
        return withdrawals_matter or package in self.unrestricted_packages


# Sentinel for "this override does not set the field".  Distinct from
# ``None``, which is a real value (a disabled upload-time cutoff).
class _Unset(Enum):
    FIELD = "unset"


def _unset_if_none(value: _PolicyValue | None) -> _PolicyValue | _Unset:
    """Map ``None`` to ``_Unset.FIELD``, retaining other values."""
    if value is None:
        return _Unset.FIELD
    return value


def _uploaded_prior_to_value(
    override: PackageOverride | IndexOverride,
) -> datetime | _Unset | None:
    """Upload-time value: a datetime, ``None`` (disabled), or ``_Unset.FIELD``."""
    if override.uploaded_prior_to is not None:
        return override.uploaded_prior_to
    if override.uploaded_prior_to_disabled:
        return None
    return _Unset.FIELD


def _build_policy_value(
    override: PackageOverride | IndexOverride,
) -> BuildPolicy | _Unset:
    """Read the build setting shared by index and package overrides."""
    return _unset_if_none(override.build_policy)


def _dist_policy_value(
    override: PackageOverride | IndexOverride,
) -> DistPolicy | _Unset:
    """Dist-policy value: a :class:`DistPolicy`, or ``_Unset.FIELD`` when unset."""
    return _unset_if_none(override.dist_policy)


def _metadata_policy_value(
    override: PackageOverride | IndexOverride,
) -> MetadataPolicy | _Unset:
    """Metadata policy value, retaining an explicitly selected default."""
    return _unset_if_none(override.metadata_policy)


def _allow_zip_sdists_value(override: PackageOverride | IndexOverride) -> bool | _Unset:
    """ZIP admission value, preserving an explicit refusal."""
    return _unset_if_none(override.allow_zip_sdists)


def _assume_universal_deps_value(
    override: PackageOverride | IndexOverride,
) -> bool | _Unset:
    """Read the cross-target assertion, preserving an explicit refusal."""
    return _unset_if_none(override.assume_universal_deps)


def _assume_consistent_metadata_value(
    override: PackageOverride | IndexOverride,
) -> bool | _Unset:
    """Read the release-wide metadata assumption, preserving an explicit refusal."""
    return _unset_if_none(override.assume_consistent_metadata)


def _cache_built_metadata_value(
    override: PackageOverride | IndexOverride,
) -> bool | _Unset:
    return _unset_if_none(override.cache_built_metadata)


# What each field a remedy can name is read with, so the layer lookup and
# the effective value read the same surfaces the same way.
_SOURCE_VALUES: dict[str, Callable[[PackageOverride | IndexOverride], object]] = {
    "uploaded-prior-to": _uploaded_prior_to_value,
    "dist-policy": _dist_policy_value,
    "metadata-policy": _metadata_policy_value,
    "allow-zip-sdists": _allow_zip_sdists_value,
    "assume-universal-deps": _assume_universal_deps_value,
    "assume-consistent-metadata": _assume_consistent_metadata_value,
    "build-policy": _build_policy_value,
}


def _declared_ranges(
    recorded: _lookahead.DepRangeUnion,
) -> tuple[RangeProtocol[Version], ...]:
    """Return the ranges a blocker's rejected candidates declared on it.

    Stating them one by one keeps the line spellable where their union is
    not; a group that recorded no range falls back to its union.
    """
    return recorded.declared or (recorded.union,)


def _prefetch_filter(ranges: list[VersionRange]) -> Callable[[str], bool]:
    """Keep each declared range's admission policy in the listing callback."""
    if len(ranges) == 1:
        return ranges[0].__contains__

    return lambda version: all(version in bounds for bounds in ranges)


class Provider:
    """Lazy index-backed provider for nab-resolver.

    Fetches version lists and metadata through ``coordinator``, the
    port the host supplies; nab's own implementation submits them to a
    background asyncio loop, so transitive deps land during resolution.

    ``target`` is the environment the resolve is for: its markers filter
    every dependency, its Python filters candidates by Requires-Python,
    and its wheel tags filter candidates by PEP 425 compatibility, so a
    version whose only wheels the target cannot install is a version the
    resolver never sees.  Left unset, markers evaluate against the host
    and neither filter runs, since nothing has said which machine the
    resolve targets.

    ``constraints`` are the user's version bounds, keyed by package name;
    a lookup under an extras proxy's ``name[extra]`` key answers with the
    base's bound.  The provider reads them when deciding whether a missing
    root extra is worth reporting.

    ``preferences`` are versions another resolve already decided, tried
    first when they are usable here.  A multi-target resolve passes the
    pins of an already-resolved target, which aligns the matrix on one
    version where every target can take it.  A package the strategy wants
    lowest for ignores the preference and takes its own floor.

    ``listing_filter_cache`` shares prepared candidate data for the
    listing filter with the other targets of the same resolve; see
    :class:`ListingFilterCache`.

    ``decision_order`` chooses whether the decision scan may rank a
    package on whether its listing has landed yet.  See
    :meth:`settled_listing`.

    ``defer_yanked`` retains withdrawn candidates for a caller that resolves
    their admission. It does not permit metadata preparation by itself.
    Like dist policy, this setting must agree across a shared listing filter cache.

    ``release_refused_wheels`` lets the wheel-tag filter drop the payload
    of the wheels it refuses
    (:func:`nab_provider.records.release_wheel_payload`).  Only the caller
    that builds the providers knows whether that is safe: pass it when no
    other reader of this coordinator's listings needs the URL, hashes or
    sidecar of a wheel these tags refuse.
    """

    # Declared in ``_provider.listing``; the scan reads it off the instance.
    PREFETCH_BATCH: int = _listing.PREFETCH_BATCH

    # Batches kept fetching during the previous batch's await in
    # ``choose_version``.  Depth>=2 reordered listing arrivals and
    # destabilised hard scenarios.
    PREFETCH_DEPTH: int = 1

    # Versions front-loaded at the top of the pipelined scan, so a walk
    # that runs past the first ``PREFETCH_BATCH`` hits cache instead of one
    # RTT per visit.  The scan only starts once the first candidate is
    # rejected, so accepting that candidate costs nothing.
    DEEP_PREFETCH_COUNT: int = 64

    # Per-call cap on decision-aware look-ahead rejections so tight version
    # clusters do not emit a flood of redundant grouped binary clauses.
    _BROAD_LA_REJECT_CAP: int = 64

    # When the scan accumulates this many rejections, all sharing the same
    # ``(blocker_pkg, blocker_version)`` (no range/root/metadata blocks),
    # abandon look-ahead for this scan: drop its pending clauses, return
    # the first candidate unchecked, and let the resolver decide it.
    # ``get_dependencies`` will then add the real dep-range clause, which
    # pubgrub's conflict resolution can use to back-jump the offending
    # blocker decision.  Look-ahead's grouped binary clauses are too narrow
    # to drive that back-jump on their own
    # (``docs/analysis/nab_lookahead_monolithic_backjump.md``).
    #
    # Set low because the trigger is conservative: a unique
    # ``(blocker_pkg, blocker_version)`` repeating across every rejection
    # is already a strong signal.
    _LOOKAHEAD_ABORT_THRESHOLD = 4

    # Max force-backtracks one blocker can drive per resolution.
    # One-shot misses sustained culprits; unlimited oscillates on
    # blockers that are also the right pin.
    _MAX_FORCE_BACKTRACKS_PER_PKG = 3

    TIER_AFFECTED = decision_priority.TIER_AFFECTED
    TIER_NORMAL = decision_priority.TIER_NORMAL
    TIER_CULPRIT = decision_priority.TIER_CULPRIT
    CONFLICT_THRESHOLD = decision_priority.CONFLICT_THRESHOLD
    CULPRIT_DEMOTE_THRESHOLD = decision_priority.CULPRIT_DEMOTE_THRESHOLD

    # A preparation provider can read the candidate before its admitting pin is known.
    # The final provider records the declarations for each selected release.
    yank_admissions: Mapping[tuple[str, Version], tuple[str, ...]] = MappingProxyType(
        {}
    )
    yanked_versions: frozenset[tuple[str, Version]] = frozenset()

    def __init__(  # noqa: PLR0913, PLR0915, PLR0917 - resolver config is wide; bundling all flags into one bag is worse for callers
        self,
        coordinator: FetchPort,
        target: ResolveTarget | None = None,
        root_requirements: dict[str, VersionRange] | None = None,
        uploaded_prior_to: datetime | None = None,
        extras_mode: ExtrasMode = ExtrasMode.ERROR_USER,
        root_extras: set[tuple[str, str]] | None = None,
        dist_policy: DistPolicy = DistPolicy.WHEEL_OR_SDIST,
        metadata_policy: MetadataPolicy = MetadataPolicy.MATCH_ARTIFACT,
        build_policy: BuildPolicy = BuildPolicy.BUILD_LOCAL,
        package_overrides: Sequence[PackageOverride] = (),
        index_overrides: Mapping[str, IndexOverride] | None = None,
        vcs_config: VcsConfig | None = None,
        local_sources: list[LocalSource] | None = None,
        vcs_sources: list[VcsSource] | None = None,
        vcs_cache_dir: Path | None = None,
        archive_sources: list[ArchiveSource] | None = None,
        archive_cache_dir: Path | None = None,
        resolution_strategy: ResolutionStrategy | str = ResolutionStrategy.HIGHEST,
        direct_packages: frozenset[str] | None = None,
        preferences: Mapping[str, Version] | None = None,
        listing_filter_cache: ListingFilterCache | None = None,
        *,
        archive_materializations: ArchiveMaterializations | None = None,
        constraints: Mapping[str, VersionRange] | None = None,
        defer_sdist_python_to_install: bool = False,
        trust_unverified_sdist_deps: bool = False,
        assume_universal_deps: bool = False,
        assume_consistent_metadata: bool = False,
        cache_built_metadata: bool = False,
        allow_zip_sdists: bool = False,
        decision_order: DecisionOrder = DecisionOrder.STABLE,
        release_refused_wheels: bool = False,
        defer_yanked: bool = False,
        lookahead_versions: int | None = None,
        root_metadata_versions: int | None = None,
    ) -> None:
        """Construct the provider; see the class docstring for parameters."""
        if isinstance(resolution_strategy, str):
            try:
                resolution_strategy = ResolutionStrategy(resolution_strategy)
            except ValueError as exc:
                valid = sorted(s.value for s in ResolutionStrategy)
                msg = (
                    f"resolution_strategy must be one of {valid!r};"
                    f" got {resolution_strategy!r}"
                )
                raise ValueError(msg) from exc

        if lookahead_versions is not None and lookahead_versions < 0:
            msg = "lookahead_versions must be non-negative"
            raise ValueError(msg)
        if root_metadata_versions is not None and root_metadata_versions < 0:
            msg = "root_metadata_versions must be non-negative"
            raise ValueError(msg)

        self._lookahead_versions = lookahead_versions
        self.root_metadata_versions = (
            _listing.PREFETCH_BATCH
            if root_metadata_versions is None
            else root_metadata_versions
        )

        self.coordinator = coordinator
        self.target = target
        self.uploaded_prior_to = uploaded_prior_to
        # The pre-tag half of the listing filter, shared with the other
        # targets of this resolve.  ``None`` computes it here instead.
        self.listing_filter_cache = listing_filter_cache

        self._preferred_trial: _PreferredReleaseTrial | None = None

        self.release_refused_wheels = release_refused_wheels
        self.defer_yanked = defer_yanked
        self._searching_live_blockers = False
        self._postponed_yank = False

        self.extras_mode = extras_mode
        self.root_extras = root_extras or set()
        self.dist_policy = dist_policy
        self.metadata_policy = metadata_policy
        self.build_policy = build_policy
        # Build environments check the built wheel before installation.
        self.defer_sdist_python_to_install = defer_sdist_python_to_install
        # Opt-out: trust a pre-2.2 sdist's PKG-INFO deps as final instead of
        # routing through the dynamic path. Off by default (strict PEP 643).
        self.trust_unverified_sdist_deps = trust_unverified_sdist_deps
        self.assume_universal_deps = assume_universal_deps
        self.assume_consistent_metadata = assume_consistent_metadata
        self.cache_built_metadata = cache_built_metadata

        # Keep listing-context tracking off the default path.
        consistency_declared = (
            assume_consistent_metadata
            or any(
                rule.assume_consistent_metadata is not None
                for rule in package_overrides
            )
            or (
                index_overrides is not None
                and any(
                    rule.assume_consistent_metadata is not None
                    for rule in index_overrides.values()
                )
            )
        )
        self.consistent_metadata_contexts: (
            dict[str, WheelMetadataContext | None] | None
        ) = {} if consistency_declared else None

        self.allow_zip_sdists = allow_zip_sdists
        self._resolution_strategy = resolution_strategy
        # The scan asks this once per package, so keep the answer.
        self.settle_listings = decision_order is DecisionOrder.STABLE
        self._direct_packages: frozenset[str] = direct_packages or frozenset()
        # Versions another target already decided, tried first when they are
        # usable here: uv-style cross-target alignment ("target A picked numpy
        # 2.2.6, ask target B to try 2.2.6 first").  Keyed canonically, to
        # match the provider's own naming scheme.
        self._preferences: dict[str, Version] = {
            canonicalize_name(name): version
            for name, version in (preferences or {}).items()
        }
        self._package_overrides = tuple(package_overrides)
        self._index_overrides: Mapping[str, IndexOverride] = index_overrides or {}

        # With no override on either surface, every lookup is the global default.
        self.has_overrides = bool(self._package_overrides or self._index_overrides)

        # True when any override sets a time cutoff or disables one, so the
        # listing filter can skip the per-candidate dispatch otherwise.
        self.overrides_set_time = any(
            o.uploaded_prior_to is not None or o.uploaded_prior_to_disabled
            for o in self._package_overrides
        ) or any(
            o.uploaded_prior_to is not None or o.uploaded_prior_to_disabled
            for o in self._index_overrides.values()
        )

        self.vcs_config = vcs_config or VcsConfig()
        self.local_sources = _sources.index_local_sources(local_sources or [])
        self.vcs_cache_dir = vcs_cache_dir
        self.vcs_pins: dict[str, str] = {}
        self.vcs_sources = _sources.index_vcs_sources(self, vcs_sources or [])
        self.archive_cache_dir = archive_cache_dir
        self._archive_materializations = archive_materializations
        self.archive_sources = _sources.index_archive_sources(
            self, archive_sources or []
        )

        # ``env_with_extra`` is the marker environment plus the empty
        # lockfile-only set variables (see EMPTY_MEMBERSHIP_SETS).  Without a
        # target it comes from the host and ``python_version`` stays None,
        # which turns the Requires-Python filter off: nothing has declared the
        # Python a candidate could be rejecting (see _provider.listing).
        if target is None:
            self.python_version: str | None = None
            self.environment: dict[str, str] = host_environment()
            self.env_with_extra: dict[str, str | frozenset[str]] = {
                **self.environment,
                **EMPTY_MEMBERSHIP_SETS,
            }
        else:
            self.python_version = target.python_full_version
            self.environment = dict(target.marker_env)
            self.env_with_extra = target.env_with_membership()

        # The wheel tags the target installs.  ``None`` turns the tag filter
        # off, which happens when no target is set (nothing has said which
        # machine the resolve is for) or when a marker overlay moved the target
        # off its tag axis, leaving the tags describing another machine (see
        # ``ResolveTarget.with_marker_overrides``).
        self.wheel_tags: TagSet | None = (
            target.tags if target is not None and target.tags_faithful else None
        )

        # Wheels the tag filter dropped, keyed by (canonical name, version),
        # for the lock's per-package omitted count.
        self.tag_excluded_wheels_by_version: dict[tuple[str, Version], int] = {}

        # Per-package attribution of the listing filter's drops, built on the
        # failure path and never during a resolve.  ``None`` records that the
        # index served nothing to attribute.
        self.listing_diagnoses: dict[str, _diagnosis.ListingDiagnosis | None] = {}

        self.root_requirements = root_requirements or {}
        self.constraints: Mapping[str, VersionRange] = constraints or {}
        self.versions_cache: dict[str, list[tuple[Version, DistFile]]] = {}
        # Subclass filtering and priority hooks retain their own semantics.
        self.prepare_candidate_views = (
            type(self) is Provider and type(listing_filter_cache) is ListingFilterCache
        )
        self.prepared_listings: dict[str, CandidateView] = {}
        self.deps_cache: dict[tuple[str, Version], dict[str, VersionRange]] = {}
        # Metadata the pipelined scan prefetched, as ``(version string, sidecar
        # URL)``, decoded on the first read of that candidate.  A candidate the
        # solver never reads is never decoded.
        self.pending_metadata_parses: dict[tuple[str, Version], tuple[str, str]] = {}
        # One range per distinct dependency specifier text, shared by every
        # parent that names it.
        self.specifier_ranges: dict[str, VersionRange] = {}
        # Deliberately unbounded and never evicted mid-resolve: it keeps every
        # parsed Requirement (hence every Marker) alive for the whole resolve,
        # which is what makes the id(marker)-keyed marker caches below safe
        # against id reuse. Do not bound it without re-keying those caches.
        self.metadata_cache: dict[tuple[str, Version], WheelMetadata] = {}
        # Per-extra deps, split out of the cached metadata on first read: a
        # release whose extras nothing selects never pays for the split.  Read
        # it through ``extra_deps_map``.
        self._extra_deps: dict[
            tuple[str, Version], dict[str, dict[str, VersionRange]] | None
        ] = {}
        # Direct-URL deps gated behind a provided-but-unrequested extra. The
        # refusal is deferred until the extra is selected, so a plain resolve of
        # a package that merely offers such an extra is not aborted.
        self.deferred_url_extras: dict[
            tuple[str, Version], dict[str, list[tuple[Requirement, str]]]
        ] = {}

        # Retain failure data without caching tracebacks.
        self._unsupported_sdists: dict[
            tuple[str, Version], _diagnosis.MetadataBlock
        ] = {}

        # Memoised metadata-parse failures, keyed by package and version.
        self._invalid_metadata: dict[tuple[str, Version], _diagnosis.MetadataBlock] = {}

        # Nested matching cache: prioritize is called many times per resolve
        # so the per-call (normalized, range) tuple alloc is worth avoiding.
        self.matching_cache: dict[str, dict[VersionRange, int]] = {}
        # Stable scans retain fatal conflicts until deterministic selection.
        self.priority_override_errors: dict[str, str] = {}

        # Scan counter, plus the scan in which each name was last seen with its
        # listing still in flight.  See ``arrived_listing``.
        self._scan_generation = 0
        self._absent_listing_scan: dict[str, int] = {}

        # Requires-Python compatibility, keyed by the raw specifier string.
        self.requires_python_cache: dict[str, bool] = {}

        # Every dependency marker evaluated here.  The lock's ``environments``
        # declaration is built from them: it declares the variables they named
        # and how their clauses read, so an installer whose environment answers
        # differently is refused rather than handed a package set chosen for
        # another machine.
        self.consulted_markers: set[Marker] = set()

        # Marker evaluation caches keyed by id(marker); requirement parsing is
        # cached upstream so each distinct marker text shares one Marker. The
        # id keying is safe because metadata_cache keeps every evaluated marker
        # alive (see its note above).
        self.marker_base_cache: dict[int, bool] = {}
        self.marker_extra_cache: dict[int, dict[str, bool]] = {}

        # ``Marker.evaluate`` rebuilds its environment on every call, and this
        # resolve's is fixed, so prepare it up front.  The base environment is
        # never mutated; the extras one has ``extra`` written into it before
        # each evaluation.
        self.prepared_environment = prepare_environment(self.env_with_extra)
        self.prepared_extra_environment = self.prepared_environment.copy()

        # (base, extra, normalized_name) per input package string.
        self._package_parts: dict[str, tuple[str, str | None, str]] = {}

        self.previous_leaf_choices: set[str] = set()

        # Fast-path priority cache: (Range, normalized name, affected count,
        # priority) per package string.  Range identity is sound because
        # solution.get returns the same object until it changes.
        self.priority_cache: dict[
            str, tuple[VersionRange, str, int, tuple[int, int, bool]]
        ] = {}

        # What the speculative prefetch has already seen: the names it
        # requested listings for, and the candidates the transitive path
        # walked. A dep named by several parents reaches both once per parent.
        self.speculative_listings: dict[str, VersionRange | None] = {}
        self.speculative_candidates: set[tuple[str, Version]] = set()
        self.prefetched_range_urls: dict[tuple[str, Version], str] = {}
        # None awaits constraints; a version records the package's one guess.
        self.metadata_prefetch_decisions: dict[str, Version | None] = {}

        # Derived views of versions_cache, built lazily alongside the listing.
        self.versions_only_cache: dict[str, list[Version]] = {}
        # Filled beside versions_only_cache: records per version of that view.
        self.version_record_counts: dict[str, dict[Version, int]] = {}
        self._record_counters: dict[str, RecordCounter] = {}
        self.version_dists_cache: dict[str, _metadata_resolver.VersionDists] = {}

        # Widening state: the ascending versions_only view per normalized
        # name, the span-widened parent range per decided (name, version),
        # and the pure neighbor-gap range per (name, version).
        self._ascending_versions_cache: dict[str, list[Version]] = {}
        self._narrowed_ranges: dict[tuple[str, VersionRange], DisplayNarrowing] = {}
        self._widened_ranges: dict[tuple[str, Version], VersionRange] = {}
        self._gap_widened_ranges: dict[tuple[str, Version], VersionRange] = {}

        self.solution_ranges: Mapping[str, VersionRange] = {}
        self.solution_decisions: Mapping[str, Version] = {}
        self.pending_clauses: list[Incompatibility[str, Version]] = []
        self.pending_blocks: defaultdict[tuple[str, str, Version], list[Version]] = (
            defaultdict(list)
        )
        self.pending_range_blocks: defaultdict[
            tuple[str, str, RangeProtocol[Version]], list[Version]
        ] = defaultdict(list)

        # Group inspected releases by the self requirement that excludes them.
        self._deferred_self_rejections: set[str] = set()
        self.pending_self_blocks: defaultdict[
            tuple[str, VersionRange], list[Version]
        ] = defaultdict(list)

        # The dep range each rejected candidate declared for the blocker,
        # unioned per group.  Feeds the membership widening of the flushed
        # blocker term, and the no-versions message, which names the range the
        # candidate declared rather than negating the blocker it hit.
        self.pending_decision_dep_ranges: defaultdict[
            tuple[str, str, Version], _lookahead.DepRangeUnion
        ] = defaultdict(_lookahead.DepRangeUnion.zero)
        self.pending_range_dep_ranges: defaultdict[
            tuple[str, str, RangeProtocol[Version]], _lookahead.DepRangeUnion
        ] = defaultdict(_lookahead.DepRangeUnion.zero)

        # Root-requirement rejections, keyed by (candidate, blocker, the
        # candidate's dependency range, the blocker's root range).
        self.pending_root_blocks: defaultdict[
            tuple[str, str, VersionRange, VersionRange], list[Version]
        ] = defaultdict(list)

        # Metadata-error rejections, carrying the message so the failure can
        # name the real cause (sdist build needed, malformed PKG-INFO, etc).
        # Keyed by version so a re-checked candidate is counted once.
        self.pending_metadata_blocks: defaultdict[
            str, dict[Version, _diagnosis.MetadataBlock]
        ] = defaultdict(dict)

        # Last NO_VERSIONS marker per package.  Rendered into a sentence only
        # if the resolve goes on to fail; see ``get_no_versions_reason``.
        self._no_versions_reasons: dict[str, _diagnosis.NoVersionsReason] = {}

        # Metadata errors behind the permanent bans, keyed by canonical name
        # and unioned across scans.
        self._metadata_ban_blocks: dict[
            str, dict[Version, _diagnosis.MetadataBlock]
        ] = {}

        # Root constraints and rejected versions retained across look-ahead scans.
        self._root_ban_versions: dict[
            str, dict[tuple[str, VersionRange, VersionRange], dict[Version, None]]
        ] = {}

        # Blocker packages queued for force back-track by the resolver after
        # the next ``choose_version`` returns.  Populated by the look-ahead
        # abort path; drained by ``consume_force_backtrack_targets``.  uv-style
        # signal: when the scan rejects many candidates all blamed on the same
        # blocker decision, we have strong evidence the blocker is the culprit
        # and ask the resolver to back-jump it now rather than burn a full
        # natural-path conflict cycle.
        self._force_backtrack_targets: list[str] = []

        # Per-blocker fire count for force-backtrack. Each abort that
        # names the blocker bumps the count. The abort path stops
        # queueing once ``_MAX_FORCE_BACKTRACKS_PER_PKG`` is reached.
        self._force_backtrack_counts: dict[str, int] = {}

        # Set while ``has_satisfying_version`` probes.  Both look-ahead
        # shortcuts can return a version the decided blocker rejects: the abort
        # returns its first pick, and past ``_BROAD_LA_REJECT_CAP`` rejections
        # the scan drops decision-checking.  Suppress both so the probe scans to
        # a real answer.
        self._probing_satisfiable = False
        self.checking_aligned_releases = False

        self.stats = ProviderStats()

        self.automatic_prefetch_admission = False
        if isinstance(self.coordinator, MetadataPrefetchDeferral):
            # Custom provider hooks keep their existing speculative behavior.
            defer = (
                _listing.defer_metadata_prerelease if type(self) is Provider else None
            )
            self.automatic_prefetch_admission = (
                self.coordinator.set_metadata_prefetch_deferral(defer)
            )

        if isinstance(self.coordinator, MetadataArtifactHints):
            # Keep fetcher callbacks independent of provider caches.
            tags = self.wheel_tags
            target = self.target

            def select(wheels: list[WheelFile]) -> WheelFile:
                """Load metadata ranking only when a listing needs it."""
                return _metadata_resolver.pick_metadata_wheel(wheels, tags, target)

            self.coordinator.set_metadata_prefetch_selector(select)

        self._configure_metadata_admission()

        self._prefetch_root_listings()

    def _configure_metadata_admission(self) -> None:
        """Publish pure target admission when the caller's policy permits it."""
        if isinstance(self.coordinator, MetadataPrefetchAdmission):
            metadata_target = self.target
            if (
                type(self) is Provider
                and not self.has_overrides
                and metadata_target is not None
            ):

                def admit(wheels: list[WheelFile]) -> bool:
                    """Keep target admission independent of provider state."""
                    return _listing.metadata_prefetch_admitted(wheels, metadata_target)

                self.coordinator.set_metadata_prefetch_admission(admit)
            else:
                self.coordinator.set_metadata_prefetch_admission(None)

    def _prefetch_root_listings(self) -> None:
        """Request remote roots after publishing their speculative version filters."""
        remote_roots = []
        for package, version_range in self.root_requirements.items():
            _, _, normalized = self.split_and_normalize(package)
            if (
                normalized in self.local_sources
                or normalized in self.vcs_sources
                or normalized in self.archive_sources
            ):
                continue
            remote_roots.append((normalized, version_range))

        if isinstance(self.coordinator, MetadataPrefetchHints):
            # Constraints also apply to transitive listings when they arrive.
            # Only roots start listing requests below.
            bounds = {
                name: [constraint] for name, constraint in self.constraints.items()
            }
            for normalized, version_range in remote_roots:
                bounds.setdefault(normalized, []).append(version_range)

            self.coordinator.set_metadata_prefetch_filters(
                {name: _prefetch_filter(ranges) for name, ranges in bounds.items()}
            )

        for normalized, _ in remote_roots:
            self.coordinator.request_listing(normalized)

    @property
    def extra_deps_map(self) -> _metadata_resolver.ExtraDepsMap:
        """Per-extra deps per parsed release, split out when first read.

        A new view over ``_extra_deps`` each time it is asked for.  A stored
        one would hold this provider in a reference cycle, and a matrix resolve
        would then keep every finished target's caches until the collector ran.
        """
        return _metadata_resolver.ExtraDepsMap(self, self._extra_deps)

    def dependency_requirements_for(
        self,
        parent_name: str,
        parent_version: Version,
        selected_parent_extras: frozenset[str] = frozenset(),
    ) -> tuple[DependencyDeclaration, ...]:
        """Return the effective declarations active for this release and its extras."""
        metadata = self.metadata_cache[(canonicalize_name(parent_name), parent_version)]
        provided: set[str] = {
            canonicalize_name(extra) for extra in metadata.provides_extra
        }
        selected = provided & {
            canonicalize_name(extra) for extra in selected_parent_extras
        }
        active: list[DependencyDeclaration] = []
        for requirement in metadata.requires_dist:
            if requirement.url is not None:
                continue
            matched = _metadata_resolver.classify_requirement(
                self, requirement, selected
            )
            if matched is not None:
                active.append(
                    _dependency_declaration(parent_name, requirement, matched)
                )
        return tuple(active)

    def defer_extra_deps(self, cache_key: tuple[str, Version]) -> None:
        """Record a release as parsed, with its per-extra split not built yet."""
        self._extra_deps[cache_key] = None

    def fetch_versions(self, package: str) -> list[tuple[Version, DistFile]]:
        """See :func:`nab_provider._provider.listing.fetch_versions`."""
        return _listing.fetch_versions(self, package)

    def serving_index(self, canonical_name: str) -> str | None:
        """Return the index that served ``canonical_name``'s listing, or None.

        Drawn from the coordinator's record of which configured index a
        package's listing came from; ``None`` before any listing resolves
        or for synthetic (local / VCS / archive) sources.
        """
        active = _listing_read.get()
        if active is not None:
            provider, name, page = active
            if provider is self and name == canonical_name:
                return page.index_name
        return self.coordinator.index.get_listing_index(canonical_name)

    def has_listing_overrides(self, package: str, index_name: str | None) -> bool:
        """Whether a package or its serving index can change the listing filter."""
        # A subclass can supply a policy for files outside the configured rules.
        if type(self) is not Provider:
            return self.has_overrides
        if any(override.name == package for override in self._package_overrides):
            return True

        index = (
            self._index_overrides.get(index_name) if index_name is not None else None
        )
        return index is not None and (
            index.dist_policy is not None
            or index.metadata_policy is not None
            or index.allow_zip_sdists is not None
            or index.uploaded_prior_to is not None
            or index.uploaded_prior_to_disabled
        )

    def effective_build_policy(
        self,
        canonical_name: str,
        version: Version,
        index_name: str | None = None,
    ) -> BuildPolicy:
        """Return the build policy for ``canonical_name==version`` from ``index_name``.

        Caller must canonicalise the name first.  A per-package override
        whose version range contains ``version`` and a per-index override
        for ``index_name`` that both set ``build-policy`` are a conflict
        (raises :class:`~nab_provider.errors.OverrideConflictError`).
        """
        result: BuildPolicy = self._effective_field(
            canonical_name,
            version,
            index_name,
            field="build-policy",
            value=_build_policy_value,
            default=self.build_policy,
        )
        if (
            self.target is not None
            and self.target.platform_spec is not None
            and not self.effective_assume_universal_deps(
                canonical_name, version, index_name
            )
        ):
            return BuildPolicy.NEVER
        return result

    def effective_build_policy_for_source(self, canonical_name: str) -> BuildPolicy:
        """Return the build policy for a synthetic local/VCS/archive source.

        These sources have no serving index and their version is not
        known until the backend runs, so the version-scoped lookup does
        not apply.  A per-package override is honoured only when it uses a
        bare-name requirement (full range); a version-scoped override does
        not govern such a source's build decision.
        """
        assume_universal = self.assume_universal_deps
        for override in self._package_overrides:
            if (
                override.name == canonical_name
                and override.assume_universal_deps is not None
                and not str(override.requirement.specifier)
            ):
                assume_universal = override.assume_universal_deps
        if (
            self.target is not None
            and self.target.platform_spec is not None
            and not assume_universal
        ):
            return BuildPolicy.NEVER
        for override in self._package_overrides:
            if (
                override.name == canonical_name
                and override.build_policy is not None
                and not str(override.requirement.specifier)
            ):
                return override.build_policy
        return self.build_policy

    def effective_dist_policy(
        self,
        canonical_name: str,
        version: Version,
        index_name: str | None = None,
    ) -> DistPolicy:
        """Return the dist policy for ``name==version`` served from ``index_name``."""
        if not self.has_overrides:
            return self.dist_policy

        return self._effective_field(
            canonical_name,
            version,
            index_name,
            field="dist-policy",
            value=_dist_policy_value,
            default=self.dist_policy,
        )

    def effective_metadata_policy(
        self,
        canonical_name: str,
        version: Version,
        index_name: str | None = None,
    ) -> MetadataPolicy:
        """Return the metadata source policy for this indexed release."""
        if not self.has_overrides:
            return self.metadata_policy
        return self._effective_field(
            canonical_name,
            version,
            index_name,
            field="metadata-policy",
            value=_metadata_policy_value,
            default=self.metadata_policy,
        )

    def effective_allow_zip_sdists(
        self,
        canonical_name: str,
        version: Version,
        index_name: str | None = None,
    ) -> bool:
        """Return whether this indexed release may use legacy ZIP sdists."""
        if not self.has_overrides:
            return self.allow_zip_sdists
        return self._effective_field(
            canonical_name,
            version,
            index_name,
            field="allow-zip-sdists",
            value=_allow_zip_sdists_value,
            default=self.allow_zip_sdists,
        )

    def effective_uploaded_prior_to(
        self,
        canonical_name: str,
        version: Version,
        index_name: str | None = None,
    ) -> datetime | None:
        """Return the upload-time cutoff for ``canonical_name==version``, or None.

        A matching override may set an absolute cutoff or disable it (the
        ``false`` form); a disabling override returns ``None``.  Falls
        back to the global ``uploaded_prior_to`` when no override sets the
        field.  A per-package (range-matching) and a per-index override
        that both set the field are a conflict.
        """
        return self._effective_field(
            canonical_name,
            version,
            index_name,
            field="uploaded-prior-to",
            value=_uploaded_prior_to_value,
            default=self.uploaded_prior_to,
        )

    def effective_trust_unverified(
        self,
        canonical_name: str,
        version: Version,
        index_name: str | None = None,
    ) -> bool:
        """Return the sdist-trust flag for ``canonical_name==version``."""
        return self._effective_field(
            canonical_name,
            version,
            index_name,
            field="dist-policy.trust-unverified-deps",
            value=lambda o: _unset_if_none(o.dist_trust_unverified_deps),
            default=self.trust_unverified_sdist_deps,
        )

    def effective_assume_universal_deps(
        self,
        canonical_name: str,
        version: Version,
        index_name: str | None = None,
    ) -> bool:
        """Whether this release's dependency metadata may be reused across targets."""
        return self._effective_field(
            canonical_name,
            version,
            index_name,
            field="assume-universal-deps",
            value=_assume_universal_deps_value,
            default=self.assume_universal_deps,
        )

    def effective_assume_consistent_metadata(
        self,
        canonical_name: str,
        version: Version,
        index_name: str | None = None,
    ) -> bool:
        """Whether this release may reuse another wheel's complete metadata."""
        if not self._package_overrides and not self._index_overrides:
            return self.assume_consistent_metadata

        return self._effective_field(
            canonical_name,
            version,
            index_name,
            field="assume-consistent-metadata",
            value=_assume_consistent_metadata_value,
            default=self.assume_consistent_metadata,
        )

    def effective_cache_built_metadata(
        self, canonical_name: str, version: Version, index_name: str | None
    ) -> bool:
        """Whether a permitted build may reuse cached metadata for this release."""
        return self._effective_field(
            canonical_name,
            version,
            index_name,
            field="cache-built-metadata",
            value=_cache_built_metadata_value,
            default=self.cache_built_metadata,
        )

    def effective_dependencies(
        self, canonical_name: str, version: Version
    ) -> tuple[Requirement, ...] | None:
        """Return the ``dependencies`` metadata override for ``name==version``.

        Metadata overrides live only on the per-package surface, so this
        is a single-surface lookup with no per-index arbitration and no
        :class:`OverrideConflictError`.  Returns the replacement
        requirement tuple (possibly empty, meaning "no runtime deps")
        when a range-matching override sets ``dependencies``, else
        ``None`` when nothing overrides them.
        """
        override = self._matching_package_override(
            canonical_name,
            version,
            lambda o: _unset_if_none(o.dependencies),
        )
        if override is None:
            return None
        return override.dependencies

    def effective_requires_python(
        self, canonical_name: str, version: Version
    ) -> str | None:
        """Return the ``requires-python`` metadata override for ``name==version``.

        Single-surface (per-package only), like
        :meth:`effective_dependencies`.  Returns the raw specifier string a
        range-matching override sets (which may be ``""``, meaning "no Python
        requirement"), else ``None`` when nothing overrides it.
        """
        if not self._package_overrides:
            return None

        override = self._matching_package_override(
            canonical_name,
            version,
            lambda o: _unset_if_none(o.requires_python),
        )
        if override is None:
            return None
        return override.requires_python

    def effective_provides_extra(
        self, canonical_name: str, version: Version
    ) -> tuple[str, ...] | None:
        """Return the ``provides-extra`` metadata override for ``name==version``.

        Single-surface (per-package only).  Returns the declared extras
        (possibly empty, meaning "no extras") a range-matching override
        sets, else ``None`` when nothing overrides them.
        """
        override = self._matching_package_override(
            canonical_name,
            version,
            lambda o: _unset_if_none(o.provides_extra),
        )
        if override is None:
            return None
        return override.provides_extra

    def _source_metadata_override(
        self, canonical_name: str
    ) -> tuple[tuple[Requirement, ...] | None, str | None, tuple[str, ...] | None]:
        """Resolve a local/VCS/archive source's metadata override bundle.

        These sources have no listing and their version is not known
        until materialised, so a metadata override governs them only through
        a bare-name requirement (full range); a version-scoped override does
        not match a source.  Mirrors
        :meth:`effective_build_policy_for_source`.  Each field is taken from
        the first bare-name entry that sets it (a present ``""`` or ``()`` is
        a set value); the parse-time overlap rules make that entry unique.
        """
        deps: tuple[Requirement, ...] | None = None
        requires_python: str | None = None
        provides_extra: tuple[str, ...] | None = None
        for override in self._package_overrides:
            if override.name != canonical_name:
                continue
            if str(override.requirement.specifier):
                continue
            if deps is None and override.dependencies is not None:
                deps = override.dependencies
            if requires_python is None and override.requires_python is not None:
                requires_python = override.requires_python
            if provides_extra is None and override.provides_extra is not None:
                provides_extra = override.provides_extra
        return (deps, requires_python, provides_extra)

    def effective_metadata_override(
        self, canonical_name: str, version: Version
    ) -> tuple[tuple[Requirement, ...] | None, str | None, tuple[str, ...] | None]:
        """Resolve the ``(dependencies, requires_python, provides_extra)`` override.

        A local/VCS/archive source selects bare-name-only (its materialised
        version is not knowable to the user when writing the selector); every
        other candidate selects version-scoped.  Each field resolves
        independently, so the three may come from different entries.
        """
        if (
            canonical_name in self.local_sources
            or canonical_name in self.vcs_sources
            or canonical_name in self.archive_sources
        ):
            return self._source_metadata_override(canonical_name)
        return (
            self.effective_dependencies(canonical_name, version),
            self.effective_requires_python(canonical_name, version),
            self.effective_provides_extra(canonical_name, version),
        )

    def _matching_package_override(
        self,
        canonical_name: str,
        version: Version,
        sets_field: Callable[[PackageOverride], object],
    ) -> PackageOverride | None:
        """Return the per-package override for ``version`` that sets the field.

        At most one matches because the parse-time non-overlap check
        forbids two same-field entries with overlapping ranges.
        """
        for override in self._package_overrides:
            if override.name != canonical_name:
                continue
            if version not in override.version_range:
                continue
            if sets_field(override) is not _Unset.FIELD:
                return override
        return None

    def _effective_field(
        self,
        canonical_name: str,
        version: Version,
        index_name: str | None,
        *,
        field: str,
        value: Callable[[PackageOverride | IndexOverride], _PolicyValue | _Unset],
        default: _PolicyValue,
    ) -> _PolicyValue:
        """Resolve a field from matching package and serving index overrides.

        Raise :class:`~nab_provider.errors.OverrideConflictError` if both set it.
        Use the global default if neither override sets the field.

        ``value`` accepts either override type; ``_Unset.FIELD`` marks an absent field.
        ``None`` is a set value, as with a disabled upload-time cutoff.
        """
        pkg = self._matching_package_override(canonical_name, version, value)
        idx = self._index_overrides.get(index_name) if index_name is not None else None
        idx_value = value(idx) if idx is not None else _Unset.FIELD

        if pkg is not None and idx_value is not _Unset.FIELD:
            report = DiagnosticMessage(
                (
                    f"override conflict for {canonical_name}=={version} served from "
                    f"index {index_name!r}: both a per-package override ("
                    f"{str(pkg.requirement)!r}) and the per-index override set "
                    f"{field!r}.  The per-package and per-index surfaces are not ranked"
                ),
                suggestions=(
                    Suggestion(
                        f"remove {field!r} from the override for "
                        f"{str(pkg.requirement)!r} or index {index_name!r}"
                        "; remove the whole entry if it would otherwise set no policy"
                    ),
                ),
            )
            raise OverrideConflictError(report)

        selected = value(pkg) if pkg is not None else idx_value
        return default if selected is _Unset.FIELD else selected

    def force_backtrack_count(self, canonical_name: str) -> int:
        """How many times this package has triggered force-backtrack."""
        return self._force_backtrack_counts.get(canonical_name, 0)

    def has_invalid_metadata(self, canonical_name: str, version: Version) -> bool:
        """Return True if metadata parsing previously failed for this pin."""
        return (canonical_name, version) in self._invalid_metadata

    def invalid_metadata_reason(
        self, canonical_name: str, version: Version
    ) -> str | None:
        """Return the recorded parse failure for this pin, or ``None``."""
        message = self.invalid_metadata_message(canonical_name, version)
        return str(message) if message is not None else None

    def invalid_metadata_message(
        self, canonical_name: str, version: Version
    ) -> DiagnosticMessage | None:
        """Return the cached diagnostic, including child causes and suggestions."""
        failure = self._invalid_metadata.get((canonical_name, version))
        if failure is None:
            return None

        return failure.diagnostic

    def materialize_source(
        self,
        normalized: str,
        source: LocalSource | VcsSource | ArchiveSource,
    ) -> list[tuple[Version, DistFile]]:
        """Have the host materialise ``source`` and seed its one candidate.

        The build policy is resolved here, out of the provider's overrides; the
        directory read, the clone and the download are the host's.
        """
        request = SourceRequest(
            package=normalized,
            source=source,
            build_policy=self.effective_build_policy_for_source(normalized),
            vcs_cache_dir=self.vcs_cache_dir,
            archive_cache_dir=self.archive_cache_dir,
            require_pin=self.vcs_config.require_pin,
        )

        # The source declaration can be mutable. Snapshot its URL and policy
        # before sharing a verified archive across this resolve's targets.
        cache = self._archive_materializations
        key = (
            (
                normalized,
                source.url,
                request.build_policy,
                self.archive_cache_dir,
                source.cache_built_metadata,
            )
            if isinstance(source, ArchiveSource)
            else None
        )
        materialized = cache.get(key) if cache is not None and key is not None else None
        if materialized is None:
            try:
                materialized = self.coordinator.materialize_source(request)
            except SourceBuildPolicyError:
                self.stats.excluded_by_build_policy += 1
                raise

        if materialized.commit_sha is not None:
            self.vcs_pins[normalized] = materialized.commit_sha

        metadata = materialized.metadata
        if isinstance(source, LocalSource):
            metadata = source.dependency_metadata(metadata, self.local_sources.keys())
        result: list[tuple[Version, DistFile]] = []
        for version, sdist in _sources.seed_synthetic_listing(
            self,
            normalized,
            materialized.path,
            metadata,
            source.descriptor,
        ):
            result.append((version, sdist))

        if cache is not None and key is not None:
            cache[key] = materialized
        return result

    def versions_only(
        self,
        normalized: str,
        version_list: list[tuple[Version, DistFile]],
    ) -> list[Version]:
        """See :func:`nab_provider._provider.listing.versions_only`."""
        return _listing.versions_only(self, normalized, version_list)

    def count_matching_records(
        self,
        normalized: str,
        version_range: VersionRange,
        versions: list[tuple[Version, DistFile]],
    ) -> int:
        """Count in-bounds artifact records, including pre-releases."""
        prepared = self.prepared_listings.get(normalized)
        if prepared is not None:
            return prepared.count_matching(version_range)

        distinct = self.versions_only(normalized, versions)
        counter = self._record_counters.get(normalized)
        if counter is None or counter.versions is not distinct:
            counter = RecordCounter(distinct, self.version_record_counts[normalized])
            self._record_counters[normalized] = counter

        return counter.count(version_range)

    def _wheel_by_version(
        self,
        normalized: str,
        version_list: list[tuple[Version, DistFile]],
    ) -> Mapping[Version, DistFile]:
        """Return the picked-dist view of ``normalized``'s listing.

        See :func:`nab_provider._provider.metadata_resolver.version_dists`.
        """
        return _metadata_resolver.version_dists(self, normalized, version_list).picked

    def speculative_prefetch(
        self,
        normalized: str,
        versions: list[tuple[Version, DistFile]],
    ) -> None:
        """See :func:`nab_provider._provider.listing.speculative_prefetch`."""
        _listing.speculative_prefetch(self, normalized, versions)

    def prefetch_in_range(
        self,
        normalized: str,
        versions: list[tuple[Version, DistFile]],
        version_range: VersionRange,
    ) -> None:
        """Use known positive constraints for deferred metadata guesses."""
        if self.automatic_prefetch_admission:
            _listing.speculative_prefetch(
                self, normalized, versions, version_range=version_range
            )
        else:
            self.speculative_prefetch(normalized, versions)

    def first_matching_version(
        self,
        normalized: str,
        version_range: VersionRange,
        versions: list[tuple[Version, DistFile]],
    ) -> Version | None:
        """Find the first admitted prepared version without inspecting metadata."""
        # Extras proxies still obey their base package's positive bounds.
        base_range = self.solution_ranges.get(normalized)
        if base_range is not None:
            version_range = version_range & base_range
        constraint = self.constraints.get(normalized)
        if constraint is not None:
            try:
                version_range &= constraint
            except ValueError:
                # Different configured prerelease policies cannot be combined.
                # Demand can still fetch metadata when there is no safe guess.
                return None

        ordered = self._ordered_candidates(
            normalized,
            version_range,
            self.versions_only(normalized, versions),
            versions,
        )
        return next(ordered, None)

    def prefetch_waits_for_preference(self, normalized: str) -> bool:
        """Report whether demand should validate this package's preference first."""
        return (
            self.automatic_prefetch_admission
            and normalized in self._preferences
            and not self.has_overrides
            and not self.wants_lowest(normalized)
        )

    def _prefetch_walk_ahead(
        self, normalized: str, version_range: RangeProtocol[Version]
    ) -> None:
        """See :func:`nab_provider._provider.listing.prefetch_walk_ahead`."""
        _listing.prefetch_walk_ahead(
            self,
            normalized,
            version_range,
            self.DEEP_PREFETCH_COUNT
            if self._lookahead_versions is None
            else self._lookahead_versions,
        )

    @contextmanager
    def checking_preferred_metadata(
        self, *, aligned: bool
    ) -> Generator[None, None, None]:
        """Defer a failed candidate read to ordinary resolution.

        An alignment trial on full listings also defers speculative fetches and
        any build whose metadata this resolution has yet to obtain.
        """
        previous = self.checking_aligned_releases
        self.checking_aligned_releases = previous or aligned
        try:
            yield
        except _candidate_errors(IndexAccessError) as exc:
            # A different decision order may rule out the failing artifact.
            raise UnavailableMetadataError(str(exc)) from exc
        finally:
            self.checking_aligned_releases = previous

    def prepare_preferred_releases(
        self, preferred: Mapping[str, Version], *, unchanged_only: bool = False
    ) -> None:
        """Restrict a fresh provider to saved versions for a model check.

        Failed trials require a fresh provider; unchanged-only trials reject changes.
        """
        # Reject partially prepared providers before narrowing their candidates.
        if (
            self.versions_cache
            or self.metadata_cache
            or self.pending_clauses
            or self.solution_decisions
            or self._preferred_trial is not None
        ):
            msg = "preferred release preparation requires a fresh provider"
            raise ValueError(msg)

        # Cutoff errors and prerelease admission can depend on other releases.
        cache = self.listing_filter_cache
        if (
            cache is None
            or self.uploaded_prior_to is not None
            or any(version.is_prerelease for version in preferred.values())
        ):
            return

        # A base package and its extras must agree after name normalization.
        releases: dict[str, Version] = {}
        for package, version in preferred.items():
            _, _, normalized = self.split_and_normalize(package)
            previous = releases.get(normalized)
            if previous is not None and previous != version:
                msg = "preferred base and extra versions must agree"
                raise ValueError(msg)
            releases[normalized] = version

        self._preferred_trial = _PreferredReleaseTrial(
            releases, cache, unchanged_only=unchanged_only
        )

    def reading_listing(
        self, normalized: str, files: Sequence[DistFile]
    ) -> AbstractContextManager[None]:
        """Bind shared filters to the files and index used for this read."""
        cache = self.listing_filter_cache
        return (
            nullcontext() if cache is None else cache.reading(self, normalized, files)
        )

    def filter_listing_source(
        self, normalized: str, source: list[DistFile] | ListingSnapshot
    ) -> list[tuple[Version, DistFile]]:
        """Select candidates from the exact page returned for this read."""
        if not isinstance(source, ListingSnapshot):
            return self.filter_distributions(normalized, source)
        if not self.prepare_candidate_views:
            return self.filter_distributions(normalized, source.complete())

        self._observe_listing(normalized, source)
        key = self._file_filter_key(normalized, source)
        if key is None:
            return self._filter_distributions(normalized, source)

        saved = source.lookup(key, tags=self.wheel_tags)
        if saved is not None:
            self.prepared_listings[normalized] = CandidateView(
                saved.files,
                saved.tag_exclusions,
                saved.counters.excluded_versions_no_compatible_wheel,
            )
            _replay(self.stats, saved.counters, FileFilterCounts._fields)
            for version, count in saved.tag_exclusions:
                tally = normalized, version
                self.tag_excluded_wheels_by_version[tally] = (
                    self.tag_excluded_wheels_by_version.get(tally, 0) + count
                )
            return list(saved.files)

        before = _file_filter_counts(self.stats)
        result = self._filter_distributions(normalized, source)
        view = self.prepared_listings[normalized]
        after = _file_filter_counts(self.stats)
        delta = FileFilterCounts(
            *(new - old for old, new in zip(before, after, strict=True))
        )
        source.remember(
            key, FileFilterResult(view.distributions, delta, view.tag_exclusions)
        )
        return result

    def _file_filter_key(
        self, package: str, source: ListingSnapshot
    ) -> FileFilterKey | None:
        """Describe a whole-page or single-release filter with native policy."""
        if (
            not self.defer_yanked
            or self.wheel_tags is None
            or self.target is None
            or self.has_listing_overrides(package, self.serving_index(package))
        ):
            return None

        # A preferred-model trial may have prepared only one release.
        selected = None
        trial = self._preferred_trial
        if trial is not None and not trial.needs_all_releases(
            self, package, has_withdrawals=bool(source.withdrawn_versions)
        ):
            preferred = trial.releases.get(package)
            if preferred is None:
                return None

            selected = str(preferred)

        target_key = self.target.file_filter_identity(self.wheel_tags)
        if target_key is None:
            return None

        return FileFilterKey(
            *target_key,
            self.dist_policy.value,
            self.metadata_policy.value,
            self.allow_zip_sdists,
            selected,
            self.uploaded_prior_to.isoformat() if self.uploaded_prior_to else None,
        )

    def _observe_listing(
        self, package: str, source: Sequence[DistFile] | ListingSnapshot
    ) -> bool:
        """Bind wheel metadata sharing and withdrawal evidence to this raw page."""
        if (
            self.consistent_metadata_contexts is not None
            and package not in self.versions_cache
        ):
            self.consistent_metadata_contexts[package] = (
                self.coordinator.index.consistent_metadata_context(package, source)
            )
        raw_versions: Collection[str] = getattr(source, "withdrawn_versions", ())
        if raw_versions:
            self.yanked_versions = self.yanked_versions | {
                (package, version)
                for raw in raw_versions
                if (version := _listing.parsed_version(raw)) is not None
            }
        return bool(raw_versions)

    def filter_distributions(
        self, normalized: str, files: Sequence[WheelFile | SdistFile]
    ) -> list[tuple[Version, DistFile]]:
        """See :func:`nab_provider._provider.listing.filter_distributions`."""
        return self._filter_distributions(normalized, files)

    def _filter_distributions(
        self, normalized: str, source: Sequence[DistFile] | ListingSnapshot
    ) -> list[tuple[Version, DistFile]]:
        files = source.complete() if isinstance(source, ListingSnapshot) else source
        has_withdrawals = self._observe_listing(normalized, files)
        self.prepared_listings.pop(normalized, None)

        with self.reading_listing(normalized, files):
            cache = self.listing_filter_cache
            if self._preferred_trial is not None:
                files, cache = self._preferred_trial.select(
                    self, normalized, files, has_withdrawals=has_withdrawals
                )

            if not self.defer_yanked:
                admitted = [
                    file
                    for file in files
                    if not file.yanked
                    or (normalized, _listing.parsed_version(file.version))
                    in self.yank_admissions
                ]

                # Withdrawals can have different admissions on another target.
                if len(admitted) != len(files):
                    cache = None
                files = admitted

            return _listing.filter_distributions(
                self,
                normalized,
                files,
                cache,
                snapshot=isinstance(source, ListingSnapshot),
            )

    def pick_best_candidate(
        self,
        normalized: str,
        versions: list[tuple[Version, DistFile]],
    ) -> tuple[Version, DistFile] | None:
        """See :func:`nab_provider._provider.listing.pick_best_candidate`."""
        return _listing.pick_best_candidate(self, normalized, versions)

    def choose_version(
        self, package: str, version_range: RangeProtocol[Version]
    ) -> Version | None:
        """Pick a version within the allowed range, respecting the strategy.

        A preference another resolve decided wins when it is in range and
        usable here; otherwise the strategy picks.
        """
        version_range = require_version_range(package, version_range)
        self.stats.choose_version_calls += 1

        base, extra, normalized = self.split_and_normalize(package)

        # A forced version change needs alternatives before a view is cached.
        if self._preferred_trial is not None and normalized not in self.versions_cache:
            expected = self._preferred_trial.releases.get(normalized)
            required = version_range

            # Extras also obey the base package's current solution range.
            if extra is not None:
                base_range = self.solution_ranges.get(normalized)
                if base_range is not None:
                    required = required & base_range

            if expected is not None and expected not in required:
                self._preferred_trial.unrestricted_packages.add(normalized)

        priority_error = self.priority_override_errors.get(normalized)
        if priority_error is not None:
            raise OverrideConflictError(priority_error)

        preferred = self._preferred_version(
            package, base, extra, normalized, version_range
        )
        if preferred is not None:
            self._flush_selection_blocks(normalized)
            return preferred

        if extra is not None:
            return _extras.choose_extra_version(
                self, package, base, extra, version_range
            )

        version_list = self._fetch_versions_for_selection(
            package, normalized, version_range
        )
        all_versions = self.versions_only(normalized, version_list)
        candidates = self._ordered_candidates(
            normalized, version_range, all_versions, version_list
        )
        first = next(candidates, None)
        if first is None or (
            self._searching_live_blockers
            and (normalized, first) in self.yanked_versions
            and self._postpone_withdrawn_blocker(normalized, first, version_list)
        ):
            self._record_no_versions_reason(
                package, all_versions, version_range=version_range
            )
            return None

        no_lookahead = not self.root_requirements and not self.solution_decisions
        if no_lookahead:
            return first

        wheel_by_version = self._wheel_by_version(normalized, version_list)
        chosen = self._run_full_scan(
            normalized,
            first,
            candidates,
            wheel_by_version,
            package,
            all_versions,
            version_range,
        )
        self._remember_transitive_leaf(package, normalized, chosen)
        return chosen

    def _remember_transitive_leaf(
        self, package: str, normalized: str, chosen: Version | None
    ) -> None:
        """Track dependency-free choices from ordinary transitive release scans."""
        if (
            chosen is None
            or self._probing_satisfiable
            or self._resolution_strategy is not ResolutionStrategy.HIGHEST
            or not self.root_requirements
            or normalized in self.root_requirements
            or normalized in self._direct_packages
            or normalized in self._preferences
        ):
            return

        self.priority_cache.pop(package, None)
        if self.deps_cache.get((normalized, chosen)) == {}:
            self.previous_leaf_choices.add(package)
        else:
            self.previous_leaf_choices.discard(package)

    def _fetch_versions_for_selection(
        self, package: str, normalized: str, version_range: VersionRange
    ) -> list[tuple[Version, DistFile]]:
        """Fetch the listing and resume any guess awaiting positive constraints."""
        versions = self.fetch_versions(package)
        if (
            normalized in self.metadata_prefetch_decisions
            and self.metadata_prefetch_decisions[normalized] is None
        ):
            self.prefetch_in_range(normalized, versions, version_range)
        return versions

    def _live_releases_first(
        self,
        package: str,
        files: list[tuple[Version, DistFile]],
        candidates: Iterator[Version],
    ) -> Iterator[Version]:
        """Keep releases with a live file ahead of wholly withdrawn releases."""
        withdrawn: list[Version] = []
        for version in candidates:
            # A mixed release keeps its place because its live file may be usable.
            if (package, version) in self.yanked_versions and all(
                file.yanked
                for file in _metadata_resolver.dists_at_version(files, version)
            ):
                withdrawn.append(version)
            else:
                yield version

        yield from withdrawn

    def _postpone_withdrawn_blocker(
        self, package: str, first: Version, files: list[tuple[Version, DistFile]]
    ) -> bool:
        """Postpone a withdrawal if the selected parents still allow a live choice."""
        if (
            self._probing_satisfiable
            or not self.force_backtrack_count(package)
            or package in self.root_requirements
            or package in self.constraints
        ):
            return False

        # Live choices come first. A mixed release may still have a usable file.
        if any(
            not file.yanked
            for file in _metadata_resolver.dists_at_version(files, first)
        ):
            return False

        ranges = []
        for parent, version in self.solution_decisions.items():
            if parent is ROOT:
                continue

            dependencies = self.deps_cache.get((parent, version))
            if dependencies is None:
                return False

            constraint = dependencies.get(package)
            if constraint is not None:
                ranges.append(constraint)

        # Learned clauses may have narrowed the domain past all these releases.
        if ranges and any(
            not version.is_prerelease
            and (package, version) in self.deps_cache
            and (package, version) not in self.yanked_versions
            and all(version in constraint for constraint in ranges)
            for version in self.versions_only(package, files)
        ):
            self._postponed_yank = True
            return True

        return False

    @contextmanager
    def postpone_withdrawn_blockers(
        self, requirements: Iterable[Requirement]
    ) -> Generator[None, None, None]:
        """Check for a pin before accepting a search that postponed a withdrawn file."""
        self._searching_live_blockers = (
            self._resolution_strategy is ResolutionStrategy.HIGHEST
        )
        self._postponed_yank = False
        try:
            yield
        finally:
            self._searching_live_blockers = False

        if not self._postponed_yank:
            return

        # A different parent, including one explored later, may have supplied a pin.
        withdrawn_names = {name for name, _ in self.yanked_versions}
        declarations = chain.from_iterable(
            meta.requires_dist for meta in self.metadata_cache.values()
        )
        for req in chain(requirements, declarations):
            name = canonicalize_name(req.name)
            if name not in withdrawn_names or not is_pin(req):
                continue

            for version, file in self.versions_cache.get(name, ()):
                if file.yanked and req.specifier.contains(
                    file.version, prereleases=True
                ):
                    raise YankAdmissionRequiredError(name, version)

    def _ordered_candidates(
        self,
        normalized: str,
        version_range: VersionRange,
        all_versions: list[Version],
        version_list: list[tuple[Version, DistFile]],
    ) -> Iterator[Version]:
        """Return the in-range versions in the order the strategy walks them.

        ``VersionRange.filter`` bisects a sorted listing lazily, so HIGHEST
        walks the newest-first view and LOWEST the cached ascending one, and
        the two reverse each other while a final release is in range. When
        none is, each walk flushes its buffered pre-releases after the ones
        it admitted in place, which is not a mirror image, so LOWEST falls
        back to reversing the newest-first walk whenever its first match is
        a pre-release.
        """
        if self.wants_lowest(normalized):
            ascending = self._ascending_versions(normalized, version_list)
            oldest_first = version_range.filter(ascending)
            first = next(oldest_first, None)
            if first is None:
                return iter(())

            if first.is_prerelease:
                candidates = reversed(list(version_range.filter(all_versions)))
            else:
                candidates = chain((first,), oldest_first)
        else:
            candidates = version_range.filter(all_versions)

        if self.defer_yanked and self.yanked_versions:
            return self._live_releases_first(normalized, version_list, candidates)
        return candidates

    def _preferred_version(
        self,
        package: str,
        base: str,
        extra: str | None,
        normalized: str,
        version_range: VersionRange,
    ) -> Version | None:
        """Return the preferred version for ``package``, or None to pick fresh.

        A preference is honored only when it is in range and usable here: a
        base version needs extractable metadata, an extras proxy
        additionally needs to declare the extra.  A package the strategy
        wants lowest for keeps its own floor, so alignment cannot make the
        result depend on the order the targets resolve in.
        """
        preferred = self._preferences.get(normalized)
        if preferred is None or self.wants_lowest(normalized):
            return None

        version_list = self.fetch_versions(package)

        # The proxy's range is built full(), so intersect it with the base's
        # positive range, which carries the pre-release admission granted by
        # the requirement that named the extra.  This mirrors
        # choose_extra_version.
        admit_range = version_range
        if extra is not None:
            base_range = self.solution_ranges.get(normalized)
            if base_range is not None:
                admit_range = version_range & base_range

        listed = self._listed_preference(
            normalized, version_list, admit_range, preferred
        )
        if listed is None:
            return None

        usable = (
            _extras.version_provides_extra(self, base, extra, listed)
            if extra is not None
            else self._look_ahead_ok(normalized, listed, check_decisions=True)
        )
        return listed if usable else None

    def _listed_preference(
        self,
        normalized: str,
        version_list: list[tuple[Version, DistFile]],
        admit_range: VersionRange,
        preferred: Version,
    ) -> Version | None:
        """Find the current release matching the preference and the requested range."""
        if preferred.is_prerelease:
            # The complete listing determines whether a fallback prerelease is admitted.
            versions = self.versions_only(normalized, version_list)
            admitted = admit_range.filter(versions)
            return next((listed for listed in admitted if listed == preferred), None)

        start = _metadata_resolver.release_start(version_list, preferred)
        if start < len(version_list):
            # Equal versions can have different text under a literal requirement.
            listed = version_list[start][0]
            if listed == preferred and listed in admit_range:
                return listed
        return None

    def has_satisfying_version(
        self, package: str, version_range: RangeProtocol[Version]
    ) -> bool:
        """Report whether a usable version exists without affecting later decisions.

        Runs the real ``choose_version`` so look-ahead rejections count, then
        clears its clauses, pending blocks, and force-backtrack state. The
        probed package's no-versions reason and permanent metadata-ban evidence
        may remain because they affect only failure diagnostics.

        Candidate-specific integrity, metadata, policy, and format failures
        count as unsatisfied. Transport failures propagate. Decision-affecting
        state is restored either way.
        """
        saved_counts = dict(self._force_backtrack_counts)
        saved_reasons = dict(self._no_versions_reasons)

        self._probing_satisfiable = True
        try:
            return self.choose_version(package, version_range) is not None
        except _candidate_errors():
            return False
        finally:
            self._probing_satisfiable = False
            self.consume_pending_clauses()
            self.consume_force_backtrack_targets()
            _lookahead.reset_pending_blocks(self)
            self._force_backtrack_counts = saved_counts

            # Restore the snapshot but keep the probe's own blocker reason.
            probed_reason = self._no_versions_reasons.get(package)
            self._no_versions_reasons = saved_reasons
            if probed_reason is not None:
                self._no_versions_reasons[package] = probed_reason

    def _run_full_scan(
        self,
        normalized: str,
        first: Version,
        rest: Iterator[Version],
        wheel_by_version: Mapping[Version, DistFile],
        package: str,
        all_versions: list[Version],
        version_range: RangeProtocol[Version],
    ) -> Version | None:
        """Run the decision-aware look-ahead scan over candidates.

        After the first rejection, draw only the batches needed for prefetch.
        """
        broad_rejections = 0
        if self._look_ahead_ok(normalized, first, check_decisions=True):
            self._flush_selection_blocks(normalized)
            return first
        self.stats.look_ahead_rejections += 1
        broad_rejections += 1

        try:
            found = self._scan_candidates_pipelined(
                normalized,
                rest,
                wheel_by_version,
                broad_rejections,
                version_range,
                first_candidate=first,
            )
        except YankAdmissionRequiredError as exc:
            if (
                exc.package != normalized
                or self._probing_satisfiable
                or not self._discard_shared_range_block()
            ):
                raise

            # Let the solver see the live candidate's real dependency before
            # starting an admission search for a less preferred release.
            found = first

        if found is not None:
            self._flush_selection_blocks(normalized)
            return found

        # Every candidate rejected. Flush so the resolver replaces the default
        # NO_VERSIONS clause with the grouped binary incompatibilities.
        blockers, metadata = self._capture_lookahead_blockers(normalized)
        self._flush_pending_blocks()
        self._record_no_versions_reason(
            package, all_versions, blockers=blockers, metadata=metadata
        )
        return None

    def _scan_candidates_pipelined(
        self,
        normalized: str,
        remaining: Iterator[Version],
        wheel_by_version: Mapping[Version, DistFile],
        broad_rejections: int,
        version_range: RangeProtocol[Version],
        *,
        first_candidate: Version | None = None,
    ) -> Version | None:
        """Scan ``remaining`` with ``PREFETCH_DEPTH`` batches in flight.

        Returns the first ``_look_ahead_ok`` version, or ``first_candidate``
        if the scan trips the monolithic-rejection abort, or ``None`` when
        every candidate was rejected.  Caller flushes pending blocks on
        every return path.

        Abort semantics: when ``broad_rejections`` crosses
        ``_LOOKAHEAD_ABORT_THRESHOLD`` and every queued rejection for
        ``normalized`` shares one ``(blocker_pkg, blocker_version)``,
        discard the misleading pending decision blocks for
        ``normalized`` and return ``first_candidate``.  The resolver then
        decides that candidate tentatively, ``get_dependencies`` emits the
        actual dep-range clause, and pubgrub back-jumps the offending
        blocker on its own.  Sound because no clause is emitted by the
        abort path.
        """
        # Front-load deep metadata so a walk past the first batch hits cache.
        self._prefetch_walk_ahead(normalized, version_range)

        in_flight: deque[
            tuple[list[Version], list[tuple[Version, str, str, Waitable]]]
        ] = deque()
        for _ in range(self.PREFETCH_DEPTH):
            batch = list(islice(remaining, self.PREFETCH_BATCH))
            if not batch:
                break

            submitted = self._prefetch_batch(normalized, batch, wheel_by_version)
            in_flight.append((batch, submitted))

        while in_flight:
            batch, submitted = in_flight.popleft()
            # Refill before awaiting so the next fetch overlaps the wait.
            next_batch = list(islice(remaining, self.PREFETCH_BATCH))
            if next_batch:
                next_submitted = self._prefetch_batch(
                    normalized, next_batch, wheel_by_version
                )
                in_flight.append((next_batch, next_submitted))
            self._await_metadata_batch(normalized, submitted)
            outcome, broad_rejections = self._scan_batch(
                normalized, batch, broad_rejections, first_candidate
            )
            if outcome is not None:
                return outcome
        return None

    def _scan_batch(
        self,
        normalized: str,
        batch: list[Version],
        broad_rejections: int,
        first_candidate: Version | None,
    ) -> tuple[Version | None, int]:
        """Look-ahead-check each version. Return (winner, new_rejection_count).

        Winner is the first compatible candidate, or ``first_candidate``
        when the abort fires, or None to keep scanning further batches.
        """
        for version in batch:
            check_decisions = (
                self._probing_satisfiable
                or broad_rejections < self._BROAD_LA_REJECT_CAP
            )
            if self._look_ahead_ok(
                normalized, version, check_decisions=check_decisions
            ):
                return version, broad_rejections
            self.stats.look_ahead_rejections += 1
            if not check_decisions:
                continue
            broad_rejections += 1
            if first_candidate is None:
                continue
            if broad_rejections < self._LOOKAHEAD_ABORT_THRESHOLD:
                continue
            if self._probing_satisfiable:
                continue
            if self._try_abort_lookahead(normalized):
                return first_candidate, broad_rejections
        return None, broad_rejections

    def _discard_shared_range_block(self) -> bool:
        """Whether the first live candidate can expose the sole propagated blocker."""
        if (
            len(self.pending_range_blocks) != 1
            or self.pending_blocks
            or self.pending_root_blocks
            or self.pending_metadata_blocks
            or self.pending_self_blocks
        ):
            return False

        # Each rejected candidate recorded a blocker, including the first.
        key, _ = self.pending_range_blocks.popitem()
        del self.pending_range_dep_ranges[key]
        return True

    def _try_abort_lookahead(self, normalized: str) -> bool:
        """Run the monolithic-rejection abort. Return True when it fires.

        Firing queues the blocker for force-backtrack, up to the per-blocker
        cap; the caller then falls back to its first candidate.
        """
        blocker = self._should_abort_lookahead(normalized)
        if blocker is None:
            return False
        self._discard_pending_decision_blocks(normalized)
        blocker_pkg, _ = blocker
        prior_fires = self._force_backtrack_counts.get(blocker_pkg, 0)
        if (
            blocker_pkg not in self._force_backtrack_targets
            and prior_fires < self._MAX_FORCE_BACKTRACKS_PER_PKG
        ):
            self._force_backtrack_targets.append(blocker_pkg)
            self._force_backtrack_counts[blocker_pkg] = prior_fires + 1
        return True

    def _should_abort_lookahead(self, normalized: str) -> tuple[str, Version] | None:
        """Return the single shared blocker if every rejection blames it.

        The trigger is intentionally narrow: only when *every* rejection for
        ``normalized`` is a decision block with the same ``(blocker_pkg,
        blocker_version)`` key and no other kind of block was queued.
        Returns ``(blocker_pkg, blocker_version)`` when the condition holds,
        else ``None``.  Mixed-cause scans keep the per-version clauses
        because at least one rejection cause is a real constraint the
        resolver still needs to learn.
        """
        seen: set[tuple[str, Version]] = set()
        for cand, blocker_pkg, blocker_version in self.pending_blocks:
            if cand == normalized:
                seen.add((blocker_pkg, blocker_version))
                if len(seen) > 1:
                    return None
        if len(seen) != 1 or self._has_non_decision_block(normalized):
            return None
        return next(iter(seen))

    def _has_non_decision_block(self, normalized: str) -> bool:
        """Whether ``normalized`` was rejected for a reason beyond a decision.

        Range, self-dependency, root and metadata blocks each state a
        constraint the resolver still has to learn, so the abort path must
        leave their clauses alone.
        """
        return (
            normalized in self.pending_metadata_blocks
            or any(cand == normalized for cand, *_ in self.pending_range_blocks)
            or any(cand == normalized for cand, *_ in self.pending_self_blocks)
            or any(cand == normalized for cand, *_ in self.pending_root_blocks)
        )

    def _discard_pending_decision_blocks(self, normalized: str) -> None:
        """Drop decision-block entries for ``normalized`` without emitting clauses.

        Used by the look-ahead abort path: the blocker clauses the queue
        would otherwise produce are exactly the ones that mislead the
        resolver into picking a deep candidate.  The other block kinds are
        left in place because the abort path only fires when none exist for
        this candidate; this helper still scopes its delete to the matching
        candidate name for safety.
        """
        self.pending_blocks = defaultdict(
            list,
            {k: v for k, v in self.pending_blocks.items() if k[0] != normalized},
        )
        # Drop the matching accumulators too: a stale one would over-count a
        # later group under the same key and disable its widening.
        self.pending_decision_dep_ranges = defaultdict(
            _lookahead.DepRangeUnion.zero,
            {
                k: v
                for k, v in self.pending_decision_dep_ranges.items()
                if k[0] != normalized
            },
        )

    def wants_lowest(self, normalized: str) -> bool:
        """Whether the resolver should pick the minimum version for ``normalized``.

        Lookup keys are canonical names; extras-proxy callers must
        pass the *base* name (the strategy decision is keyed off the
        underlying package, not the proxy).
        """
        if self._resolution_strategy is ResolutionStrategy.LOWEST:
            return True
        if self._resolution_strategy is ResolutionStrategy.LOWEST_DIRECT:
            return normalized in self._direct_packages
        return False

    def _record_no_versions_reason(
        self,
        package: str,
        all_versions: list[Version],
        *,
        blockers: Sequence[_diagnosis.Blocker] = (),
        metadata: tuple[_diagnosis.MetadataBlock, ...] = (),
        version_range: VersionRange | None = None,
    ) -> None:
        """Store deferred failure evidence for ``package``.

        ``blockers`` and ``metadata`` are look-ahead rejection causes.
        ``version_range`` separates a filtered release from no match. An
        empty post-filter listing reuses its stored diagnosis, including
        offline-skipped and unusable-file pages. A later generic miss
        does not replace an earlier blocker.
        """
        if not all_versions:
            reason = self._listing_no_versions_reason(package, version_range)
        elif blockers or metadata:
            # Look-ahead rejection: candidates DID match the range but
            # were rejected.  Naming the blocker is more useful than
            # a generic "no version matches" line, which would
            # otherwise fire because ``all_versions`` contains
            # versions inside ``version_range``.
            reason = _diagnosis.NoVersionsReason(
                _diagnosis.ReasonKind.BLOCKERS,
                blockers=tuple(blockers),
                metadata=metadata,
            )
        elif package in self._no_versions_reasons:
            # The weakest reason: keep whatever is already recorded.
            return
        else:
            reason = _diagnosis.NoVersionsReason(
                _diagnosis.ReasonKind.NO_MATCH, version_range=version_range
            )
        self._no_versions_reasons[package] = reason

    def _listing_no_versions_reason(
        self, package: str, version_range: VersionRange | None
    ) -> _diagnosis.NoVersionsReason:
        """Classify a filtered listing within one requested version domain."""
        normalized = self.split_and_normalize(package)[2]
        if self.versions_cache[normalized]:
            return _diagnosis.NoVersionsReason(
                _diagnosis.ReasonKind.NO_MATCH, version_range=version_range
            )
        reason = self._empty_listing_marker(normalized)
        if reason.kind == _diagnosis.ReasonKind.FILTERED_EMPTY:
            return _diagnosis.NoVersionsReason(reason.kind, version_range=version_range)
        return reason

    def record_extra_no_versions(
        self,
        package: str,
        kind: _diagnosis.ExtraKind,
        *,
        metadata: tuple[_diagnosis.MetadataBlock, ...] = (),
        version_range: VersionRange | None = None,
        declaring_version: Version | None = None,
    ) -> None:
        """Record why an extras proxy found no version of its base to offer.

        ``choose_version`` hands a proxy to the extras chooser before either
        listing-level record is made, so without this the proxy reaches the
        report with nothing to say and the tree names a package the
        ``Diagnostics:`` section cannot.
        """
        base, extra, _ = self.split_and_normalize(package)
        if extra is None:
            msg = f"Cannot record an extra failure for {package!r} without an extra."
            raise ValueError(msg)
        self._no_versions_reasons[package] = _diagnosis.ExtraFailure(
            base,
            extra,
            kind,
            metadata=metadata,
            version_range=version_range,
            declaring_version=declaring_version,
        )

    def record_extra_base_empty(self, package: str) -> None:
        """Keep the base listing's reason when an extras proxy has no candidates."""
        _, _, normalized = self.split_and_normalize(package)
        self._no_versions_reasons[package] = self._empty_listing_marker(normalized)

    def _empty_listing_marker(self, normalized: str) -> _diagnosis.NoVersionsReason:
        """Classify a package the filter left with nothing, without walking it.

        Reads only what the index client already holds, so an ask that ends
        here during ordinary backtracking builds no sentence.
        """
        index = self.coordinator.index
        if index.get_listing(normalized):
            return _diagnosis.FILTERED_EMPTY
        if index.is_offline_listing_miss(normalized):
            return _diagnosis.OFFLINE_MISS

        served = self._served_page_marker(normalized)
        if served is not None:
            return served
        return self._absent_listing_marker(normalized)

    def _served_page_marker(
        self, normalized: str
    ) -> _diagnosis.NoVersionsReason | None:
        """Classify an empty listing by the marks its page was stored with.

        One page can carry several, so the order is the one the report
        prefers: the most specific reason nothing came off the page first,
        the bare fact that it named files last.  ``None`` when no index
        marked a page for ``normalized``.
        """
        index = self.coordinator.index
        if index.is_unreadable_only_listing(normalized):
            return _diagnosis.UNREADABLE_ONLY
        if index.is_unreachable_only_listing(normalized):
            return _diagnosis.UNREACHABLE_ONLY
        if index.is_all_yanked_listing(normalized):
            return _diagnosis.YANKED_ONLY
        if index.is_no_usable_file_listing(normalized):
            return _diagnosis.NONE_USABLE
        return None

    def _absent_listing_marker(self, normalized: str) -> _diagnosis.NoVersionsReason:
        """Classify a package no index served a page for.

        A pin routes the ask to one index, so missing there is not missing
        from the configured set.
        """
        index_name = self.coordinator.index.pinned_listing_index(normalized)
        if index_name is not None:
            return _diagnosis.PinnedIndexMiss(index_name)
        return _diagnosis.ABSENT

    def _capture_lookahead_blockers(
        self, normalized: str
    ) -> tuple[list[_diagnosis.Blocker], tuple[_diagnosis.MetadataBlock, ...]]:
        """Snapshot the pending look-ahead rejections for ``normalized``.

        Returns one record per dependency the scan found holding every
        candidate out, plus the metadata failures recorded against them.
        The queues reset at the next flush, so the ranges are taken now and
        spelled only if the resolve fails.
        """
        out: list[_diagnosis.Blocker] = []

        for cand, blocker_pkg, blocker_version in self.pending_blocks:
            if cand != normalized:
                continue
            recorded = self.pending_decision_dep_ranges[
                (cand, blocker_pkg, blocker_version)
            ]

            # The blocker is decided, so the record keeps that version rather
            # than a singleton range, which has no specifier form.
            out.append(
                _diagnosis.Blocker(
                    _diagnosis.BlockerKind.DECIDED,
                    blocker_pkg,
                    _declared_ranges(recorded),
                    blocker_version,
                )
            )

        for cand, blocker_pkg, pos_range in self.pending_range_blocks:
            if cand != normalized:
                continue
            recorded = self.pending_range_dep_ranges[(cand, blocker_pkg, pos_range)]
            out.append(
                _diagnosis.Blocker(
                    _diagnosis.BlockerKind.HELD,
                    blocker_pkg,
                    _declared_ranges(recorded),
                    pos_range,
                )
            )

        for cand, dep_range in self.pending_self_blocks:
            if cand != normalized:
                continue

            # The proof names the rejected self requirements. Leave room for
            # a listing diagnosis if a different release could repair the edge.
            held = self.solution_ranges.get(cand)
            if (
                held is not None
                and dep_range.is_disjoint(held)
                and not _listing.dropped_release_in_range(self, cand, held)
            ):
                out.append(
                    _diagnosis.Blocker(
                        _diagnosis.BlockerKind.HELD, cand, (dep_range,), held
                    )
                )

        for (
            cand,
            blocker_pkg,
            dep_range,
            root_range,
        ) in self.pending_root_blocks:
            if cand != normalized:
                continue
            out.append(
                _diagnosis.Blocker(
                    _diagnosis.BlockerKind.ROOT,
                    blocker_pkg,
                    (dep_range,),
                    root_range,
                )
            )

        meta = self.pending_metadata_blocks.get(normalized) or {}
        return out, tuple(meta.values())

    def record_root_ban(
        self,
        normalized: str,
        blocker: str,
        declared: VersionRange,
        root_range: VersionRange,
        versions: Sequence[Version],
    ) -> None:
        """Retain a root constraint and its rejected versions across scans."""
        recorded = self._root_ban_versions.setdefault(normalized, {})
        banned = recorded.setdefault((blocker, declared, root_range), {})
        banned.update(dict.fromkeys(versions))

    def record_metadata_ban(
        self, normalized: str, blocks: Mapping[Version, _diagnosis.MetadataBlock]
    ) -> None:
        """Accumulate the metadata errors behind ``normalized``'s permanent ban.

        The ban lasts the whole resolve, so its reason has to outlive the scan
        that raised it, and bans from several scans union into one line.
        """
        recorded = self._metadata_ban_blocks.setdefault(normalized, {})
        for version, message in blocks.items():
            recorded.setdefault(version, message)

    def _root_bans(
        self, normalized: str, failed_range: RangeProtocol[Version] | None
    ) -> list[_diagnosis.RootBan]:
        """Return root bans restricted to failed_range; None includes all versions."""
        bans: list[_diagnosis.RootBan] = []
        recorded = self._root_ban_versions.get(normalized, {})
        for (blocker, declared, root_range), banned in recorded.items():
            versions = tuple(
                version
                for version in banned
                if failed_range is None or version in failed_range
            )
            if not versions:
                continue
            bans.append(
                _diagnosis.RootBan(
                    _diagnosis.Blocker(
                        _diagnosis.BlockerKind.ROOT, blocker, (declared,), root_range
                    ),
                    versions,
                )
            )
        return bans

    def _metadata_bans(
        self, normalized: str, failed_range: RangeProtocol[Version] | None
    ) -> list[_diagnosis.MetadataBlock]:
        """Return metadata bans within failed_range, or all bans when it is None."""
        recorded = self._metadata_ban_blocks.get(normalized, {})
        return [
            block
            for version, block in recorded.items()
            if failed_range is None or version in failed_range
        ]

    def extra_requirement_range(
        self, package: str, incompatibility: Incompatibility[str, Version]
    ) -> VersionRange | None:
        """Recover an extras proxy's base bounds from the failure proof."""
        base, _ = split_extra(package)
        allowed: VersionRange | None = None
        for node in incompatibility.walk():
            if node.cause not in (
                IncompatibilityCause.ROOT,
                IncompatibilityCause.DEPENDENCY,
            ):
                continue
            if not any(
                term.package == package and not term.is_positive()
                for term in node.terms[1:]
            ):
                continue

            if node.cause is IncompatibilityCause.ROOT:
                domains = [self.root_requirements[base]]
            else:
                parent = node.terms[0]
                # Widened clauses can cover releases with different base bounds.
                domains = [
                    deps[base]
                    for (name, version), deps in self.deps_cache.items()
                    if name == parent.package
                    and version in parent.constraint
                    and package in deps
                ]

            for domain in domains:
                allowed = domain if allowed is None else allowed | domain

        if allowed is not None:
            allowed &= self.root_requirements.get(base, VersionRange.full())
            allowed &= self.constraints.get(base, VersionRange.full())

        return allowed

    def get_no_versions_reason(
        self,
        package: str,
        failed_range: RangeProtocol[Version] | None = None,
        *,
        availability_range: RangeProtocol[Version] | None = None,
    ) -> Diagnostic | None:
        """Return the recorded no-versions diagnostic for package.

        Specific recorded causes take precedence over permanent bans.
        ``failed_range`` restricts banned versions; None includes every ban.
        ``availability_range`` scopes listing causes apart from dependency conflicts.
        """
        normalized = self.split_and_normalize(package)[2]
        recorded = self._no_versions_reasons.get(package)
        listing_range = (
            failed_range if availability_range is None else availability_range
        )
        if isinstance(listing_range, VersionRange) and (
            recorded is None
            or recorded.kind
            in (
                _diagnosis.ReasonKind.NO_MATCH,
                _diagnosis.ReasonKind.FILTERED_EMPTY,
            )
        ):
            versions = self.versions_cache.get(normalized)
            if versions is not None:
                # A no-versions clause can cover more than the user's constraint.
                constraint = self.constraints.get(normalized)
                if constraint is not None:
                    listing_range &= constraint
                # A reporting query must not retain another requirement's domain.
                recorded = (
                    self._listing_no_versions_reason(package, listing_range)
                    if not list(listing_range.filter([v for v, _ in versions]))
                    else None
                )
        if recorded is not None and not recorded.is_generic:
            return self._render_no_versions_reason(package, recorded)

        bans = self._root_bans(normalized, failed_range)
        blocks = self._metadata_bans(normalized, failed_range)
        if bans or blocks:
            return _diagnosis.ban_diagnostic(self, normalized, bans, blocks)
        if recorded is None:
            return None
        return self._render_no_versions_reason(package, recorded)

    def _render_no_versions_reason(
        self, package: str, recorded: _diagnosis.NoVersionsReason
    ) -> Diagnostic:
        """Turn one recorded marker into the entry the user reads."""
        fixed = _diagnosis.FIXED_DIAGNOSTICS.get(recorded.kind)
        if fixed is not None:
            return fixed
        if recorded.kind == _diagnosis.ReasonKind.BLOCKERS:
            _, _, normalized = self.split_and_normalize(package)
            return _diagnosis.blockers_diagnostic(
                self, normalized, recorded.blockers, recorded.metadata
            )
        if isinstance(recorded, _diagnosis.PinnedIndexMiss):
            return _diagnosis.pinned_index_diagnostic(recorded.index_name)
        if isinstance(recorded, _diagnosis.ExtraFailure):
            searched = recorded.version_range
            return _diagnosis.extra_diagnostic(
                recorded,
                "" if searched is None else self._format_blocker_range(searched),
            )
        return self._render_listing_reason(package, recorded)

    def _render_listing_reason(
        self, package: str, recorded: _diagnosis.NoVersionsReason
    ) -> Diagnostic:
        """Render the two markers whose entry comes from the listing walk.

        Falls back to the no-match line wherever the walk has nothing to
        say: a local, VCS or archive source has no index page for a filter
        to have dropped anything from, and an in-range marker whose range
        holds nothing the filter dropped is a requirement for a version the
        index never published.
        """
        _, _, normalized = self.split_and_normalize(package)
        in_range = None
        if recorded.kind != _diagnosis.ReasonKind.FILTERED_EMPTY:
            # A version the index never published needs no per-file explanation.
            in_range = recorded.version_range
            if in_range is None or not _listing.dropped_release_in_range(
                self, normalized, in_range
            ):
                return _diagnosis.NO_MATCH

        diagnosis = self.diagnose_listing(normalized)
        if diagnosis is None:
            return _diagnosis.NO_MATCH
        if in_range is None:
            return _diagnosis.empty_listing_diagnostic(
                self, normalized, diagnosis, recorded.version_range
            )
        return (
            _diagnosis.in_range_diagnostic(self, normalized, in_range, diagnosis)
            or _diagnosis.NO_MATCH
        )

    def diagnose_listing(self, normalized: str) -> _diagnosis.ListingDiagnosis | None:
        """Attribute ``normalized``'s listing drops, once per package per target.

        The walk calls the filter's own predicates, which bump counters the
        benchmarks read, so it is bracketed: whatever it added to
        :attr:`stats` and to the per-version tag tally is taken back before
        the answer is returned.
        """
        cached = self.listing_diagnoses.get(normalized, _Unset.FIELD)
        if cached is not _Unset.FIELD:
            return cached

        files = self.coordinator.index.get_listing(normalized)
        if files is None:
            # A pending request can still publish the files that explain this failure.
            return None
        if not files:
            self.listing_diagnoses[normalized] = None
            return None

        before = _counters(self.stats)
        tag_counts = dict(self.tag_excluded_wheels_by_version)
        try:
            with self.reading_listing(normalized, files):
                diagnosis = _diagnosis.walk_listing(self, normalized, files)
        finally:
            _restore(self.stats, before)
            self.tag_excluded_wheels_by_version.clear()
            self.tag_excluded_wheels_by_version.update(tag_counts)

        self.listing_diagnoses[normalized] = diagnosis
        return diagnosis

    def filtered_sdist_diagnostic(
        self, normalized: str, version: Version
    ) -> Diagnostic | None:
        """Name the listing-filter rung that took ``version``'s sdist.

        Asked while rendering a failure, for a version the metadata ladder
        marked: it knew the index published an sdist and that the filter
        removed it, but naming the rung is a walk, so it left the marker
        instead.  Returns the report entry, or ``None`` when the walk cannot
        name a rung.
        """
        diagnosis = self.diagnose_listing(normalized)
        if diagnosis is None:
            return None
        return _diagnosis.filtered_sdist_diagnostic(
            self, normalized, version, diagnosis
        )

    def override_source(
        self,
        canonical_name: str,
        version: Version,
        index_name: str | None,
        *,
        field: _diagnosis.Field,
    ) -> _diagnosis.Remedy:
        """Return the config layer that set ``field`` for this candidate.

        Reads the two override surfaces through the same matcher
        :meth:`_effective_field` reads them with, but never raises: it runs
        while a failure is being rendered, where the probe may already have
        swallowed the conflict :meth:`_effective_field` would.
        """
        value = _SOURCE_VALUES[field]
        override = self._matching_package_override(canonical_name, version, value)
        if override is not None:
            return self._entry_remedy(field, _diagnosis.OverrideLayer.PACKAGE, override)

        if index_name is not None:
            index = self._index_overrides.get(index_name)
            if index is not None and value(index) is not _Unset.FIELD:
                return _diagnosis.Remedy(
                    field,
                    _diagnosis.OverrideLayer.INDEX,
                    index_name,
                    index_name,
                )

        scoped = self._scoped_exception(canonical_name, version, field, value)
        if scoped is not None:
            return scoped

        bare = self._bare_name_entry(canonical_name)
        if bare is not None:
            return self._entry_remedy(
                field, _diagnosis.OverrideLayer.GLOBAL_BARE_ENTRY, bare
            )
        return _diagnosis.Remedy(
            field, _diagnosis.OverrideLayer.GLOBAL, "", canonical_name
        )

    def _entry_remedy(
        self,
        field: _diagnosis.Field,
        layer: _diagnosis.Layer,
        override: PackageOverride,
    ) -> _diagnosis.Remedy:
        """Build the remedy that changes ``override``'s own config entry."""
        label = override.source_label
        return _diagnosis.Remedy(
            field,
            layer,
            label or str(override.requirement),
            str(override.requirement),
            self._entry_covers(label),
        )

    def _entry_covers(self, label: str) -> int:
        """Count the packages the entry labelled ``label`` matches.

        A ``[[package-rules]]`` entry becomes one override per requirement
        in its ``match`` list, each carrying the entry's label, so a remedy
        naming the entry can say how much changing it moves.  An override a
        host built itself carries no label and speaks for its own package.
        """
        if not label:
            return 1
        return len(
            {
                override.name
                for override in self._package_overrides
                if override.source_label == label
            }
        )

    def _scoped_exception(
        self,
        canonical_name: str,
        version: Version,
        field: _diagnosis.Field,
        value: Callable[[PackageOverride | IndexOverride], object],
    ) -> _diagnosis.Remedy | None:
        """Suggest a standard selector outside existing ranges setting the field."""
        scoped = [
            override
            for override in self._package_overrides
            if override.name == canonical_name and value(override) is not _Unset.FIELD
        ]
        if not scoped:
            return None

        uncovered = SpecifierSet(f"=={version}").to_range()
        for override in scoped:
            uncovered -= override.version_range
        selector = uncovered.to_specifier_set()
        layer: _diagnosis.Layer = (
            _diagnosis.OverrideLayer.GLOBAL_SCOPED_OVERLAP
            if selector is None
            else _diagnosis.OverrideLayer.GLOBAL_SCOPED_ENTRY
        )
        first = scoped[0]
        return _diagnosis.Remedy(
            field,
            layer,
            first.source_label or str(first.requirement),
            "" if selector is None else f"{canonical_name}{selector}",
            self._entry_covers(first.source_label),
        )

    def _bare_name_entry(self, canonical_name: str) -> PackageOverride | None:
        """Return the name-keyed entry a bare-name remedy would collide with.

        Asked where no entry sets the failing field, so the remedy is the
        one that writes ``packages."<name>"``.  Where the package already
        has a table under that exact key, TOML refuses a second declaration
        of it and the remedy has to name the table instead.  A
        ``[[package-rules]]`` entry is an array element rather than that
        table, so it does not collide.
        """
        for override in self._package_overrides:
            if (
                override.name_keyed
                and override.name == canonical_name
                and str(override.requirement) == canonical_name
            ):
                return override
        return None

    def _prefetch_batch(
        self,
        package: str,
        versions: list[Version],
        wheel_by_version: Mapping[Version, DistFile],
    ) -> list[tuple[Version, str, str, Waitable]]:
        """See :func:`nab_provider._provider.listing.prefetch_batch`."""
        return _listing.prefetch_batch(self, package, versions, wheel_by_version)

    def _await_metadata_batch(
        self,
        package: str,
        submitted: list[tuple[Version, str, str, Waitable]],
    ) -> None:
        """See :func:`nab_provider._provider.listing.await_metadata_batch`."""
        _listing.await_metadata_batch(self, package, submitted)

    def receive_partial_solution_hint(
        self,
        positive_ranges: Mapping[str, RangeProtocol[Version]],
        decisions: Mapping[str, Version],
    ) -> None:
        """Accept a snapshot of the resolver's positive ranges and decisions.

        Decision-only forward checking is safer than reasoning over
        derivations because backjumping a decision also undoes its derivations.

        Both maps are read-only and pinned to the moment the caller took them,
        so storing the references is enough. The resolver builds its ranges
        from the :class:`VersionRange` values this provider hands it, which
        the cast records.
        """
        self.solution_ranges = cast("Mapping[str, VersionRange]", positive_ranges)
        self.solution_decisions = decisions

    def _look_ahead_ok(
        self, package: str, version: Version, *, check_decisions: bool = True
    ) -> bool:
        """See :func:`nab_provider._provider.lookahead.look_ahead_ok`."""
        return _lookahead.look_ahead_ok(
            self, package, version, check_decisions=check_decisions
        )

    def _flush_selection_blocks(self, normalized: str) -> None:
        """Postpone self-rejection clauses on the first successful scan."""
        if self.pending_self_blocks and (
            self._probing_satisfiable
            or normalized not in self._deferred_self_rejections
        ):
            # Cached dependencies reproduce these rejections on a later scan.
            # Publish them on that visit to bound repeated work during backtracking.
            # An availability probe discards its clauses and does not count as a visit.
            if not self._probing_satisfiable:
                self._deferred_self_rejections.add(normalized)
            self.pending_self_blocks.clear()

        self._flush_pending_blocks()

    def _flush_pending_blocks(self) -> None:
        """See :func:`nab_provider._provider.lookahead.flush_pending_blocks`."""
        _lookahead.flush_pending_blocks(self)

    def consume_pending_clauses(self) -> list[Incompatibility[str, Version]]:
        """Drain queued binary clauses for the resolver to absorb."""
        clauses = self.pending_clauses
        self.pending_clauses = []
        return clauses

    def consume_force_backtrack_targets(self) -> list[str]:
        """Drain blocker packages queued by the look-ahead abort path.

        See ``ResolverProvider.consume_force_backtrack_targets`` for the
        contract.  Returning a non-empty list asks the resolver to skip
        deciding the candidate just returned by ``choose_version`` and
        instead targeted-back-track these packages immediately.
        """
        targets = self._force_backtrack_targets
        self._force_backtrack_targets = []
        return targets

    def _ascending_versions(
        self,
        normalized: str,
        version_list: list[tuple[Version, DistFile]],
    ) -> list[Version]:
        """Return the ascending version universe for ``normalized``, cached.

        The reversed ``versions_only`` view of the post-filter listing, so
        pre-release, dev, post, and local versions all fence widening.
        A withdrawn version retained for admission also bounds the gap
        around its neighbors.
        """
        cached = self._ascending_versions_cache.get(normalized)
        if cached is None:
            cached = list(reversed(self.versions_only(normalized, version_list)))
            self._ascending_versions_cache[normalized] = cached
        return cached

    def widen_decision(self, package: str, version: Version) -> VersionRange | None:
        """Return the widened parent range for a decided ``version``, or None.

        For a base package the range spans adjacent listed versions whose
        cached dependency dicts equal the decided version's, then widens to
        the open gap around that span, so every selectable version inside
        has exactly the dependencies being recorded (see
        ``ResolverProvider.widen_decision`` for the contract).  Under a
        lowest preference the upward half is capped and that side keeps
        the plain neighbor gap (see ``_span_identical_deps``); otherwise
        the span runs both ways.  Extras proxies keep the pure neighbor
        gap over the base package's universe: their dependency sets are
        per-extra-context.  Local, VCS, and archive sources (synthesized
        single-version listings) and packages whose listing is not cached
        are not widened.

        The span is computed once from ``deps_cache`` and memoized.  Later
        fetches cannot invalidate it: metadata is immutable and the
        universe never grows mid-resolve, so recomputing could only widen
        the span.  The cap is not part of the memo key: the strategy and
        the direct-package set are both fixed at construction, so
        ``wants_lowest`` gives one answer per package for the provider's
        whole life.
        """
        _, extra, normalized = self.split_and_normalize(package)
        return self._widen(normalized, version, span=extra is None)

    def widen_decision_gap(self, package: str, version: Version) -> VersionRange | None:
        """Return ``version``'s pure neighbor-gap range, or None.

        Contract: the gap contains ``version`` and no other listed version,
        so a term built from it names exactly ``version``.  Look-ahead
        terms widen through this path: a ``widen_decision`` span does not
        meet that contract.  Gating matches ``widen_decision``.
        """
        _, _, normalized = self.split_and_normalize(package)
        return self._widen(normalized, version, span=False)

    def _widen(
        self, normalized: str, version: Version, *, span: bool
    ) -> VersionRange | None:
        """Widen ``version`` over ``normalized``'s universe; memoized per shape."""
        if (
            normalized in self.local_sources
            or normalized in self.vcs_sources
            or normalized in self.archive_sources
        ):
            return None
        version_list = self.versions_cache.get(normalized)
        if version_list is None:
            return None

        key = (normalized, version)
        memo = self._widened_ranges if span else self._gap_widened_ranges
        widened = memo.get(key)
        if widened is None:
            universe = self._ascending_versions(normalized, version_list)
            below = bisect.bisect_left(universe, version)
            above = bisect.bisect_right(universe, version)
            if span:
                below, above = self._span_identical_deps(
                    normalized, version, universe, below, above
                )
            prev = universe[below - 1] if below else None
            nxt = universe[above] if above < len(universe) else None

            widened = VersionRange.from_bounds(
                prev, nxt, include_lower=False, include_upper=False
            )
            memo[key] = widened
        return widened

    def _span_identical_deps(
        self,
        normalized: str,
        version: Version,
        universe: list[Version],
        below: int,
        above: int,
    ) -> tuple[int, int]:
        """Extend ``[below, above)`` across neighbors with equal cached deps.

        Reads ``deps_cache`` only, never fetches.  A neighbor whose cached
        dependency dict is missing or differs fences the span; so does a
        decided version whose own deps are not cached.

        The upward half is capped when ``wants_lowest`` picks the minimum
        for this package, the same per-package answer ``choose_version``
        orders candidates by.  Under a lowest preference the answer sits
        near the floor, so an upward span carries the search away from it
        a whole run at a time; capping leaves the plain neighbor gap
        there, and the search resumes at the adjacent listed version.
        Every other package spans both ways.
        """
        cached = self.deps_cache
        deps = cached.get((normalized, version))
        if deps is None:
            return below, above
        while below and cached.get((normalized, universe[below - 1])) == deps:
            below -= 1
        if self.wants_lowest(normalized):
            return below, above
        top = len(universe)
        while above < top and cached.get((normalized, universe[above])) == deps:
            above += 1
        return below, above

    def narrow_for_display(
        self, package: object, constraint: RangeProtocol[Version]
    ) -> RangeProtocol[Version]:
        """Map a possibly-widened ``constraint`` back onto listed versions.

        Returns a requirement admitting the same listed versions as
        ``constraint``, built from specifiers for :meth:`format_range`.
        Where no short requirement states those versions, ``constraint``
        stands if it has a specifier form. Otherwise, it is snapped onto
        the listing.

        A constraint containing every listed version becomes the full range,
        so it reads as "any version".  One containing none is returned
        unchanged, as is any constraint under an empty listing: promoting
        there would widen a constraint no version satisfies.

        Render-time only and cache-only: the ROOT sentinel (a non-str
        package) and packages whose listing is not cached return
        ``constraint`` unchanged, as do other range backends. Nothing is fetched.
        """
        if not isinstance(package, str) or not isinstance(constraint, VersionRange):
            return constraint
        _, _, normalized = self.split_and_normalize(package)
        version_list = self.versions_cache.get(normalized)
        if version_list is None:
            return constraint

        # Conflict reports ask for the same ranges many times.
        key = (normalized, constraint)
        narrowed = self._narrowed_ranges.get(key)
        if narrowed is None or (
            narrowed.source is not None and narrowed.source is not constraint
        ):
            universe = self._ascending_versions(normalized, version_list)
            narrowed = narrow_over_listing(constraint, universe)
            self._narrowed_ranges[key] = narrowed

        return constraint if narrowed.result is None else narrowed.result

    def format_range(self, constraint: RangeProtocol[Version]) -> str:
        """Render ``constraint`` for a failure report.

        ``VersionRange`` has no ``__str__``, so interpolating one gives the
        debug repr, including the internal boundary-kind sentinels.  A range a
        specifier set can spell reads as that specifier set, so ``==3.0.0``
        shows the way a user would have written it.

        An unconstrained range renders as nothing, leaving the package name to
        carry the line, and the empty range gets a phrase rather than the
        ``<0`` from a specifier set. A range without a specifier-set
        form, such as a disjunction, keeps the range's own rendering. Other
        backends also supply their own rendering.
        """
        if not isinstance(constraint, VersionRange):
            return str(constraint)
        if constraint.is_empty:
            return "no version"
        if (~constraint).is_empty:
            return ""
        specifier_set = constraint.to_specifier_set()
        if specifier_set is None:
            return str(constraint)
        return str(specifier_set)

    def _format_blocker_range(self, constraint: RangeProtocol[Version]) -> str:
        """Render one side of a blocker line, naming an unconstrained range.

        :meth:`format_range` spells an unconstrained range as nothing, which
        would end the line on a dangling ``in``.
        """
        return self.format_range(constraint) or "any version"

    def get_dependencies(
        self, package: str, version: Version
    ) -> dict[str, VersionRange]:
        """Fetch .metadata and return dependencies as VersionRange."""
        self.stats.get_dependencies_calls += 1

        base, extra, normalized = self.split_and_normalize(package)
        if extra is not None:
            return _extras.get_extra_dependencies(self, base, extra, version)

        cache_key = (normalized, version)
        if self.yanked_versions and cache_key in self.yanked_versions:
            _metadata_resolver.require_yank_admission(
                self, self.fetch_versions(base), normalized, version
            )

        if cache_key in self.deps_cache:
            return self.deps_cache[cache_key]
        cached_unsupported = self._unsupported_sdists.get(cache_key)
        if cached_unsupported is not None:
            raise cached_unsupported.as_error(UnsupportedSdistError)
        cached_invalid = self._invalid_metadata.get(cache_key)
        if cached_invalid is not None:
            raise cached_invalid.as_error(MetadataError)

        versions = self.fetch_versions(package)
        if self.yanked_versions and cache_key in self.yanked_versions:
            _metadata_resolver.require_yank_admission(
                self, versions, normalized, version
            )

        # Local, VCS, and archive sources pre-populate metadata during
        # fetch_versions.
        if cache_key in self.metadata_cache and (
            normalized in self.local_sources
            or normalized in self.vcs_sources
            or normalized in self.archive_sources
        ):
            _metadata_resolver.cache_deps_from_metadata(
                self, cache_key, self.metadata_cache[cache_key]
            )
            return self.deps_cache[cache_key]

        # Skip-fetch: a complete ``dependencies`` override (even an empty
        # tuple) supplies the deps, so no METADATA fetch or build is needed.
        # After the local/VCS/archive branch so sources still materialise;
        # metadata caching applies the remaining override fields to the bare
        # record.
        if self.effective_dependencies(normalized, version) is not None:
            _metadata_resolver.require_yank_admission(
                self, versions, normalized, version
            )
            _metadata_resolver.cache_deps_from_metadata(
                self,
                cache_key,
                WheelMetadata(name=normalized, version=version),
            )
            self.prefetch_new_deps(self.deps_cache[cache_key])
            return self.deps_cache[cache_key]

        # A queued sidecar and a direct read must pass the same sibling check.
        _listing.parse_prefetched_metadata(self, cache_key)
        if cache_key in self.deps_cache:
            return self._checked_index_dependencies(cache_key, versions)

        metadata_text, from_sdist = _metadata_resolver.resolve_metadata(
            self, versions, package, version
        )
        self._parse_and_cache_metadata_guarded(
            cache_key, metadata_text, from_sdist=from_sdist
        )

        deps = self._checked_index_dependencies(cache_key, versions)
        self.stats.metadata_fetched += 1
        self.prefetch_new_deps(deps)
        return deps

    def _checked_index_dependencies(
        self, cache_key: tuple[str, Version], versions: list[tuple[Version, DistFile]]
    ) -> dict[str, VersionRange]:
        """Return parsed dependencies after checking the resident wheels."""
        package, version = cache_key
        if (
            self.consistent_metadata_contexts is not None
            and self.effective_assume_consistent_metadata(
                package, version, self.serving_index(package)
            )
        ):
            return self.deps_cache[cache_key]

        try:
            compared = _metadata_resolver.check_sibling_metadata_divergence(
                self, versions, package, version
            )
        except Exception:
            # A failed candidate probe can be followed by a real dependency read.
            del self.deps_cache[cache_key]
            del self._extra_deps[cache_key]
            del self.deferred_url_extras[cache_key]
            del self.metadata_cache[cache_key]
            raise
        if compared:
            # Tied wheels must agree on the dependencies of all their extras.
            self.consulted_markers.update(
                req.marker
                for req in self.metadata_cache[cache_key].requires_dist
                if req.marker is not None
            )

        return self.deps_cache[cache_key]

    def _parse_and_cache_metadata_guarded(
        self, cache_key: tuple[str, Version], metadata_text: str, *, from_sdist: bool
    ) -> None:
        """Parse fetched metadata, routing each failure to its own cache.

        A disallowed build, a candidate ruled out by its own metadata, and an
        unparseable payload each record their own failure kind so a re-query
        is answered from cache. Hard errors propagate unrecorded.
        """
        package, version = cache_key

        try:
            self.parse_and_cache_metadata(
                cache_key, metadata_text, from_sdist=from_sdist
            )
        except UnsupportedSdistError as exc:
            self._unsupported_sdists[cache_key] = _diagnosis.MetadataBlock.from_error(
                exc
            )
            raise
        except (ForeignMetadataError, IncompatiblePythonError) as exc:
            self._invalid_metadata[cache_key] = _diagnosis.MetadataBlock.from_error(exc)
            raise
        except (
            UnavailableMetadataError,
            SdistHashMismatchError,
            MetadataHashMismatchError,
            IndexAccessError,
            UnsupportedVcsError,
            NotImplementedError,
            InvalidUploadTimeError,
            OverrideConflictError,
        ):
            # A hash mismatch, a build-remote archive the index failed to serve,
            # a refused direct-URL dep, a naive upload-time hit, or a
            # contradictory config override while building an sdist is a hard
            # error, not a skip.
            raise
        except Exception as exc:
            logger.warning(
                "Skipping %s==%s: metadata cannot be parsed (%s)."
                " Subsequent lookups for this version reuse the cached"
                " failure and do not re-emit this warning.",
                package,
                version,
                exc,
            )
            msg = f"Invalid metadata for {package}=={version}: {exc}"
            self._invalid_metadata[cache_key] = _diagnosis.MetadataBlock(msg)
            raise MetadataError(msg) from exc

    def prefetch_new_deps(self, deps: dict[str, VersionRange]) -> None:
        """See :func:`nab_provider._provider.listing.prefetch_new_deps`."""
        _listing.prefetch_new_deps(self, deps)

    def parse_and_cache_metadata(
        self,
        cache_key: tuple[str, Version],
        metadata_text: str,
        *,
        from_sdist: bool = False,
    ) -> None:
        """See :func:`._provider.metadata_resolver.parse_and_cache_metadata`."""
        parse_metadata = (
            _metadata_resolver.parse_consistent_metadata
            if self.consistent_metadata_contexts is not None
            else _metadata_resolver.parse_and_cache_metadata
        )
        parse_metadata(self, cache_key, metadata_text, from_sdist=from_sdist)

    def split_and_normalize(self, package: str) -> tuple[str, str | None, str]:
        """Return ``(base, extra, normalized_base)`` for ``package``, cached."""
        cached = self._package_parts.get(package)
        if cached is not None:
            return cached
        base, extra = split_extra(package)
        normalized = canonicalize_name(base)
        result = (base, extra, normalized)
        self._package_parts[package] = result
        return result

    def begin_decision_scan(self) -> Callable[[str], bool] | None:
        """Open a decision scan, expiring the last one's in-flight answers.

        The coming scan re-reads the index, then holds any name it finds still
        in flight that way until the next call.

        Offers no probe under :attr:`DecisionOrder.STABLE`, where a scan waits
        for a listing instead of ranking its absence and so has nothing to wait
        on between scans.
        """
        self._scan_generation += 1
        return None if self.settle_listings else self._listing_landed

    def _listing_landed(self, package: str) -> bool:
        """Return whether the listing ``package``'s key waits on has arrived.

        Asked of the base package: an extras proxy's own ``is_ready`` reads the
        base's ``versions_cache`` entry, which ``prioritize`` fills only once
        the listing has landed, so it would hold the proxy past the arrival it
        is waiting for.
        """
        base, _, _ = self.split_and_normalize(package)
        return self.is_ready(base)

    def _arrived_source(
        self, normalized: str
    ) -> list[DistFile] | ListingSnapshot | None:
        if self._absent_listing_scan.get(normalized) == self._scan_generation:
            return None

        source = self.coordinator.index.listing_source(normalized)
        if source is None:
            self._absent_listing_scan[normalized] = self._scan_generation
        return source

    def arrived_listing(self, normalized: str) -> list[DistFile] | None:
        """Return ``normalized``'s listing, or None while it is in flight.

        The fetcher thread publishes listings asynchronously, so a bare index
        read can answer differently for two packages compared inside one
        decision scan, and differently for the two halves of one package's
        sort key.  A name first seen in flight stays in flight until the next
        ``begin_decision_scan``, so one scan sorts against one view of what
        has landed.
        """
        source = self._arrived_source(normalized)
        return source.complete() if isinstance(source, ListingSnapshot) else source

    def _settled_source(
        self, normalized: str
    ) -> list[DistFile] | ListingSnapshot | None:
        index = self.coordinator.index
        source = index.listing_source(normalized)
        if source is not None or index.get_listing_error(normalized) is not None:
            return source

        self.coordinator.request_listing(normalized).wait()
        return index.listing_source(normalized)

    def settled_listing(self, normalized: str) -> list[DistFile] | None:
        """Return ``normalized``'s listing, waiting once for it to land.

        The blocking counterpart of :meth:`arrived_listing`, used by the
        decision scan under :attr:`DecisionOrder.STABLE`: waiting for the
        fetch gives the scan the same version count whatever the HTTP
        cache held, where reading what has arrived so far does not.

        A listing that already failed is not re-requested, and one wait is
        enough because every terminal path in the fetcher sets the event.
        ``None`` still means there is no listing to count, so a caller must
        not spin on it.
        """
        source = self._settled_source(normalized)
        return source.complete() if isinstance(source, ListingSnapshot) else source

    def listing_for_priority(
        self, normalized: str
    ) -> list[DistFile] | ListingSnapshot | None:
        """Take the source whose file choices determine this package's priority."""
        if type(self) is not Provider:
            return (
                self.settled_listing(normalized)
                if self.settle_listings
                else self.arrived_listing(normalized)
            )

        return (
            self._settled_source(normalized)
            if self.settle_listings
            else self._arrived_source(normalized)
        )

    def is_ready(self, package: str) -> bool:
        """Check if a package's listing is available without blocking.

        Used by the resolver to prefer packages with cached data,
        letting it make progress while other listings are in flight.

        Under :attr:`DecisionOrder.STABLE` it needs no blocking half of its
        own.  ``prioritize`` runs first in the same sort key and has already
        settled the listing into ``versions_cache``; what is left is a
        failed listing, a retained override conflict, or a package served from
        a local, VCS, or archive source. A retained conflict is always ready.
        """
        _, extra, normalized = self.split_and_normalize(package)
        if normalized in self.priority_override_errors:
            return True
        if extra is not None:
            return normalized in self.versions_cache
        if normalized in self.versions_cache:
            return True
        if type(self) is Provider:
            return self._arrived_source(normalized) is not None

        return self.arrived_listing(normalized) is not None

    def prioritize(
        self,
        package: str,
        version_range: RangeProtocol[Version],
        conflict_counts: Mapping[str, int],
        culprit_counts: Mapping[str, int] | None = None,
    ) -> tuple[int, int, bool]:
        """Prioritize packages for resolution order.

        Returns ``(tier, matching_count, is_base)``. Look-ahead can request a
        backtrack when one decision blocks several releases. Once that happens,
        ordinary packages involved in a conflict take precedence over unrelated
        choices. A package with no matching files keeps its priority so the
        solver can learn from its failure.

        See :mod:`nab_provider._provider.priority` for the implementation.
        """
        priority = _priority.prioritize(
            self, package, version_range, conflict_counts, culprit_counts
        )
        tier, matching, is_base = priority

        # Conflict evidence can change while the listing priority stays cached.
        if (
            self._force_backtrack_counts
            and tier == self.TIER_NORMAL
            and matching
            and not conflict_counts.get(package)
            and not (culprit_counts and culprit_counts.get(package))
        ):
            return decision_priority.TIER_UNRELATED, matching, is_base

        return priority

    def local_source_for(self, canonical_name: str) -> LocalSource | None:
        """Return the local source registered under ``canonical_name`` or None."""
        return self.local_sources.get(canonicalize_name(canonical_name))

    def vcs_source_for(self, canonical_name: str) -> VcsSource | None:
        """Return the VCS source registered under ``canonical_name`` or None."""
        return self.vcs_sources.get(canonicalize_name(canonical_name))

    def archive_source_for(self, canonical_name: str) -> ArchiveSource | None:
        """Return the archive source registered under ``canonical_name`` or None."""
        return self.archive_sources.get(canonicalize_name(canonical_name))

    def vcs_pin_for(self, canonical_name: str) -> str | None:
        """Return the post-clone commit SHA for ``canonical_name``, or None.

        Written by :meth:`materialize_source` after the host's shallow clone
        resolves the ref to a 40-char SHA.
        """
        return self.vcs_pins.get(canonicalize_name(canonical_name))

    def has_withdrawn_alternative(self) -> bool:
        """Check whether metadata or a version alias warrants a withdrawn-file trial."""
        if self._postponed_yank:
            return True

        for package, versions in self.versions_cache.items():
            checked_version_text = None
            for version, file in versions:
                if not file.yanked:
                    continue
                if (
                    package,
                    version,
                ) in self.metadata_cache or self.invalid_metadata_reason(
                    package, version
                ) is not None:
                    return True

                # Equal releases are adjacent, but 1 and 1.0 have different text.
                version_text = str(version)
                if version_text == checked_version_text:
                    continue
                checked_version_text = version_text
                siblings = _metadata_resolver.dists_at_version(versions, version)
                if any(sibling.version != version_text for sibling in siblings):
                    return True
        return False

    def dist_files_for(self, canonical_name: str, version: Version) -> list[DistFile]:
        """Return every distribution file the resolver saw at ``version``.

        Drawn from the cached listing populated during the resolve, so
        callers do not pay another fetch.  When the package was never
        listed (synthetic / not asked for), returns an empty list.
        """
        normalized = canonicalize_name(canonical_name)
        listing = self.versions_cache.get(normalized, [])
        files = _metadata_resolver.dists_at_version(listing, version)
        if (
            not self.yanked_versions
            or (normalized, version) not in self.yanked_versions
            or (
                normalized,
                version,
            )
            in self.yank_admissions
        ):
            return files
        live = [file for file in files if not file.yanked]
        if len(live) == len(files):
            return files
        if not live or (
            self.effective_dist_policy(
                normalized, version, self.serving_index(normalized)
            )
            is DistPolicy.SDIST_ONLY
            and not any(isinstance(file, SdistFile) for file in live)
        ):
            raise YankAdmissionRequiredError(normalized, version)
        return live

    def tag_excluded_wheel_count(self, canonical_name: str, version: Version) -> int:
        """Return how many wheels the tag filter dropped at ``version`` (0 if none)."""
        normalized = canonicalize_name(canonical_name)
        return self.tag_excluded_wheels_by_version.get((normalized, version), 0)
