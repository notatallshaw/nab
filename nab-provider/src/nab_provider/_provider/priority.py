"""Priority computation for :class:`nab_provider.provider.Provider`.

Owns the tier/matching/culprit logic that backs ``prioritize``.
Affected packages with high conflict counts get tier 0 (decide
first inside a conflict cluster); runaway top culprits get tier 2
(uv's deprioritise-on-conflict); ordinary packages otherwise get tier 1.
On a revisit, a transitive package whose previous version added no
requirements also uses tier 2. Retained fatal override conflicts get tier -1.
"""

from __future__ import annotations

__lazy_modules__ = (
    "nab_provider.errors",
    "nab_provider.ranges",
)

from typing import TYPE_CHECKING

from nab_resolver.priority import CULPRIT_DEMOTE_THRESHOLD, compute_tier

from ..errors import OverrideConflictError
from ..ranges import require_version_range

if TYPE_CHECKING:
    from collections.abc import Mapping

    from packaging.version import Version

    from nab_resolver.types import RangeProtocol

    from ..provider import Provider
    from ..ranges import VersionRange


TIER_FATAL = -1

# Matching count used while a listing is in flight, so not-yet-fetched
# packages sort behind ready ones.
_NO_LISTING_PRIOR = 1000


def compute_matching(
    provider: Provider,
    normalized: str,
    version_range: VersionRange,
) -> int:
    """Count cached artifact records matching ``version_range`` for ``normalized``.

    Also fires speculative metadata prefetch when this is the first time we
    notice the listing has arrived in the coordinator index.  Returns
    :data:`_NO_LISTING_PRIOR` while the listing is still in flight, reading
    arrival through ``arrived_listing`` so it agrees with ``is_ready`` for the
    whole decision scan.

    Under :attr:`~nab_provider.provider.DecisionOrder.STABLE` it waits for the
    listing. It retains override conflicts and returns zero for them.
    """
    per_pkg = provider.matching_cache.get(normalized)
    if per_pkg is not None:
        cached = per_pkg.get(version_range)
        if cached is not None:
            return cached

    # Local/VCS/archive sources short-circuit the listing path; their synthetic
    # listing is materialised lazily by fetch_versions.
    has_local_source = (
        normalized in provider.local_sources
        or normalized in provider.vcs_sources
        or normalized in provider.archive_sources
    )
    if normalized not in provider.versions_cache and not has_local_source:
        files = provider.listing_for_priority(normalized)
        if files is not None:
            try:
                versions = provider.filter_listing_source(normalized, files)
            except OverrideConflictError as exc:
                if not provider.settle_listings:
                    raise
                provider.priority_override_errors[normalized] = str(exc)
                return 0
            provider.versions_cache[normalized] = versions
            provider.stats.listings_fetched += 1
            provider.prefetch_in_range(normalized, versions, version_range)

    if normalized in provider.versions_cache:
        versions = provider.versions_cache[normalized]

        matching = provider.count_matching_records(normalized, version_range, versions)
    elif has_local_source:
        matching = 1
    else:
        # Not cached, so a later scan re-checks the index and the
        # listing-arrival side effect above can still fire.
        return _NO_LISTING_PRIOR

    if per_pkg is None:
        per_pkg = {}
        provider.matching_cache[normalized] = per_pkg
    per_pkg[version_range] = matching
    return matching


def prioritize(
    provider: Provider,
    package: str,
    version_range: RangeProtocol[Version],
    conflict_counts: Mapping[str, int],
    culprit_counts: Mapping[str, int] | None = None,
) -> tuple[int, int, bool]:
    """Prioritize packages for resolution order.

    Returns ``(tier, matching_count, is_base)``.
    Extras proxies precede their base at equal non-fatal tiers.

    Blocks on I/O only under
    :attr:`~nab_provider.provider.DecisionOrder.STABLE`, which waits for a
    listing rather than ranking its absence.
    """
    provider.stats.prioritize_calls += 1

    # A cached entry holds while its Range, conflict count and two demotion
    # signals are unchanged.  It stores the normalized name so that check can
    # read the counts without splitting `package` first.
    cached = provider.priority_cache.get(package)
    if cached is not None:
        cached_range, cached_name, cached_affected, cached_priority = cached
        if (
            cached_range is version_range
            and conflict_counts.get(cached_name, 0) == cached_affected
            and (
                culprit_counts is None
                or culprit_counts.get(cached_name, 0) < CULPRIT_DEMOTE_THRESHOLD
            )
            and provider.force_backtrack_count(cached_name) == 0
        ):
            return cached_priority

    _, extra, normalized = provider.split_and_normalize(package)
    affected_count = conflict_counts.get(normalized, 0)
    culprit_count = (
        culprit_counts.get(normalized, 0) if culprit_counts is not None else 0
    )
    force_backtracked = provider.force_backtrack_count(normalized) > 0

    # With neither demotion signal firing the tier depends only on affected_count.
    cacheable = culprit_count < CULPRIT_DEMOTE_THRESHOLD and not force_backtracked

    tier = compute_tier(
        normalized,
        affected_count,
        culprit_count,
        culprit_counts,
        force_backtracked=force_backtracked,
    )
    native_range = require_version_range(package, version_range)
    matching = compute_matching(provider, normalized, native_range)
    if normalized in provider.priority_override_errors:
        # Fatal errors precede every ordinary decision, with no base/extra bias.
        return (TIER_FATAL, 0, False)
    # Other decisions may narrow a leaf before we need to choose its version again.
    if (
        tier == provider.TIER_NORMAL
        and matching
        and package in provider.previous_leaf_choices
    ):
        tier = provider.TIER_CULPRIT
    priority = (tier, matching, extra is None)

    # Don't cache the in-flight placeholder; compute_matching's listing-arrival
    # side effect (speculative prefetch) lives in the cache-miss branch.
    if cacheable and normalized in provider.versions_cache:
        provider.priority_cache[package] = (
            native_range,
            normalized,
            affected_count,
            priority,
        )
    return priority
