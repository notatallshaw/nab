"""Schedule listing and metadata work ahead of the provider's demand."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_provider._provider.metadata_resolver",
    "nab_provider.errors",
    "nab_provider.fetch_port",
    "nab_provider.index.files",
    "nab_provider.sources.vcs_admission",
    "packaging.version",
)

from typing import TYPE_CHECKING

from packaging.version import InvalidVersion, Version

from ...errors import ForeignMetadataError, IncompatiblePythonError, IndexAccessError
from ...fetch_port import BoundedListingPrefetch, RequiredWheelPrefetch
from ...index.files import WheelFile
from ...sources.vcs_admission import UnsupportedVcsError
from ..metadata_resolver import (
    is_bare_remote_wheel,
    pick_dist_for_metadata,
    shared_wheel,
    version_dists,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from packaging.ranges import VersionRange

    from nab_resolver.types import RangeProtocol

    from ...fetch_port import Waitable
    from ...provider import DistFile, Provider


# Matched to the provider's look-ahead abort threshold: prefetching 8 versions
# covers the worst-case abort scan without overshooting.  Used by the
# speculative root-batch prefetch and by the pipelined scan's batch.
PREFETCH_BATCH = 8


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


def prefetch_walk_ahead(
    provider: Provider,
    normalized: str,
    version_range: RangeProtocol[Version],
    deep_count: int,
) -> None:
    """Queue sidecar requests in the next ``deep_count`` distinct listing releases.

    Every release occupies a slot in the window. Only releases inside the
    range can send a request. Use the same artifact that dependency reads
    would pick and skip versions whose dependencies or sidecars are cached.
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
    """Wait for sidecars and queue their text for decoding on demand.

    Check fetch errors here. A later sdist failure can change the
    version-level error seen when dependencies are decoded.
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
    """Request listings and metadata ahead of demand for newly discovered deps.

    The first speculative request records which listing was requested.
    Declared sources are fetched through materialization when needed.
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
