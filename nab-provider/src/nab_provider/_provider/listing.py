"""Listing fetch, filter, and prefetch coordination for the provider.

Owns ``fetch_versions`` and the speculative-metadata prefetch
chain that feeds the resolver's ``choose_version`` look-ahead with
already-cached metadata where possible.
"""

from __future__ import annotations

__lazy_modules__ = (
    "functools",
    "nab_provider._provider.metadata_resolver",
    "nab_provider.errors",
    "nab_provider.fetch_port",
    "nab_provider.iso8601",
    "nab_provider.metadata",
    "nab_provider.policy",
    "nab_provider.records",
    "nab_provider.tags",
    "nab_provider.vcs_admission",
    "packaging.specifiers",
    "packaging.version",
)

from functools import partial
from typing import TYPE_CHECKING, Final, TypeGuard

from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion, Version

from nab_candidates.records import HashableRecord

from ..errors import (
    ForeignMetadataError,
    IncompatiblePythonError,
    IndexAccessError,
    InvalidUploadTimeError,
)
from ..fetch_port import BoundedListingPrefetch, RequiredWheelPrefetch
from ..iso8601 import fast_iso_parser, parse_iso_datetime
from ..metadata import intern_version as _intern_version
from ..policy import DistPolicy, MetadataPolicy
from ..records import SdistFile, WheelFile, release_wheel_payload
from ..tags import TagSet
from ..vcs_admission import UnsupportedVcsError
from .metadata_resolver import (
    is_bare_remote_wheel,
    pick_dist_for_metadata,
    shared_wheel,
    version_dists,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence
    from datetime import datetime
    from typing import Literal, TypeAlias

    from packaging.ranges import VersionRange

    from nab_resolver.types import RangeProtocol

    from ..fetch_port import Waitable
    from ..policy import ArchiveSource, LocalSource, VcsSource
    from ..provider import DistFile, ListingFilterCache, Provider, ProviderStats
    from ..target import ResolveTarget

    _PreparedListing = tuple[
        list[tuple[Version, DistFile]],
        set[Version],
        bool,
    ]

    # The values :class:`DropCause` names, so a checker holds a cause to
    # that set rather than to ``str``.
    Cause: TypeAlias = Literal[
        "upload-time-missing",
        "upload-time-unparseable",
        "upload-time-naive",
        "upload-time-after-cutoff",
        "dist-policy",
        "zip-sdist",
        "sdist-required-no-sdist",
        "requires-python",
        "wheel-tags",
        "invalid-version",
        "yanked",
    ]

    # A prepared listing plus the cutoff verdicts taken over it, keyed by
    # position in the listing, or ``None`` when no cutoff is configured.
    SharedListing = tuple[
        list[tuple[Version, DistFile]],
        set[Version],
        bool,
        dict[int, Cause | None] | None,
    ]


# Matched to the provider's look-ahead abort threshold: prefetching 8 versions
# covers the worst-case abort scan without overshooting.  Used by the
# speculative root-batch prefetch and by the pipelined scan's batch.
PREFETCH_BATCH = 8


class DropCause:
    """Why the listing filter refused one file, or one whole version.

    :data:`REPORT_ORDER` is the order the clauses print in, which is not
    the order the filter applies.  A file is refused at the first rung that
    objects. The diagnostic checks ``INVALID_VERSION``, ``YANKED``, ``DIST_POLICY``,
    ``REQUIRES_PYTHON``, the four ``UPLOAD_TIME_*``, ``ZIP_SDIST``,
    ``SDIST_REQUIRED_NO_SDIST``, ``WHEEL_TAGS``.
    """

    UPLOAD_TIME_MISSING: Final = "upload-time-missing"
    UPLOAD_TIME_UNPARSEABLE: Final = "upload-time-unparseable"
    UPLOAD_TIME_NAIVE: Final = "upload-time-naive"
    UPLOAD_TIME_AFTER_CUTOFF: Final = "upload-time-after-cutoff"
    DIST_POLICY: Final = "dist-policy"
    ZIP_SDIST: Final = "zip-sdist"
    SDIST_REQUIRED_NO_SDIST: Final = "sdist-required-no-sdist"
    REQUIRES_PYTHON: Final = "requires-python"
    WHEEL_TAGS: Final = "wheel-tags"
    INVALID_VERSION: Final = "invalid-version"
    YANKED: Final = "yanked"

    REPORT_ORDER: Final = (
        UPLOAD_TIME_MISSING,
        UPLOAD_TIME_UNPARSEABLE,
        UPLOAD_TIME_NAIVE,
        UPLOAD_TIME_AFTER_CUTOFF,
        DIST_POLICY,
        ZIP_SDIST,
        SDIST_REQUIRED_NO_SDIST,
        REQUIRES_PYTHON,
        WHEEL_TAGS,
        INVALID_VERSION,
        YANKED,
    )


def fetch_versions(provider: Provider, package: str) -> list[tuple[Version, DistFile]]:
    """Fetch and cache available versions for a package.

    Checks the in-memory index first; if missing, requests from the coordinator
    and blocks until the listing arrives.  A declared local, VCS or archive
    source short-circuits: it becomes the package's only candidate.
    """
    _, _, normalized = provider.split_and_normalize(package)
    if normalized in provider.versions_cache:
        return provider.versions_cache[normalized]

    declared: LocalSource | VcsSource | ArchiveSource | None = (
        provider.local_sources.get(normalized)
    )
    if declared is None:
        declared = provider.vcs_sources.get(normalized)
    if declared is None:
        declared = provider.archive_sources.get(normalized)

    if declared is not None:
        result = provider.materialize_source(normalized, declared)
        provider.versions_cache[normalized] = result
        return result

    files = provider.coordinator.index.listing_source(normalized)
    if files is None:
        event = provider.coordinator.request_listing(normalized)
        event.wait()
        error = provider.coordinator.index.get_listing_error(normalized)
        if error is not None:
            raise error

        files = provider.coordinator.index.listing_source(normalized)
        if files is None:
            msg = (
                f"Listing request for {normalized!r} was marked complete before "
                "the application stored the list of files or an error."
            )
            raise IndexAccessError(msg)

    # Routed through the method (not the module function) so a subclass
    # override still runs.
    result = provider.filter_listing_source(normalized, files)
    provider.versions_cache[normalized] = result
    provider.stats.listings_fetched += 1

    if result:
        speculative_prefetch(provider, normalized, result)

    return result


def versions_only(
    provider: Provider,
    normalized: str,
    version_list: list[tuple[Version, DistFile]],
) -> list[Version]:
    """Return the cached version-only view for ``normalized``.

    One entry per version, in listing order, so a release with both a
    wheel and an sdist is not listed twice.  The same pass counts each
    version's records into ``provider.version_record_counts``, for a caller
    that walks versions but counts records.
    """
    cached = provider.versions_only_cache.get(normalized)
    if cached is None:
        counts: dict[Version, int] = {}
        cached = []
        for version, _ in version_list:
            count = counts.get(version)
            if count is None:
                cached.append(version)
                counts[version] = 1
            else:
                counts[version] = count + 1
        provider.versions_only_cache[normalized] = cached
        provider.version_record_counts[normalized] = counts
    return cached


def speculative_prefetch(
    provider: Provider,
    normalized: str,
    versions: list[tuple[Version, DistFile]],
    *,
    version_range: VersionRange | None = None,
) -> None:
    """Fire metadata prefetch for likely candidates.

    Called from fetch_versions and prioritize when a listing
    first becomes available. For constrained root requirements,
    batch-prefetch the first N candidates within the root range
    so choose_version's look-ahead finds them cached. For
    transitive deps, just prefetch the single best candidate.
    """
    if provider.checking_aligned_releases:
        return

    root_range = provider.root_requirements.get(normalized)
    if root_range is not None and not (~root_range).is_empty:
        prefetch_root_batch(provider, normalized, versions, root_range)
    else:
        _prefetch_transitive_best(
            provider, normalized, versions, version_range=version_range
        )


def defer_metadata_prerelease(version: str) -> bool:
    """Wait for a positive range before guessing metadata for a prerelease."""
    try:
        return Version(version).is_prerelease
    except InvalidVersion:
        return True


def _has_metadata_override_or_representative(
    provider: Provider, normalized: str, version: Version
) -> bool:
    """Whether a declared override or assumed wheel source can answer."""
    if provider.effective_dependencies(normalized, version) is not None:
        return True
    if provider.consistent_metadata_contexts is None:
        return False
    source = shared_wheel(provider, normalized, version)
    return source is not None and source.text is not None


def prefetch_root_batch(
    provider: Provider,
    normalized: str,
    versions: list[tuple[Version, DistFile]],
    root_range: VersionRange,
) -> None:
    """Batch metadata fetch for the candidates inside ``root_range``.

    Versions go out in the order ``choose_version`` walks them, so the look-ahead
    finds the ones it tries first already cached.
    """
    # Reverse out of place: ``versions`` is the shared cached listing.
    ordered = (
        list(reversed(versions)) if provider.wants_lowest(normalized) else versions
    )

    items: list[tuple[str, str, str, tuple[str, str] | None]] = []
    window = provider.root_metadata_versions
    matches = 0
    match: DistFile | None = None
    previous_version: Version | None = None
    in_root_range = False
    constraint = provider.constraints.get(normalized)
    for version, dist in ordered:
        if len(items) >= window:
            break

        # Equal versions can retain different text for literal matching.
        if previous_version is None or version is not previous_version:
            previous_version = version
            in_root_range = version in root_range and (
                constraint is None or version in constraint
            )
        if not in_root_range:
            continue

        matches += 1
        if (normalized, version) in provider.deps_cache:
            continue
        if _has_metadata_override_or_representative(provider, normalized, version):
            continue

        match = dist
        if (
            isinstance(dist, WheelFile)
            and not dist.yanked
            and (url := dist.metadata_url) is not None
        ):
            items.append((normalized, dist.version, url, dist.metadata_hash))

    if items:
        provider.coordinator.request_metadata_batch(items)
    elif matches == 1:
        _prefetch_required_wheel(provider, normalized, versions, root_range, match)


def _prefetch_required_wheel(
    provider: Provider,
    normalized: str,
    versions: list[tuple[Version, DistFile]],
    root_range: VersionRange,
    dist: DistFile | None,
) -> None:
    """Start a range read when the root admits only this remote wheel."""
    if (
        not provider.automatic_prefetch_admission
        or provider.coordinator.offline
        or not is_bare_remote_wheel(dist)
        or dist.yanked
    ):
        return

    # Demand also checks the base range, prerelease admission and user constraints.
    version = provider.first_matching_version(normalized, root_range, versions)
    if version is None or (normalized, version) in provider.prefetched_range_urls:
        return

    # A literal bound can distinguish two file labels for the same version.
    if (
        pick_dist_for_metadata(versions, version, provider.wheel_tags, provider.target)
        is not dist
    ):
        return

    if provider.coordinator.index.has_metadata(normalized, str(version), dist.url):
        return

    if isinstance(provider.coordinator, RequiredWheelPrefetch):
        provider.prefetched_range_urls[(normalized, version)] = dist.url
        provider.coordinator.prefetch_required_wheel(
            normalized, str(version), dist.url, dist.hashes
        )


def _metadata_prefetch_version(
    provider: Provider,
    normalized: str,
    versions: list[tuple[Version, DistFile]],
    *,
    version_range: VersionRange | None = None,
) -> Version | None:
    """Return one guess, deferring preference and prerelease admission."""
    # Let demand validate known preferences before guessing another version.
    if provider.prefetch_waits_for_preference(normalized):
        return None

    # Keep the provider's candidate-selection hook on this path.
    best = provider.pick_best_candidate(normalized, versions)
    if best is None:
        return None
    version, _ = best
    if provider.automatic_prefetch_admission and version.is_prerelease:
        if provider.metadata_prefetch_decisions.get(normalized) is not None:
            return None
        if version_range is None:
            provider.metadata_prefetch_decisions.setdefault(normalized, None)
            return None
        # Use the same admission and strategy as demand, including pre-only fallback.
        selected = provider.first_matching_version(normalized, version_range, versions)
        if selected is None:
            return None
        provider.metadata_prefetch_decisions[normalized] = selected
        version = selected
    # Keep the next guess within the known range when the listing used a bound.
    bound = provider.speculative_listings.get(normalized)
    if bound is not None:
        bound = version_range if version_range is not None else bound

    return version if bound is None or version in bound else None


def _prefetch_transitive_best(
    provider: Provider,
    normalized: str,
    versions: list[tuple[Version, DistFile]],
    *,
    version_range: VersionRange | None = None,
) -> None:
    """Request one transitive guess without repeating cached or declined work."""
    version = _metadata_prefetch_version(
        provider, normalized, versions, version_range=version_range
    )
    if version is None:
        return

    # A custom candidate-selection hook can propose a release outside the constraint.
    constraint = provider.constraints.get(normalized)
    if constraint is not None and version not in constraint:
        return
    if (normalized, version) in provider.deps_cache:
        return

    if (normalized, version) in provider.speculative_candidates:
        return
    provider.speculative_candidates.add((normalized, version))

    if _has_metadata_override_or_representative(provider, normalized, version):
        return

    # Prefetch the artifact the read picks, not the listing's first at that version.
    dist = pick_dist_for_metadata(
        versions, version, provider.wheel_tags, provider.target
    )
    if (
        isinstance(dist, WheelFile)
        and not dist.yanked
        and (url := dist.metadata_url) is not None
    ):
        provider.coordinator.request_metadata(
            normalized, dist.version, url, dist.metadata_hash
        )


def pick_best_candidate(
    provider: Provider,
    normalized: str,
    versions: list[tuple[Version, DistFile]],
) -> tuple[Version, DistFile] | None:
    """Pick the version the resolver will most likely try first.

    ``versions`` is newest-first, the order a highest strategy scans, so a
    package under a lowest strategy is read from the other end.
    """
    # Reverse out of place: ``versions`` is the shared cached listing.
    ordered: Iterable[tuple[Version, DistFile]] = (
        reversed(versions) if provider.wants_lowest(normalized) else versions
    )

    version_range = provider.root_requirements.get(normalized)
    constraint = provider.constraints.get(normalized)
    for version, dist in ordered:
        if constraint is not None and version not in constraint:
            continue
        if version_range is None or version in version_range:
            return (version, dist)
    return None


def filter_distributions(
    provider: Provider,
    normalized: str,
    files: Sequence[WheelFile | SdistFile],
    cache: ListingFilterCache | None,
    *,
    snapshot: bool = False,
) -> list[tuple[Version, DistFile]]:
    """Return candidate listing records, newest version first.

    :func:`base_distributions` applies dist policy, Requires-Python, upload
    cutoffs, and equal-version ordering before the target-specific wheel-tag
    pass. Package and index overrides are evaluated for each candidate version.

    Metadata policy can retain wheels as a metadata source for source-only
    installation. Those releases still require a surviving sdist.
    """
    base = base_distributions(provider, normalized, files, cache)
    return _apply_wheel_tags(provider, normalized, base, cache, snapshot=snapshot)


def base_distributions(
    provider: Provider,
    normalized: str,
    files: Sequence[WheelFile | SdistFile],
    cache: ListingFilterCache | None,
) -> list[tuple[Version, DistFile]]:
    """Return the pre-tag filter result, through the shared memo when there is one."""
    if cache is None:
        return _filter_base(provider, normalized, files, cache)

    return cache.filtered(
        normalized,
        provider.python_version,
        provider.stats,
        partial(_filter_base, provider, normalized, files, cache),
    )


class ListingPolicy(HashableRecord):
    """Resolve-wide defaults and override flags for filtering one listing."""

    __slots__ = __match_args__ = (
        "index_name",
        "overridden",
        "default_dist_policy",
        "default_metadata_policy",
        "default_cutoff",
        "time_filter_active",
        "default_drops_sdists",
        "default_allow_zip_sdists",
    )

    index_name: Final[str | None]
    overridden: Final[bool]
    default_dist_policy: Final[DistPolicy]
    default_metadata_policy: Final[MetadataPolicy]
    default_cutoff: Final[datetime | None]
    time_filter_active: Final[bool]
    default_drops_sdists: Final[bool]
    default_allow_zip_sdists: Final[bool]

    def __init__(
        self,
        *,
        index_name: str | None,
        overridden: bool,
        default_dist_policy: DistPolicy,
        default_cutoff: datetime | None,
        time_filter_active: bool,
        default_drops_sdists: bool,
        default_allow_zip_sdists: bool,
        default_metadata_policy: MetadataPolicy,
    ) -> None:
        self.index_name = index_name
        self.overridden = overridden
        self.default_dist_policy = default_dist_policy
        self.default_metadata_policy = default_metadata_policy
        self.default_cutoff = default_cutoff
        self.time_filter_active = time_filter_active
        self.default_drops_sdists = default_drops_sdists
        self.default_allow_zip_sdists = default_allow_zip_sdists


def listing_policy(provider: Provider, normalized: str) -> ListingPolicy:
    """Return the policy answers for one listing, for its per-file loop to consult."""
    default_dist_policy = provider.dist_policy
    index_name = provider.serving_index(normalized)
    overridden = provider.has_listing_overrides(normalized, index_name)
    return ListingPolicy(
        index_name=index_name,
        overridden=overridden,
        default_dist_policy=default_dist_policy,
        default_metadata_policy=provider.metadata_policy,
        default_cutoff=provider.uploaded_prior_to,
        time_filter_active=(
            provider.uploaded_prior_to is not None
            or (overridden and provider.overrides_set_time)
        ),
        default_drops_sdists=default_dist_policy == DistPolicy.WHEEL_ONLY,
        default_allow_zip_sdists=provider.allow_zip_sdists,
    )


def _filter_base(
    provider: Provider,
    normalized: str,
    files: Sequence[WheelFile | SdistFile],
    cache: ListingFilterCache | None,
) -> list[tuple[Version, DistFile]]:
    """Filter by policy, Python and upload time before matching wheel tags.

    The result depends on the target Python, not its platform tags.
    Source-only releases are checked here because wheel tags cannot
    remove an admitted sdist.
    """
    policy = listing_policy(provider, normalized)

    if cache is None or not cache.shares_pythons:
        result, sdist_required_versions, sort_with_wheel_first = _prepare_listing(
            provider,
            normalized,
            files,
            policy,
            target_drops=True,
        )
    else:
        parsed, sdist_required_versions, sort_with_wheel_first, time_causes = (
            cache.prepared(
                normalized,
                provider.stats,
                partial(_prepare_shared, provider, normalized, files, policy),
            )
        )
        result = _apply_target_drops(provider, normalized, policy, parsed, time_causes)

    result = _drop_sdist_required_wheel_only(result, sdist_required_versions)

    _sort_listing(
        result,
        wheel_first=sort_with_wheel_first,
        zip_policy_active=provider.allow_zip_sdists or policy.overridden,
        wheel_only=policy.default_drops_sdists and not policy.overridden,
    )
    return _canonicalize_equal_versions(result)


def _sort_listing(
    result: list[tuple[Version, DistFile]],
    *,
    wheel_first: bool,
    zip_policy_active: bool,
    wheel_only: bool,
) -> None:
    """Order candidates newest first, preferring gzip-tar to legacy ZIP ties."""
    if zip_policy_active:
        result.sort(key=lambda pair: pair[1].filename.endswith(".zip"))

    if wheel_first and wheel_only:
        # Tuple comparison skips equal interned versions by identity. Every file
        # here is a wheel, so the artifact kind adds nothing to the key.
        result.sort(key=lambda pair: (pair[0],), reverse=True)
    elif wheel_first:
        result.sort(
            key=lambda pair: (pair[0], isinstance(pair[1], WheelFile)), reverse=True
        )
    else:
        result.sort(key=lambda pair: pair[0], reverse=True)


def _count_files_seen(stats: ProviderStats, wheels: int, sdists: int) -> None:
    """Raise the listing counters by the wheels and sdists one pass classified.

    Both preparation passes call this from a ``finally``, so a pass that
    raises part way through still reports the files it reached.
    """
    stats.distributions_seen += wheels + sdists
    stats.wheels_seen += wheels
    stats.sdists_seen += sdists


def _prepare_shared(
    provider: Provider,
    normalized: str,
    files: Sequence[WheelFile | SdistFile],
    policy: ListingPolicy,
) -> SharedListing:
    """Run the half of the pass a matrix shares, and start its cutoff table.

    A cutoff verdict reads the file's stamp and its effective cutoff, and
    neither varies with the target, so one verdict answers every Python.
    The table starts empty: :func:`_python_or_shared_time_cause` fills it
    as it reaches each file, so a file no target admits is never dated.
    """
    parsed, sdist_required_versions, sort_with_wheel_first = _prepare_listing(
        provider, normalized, files, policy, target_drops=False
    )

    time_causes: dict[int, Cause | None] | None = None
    if policy.time_filter_active:
        time_causes = {}

    return parsed, sdist_required_versions, sort_with_wheel_first, time_causes


def _apply_target_drops(
    provider: Provider,
    normalized: str,
    policy: ListingPolicy,
    parsed: list[tuple[Version, DistFile]],
    time_causes: dict[int, Cause | None] | None,
) -> list[tuple[Version, DistFile]]:
    """Drop the prepared files this target's Python or the cutoff refuses.

    ``time_causes`` holds the matrix's cutoff verdicts by position in
    ``parsed``, and is ``None`` when no cutoff is configured and only the
    Requires-Python drop runs.
    """
    if time_causes is None and not policy.overridden and not policy.time_filter_active:
        return _apply_default_target_drops(provider, parsed, policy)

    if time_causes is None:
        return [
            pair
            for pair in parsed
            if not python_or_time_cause(provider, normalized, pair[0], pair[1], policy)
            and not zip_sdist_cause(provider, normalized, pair[0], pair[1], policy)
        ]

    return [
        pair
        for index, pair in enumerate(parsed)
        if not _python_or_shared_time_cause(
            provider, normalized, pair[0], pair[1], policy, time_causes, index
        )
        and not zip_sdist_cause(provider, normalized, pair[0], pair[1], policy)
    ]


def _apply_default_target_drops(
    provider: Provider,
    parsed: list[tuple[Version, DistFile]],
    policy: ListingPolicy,
) -> list[tuple[Version, DistFile]]:
    """Apply one Python's cached admission without version-specific policies."""
    result: list[tuple[Version, DistFile]] = []
    requires_python_cache = provider.requires_python_cache
    stats = provider.stats
    for pair in parsed:
        _, dist = pair
        requires_python = dist.requires_python
        excluded = (
            requires_python_cache.get(requires_python)
            if requires_python is not None and requires_python
            else False
        )
        if excluded is None:
            excluded = excluded_by_python(provider, dist, None)
        elif excluded:
            stats.excluded_by_python += 1
        if excluded:
            continue
        if (
            isinstance(dist, SdistFile)
            and dist.filename.endswith(".zip")
            and not policy.default_allow_zip_sdists
        ):
            stats.excluded_zip_sdists += 1
            continue
        result.append(pair)
    return result


def _prepare_listing(
    provider: Provider,
    normalized: str,
    files: Sequence[WheelFile | SdistFile],
    policy: ListingPolicy,
    *,
    target_drops: bool,
) -> _PreparedListing:
    """Parse and dist-policy-filter the listing.

    With ``target_drops`` the Requires-Python and upload-cutoff drops run
    here as well, which is what a one-Python resolve asks for.  A matrix
    leaves them off so its Pythons can share the pass, and runs them over
    the result instead.

    Returns the surviving (version, file) pairs in listing order, the
    versions the dist-policy pass judged
    :attr:`~nab_provider.policy.DistPolicy.SDIST_ONLY`, and whether
    any version's policy wants wheels sorted ahead of sdists.
    """
    if target_drops and not policy.overridden:
        return _prepare_listing_defaults(provider, normalized, files, policy)

    result: list[tuple[Version, DistFile]] = []
    sort_with_wheel_first = False
    overridden = policy.overridden
    sdist_required_versions: set[Version] = set()
    wheels_walked = 0
    sdists_walked = 0
    try:
        for dist in files:
            if isinstance(dist, WheelFile):
                wheels_walked += 1
            else:
                sdists_walked += 1

            # Parse the version first: the policy and the cutoff are
            # version-scoped, so an unparseable version is dropped before
            # either is consulted.
            try:
                version = _intern_version(dist.version)
            except InvalidVersion:
                continue

            if overridden:
                effective_dist_policy = provider.effective_dist_policy(
                    normalized, version, policy.index_name
                )
            else:
                effective_dist_policy = policy.default_dist_policy

            metadata_policy = (
                provider.effective_metadata_policy(
                    normalized, version, policy.index_name
                )
                if overridden
                else policy.default_metadata_policy
            )
            if excluded_by_dist_policy(dist, effective_dist_policy, metadata_policy):
                provider.stats.excluded_by_dist_policy += 1
                continue

            if effective_dist_policy is DistPolicy.SDIST_ONLY:
                sdist_required_versions.add(version)
            if metadata_policy is MetadataPolicy.PREFER_WHEEL:
                sort_with_wheel_first = True

            if target_drops and (
                python_or_time_cause(provider, normalized, version, dist, policy)
                or zip_sdist_cause(provider, normalized, version, dist, policy)
            ):
                continue

            result.append((version, dist))
    finally:
        _count_files_seen(provider.stats, wheels_walked, sdists_walked)

    return result, sdist_required_versions, sort_with_wheel_first


def _prepare_listing_defaults(
    provider: Provider,
    normalized: str,
    files: Sequence[WheelFile | SdistFile],
    policy: ListingPolicy,
) -> _PreparedListing:
    """Run :func:`_prepare_listing`'s pass with the policy answers already taken.

    Reached when no override can vary an answer by version and the target
    drops belong to this pass, so one dist policy and one cutoff hold for
    the whole listing and each Requires-Python string has one verdict.
    Per file the general pass calls a dist-policy check and a combined
    Requires-Python and cutoff check; here the first is a pair of
    booleans, the second a dict lookup, and only the cutoff still calls
    out.

    ``sort_with_wheel_first`` follows the policy rather than the files
    that survive it, so it can be true where the general pass returns
    false. That happens only when nothing survives, and the caller sorts
    an empty list either way.
    """
    stats = provider.stats
    requires_python_cache = provider.requires_python_cache
    drops_wheels = (
        policy.default_dist_policy is DistPolicy.SDIST_ONLY
        and policy.default_metadata_policy is MetadataPolicy.MATCH_ARTIFACT
    )
    drops_sdists = policy.default_drops_sdists
    time_filter_active = policy.time_filter_active
    cutoff = policy.default_cutoff

    dist_policy = policy.default_dist_policy
    sdist_required = dist_policy is DistPolicy.SDIST_ONLY
    sort_with_wheel_first = (
        policy.default_metadata_policy is MetadataPolicy.PREFER_WHEEL
    )

    result: list[tuple[Version, DistFile]] = []
    sdist_required_versions: set[Version] = set()
    wheels_walked = 0
    sdists_walked = 0
    try:
        for dist in files:
            is_wheel = isinstance(dist, WheelFile)
            if is_wheel:
                wheels_walked += 1
            else:
                sdists_walked += 1

            # Parse before the kind check so an unparseable file is not
            # counted as a dist-policy exclusion.
            try:
                version = _intern_version(dist.version)
            except InvalidVersion:
                continue

            wrong_kind = drops_wheels if is_wheel else drops_sdists
            if wrong_kind:
                stats.excluded_by_dist_policy += 1
                continue

            if sdist_required:
                sdist_required_versions.add(version)

            requires_python = dist.requires_python
            excluded = (
                requires_python_cache.get(requires_python) if requires_python else False
            )
            if excluded is None:
                excluded = excluded_by_python(provider, dist, None)
            elif excluded:
                # excluded_by_python counts its own drops; a cache hit skips it.
                stats.excluded_by_python += 1

            if excluded:
                continue

            if (
                time_filter_active
                and _excluded_by_upload_time(provider, normalized, dist, cutoff)
            ) or zip_sdist_cause(provider, normalized, version, dist, policy):
                continue

            result.append((version, dist))
    finally:
        _count_files_seen(stats, wheels_walked, sdists_walked)

    return result, sdist_required_versions, sort_with_wheel_first


def _prepared_tag_result(
    provider: Provider,
    normalized: str,
    tags: TagSet,
    cache: ListingFilterCache | None,
    *,
    snapshot: bool,
) -> list[tuple[Version, DistFile]] | None:
    """Replay a shared projection only for unmodified native filter contracts."""
    if (
        cache is not None
        and provider.prepare_candidate_views
        and (snapshot or (cache.shares_targets and not provider.release_refused_wheels))
        and type(tags) is TagSet
    ):
        prepared = cache.tagged(normalized, provider.python_version, tags)
        provider.prepared_listings[normalized] = prepared
        for version, count in prepared.tag_exclusions:
            _tally_tag_exclusions(provider, normalized, version, count)

        provider.stats.excluded_versions_no_compatible_wheel += prepared.empty_versions
        return list(prepared.distributions)

    return None


def zip_sdist_cause(
    provider: Provider,
    normalized: str,
    version: Version,
    dist: DistFile,
    policy: ListingPolicy,
) -> Cause | None:
    """Refuse a legacy ZIP sdist unless its effective policy permits it."""
    if not isinstance(dist, SdistFile) or not dist.filename.endswith(".zip"):
        return None
    allowed = (
        provider.effective_allow_zip_sdists(normalized, version, policy.index_name)
        if policy.overridden
        else policy.default_allow_zip_sdists
    )
    if allowed:
        return None
    provider.stats.excluded_zip_sdists += 1
    return DropCause.ZIP_SDIST


def _apply_wheel_tags(
    provider: Provider,
    normalized: str,
    base: list[tuple[Version, DistFile]],
    cache: ListingFilterCache | None,
    *,
    snapshot: bool,
) -> list[tuple[Version, DistFile]]:
    """Drop the wheels this target cannot install, and the versions they leave empty.

    Equal tag-admission answers may share a prepared view; wheel ranking and
    metadata validation remain target-specific.

    Where the provider's caller allows it, a refused wheel is released unless
    ``assume-universal-deps`` retains it as a dependency-metadata source.
    """
    tags = provider.wheel_tags
    if tags is None:
        return base

    prepared = _prepared_tag_result(
        provider, normalized, tags, cache, snapshot=snapshot
    )
    if prepared is not None:
        return prepared

    accepts = tags.accepts
    # A saved page can supply other policies and diagnostics after this read.
    release_refused = provider.release_refused_wheels and not snapshot

    result: list[tuple[Version, DistFile]] = []
    tag_rejected_versions: set[Version] = set()
    run_version: Version | None = None
    run_length = 0

    for pair in base:
        version, dist = pair  # a kept pair is appended as-is, not rebuilt

        # Copied from excluded_by_wheel_tags rather than called: this runs per file.
        if not isinstance(dist, WheelFile) or accepts(dist.filename):
            result.append(pair)
            continue

        if release_refused and not provider.effective_assume_universal_deps(
            normalized, version, provider.serving_index(normalized)
        ):
            release_wheel_payload(dist)

        # ``base`` is sorted by version, so a version's rejected wheels arrive
        # together and fold into one tally update.  Identity is enough for the
        # boundary: a split run tallies twice and the counts still add up.
        if version is not run_version:
            if run_version is not None:
                _tally_tag_exclusions(provider, normalized, run_version, run_length)
            tag_rejected_versions.add(version)
            run_version = version
            run_length = 0
        run_length += 1

    if run_version is not None:
        _tally_tag_exclusions(provider, normalized, run_version, run_length)

    if tag_rejected_versions:
        # A version whose every wheel the target refused, and which ships no
        # sdist, has nothing left to install: it is gone, not merely wheel-less.
        kept = {version for version, _ in result}
        provider.stats.excluded_versions_no_compatible_wheel += len(
            tag_rejected_versions - kept
        )

    return result


def python_or_time_cause(
    provider: Provider,
    normalized: str,
    version: Version,
    dist: DistFile,
    policy: ListingPolicy,
) -> Cause | None:
    """Return why Requires-Python or the upload cutoff refuses ``dist``, or None.

    Counts the drop and, on a timezone-naive upload time, refuses the run.
    The diagnosis walk calls this same body rather than a copy of it, and
    brackets the counters it raises; see
    :func:`nab_provider._provider.listing_diagnosis.python_or_time_verdict`,
    which is the total sibling that answers instead of raising.
    """
    if policy.overridden:
        override_rp = provider.effective_requires_python(normalized, version)
    else:
        override_rp = None

    if excluded_by_python(provider, dist, override_rp):
        return DropCause.REQUIRES_PYTHON

    if not policy.time_filter_active:
        return None

    if policy.overridden:
        cutoff = provider.effective_uploaded_prior_to(
            normalized, version, policy.index_name
        )
    else:
        cutoff = policy.default_cutoff

    cause = upload_time_cause(dist, cutoff)
    if cause is None:
        return None
    if cause == DropCause.UPLOAD_TIME_NAIVE:
        raise InvalidUploadTimeError(_naive_upload_time_message(normalized, dist))
    provider.stats.excluded_by_time += 1
    return cause


def _python_or_shared_time_cause(
    provider: Provider,
    normalized: str,
    version: Version,
    dist: DistFile,
    policy: ListingPolicy,
    time_causes: dict[int, Cause | None],
    index: int,
) -> Cause | None:
    """Answer :func:`python_or_time_cause` from the matrix's shared cutoff verdicts.

    The first target to get the file at ``index`` past Requires-Python
    takes its cutoff verdict into ``time_causes``, and the rest read that
    back.  Requires-Python is asked first, as it is per target, so a file
    no target admits is never given a cutoff.

    Written out rather than shared with :func:`python_or_time_cause`
    through helpers: both run once per file per target, and the frames
    that sharing adds cost more than the duplication saves.
    """
    if policy.overridden:
        override_rp = provider.effective_requires_python(normalized, version)
    else:
        override_rp = None

    if excluded_by_python(provider, dist, override_rp):
        return DropCause.REQUIRES_PYTHON

    if index in time_causes:
        cause = time_causes[index]
    else:
        if policy.overridden:
            cutoff = provider.effective_uploaded_prior_to(
                normalized, version, policy.index_name
            )
        else:
            cutoff = policy.default_cutoff

        cause = upload_time_cause(dist, cutoff)
        time_causes[index] = cause

    if cause is None:
        return None
    if cause == DropCause.UPLOAD_TIME_NAIVE:
        raise InvalidUploadTimeError(_naive_upload_time_message(normalized, dist))
    provider.stats.excluded_by_time += 1
    return cause


def excluded_by_wheel_tags(dist: DistFile, tags: TagSet) -> TypeGuard[WheelFile]:
    """Return True when ``dist`` is a wheel the target cannot install.

    An sdist is never excluded here: it carries no tags, and building it
    produces a wheel for whatever machine runs the build.
    """
    return isinstance(dist, WheelFile) and not tags.accepts(dist.filename)


def _tally_tag_exclusions(
    provider: Provider,
    normalized: str,
    version: Version,
    count: int,
) -> None:
    """Add one version's ``count`` tag-rejected wheels to the diagnostic tallies.

    The per-``(package, version)`` count feeds the lock's omitted-wheel count.
    """
    provider.stats.excluded_by_wheel_tags += count
    key = (normalized, version)
    provider.tag_excluded_wheels_by_version[key] = (
        provider.tag_excluded_wheels_by_version.get(key, 0) + count
    )


def parsed_version(raw: str) -> Version | None:
    """Return the interned version, or None when it is not a PEP 440 version."""
    try:
        return _intern_version(raw)
    except InvalidVersion:
        return None


def dropped_release_in_range(
    provider: Provider, normalized: str, version_range: VersionRange
) -> bool:
    """Whether a file the filter dropped carries a version inside ``version_range``.

    Failure reporting uses this to find a release the requirement asked for.
    A dropped version equal to a survivor is represented by that survivor:
    :func:`filter_distributions` collapses equal versions onto one
    representative. ``===`` compares its string form. Filtering through
    ``version_range`` keeps the pre-release
    semantics candidate selection uses.
    """
    return any(version_range.filter(dropped_versions(provider, normalized)))


def dropped_versions(provider: Provider, normalized: str) -> Iterator[Version]:
    """Yield listed versions with no surviving file."""
    files = provider.coordinator.index.get_listing(normalized)
    if not files:
        return

    surviving = {
        version for version, _dist in provider.versions_cache.get(normalized) or []
    }
    for dist in files:
        version = parsed_version(dist.version)
        if version is not None and version not in surviving:
            yield version


def sdist_required_wheel_only(
    result: list[tuple[Version, DistFile]],
    sdist_required_versions: set[Version],
) -> set[Version]:
    """Return the source-only versions of ``result`` whose artifacts are all wheels.

    Shared with the diagnosis walk, so both read this rung from one body.
    """
    if not sdist_required_versions:
        return set()

    versions_with_sdist = {v for v, d in result if isinstance(d, SdistFile)}
    return sdist_required_versions - versions_with_sdist


def _drop_sdist_required_wheel_only(
    result: list[tuple[Version, DistFile]],
    sdist_required_versions: set[Version],
) -> list[tuple[Version, DistFile]]:
    """Drop source-only versions whose surviving artifacts are all wheels.

    Such a version has no source to install, so it must not reach the
    resolver even though its wheels stay as a cheap metadata source.
    """
    drop = sdist_required_wheel_only(result, sdist_required_versions)
    if not drop:
        return result
    return [pair for pair in result if pair[0] not in drop]


def _canonicalize_equal_versions(
    result: list[tuple[Version, DistFile]],
) -> list[tuple[Version, DistFile]]:
    """Share one ``Version`` object across artifacts of one logical release.

    ``Version("1.0") == Version("1.0.0")`` yet their ``str()`` differ, so a
    release shipping a wheel filename ``1.0`` and an sdist filename ``1.0.0``
    would carry two equal but differently stringed versions, and the pin
    string (``str`` of the decided version) would then vary with resolution
    strategy and listing order.  Collapse each equal group to one
    representative, chosen by fewest release segments then string, so the
    pin is deterministic.
    """
    representative: dict[Version, Version] = {}
    needs_rebuild = False
    run_version: Version | None = None

    for version, _ in result:
        # ``result`` is sorted by version and the listing interns its versions,
        # so artifacts sharing a version string arrive as a run of one object.
        if version is run_version:
            continue
        run_version = version

        chosen = representative.setdefault(version, version)
        if chosen is not version:
            needs_rebuild = True
            if (len(version.release), str(version)) < (
                len(chosen.release),
                str(chosen),
            ):
                representative[version] = version

    if not needs_rebuild:
        return result
    return [(representative[version], dist) for version, dist in result]


def excluded_by_dist_policy(
    dist: DistFile,
    policy: object,
    metadata_policy: MetadataPolicy | None = None,
) -> bool:
    """Return True when ``policy`` rejects ``dist``'s artifact kind.

    ``WHEEL_ONLY`` drops sdists and ``SDIST_ONLY`` drops wheels; the
    other policies admit both kinds here (metadata policy can retain
    wheels for source-only installation until lock construction).
    """
    if policy == DistPolicy.WHEEL_ONLY:
        return not isinstance(dist, WheelFile)
    if policy == DistPolicy.SDIST_ONLY:
        return (
            isinstance(dist, WheelFile)
            and metadata_policy is not MetadataPolicy.PREFER_WHEEL
        )
    return False


def excluded_by_python(
    provider: Provider, dist: DistFile, override_rp: str | None
) -> bool:
    """Return True when the target Python is excluded for this candidate.

    ``override_rp`` is the candidate's per-package ``requires-python``
    override and substitutes for ``dist.requires_python``.  Either goes
    through the same cached comparison, keyed by the specifier string,
    since the verdict depends only on that string and the fixed
    ``provider.target``.  The specifier is read at the language minor, so
    a micro segment never excludes a target (see
    :meth:`~nab_provider.target.ResolveTarget.admits_requires_python`).
    """
    effective = override_rp if override_rp is not None else dist.requires_python
    if not effective or provider.target is None:
        return False
    cached = provider.requires_python_cache.get(effective)
    if cached is None:
        cached = not _admits_python_requirement(provider.target, effective)
        provider.requires_python_cache[effective] = cached
    if cached:
        provider.stats.excluded_by_python += 1
    return cached


def _admits_python_requirement(target: ResolveTarget, requirement: str) -> bool:
    """Apply target admission, treating malformed bounds as unknown."""
    try:
        return target.admits_requires_python(SpecifierSet(requirement))
    except ValueError:
        return True


def metadata_prefetch_admitted(wheels: list[WheelFile], target: ResolveTarget) -> bool:
    """Admit a group unless every candidate's Python support excludes the target."""
    excluded: set[str] = set()
    for wheel in wheels:
        requirement = wheel.requires_python
        if requirement is None or requirement == "":
            return True
        if requirement in excluded:
            continue
        if _admits_python_requirement(target, requirement):
            return True
        excluded.add(requirement)
    return False


def upload_time_cause(dist: DistFile, cutoff: datetime | None) -> Cause | None:
    """Return the upload-time rule that refuses ``dist``, if any.

    ``cutoff`` is the effective upload-time cutoff for the package, already
    resolved through the overrides and the global ``uploaded-prior-to``
    (``None`` means no cutoff applies to it).

    Total: a timezone-naive stamp is answered rather than raised, so a
    diagnosis can meet one without turning a report into an error.  The
    filter's caller raises on that answer.
    """
    # Files on disk remain eligible regardless of any upload time in the listing.
    if cutoff is None or dist.local_path is not None:
        return None

    raw = dist.upload_time
    if raw is None:
        return DropCause.UPLOAD_TIME_MISSING

    try:
        upload_dt = fast_iso_parser(raw)
    except ValueError:
        # The fast parser can be the stricter of the two, so what it rejects
        # still gets the rewriting parse.
        try:
            upload_dt = parse_iso_datetime(raw)
        except ValueError:
            return DropCause.UPLOAD_TIME_UNPARSEABLE

    # PEP 700 mandates timezone-aware UTC upload times; refuse to guess.
    if upload_dt.tzinfo is None:
        return DropCause.UPLOAD_TIME_NAIVE

    if upload_dt >= cutoff:
        return DropCause.UPLOAD_TIME_AFTER_CUTOFF
    return None


def _naive_upload_time_message(normalized: str, dist: DistFile) -> str:
    """Return the error text for a candidate whose upload time carries no zone."""
    return (
        f"{normalized} {dist.version} has a timezone-naive upload time "
        f"{dist.upload_time!r}; the Simple API requires "
        f"timezone-aware (UTC) upload times"
    )


def _excluded_by_upload_time(
    provider: Provider, normalized: str, dist: DistFile, cutoff: datetime | None
) -> bool:
    """Return True when ``cutoff`` refuses ``dist``, counting the drop.

    The partial sibling of :func:`upload_time_cause`: a timezone-naive
    stamp refuses the run here rather than being answered.
    """
    cause = upload_time_cause(dist, cutoff)
    if cause is None:
        return False
    if cause == DropCause.UPLOAD_TIME_NAIVE:
        raise InvalidUploadTimeError(_naive_upload_time_message(normalized, dist))
    provider.stats.excluded_by_time += 1
    return True


def prefetch_walk_ahead(
    provider: Provider,
    normalized: str,
    version_range: RangeProtocol[Version],
    deep_count: int,
) -> None:
    """Submit metadata for the next ``deep_count`` wheels of ``normalized``.

    Called at the top of the pipelined scan, so a walk that runs past the
    first ``PREFETCH_BATCH`` window hits cache instead of paying one RTT
    per visit.

    ``version_range`` is the range the scan walks.  A version outside it
    is not requested, since the scan never reaches it, but it still fills
    its window slot.

    Takes each version's artifact from
    :func:`~nab_provider._provider.metadata_resolver.version_dists`, so the
    sidecar it warms is the one the read asks for.  Skips already-cached
    versions, versions whose artifact publishes no sidecar, and versions
    whose metadata the coordinator already holds.  Fire-and-forget.
    """
    versions_list = provider.versions_cache.get(normalized)
    if not versions_list:
        return
    picked = version_dists(provider, normalized, versions_list).picked
    coordinator_index = provider.coordinator.index

    # Reverse out of place: ``versions_list`` is the shared cached listing.
    ordered = (
        list(reversed(versions_list))
        if provider.wants_lowest(normalized)
        else versions_list
    )

    items: list[tuple[str, str, str, tuple[str, str] | None]] = []
    for version in _walk_ahead_window(ordered, version_range, deep_count):
        if (normalized, version) in provider.deps_cache:
            continue
        dist = picked[version]
        if (
            not isinstance(dist, WheelFile)
            or dist.yanked
            or (url := dist.metadata_url) is None
        ):
            continue
        if _has_metadata_override_or_representative(provider, normalized, version):
            continue
        if coordinator_index.has_metadata(normalized, dist.version, url):
            continue
        items.append((normalized, dist.version, url, dist.metadata_hash))
    if items:
        provider.coordinator.request_metadata_batch(items)


def _walk_ahead_window(
    ordered: Sequence[tuple[Version, DistFile]],
    version_range: RangeProtocol[Version],
    deep_count: int,
) -> Iterator[Version]:
    """Yield the in-range versions among the first ``deep_count`` distinct ones.

    An excluded version still consumes its slot, so the window covers the
    same stretch of the listing whatever the range is.
    """
    seen: set[Version] = set()
    for version, _ in ordered:
        if version in seen:
            continue
        seen.add(version)
        if len(seen) > deep_count:
            return
        if version in version_range:
            yield version


def prefetch_batch(
    provider: Provider,
    package: str,
    versions: list[Version],
    wheel_by_version_map: Mapping[Version, DistFile],
) -> list[tuple[Version, str, str, Waitable]]:
    """Submit metadata fetches for a batch of candidates.

    Uses request_metadata_batch so all requests reach the fetcher
    as a single queue item and are processed concurrently.
    Returns list of (version, ver_str, metadata_url, event) for submitted
    requests.  Sibling wheels of one version hold their own texts, so the
    await reads the metadata back by the sidecar URL submitted here.
    """
    items: list[tuple[str, str, str, tuple[str, str] | None]] = []
    version_map: list[tuple[Version, str, str]] = []
    for v in versions:
        if (package, v) in provider.deps_cache or v not in wheel_by_version_map:
            continue
        # A complete override supplies the deps, so fetching this version's
        # metadata is wasted work.
        if _has_metadata_override_or_representative(provider, package, v):
            continue
        wheel = wheel_by_version_map[v]
        if (
            isinstance(wheel, WheelFile)
            and not wheel.yanked
            and (url := wheel.metadata_url) is not None
        ):
            items.append((package, wheel.version, url, wheel.metadata_hash))
            version_map.append((v, wheel.version, url))

    if not items:
        return []

    raw = provider.coordinator.request_metadata_batch(items)
    submitted = []
    for (_pkg, _ver, ev), (version, ver_str, metadata_url) in zip(
        raw, version_map, strict=True
    ):
        submitted.append((version, ver_str, metadata_url, ev))
    return submitted


def await_metadata_batch(
    provider: Provider,
    package: str,
    submitted: list[tuple[Version, str, str, Waitable]],
) -> None:
    """Wait for all submitted metadata to arrive and queue it for decoding.

    A batch is scanned only until look-ahead accepts a candidate, so the rest
    of it is often never read.  :func:`parse_prefetched_metadata` decodes an
    entry when a caller asks for that candidate's dependencies.

    The integrity check stays at await time: it also reads the version-level
    error slot, which a later sdist failure can write, so a deferred check
    would see a failure this sidecar fetch never had.
    """
    index = provider.coordinator.index
    pending = provider.pending_metadata_parses
    for version, ver_str, metadata_url, event in submitted:
        cache_key = (package, version)
        if cache_key in provider.deps_cache:
            continue
        event.wait()
        if index.get_metadata_error(package, ver_str, metadata_url) is not None:
            continue
        pending[cache_key] = (ver_str, metadata_url)


def parse_prefetched_metadata(
    provider: Provider, cache_key: tuple[str, Version]
) -> None:
    """Decode this version's queued prefetch into ``deps_cache``, if it has one.

    Every rejection below returns without caching, leaving ``get_dependencies``
    to read the metadata itself and decide what the failure means.
    """
    queued = provider.pending_metadata_parses.pop(cache_key, None)
    if queued is None:
        return

    package, _version = cache_key
    ver_str, metadata_url = queued
    text, from_sdist = provider.coordinator.index.get_metadata_with_origin(
        package, ver_str, metadata_url
    )
    if text is None:
        # No PEP 658 text arrived, and caching nothing would pin the version
        # as dependency-free.
        return
    if from_sdist:
        # A host may supply version-level PKG-INFO after a sidecar miss.
        return

    try:
        provider.parse_and_cache_metadata(cache_key, text)
    except (
        ValueError,
        ForeignMetadataError,
        IncompatiblePythonError,
        IndexAccessError,
        UnsupportedVcsError,
        NotImplementedError,
    ):
        # Malformed metadata, metadata declaring another release, a
        # Python-incompatible Requires-Python, or a refused base
        # direct-URL/VCS dep.
        return


def prefetch_new_deps(provider: Provider, deps: Mapping[str, VersionRange]) -> None:
    """Submit listing and metadata fetches for newly discovered deps.

    For deps whose listings have already arrived (e.g., from a
    prior prefetch), also fire metadata prefetch for their best
    candidate. This deepens the prefetch cascade so metadata is
    ready before the resolver asks for it.

    Local, VCS, and archive sources are skipped; they have no PyPI
    listing and the materialise path in ``fetch_versions`` will
    surface them when the resolver asks.

    A dep named by several parents arrives once per parent, so only
    the first of them requests its listing.
    """
    for dep, version_range in deps.items():
        _, _, normalized = provider.split_and_normalize(dep)
        if (
            normalized in provider.local_sources
            or normalized in provider.vcs_sources
            or normalized in provider.archive_sources
        ):
            continue
        if normalized not in provider.versions_cache:
            # Listing not cached: request it speculatively so its read work
            # overlaps resolver CPU on the fetcher thread. When it arrives,
            # prioritize() notices and fires metadata prefetch.
            if normalized not in provider.speculative_listings:
                if isinstance(provider.coordinator, BoundedListingPrefetch):
                    use_bound = (
                        provider.automatic_prefetch_admission
                        and not provider.wants_lowest(normalized)
                        and not (~version_range).is_empty
                    )
                    if use_bound:
                        provider.speculative_listings[normalized] = version_range
                        provider.coordinator.prefetch_listing(
                            normalized, version_range.__contains__
                        )
                        continue

                provider.speculative_listings[normalized] = None
                provider.coordinator.request_listing(normalized, speculative=True)
        else:
            # Listing cached: fire speculative metadata prefetch.
            speculative_prefetch(
                provider,
                normalized,
                provider.versions_cache[normalized],
                version_range=version_range
                if provider.automatic_prefetch_admission
                else None,
            )
