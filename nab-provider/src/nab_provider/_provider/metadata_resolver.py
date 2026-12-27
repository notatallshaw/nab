"""Metadata fetching, parsing, and dep classification for the provider.

Owns the bulk of ``get_dependencies``'s implementation: fetching
wheel METADATA / sdist PKG-INFO via the coordinator, parsing it
into a :class:`~nab_provider.metadata.WheelMetadata`, and classifying
each ``Requires-Dist`` entry into base deps vs per-extra deps.
"""

from __future__ import annotations

__lazy_modules__ = (
    "nab_candidates.records",
    "nab_markersets.marker_syntax",
    "nab_provider.errors",
    "nab_provider.extra_keys",
    "nab_provider.fetch_port",
    "nab_provider.index.files",
    "nab_provider.index.store",
    "nab_provider.metadata",
    "nab_provider.policy",
    "nab_provider.requirements.project",
    "nab_provider.sources.vcs_admission",
    "nab_provider.targets.environment",
    "nab_provider.targets.tags",
    "nab_resolver.diagnostics",
    "packaging.specifiers",
    "packaging.utils",
    "urllib.parse",
)

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Literal, NamedTuple, TypeGuard
from urllib.parse import urlsplit

from packaging.ranges import VersionRange
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from nab_candidates.records import replace_record
from nab_markersets.marker_syntax import extra_equality_name
from nab_resolver.diagnostics import DiagnosticMessage, Suggestion

from .._compat import override
from ..errors import (
    ForeignMetadataError,
    IncompatiblePythonError,
    MetadataError,
    SiblingMetadataDivergenceError,
    UnsupportedSdistError,
    YankAdmissionRequiredError,
)
from ..extra_keys import join_extra
from ..fetch_port import RangeOutcome, WorkspaceMetadataHints
from ..index.files import SdistFile, WheelFile
from ..index.store import sdist_artifact_key
from ..metadata import (
    DEPENDENCY_FIELDS,
    WheelMetadata,
    intern_version,
    metadata_deps_are_static,
    parse_metadata,
)
from ..policy import BuildPolicy, DistPolicy
from ..requirements.project import (
    InvalidProjectRequirementError,
    normalize_project_extra,
    parse_project_requirement,
    parse_project_requires_python,
    parse_requirements,
    project_with_static_requires_python,
    require_string_list,
)
from ..sources.vcs_admission import admit_vcs_url
from ..targets.environment import (
    UnevaluableMarkerError,
    classify_dependency,
    evaluate_prepared,
)
from ..targets.tags import python_axis_accepts

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from packaging.markers import Marker
    from packaging.requirements import Requirement

    from ..fetch_port import Waitable
    from ..index.store import InMemoryIndex, WheelMetadataContext
    from ..provider import DistFile, Provider
    from ..targets.model import ResolveTarget
    from ..targets.tags import TagSet

TargetDepSignature = tuple[
    dict[str, VersionRange],
    dict[str, dict[str, VersionRange]],
    dict[str | None, set[tuple[str, frozenset[str], str]]],
]

Gating = Literal["base", "extra", "excluded"]
"""Whether a requirement is a base dep, gated behind an extra, or excluded."""

logger = logging.getLogger(__name__)

_OFFLINE_METADATA_MISS = "offline mode skipped a metadata fetch with no cached metadata"

# Naming the rung that took the sdist means walking the whole listing, and
# look-ahead swallows this error, so a resolve that then succeeds would pay
# for a sentence nobody reads.  The report names the rung instead, off the
# marker the error carries.
_FILTERED_SDIST = "no PEP 658 metadata and the listing filter excluded the sdist"


def _sharing_context(
    provider: Provider, package: str, version: Version
) -> WheelMetadataContext | None:
    """Return this listing's token if the release policy allows metadata sharing."""
    contexts = provider.consistent_metadata_contexts
    if contexts is None or not provider.effective_assume_consistent_metadata(
        package, version, provider.serving_index(package)
    ):
        return None
    return contexts.get(package)


class _SharedWheel(NamedTuple):
    """The chosen wheel, its listing token, and any published metadata."""

    wheel: WheelFile
    context: WheelMetadataContext
    text: str | None


def shared_wheel(
    provider: Provider, package: str, version: Version
) -> _SharedWheel | None:
    """Select a representative only from wheels admitted by this target."""
    context = _sharing_context(provider, package, version)
    versions = provider.versions_cache.get(package)
    if context is None or versions is None:
        return None
    wheel = version_dists(provider, package, versions).picked.get(version)
    if not isinstance(wheel, WheelFile):
        return None
    text = provider.coordinator.index.get_consistent_wheel_metadata(
        package, str(version), context=context
    )
    return _SharedWheel(wheel, context, text)


def parse_consistent_metadata(
    provider: Provider,
    cache_key: tuple[str, Version],
    metadata_text: str,
    *,
    from_sdist: bool = False,
) -> None:
    """Validate metadata before publishing it against its original wheel listing."""
    package, version = cache_key
    source = None if from_sdist else shared_wheel(provider, package, version)
    if source is not None and source.text is not None:
        metadata_text = source.text

    parse_and_cache_metadata(provider, cache_key, metadata_text, from_sdist=from_sdist)
    if source is not None:
        provider.coordinator.index.store_consistent_wheel_metadata(
            package,
            str(version),
            source.wheel.metadata_url or source.wheel.url,
            metadata_text,
            context=source.context,
        )


def _resident_metadata(
    provider: Provider,
    package: str,
    version: Version,
    dist: DistFile | None,
    metadata_url: str | None,
) -> tuple[str | None, bool]:
    """Read shared wheel metadata or this target's own cached artifact metadata."""
    index = provider.coordinator.index
    release = str(version)
    context = _sharing_context(provider, package, version)
    if context is not None and isinstance(dist, WheelFile):
        shared = index.get_consistent_wheel_metadata(package, release, context=context)
        if shared is not None:
            return shared, False

    if not isinstance(dist, SdistFile):
        return index.get_metadata_with_origin(package, release, metadata_url)

    key = sdist_artifact_key(release, dist.url)
    text, from_sdist = index.get_metadata_with_origin(package, key)
    if text is None and not index.metadata_from_sdist(package, release):
        return index.get_metadata_with_origin(package, release)
    return text, from_sdist


def resolve_metadata(
    provider: Provider,
    versions: list[tuple[Version, DistFile]],
    package: str,
    version: Version,
) -> tuple[str, bool]:
    """Get metadata text and whether it came from an sdist.

    Returns ``(metadata_text, from_sdist)``. ``from_sdist`` is
    ``True`` when the text was extracted from a source-distribution
    ``PKG-INFO`` rather than a wheel ``METADATA``: needed because
    only sdist values are subject to the :pep:`643` Dynamic
    guarantees and may need a ``pyproject.toml`` fallback.
    """
    _, _, normalized = provider.split_and_normalize(package)

    # Sibling wheels of one version can declare different dependencies, so the
    # read is keyed by the artifact this target would install.  ``versions`` is
    # the target's own tag-filtered listing, so the pick is per-target.
    dist = version_dists(provider, normalized, versions).picked.get(version)
    if dist is not None and dist.yanked:
        require_yank_admission(provider, versions, normalized, version)

    # A wheel keys on its sidecar URL, or on its own URL when it publishes none.
    if isinstance(dist, WheelFile):
        metadata_url = dist.metadata_url or dist.url
    else:
        metadata_url = None

    text, from_sdist = _resident_metadata(
        provider, normalized, version, dist, metadata_url
    )
    prefetched_url = provider.prefetched_range_urls.pop((normalized, version), None)
    if text is not None:
        if prefetched_url is not None and prefetched_url == metadata_url:
            _record_range_outcome(provider, normalized, str(version), prefetched_url)
        return (text, from_sdist)

    if dist is None:
        msg = f"Version {version} of {package} not found in listing"
        raise MetadataError(msg)

    ver_str = str(version)
    metadata_text, from_sdist, unreadable_wheel = _read_direct_wheel_metadata(
        provider, dist, normalized, ver_str
    )

    # Rung 4: a sidecar-less remote wheel recovers its METADATA over ranged
    # HTTP reads.  Fires only for a bare http/https wheel (no PEP 658 URL, no
    # local path); a malformed-UTF-8 blob or an advertised wheel the index
    # cannot serve is re-raised and fails the resolve, like an unserveable
    # sidecar, while a plain miss (including a host without usable ranges)
    # leaves ``metadata_text`` None and the ladder steps to the sdist rung.
    if metadata_text is None and is_bare_remote_wheel(dist):
        metadata_text, from_sdist = _read_range_metadata(
            provider, normalized, ver_str, dist.url, dist.hashes
        )

    if metadata_text is not None:
        return (metadata_text, from_sdist)

    sdist = find_sdist(versions, version)
    if sdist is not None:
        metadata_text, from_sdist = fetch_sdist_metadata(
            provider, normalized, ver_str, sdist
        )
    if metadata_text is not None:
        return (metadata_text, from_sdist)

    raise _ladder_failure(
        provider,
        package,
        normalized,
        version,
        sdist=sdist,
        metadata_url=metadata_url,
        unreadable_wheel=unreadable_wheel,
    )


def _ladder_failure(
    provider: Provider,
    package: str,
    normalized: str,
    version: Version,
    *,
    sdist: SdistFile | None,
    metadata_url: str | None,
    unreadable_wheel: BaseException | None,
) -> BaseException:
    """Return the error for a version no rung of the ladder could answer.

    An unreadable local wheel takes precedence, and is deliberately not a
    :class:`~nab_provider.provider.MetadataError`: look-ahead treats those as a
    rejection, so the version would be dropped and an older release pinned
    instead of the resolve failing.
    """
    if unreadable_wheel is not None:
        return unreadable_wheel

    index = provider.coordinator.index
    ver_str = str(version)

    # Only the rung the ladder gave up on can name the reason: an earlier rung
    # skipped offline says nothing about what this one read.
    last_url = sdist.url if sdist is not None else metadata_url

    filtered_sdist = None
    if index.is_offline_metadata_miss(normalized, ver_str, last_url):
        reason = _OFFLINE_METADATA_MISS
        _report_offline_skip(index, normalized, package, version)
    elif sdist is not None:
        # A fetched sdist with no PKG-INFO is distinct from no sdist at all.
        reason = "no PEP 658 metadata and the sdist has no readable PKG-INFO"
    elif _index_published_sdist(index, normalized, version):
        reason = _FILTERED_SDIST
        filtered_sdist = version
    else:
        reason = "no PEP 658 metadata and no sdist available"

    error = MetadataError(f"No metadata for {package}=={version}: {reason}")
    error.filtered_sdist_version = filtered_sdist
    return error


def _released_version(version_str: str) -> Version | None:
    """Parse a version an index reported, or ``None`` when it is not PEP 440.

    A filename or a cache blob can carry anything, so a string that will not
    parse names no release rather than failing the resolve.
    """
    try:
        return intern_version(version_str)
    except InvalidVersion:
        return None


def _index_published_sdist(
    index: InMemoryIndex, normalized: str, version: Version
) -> bool:
    """Whether the index served an sdist for ``version``.

    The ladder only sees the post-filter listing, where an sdist the filter
    dropped and one that was never published both read as absent.
    """
    return any(
        _released_version(dist.version) == version
        for dist in index.get_listing(normalized) or ()
        if isinstance(dist, SdistFile)
    )


def _report_offline_skip(
    index: InMemoryIndex, normalized: str, package: str, version: Version
) -> None:
    """Report a release skipped for want of cached metadata.

    The resolver drops the version and can still succeed on an older one, so
    the drop has to be visible.  A cold cache drops as many releases as the
    listing holds, hence one warning per package and an info line per release.
    """
    if index.claim_offline_metadata_warning(normalized):
        logger.warning("Skipping releases of %s: %s", package, _OFFLINE_METADATA_MISS)
    logger.info("Skipping %s==%s: %s", package, version, _OFFLINE_METADATA_MISS)


def _read_direct_wheel_metadata(
    provider: Provider, dist: DistFile | None, package: str, version: str
) -> tuple[str | None, bool, BaseException | None]:
    """Rungs 2 and 3: a PEP 658 sidecar read, then a local wheel read.

    Returns ``(metadata_text, from_sdist, unreadable)``; ``from_sdist`` is
    always ``False`` since both sources are wheel METADATA.  Both rungs make
    the same request, a published sidecar at its own URL and a local wheel at
    the wheel's.

    A sidecar integrity error is re-raised and fails the resolve.  An error on
    a local wheel comes back as ``unreadable`` instead, so the version's own
    sdist still gets a turn; the caller raises it when no later rung answers.
    """
    if not isinstance(dist, WheelFile):
        return None, False, None

    if (url := dist.metadata_url) is not None:
        metadata_hash, local_wheel = dist.metadata_hash, False
    elif dist.local_path is not None:
        url, metadata_hash, local_wheel = dist.url, None, True
    else:
        return None, False, None

    index = provider.coordinator.index
    event = provider.coordinator.request_metadata(package, version, url, metadata_hash)
    event.wait()

    error = index.get_metadata_error(package, version, url)
    if error is not None:
        if local_wheel:
            return None, False, error
        raise error

    text, from_sdist = index.get_metadata_with_origin(package, version, url)
    return text, from_sdist, None


def is_bare_remote_wheel(dist: DistFile | None) -> TypeGuard[WheelFile]:
    """Whether ``dist`` is a sidecar-less remote wheel eligible for rung 4.

    A bare wheel has no PEP 658 sidecar (``metadata_url`` is ``None``) and no
    local path, and is served over ``http``/``https`` so its bytes can be read
    with ranged requests.
    """
    return (
        isinstance(dist, WheelFile)
        and dist.metadata_url is None
        and dist.local_path is None
        and urlsplit(dist.url).scheme in ("http", "https")
    )


def _read_range_metadata(
    provider: Provider,
    package: str,
    version: str,
    wheel_url: str,
    wheel_hashes: tuple[tuple[str, str], ...],
) -> tuple[str | None, bool]:
    """Run rung 4 for one bare wheel and return ``(metadata_text, from_sdist)``.

    Blocks on the coordinator's range read, re-raises a recorded metadata
    error (a malformed-UTF-8 blob, an unserveable wheel URL, a full-body wheel
    failing its published hash) so the resolve fails, and otherwise records the
    outcome counter and reads the wheel's slot.  ``wheel_hashes`` are the
    wheel's published digests, verified against a full-body read.  ``from_sdist``
    is ``False``: recovered wheel METADATA is authoritative.
    """
    event = provider.coordinator.request_range_metadata(
        package, version, wheel_url, wheel_hashes
    )
    event.wait()
    index = provider.coordinator.index
    integrity_error = index.get_metadata_error(package, version, wheel_url)
    if integrity_error is not None:
        raise integrity_error
    _record_range_outcome(provider, package, version, wheel_url)
    return index.get_metadata_with_origin(package, version, wheel_url)


def _record_range_outcome(
    provider: Provider, package: str, version: str, wheel_url: str
) -> None:
    """Bump the :class:`ProviderStats` counter for a range read's outcome.

    The mechanical outcome is discovered in nab-index and recorded on the
    index; the provider owns tier accounting.  A read that recorded no outcome
    (a refused or offline-missed request) leaves every counter untouched.
    """
    outcome = provider.coordinator.index.get_range_outcome(package, version, wheel_url)
    if outcome is None:
        return
    if outcome is RangeOutcome.PARTIAL:
        provider.stats.wheel_metadata_range_fetched += 1
    elif outcome is RangeOutcome.FULL_BODY:
        provider.stats.wheel_metadata_range_full_body += 1
    elif outcome is RangeOutcome.UNSUPPORTED:
        provider.stats.wheel_metadata_range_unsupported += 1
    else:
        provider.stats.wheel_metadata_range_missing += 1


def release_start(
    versions: Sequence[tuple[Version, DistFile]], version: Version
) -> int:
    """Find the insertion point for a release in a newest-first listing."""
    low, high = 0, len(versions)
    while low < high:
        mid = (low + high) // 2
        # Newest first, so a smaller ``version`` lies to the right of ``mid``.
        if version < versions[mid][0]:
            low = mid + 1
        else:
            high = mid
    return low


def dists_at_version(
    versions: Sequence[tuple[Version, DistFile]], version: Version
) -> list[DistFile]:
    """Return distributions at ``version`` in listing order.

    The newest-first listing keeps each version's distributions adjacent.
    """
    low = release_start(versions, version)
    stop = low
    while stop < len(versions) and versions[stop][0] == version:
        stop += 1

    return [dist for _, dist in versions[low:stop]]


def require_yank_admission(
    provider: Provider,
    versions: list[tuple[Version, DistFile]],
    package: str,
    version: Version,
) -> None:
    """Refuse a withdrawn metadata source until a live declaration admits it."""
    if (package, version) in provider.yank_admissions:
        return
    files = dists_at_version(versions, version)
    if any(file.yanked for file in files):
        raise YankAdmissionRequiredError(package, version)


def pick_dist_for_metadata(
    versions: Sequence[tuple[Version, DistFile]],
    version: Version,
    tags: TagSet | None,
    target: ResolveTarget | None = None,
) -> DistFile | None:
    """Pick the dist whose metadata answers for ``version``. See :func:`pick_dist`."""
    dists = dists_at_version(versions, version)
    return pick_dist(dists, tags, target) if dists else None


class VersionDists:
    """One package's listing indexed by version.

    ``picked`` is the dist :func:`pick_dist` answers with for each version.
    ``sibling_wheels`` holds only the versions publishing more than one wheel:
    the tie candidates for that version's pick.

    Over the provider's own cached listing both views are lazy: a version is
    indexed the first time it is asked for, so a resolve that reads a few of
    a package's versions never picks a dist for the rest.
    Iterating ``picked`` lists keys without picking distributions.
    Iterating ``sibling_wheels`` indexes every version.
    """

    __slots__ = ("picked", "sibling_wheels")

    def __init__(
        self,
        picked: Mapping[Version, DistFile],
        sibling_wheels: Mapping[Version, list[WheelFile]],
    ) -> None:
        self.picked = picked
        self.sibling_wheels = sibling_wheels

    @classmethod
    def lazy(
        cls,
        versions: Sequence[tuple[Version, DistFile]],
        tags: TagSet | None,
        target: ResolveTarget | None,
    ) -> VersionDists:
        """Index ``versions`` on demand; see :class:`_LazyVersionIndex`."""
        index = _LazyVersionIndex(versions, tags, target)
        return cls(index, _SiblingWheelsView(index))


def _pick_noting_siblings(
    dists: Sequence[DistFile],
    tags: TagSet | None,
    target: ResolveTarget | None,
    version: Version,
    sibling_wheels: dict[Version, list[WheelFile]],
) -> DistFile:
    """Pick one version's dist, recording its wheels when more than one ties."""
    if len(dists) > 1:
        wheels = [d for d in dists if isinstance(d, WheelFile)]
        if len(wheels) > 1:
            sibling_wheels[version] = wheels
        return pick_dist(dists, tags, target, wheels)
    return dists[0]


class _LazyVersionIndex(Mapping[Version, "DistFile"]):
    """Picks each version's dist the first time it is asked for.

    ``versions`` is newest-first with each version's dists adjacent, the
    order the provider keeps its cached listing in, so a version's dists are
    one bisection away (:func:`dists_at_version`) and nothing is grouped
    ahead of time.
    """

    __slots__ = ("_distinct", "_picked", "_siblings", "_tags", "_target", "_versions")

    def __init__(
        self,
        versions: Sequence[tuple[Version, DistFile]],
        tags: TagSet | None,
        target: ResolveTarget | None,
    ) -> None:
        self._versions = versions
        self._tags = tags
        self._target = target
        self._picked: dict[Version, DistFile] = {}
        self._siblings: dict[Version, list[WheelFile]] = {}
        self._distinct: list[Version] | None = None

    def distinct(self) -> list[Version]:
        """Every version of the listing once each, in listing order."""
        if self._distinct is None:
            seen: set[Version] = set()
            distinct: list[Version] = []
            for version, _ in self._versions:
                if version not in seen:
                    seen.add(version)
                    distinct.append(version)
            self._distinct = distinct
        return self._distinct

    def pick(self, version: Version) -> DistFile:
        """Return the pick for ``version``, raising ``KeyError`` when it is unlisted."""
        picked = self._picked.get(version)
        if picked is not None:
            return picked
        dists = dists_at_version(self._versions, version)
        if not dists:
            raise KeyError(version)
        picked = _pick_noting_siblings(
            dists, self._tags, self._target, version, self._siblings
        )
        self._picked[version] = picked
        return picked

    __getitem__ = pick

    def siblings(self, version: Version) -> list[WheelFile] | None:
        """Return the tie candidates of ``version``, or ``None`` when it has none."""
        if version not in self._picked:
            try:
                self.pick(version)
            except KeyError:
                return None
        return self._siblings.get(version)

    def sibling_count(self) -> int:
        """Return the number of releases with multiple wheels, indexing as needed."""
        versions = self.distinct()
        if len(self._picked) < len(versions):
            for version in versions:
                self.siblings(version)
        return len(self._siblings)

    @override
    def __contains__(self, version: object) -> bool:
        if not isinstance(version, Version):
            return False
        try:
            self.pick(version)
        except KeyError:
            return False
        return True

    @override
    def __iter__(self) -> Iterator[Version]:
        return iter(self.distinct())

    @override
    def __len__(self) -> int:
        return len(self.distinct())


class _SiblingWheelsView(Mapping[Version, "list[WheelFile]"]):
    """The tie-candidate wheels of the versions that have any, on first read."""

    __slots__ = ("_index",)

    def __init__(self, index: _LazyVersionIndex) -> None:
        self._index = index

    @override
    def __getitem__(self, version: Version) -> list[WheelFile]:
        wheels = self._index.siblings(version)
        if wheels is None:
            raise KeyError(version)
        return wheels

    @override
    def __contains__(self, version: object) -> bool:
        return (
            isinstance(version, Version) and self._index.siblings(version) is not None
        )

    @override
    def __iter__(self) -> Iterator[Version]:
        # Which versions tie is known only once every one is picked.
        index = self._index
        return iter([v for v in index.distinct() if index.siblings(v) is not None])

    @override
    def __len__(self) -> int:
        return self._index.sibling_count()


def version_dists(
    provider: Provider,
    normalized: str,
    version_list: Sequence[tuple[Version, DistFile]],
) -> VersionDists:
    """Index ``version_list`` by version, through the per-package memo.

    Only the provider's own cached listing is memoised, and only it is indexed
    lazily: the provider keeps it newest-first with each version's dists
    adjacent, which the lazy index bisects.  Another listing under the same
    name is a different set of artifacts in no promised order, so it is
    indexed whole and fresh.
    """
    if version_list is provider.versions_cache.get(normalized):
        cached = provider.version_dists_cache.get(normalized)
        if cached is not None:
            return cached

        indexed = VersionDists.lazy(version_list, provider.wheel_tags, provider.target)
        provider.version_dists_cache[normalized] = indexed
        return indexed

    # A caller-supplied listing can interleave artifacts from different versions.
    grouped: dict[Version, list[DistFile]] = {}
    for version, dist in version_list:
        grouped.setdefault(version, []).append(dist)

    picked: dict[Version, DistFile] = {}
    sibling_wheels: dict[Version, list[WheelFile]] = {}
    for version, dists in grouped.items():
        picked[version] = _pick_noting_siblings(
            dists, provider.wheel_tags, provider.target, version, sibling_wheels
        )

    return VersionDists(picked, sibling_wheels)


def pick_dist(
    dists: Sequence[DistFile],
    tags: TagSet | None,
    target: ResolveTarget | None = None,
    wheels: list[WheelFile] | None = None,
) -> DistFile:
    """Choose metadata from a non-empty sequence of one release's artifacts.

    Rank wheels by the target's tags and build tag; prefer a sidecar among
    ties. With no admitted wheel, prefer a gzip-tar sdist over a ZIP.

    Without known tags, use wheels matching the target's Python and
    implementation when available. Check fetched siblings that tie the chosen
    wheel with :func:`check_sibling_metadata_divergence`.
    """
    if len(dists) == 1:
        return dists[0]

    if wheels is None:
        wheels = [d for d in dists if isinstance(d, WheelFile)]
    if not wheels:
        return min(dists, key=lambda dist: dist.filename.endswith(".zip"))

    return pick_metadata_wheel(wheels, tags, target)


def pick_metadata_wheel(
    wheels: list[WheelFile], tags: TagSet | None, target: ResolveTarget | None = None
) -> WheelFile:
    """Select metadata from non-empty wheel candidates using the read's ranking."""
    if not wheels:
        message = "metadata wheel candidates must not be empty"
        raise ValueError(message)
    if len(wheels) == 1:
        return wheels[0]

    if tags is None:
        wheels = _python_axis_narrowed(target, wheels)
        installed = None
    else:
        # Sidecars first: ``pick`` keeps input order among wheels it ranks equally.
        installed = tags.pick(sorted(wheels, key=lambda w: not w.has_metadata))
    if installed is not None:
        return installed
    return next((w for w in wheels if w.has_metadata), wheels[0])


def _sdist_deps_need_dynamic(
    metadata: WheelMetadata, *, trust_unverified: bool
) -> bool:
    """Whether an sdist's PKG-INFO deps must route through the dynamic path.

    By default deps are trusted only when :pep:`643` static
    (Metadata-Version 2.2+, no Dynamic dependency field), so a pre-2.2
    PKG-INFO routes through the dynamic path. With ``trust_unverified``
    set (the opt-out) a pre-2.2 PKG-INFO is trusted, so only an explicit
    Dynamic dependency field forces the dynamic path.
    """
    if trust_unverified:
        return bool(DEPENDENCY_FIELDS & metadata.dynamic)
    return not metadata_deps_are_static(metadata)


def _sdist_metadata_key(provider: Provider, package: str, version: Version) -> str:
    """Return the chosen archive's cache identity for metadata reconciliation."""
    sdist = find_sdist(provider.versions_cache.get(package, []), version)
    return (
        str(version) if sdist is None else sdist_artifact_key(str(version), sdist.url)
    )


def resolve_dynamic_sdist(
    provider: Provider,
    cache_key: tuple[str, Version],
    metadata: WheelMetadata,
) -> WheelMetadata:
    """Reconcile sdist dependencies under the release's metadata and build policies."""
    package, version = cache_key
    canonical = canonicalize_name(package)
    index = provider.coordinator.index
    source_key = _sdist_metadata_key(provider, canonical, version)

    cached = index.get_resolved_sdist_metadata(canonical, source_key)
    if cached is not None:
        return cached

    augmented = _augment_from_pyproject(provider, package, version, metadata)
    if augmented is not None:
        index.store_resolved_sdist_metadata(canonical, source_key, augmented)
        return augmented

    assume_universal = provider.effective_assume_universal_deps(
        canonical, version, provider.serving_index(canonical)
    )
    if assume_universal:
        assumed = _assumed_wheel_dependencies(provider, canonical, version, metadata)
        if assumed is not None:
            return assumed

    return _build_or_refuse_sdist(provider, canonical, version, "dependencies")


def _build_or_refuse_sdist(
    provider: Provider,
    canonical: str,
    version: Version,
    field: Literal["dependencies", "Requires-Python"],
) -> WheelMetadata:
    # Building needs find_sdist from this module.
    from .build_remote import build_remote_sdist

    index = provider.serving_index(canonical)
    effective = provider.effective_build_policy(canonical, version, index)
    if effective is BuildPolicy.BUILD_REMOTE:
        return build_remote_sdist(provider, canonical, version)

    provider.stats.excluded_by_build_policy += 1
    missing = (
        "has dynamic dependencies and no static pyproject.toml fallback"
        if field == "dependencies"
        else "computes its Python requirement (Requires-Python) when built"
    )
    msg = (
        f"{canonical}=={version} sdist {missing}. Building requires build-policy"
        f" '{BuildPolicy.BUILD_REMOTE.value}' but the effective policy is"
        f" '{effective.value}'"
    )
    assume_universal = provider.effective_assume_universal_deps(
        canonical, version, index
    )
    declared = provider.target is not None and provider.target.platform_spec is not None
    steps: list[str] = []
    build_condition = ""
    if declared and not assume_universal:
        steps.append(
            _dynamic_sdist_remedy(
                provider, canonical, version, field="assume-universal-deps"
            )
        )
        # A potential wheel avoids a build only if its metadata can be read.
        if field == "dependencies" and _assumed_wheel_candidates(
            provider, canonical, version
        ):
            build_condition = "if no usable wheel metadata is available, "

    steps.append(
        build_condition
        + _dynamic_sdist_remedy(provider, canonical, version, field="build-policy")
    )

    # Both edits are prerequisites for a build, so keep them in one action.
    suggestion = Suggestion("\n".join(steps))
    report = DiagnosticMessage(msg, suggestions=(suggestion,))
    raise UnsupportedSdistError(report)


def _dynamic_sdist_remedy(
    provider: Provider,
    canonical: str,
    version: Version,
    *,
    field: Literal["assume-universal-deps", "build-policy"],
) -> str:
    """Suggest a metadata-policy edit in the declaration that controls it."""
    # listing_diagnosis imports listing, which imports this module.
    from .listings.diagnostics import OverrideLayer

    source = provider.override_source(
        canonical,
        version,
        provider.serving_index(canonical),
        field=field,
    )
    condition = (
        "if this release's dependencies apply across targets, "
        if field == "assume-universal-deps"
        else "to run the build backend for this sdist, "
    )
    setting = (
        "assume-universal-deps = true"
        if field == "assume-universal-deps"
        else 'build-policy = "build-remote"'
    )
    duplicate_advice = (
        "; if declared in both pyproject.toml and nab.toml, update both declarations"
    )
    if source.layer in (OverrideLayer.PACKAGE, OverrideLayer.GLOBAL_BARE_ENTRY):
        return (
            condition + f"set {setting} in {source.label};"
            " this changes every version and package matched by this entry"
            + duplicate_advice
        )
    if source.layer == OverrideLayer.INDEX:
        return (
            condition + f"set {setting} in index {source.selector!r};"
            " this changes every package served by this index" + duplicate_advice
        )
    if source.layer == OverrideLayer.GLOBAL_SCOPED_OVERLAP:
        return (
            condition + f"revise the scoped {field} entries to enable this"
            " release without overlapping policies"
        )

    selector = (
        source.selector
        if source.layer == OverrideLayer.GLOBAL_SCOPED_ENTRY
        else f"{canonical}=={version}"
    )
    return (
        condition + f'append {{ match = ["{selector}"], {setting} }} to package-rules'
        " (use settings.package-rules if the active lock plan defines it)"
    )


def _assumed_wheel_candidates(
    provider: Provider, package: str, version: Version
) -> list[WheelFile]:
    """Find same-release metadata candidates under the non-tag artifact policies."""
    # listing imports this module for ordinary metadata selection.
    from .listings.filtering import base_distributions

    files = provider.coordinator.index.get_listing(package) or ()
    with provider.reading_listing(package, files):
        distributions = base_distributions(
            provider, package, files, provider.listing_filter_cache
        )
    candidates = [
        dist
        for candidate, dist in distributions
        if candidate == version
        and isinstance(dist, WheelFile)
        and (not dist.yanked or (package, version) in provider.yank_admissions)
    ]
    candidates.sort(key=lambda dist: (not dist.has_metadata, dist.filename, dist.url))
    return candidates


def _assumed_wheel_dependencies(
    provider: Provider,
    package: str,
    version: Version,
    sdist_metadata: WheelMetadata,
) -> WheelMetadata | None:
    """Borrow wheel dependency fields for an explicitly opted-in release."""
    for wheel in _assumed_wheel_candidates(provider, package, version):
        text = _read_wheel_metadata(provider, package, str(version), wheel)
        if text is None:
            continue

        metadata = _parsed_metadata(provider, (package, version), text)
        _reject_foreign_metadata((package, version), metadata)

        # Borrow only dependencies; keep the sdist identity and Python requirements.
        return WheelMetadata(
            name=sdist_metadata.name,
            version=sdist_metadata.version,
            requires_python=sdist_metadata.requires_python,
            requires_dist=list(metadata.requires_dist),
            provides_extra=list(metadata.provides_extra),
            metadata_version=sdist_metadata.metadata_version,
            dynamic=sdist_metadata.dynamic,
        )

    return None


def _read_wheel_metadata(
    provider: Provider, package: str, version: str, wheel: WheelFile
) -> str | None:
    """Read this wheel alone, without substituting source metadata."""
    url = wheel.metadata_url or wheel.url
    index = provider.coordinator.index
    text, from_sdist = index.get_metadata_with_origin(package, version, url)
    if text is not None:
        return None if from_sdist else text

    text, from_sdist, error = _read_direct_wheel_metadata(
        provider, wheel, package, version
    )
    if error is not None:
        raise error
    if text is None and is_bare_remote_wheel(wheel):
        text, from_sdist = _read_range_metadata(
            provider, package, version, wheel.url, wheel.hashes
        )

    return None if from_sdist else text


def _augment_from_pyproject(
    provider: Provider,
    package: str,
    version: Version,
    metadata: WheelMetadata,
) -> WheelMetadata | None:
    """Replace dynamic deps with statically-declared pyproject deps.

    Returns the augmented metadata, or ``None`` if pyproject.toml
    is missing, unparseable, or itself marks deps dynamic via
    ``[project].dynamic``.

    Invalid dependency shapes or PEP 508 strings raise
    :class:`InvalidProjectRequirementError`; ``get_dependencies`` catches it
    and rejects the candidate version.
    """
    # Late import keeps the resolver-time path off ``WheelMetadata``
    # construction unless the dynamic-deps pyproject fallback fires.
    from ..metadata import WheelMetadata as _WheelMetadata
    from ..metadata import static_project_from_table

    data = provider.coordinator.index.get_sdist_pyproject(
        package, _sdist_metadata_key(provider, package, version)
    )
    project = static_project_from_table(data) if data is not None else None
    if project is None:
        return None

    deps = require_string_list(
        project.get("dependencies", []), "[project].dependencies"
    )
    optional = project.get("optional-dependencies", {})
    if not isinstance(optional, dict):
        msg = "[project].optional-dependencies must be a table"
        raise InvalidProjectRequirementError(msg)

    requires_dist = parse_requirements(deps, "[project].dependencies")
    provides_extra = extend_with_extras(requires_dist, optional)

    provider.stats.sdist_pyproject_fallbacks += 1
    return _WheelMetadata(
        name=metadata.name,
        version=metadata.version,
        requires_python=metadata.requires_python,
        requires_dist=requires_dist,
        provides_extra=provides_extra,
        metadata_version=metadata.metadata_version,
        dynamic=metadata.dynamic,
    )


def extend_with_extras(
    requires_dist: list[Requirement], optional: Mapping[str, object]
) -> list[str]:
    """Append extras-gated requirements and return Provides-Extra names.

    A per-extra value that is not an array of strings, or a per-extra entry
    that is not valid PEP 508, raises :class:`InvalidProjectRequirementError`,
    so the version is rejected rather than resolved with the entry dropped.
    """
    provides_extra: list[str] = []
    for extra_name, extra_deps in optional.items():
        source = f"[project].optional-dependencies extra {extra_name!r}"
        extra = normalize_project_extra(extra_name)
        provides_extra.append(extra_name)
        requires_dist.extend(
            parse_project_requirement(dep_str, source, extra=extra)
            for dep_str in require_string_list(extra_deps, source)
        )
    return provides_extra


def find_sdist(
    versions: Sequence[tuple[Version, DistFile]],
    version: Version,
) -> SdistFile | None:
    """Find an sdist for a version, preferring gzip-tar over legacy ZIP."""
    fallback = None
    for v, d in versions:
        if v == version and isinstance(d, SdistFile):
            if not d.filename.endswith(".zip"):
                return d
            if fallback is None:
                fallback = d
    return fallback


def _workspace_dependencies(
    provider: Provider, metadata: WheelMetadata
) -> dict[str, VersionRange]:
    """Collect active dependencies without recording decisions or marker usage."""
    name = metadata.name
    version = metadata.version
    constraint = provider.constraints.get(name)
    if version not in provider.root_requirements[name] or (
        constraint is not None and version not in constraint
    ):
        return {}

    key = name, version
    metadata = _effective_metadata(provider, key, metadata)
    _reject_incompatible_python(provider, key, metadata)
    extras = {
        extra
        for extra in metadata.provides_extra
        if (name, extra) in provider.root_extras
    }
    deps: dict[str, VersionRange] = {}
    for req in metadata.requires_dist:
        if req.url is not None:
            continue
        if (
            classify_dependency(req.marker, provider.prepared_environment, extras)
            is None
        ):
            continue

        child = canonicalize_name(req.name)
        if child in provider.root_requirements or child in provider.versions_cache:
            continue

        bound = _specifier_range(req.specifier, provider.specifier_ranges)
        deps[child] = deps[child] & bound if child in deps else bound
    return deps


def _prefetch_workspace_dependencies(provider: Provider, event: Waitable) -> None:
    """Use the download wait to start index requests for direct workspace members."""
    if isinstance(provider.coordinator, WorkspaceMetadataHints):
        if not provider.settle_listings or not provider.automatic_prefetch_admission:
            return

        for metadata in provider.coordinator.workspace_metadata_while_waiting(
            event, provider.workspace_prefetch_members
        ):
            try:
                deps = _workspace_dependencies(provider, metadata)
            except (IncompatiblePythonError, ValueError):
                # Report invalid metadata only when the resolver needs this member.
                continue

            provider.prefetch_new_deps(deps)


def fetch_sdist_metadata(
    provider: Provider, package: str, version: str, sdist: SdistFile
) -> tuple[str | None, bool]:
    """Block until the coordinator returns sdist PKG-INFO text.

    Returns ``(metadata_text, from_sdist)``.
    Explicit metadata supplied for this artifact keeps its recorded origin
    when deciding whether the :pep:`643` check applies.

    When ``sdist.hashes`` contains an accepted digest, the archive is verified
    before its PKG-INFO is read. A mismatch is recorded and re-raised here.
    """
    if sdist.yanked and (package, Version(version)) not in provider.yank_admissions:
        raise YankAdmissionRequiredError(package, Version(version))
    event = provider.coordinator.request_sdist(
        package, version, sdist.url, sdist.hashes
    )
    _prefetch_workspace_dependencies(provider, event)
    event.wait()
    provider.stats.sdist_pkg_info_fetched += 1
    source_key = sdist_artifact_key(version, sdist.url)
    integrity_error = provider.coordinator.index.get_metadata_error(package, source_key)
    if integrity_error is not None:
        raise integrity_error
    return provider.coordinator.index.get_metadata_with_origin(package, source_key)


def _requirement_gating(provider: Provider, req: Requirement) -> Gating:
    """Say whether ``req`` applies to the base environment, to an extra, or to neither.

    ``"extra"`` reports only that some extra could select it.  Naming them is
    :func:`_marker_matched_extras`, which costs up to one marker evaluation per
    provided extra.
    """
    marker = req.marker
    if marker is None:
        return "base"
    marker_id = id(marker)
    applies_to_base = provider.marker_base_cache.get(marker_id)
    if applies_to_base is None:
        # A patch constraint that requires an extra cannot affect the base.
        # Record it when this release's optional dependencies are requested.
        if provider.target is None or not provider.target.patch_marker_requires_extra(
            marker
        ):
            provider.consulted_markers.add(marker)
        applies_to_base = evaluate_prepared(marker, provider.prepared_environment)
        provider.marker_base_cache[marker_id] = applies_to_base
    if applies_to_base:
        return "base"
    if "extra" not in str(marker):
        return "excluded"
    return "extra"


def classify_requirement(
    provider: Provider,
    req: Requirement,
    provided_extras: set[str],
) -> set[str] | None:
    """Classify a requirement by which extras it belongs to.

    Returns None if the marker doesn't match the environment.
    Returns an empty set if the requirement is a base dep (no extra gating).
    Returns a set of normalized extra names if extra-gated.
    """
    marker = req.marker
    if marker is None:
        return set()
    gating = _requirement_gating(provider, req)
    if gating == "base":
        return set()
    if gating == "excluded" or not provided_extras:
        return None
    matched_extras = _marker_matched_extras(
        provider, marker, id(marker), provided_extras
    )
    return matched_extras or None


def _marker_matched_extras(
    provider: Provider,
    marker: Marker,
    marker_id: int,
    provided_extras: set[str],
) -> set[str]:
    """Return the extras for which the marker evaluates to True.

    Writing ``extra`` straight into a prepared environment skips the
    canonicalization ``prepare_environment`` does, so ``provided_extras`` must
    already be canonical.
    """
    if (
        provider.target is not None
        and (extra := extra_equality_name(marker)) is not None
    ):
        return {extra} if extra in provided_extras else set()

    per_marker = provider.marker_extra_cache.get(marker_id)
    if per_marker is None:
        per_marker = {}
        provider.marker_extra_cache[marker_id] = per_marker
    env = provider.prepared_extra_environment
    matched: set[str] = set()
    for extra_name in provided_extras:
        result = per_marker.get(extra_name)
        if result is None:
            env["extra"] = extra_name
            result = evaluate_prepared(marker, env)
            per_marker[extra_name] = result
        if result:
            matched.add(extra_name)
    return matched


def parse_and_cache_metadata(
    provider: Provider,
    cache_key: tuple[str, Version],
    metadata_text: str,
    *,
    from_sdist: bool = False,
) -> None:
    """Parse metadata text and classify the deps it declares.

    When ``from_sdist`` is set and the PKG-INFO deps are not trusted as
    final (not :pep:`643` static, or a Dynamic dependency field under
    the dist-policy ``trust-unverified-deps`` opt-out), attempts the
    ``pyproject.toml`` fallback before raising
    :class:`UnsupportedSdistError` under :class:`BuildPolicy.NEVER`.

    The parsed :class:`WheelMetadata` is shared via the
    :class:`~nab_provider.index.store.InMemoryIndex`, keyed by the text it was
    parsed from, so a universal-mode resolve runs :func:`parse_metadata`
    once per distinct text, however many tuples read it.

    Per-tuple classification (marker evaluation, extras admission)
    still runs locally in :func:`cache_deps_from_metadata`.  The
    static pyproject fallback is shared across targets. Borrowed wheel
    dependencies and host-built metadata require each target's own policy
    check before they can be reused.
    """
    metadata = _parsed_metadata(provider, cache_key, metadata_text)

    _reject_foreign_metadata(cache_key, metadata)

    if from_sdist:
        metadata = _metadata_from_sdist(provider, cache_key, metadata)

    cache_deps_from_metadata(provider, cache_key, metadata)


def _metadata_from_sdist(
    provider: Provider, cache_key: tuple[str, Version], metadata: WheelMetadata
) -> WheelMetadata:
    """Read the Python requirement and dependencies the sdist leaves to its backend."""
    package, version = cache_key
    check_python = (
        "requires-python" in metadata.dynamic
        and provider.effective_requires_python(package, version) is None
    )
    requires_python = None
    if check_python:
        data = provider.coordinator.index.get_sdist_pyproject(
            package, _sdist_metadata_key(provider, package, version)
        )
        project = project_with_static_requires_python(data, package)
        if project is not None:
            requires_python = parse_project_requires_python(
                project.get("requires-python")
            )
        elif not provider.defer_sdist_python_to_install:
            # Another wheel's Python requirement only describes that wheel.
            return _build_or_refuse_sdist(provider, package, version, "Requires-Python")

    if _sdist_deps_need_dynamic(
        metadata,
        trust_unverified=provider.effective_trust_unverified(
            package, version, provider.serving_index(package)
        ),
    ):
        metadata = resolve_dynamic_sdist(provider, cache_key, metadata)

    if check_python:
        # A cached dependency record may still have the sdist's provisional value.
        return replace_record(metadata, requires_python=requires_python)

    return metadata


def _parsed_metadata(
    provider: Provider, cache_key: tuple[str, Version], text: str
) -> WheelMetadata:
    """Return the shared parse of one artifact's metadata text."""
    package, version = cache_key
    index = provider.coordinator.index
    metadata = index.get_parsed_metadata(package, str(version), text)
    if metadata is None:
        metadata = parse_metadata(text)
        index.store_parsed_metadata(package, str(version), metadata, text)
    return metadata


def _declares_served_release(
    cache_key: tuple[str, Version], metadata: WheelMetadata
) -> bool:
    """Whether ``metadata`` claims the release the artifact was served as."""
    package, version = cache_key
    return canonicalize_name(metadata.name) == package and metadata.version == version


def _reject_foreign_metadata(
    cache_key: tuple[str, Version], metadata: WheelMetadata
) -> None:
    """Reject an index candidate whose METADATA declares a different release.

    Nothing binds a :pep:`658` sidecar or an artifact's own METADATA fields
    to the project and version it was served under.  Checked ahead of the
    sdist reconciliation so a contradicting sdist is never built.
    """
    if _declares_served_release(cache_key, metadata):
        return

    package, version = cache_key
    msg = (
        f"{package} {version} metadata declares"
        f" {metadata.name}=={metadata.version}, not {package}=={version}"
    )
    raise ForeignMetadataError(msg)


def _reject_incompatible_python(
    provider: Provider, cache_key: tuple[str, Version], metadata: WheelMetadata
) -> None:
    """Reject effective metadata whose Requires-Python excludes the target."""
    target = provider.target
    if target is None:
        return

    package, version = cache_key
    spec = metadata.requires_python
    if spec is None or target.admits_requires_python(spec):
        return

    msg = (
        f"{package} {version} requires Python {spec} but the"
        f" {target.label} resolve targets Python {target.python_version}"
    )
    raise IncompatiblePythonError(msg)


def _effective_metadata(
    provider: Provider,
    cache_key: tuple[str, Version],
    metadata: WheelMetadata,
) -> WheelMetadata:
    """Apply the per-package metadata override, or return ``metadata`` as is.

    A fresh record rather than a mutation: the raw parse is shared across
    tuples via ``store_parsed_metadata``, so mutating would leak one tuple's
    override into another.  A replaced dep list strips extra-gated lines, so an
    unset provides-extra declares none rather than keep now-incoherent extras.
    """
    package, version = cache_key
    override_deps, override_rp, override_pe = provider.effective_metadata_override(
        package, version
    )
    if override_deps is None and override_rp is None and override_pe is None:
        return metadata

    requires_python = (
        SpecifierSet(override_rp)
        if override_rp is not None
        else metadata.requires_python
    )
    requires_dist = (
        list(override_deps)
        if override_deps is not None
        else list(metadata.requires_dist)
    )
    provides_extra: list[str]
    if override_pe is not None:
        provides_extra = list(override_pe)
    elif override_deps is not None:
        provides_extra = []
    else:
        provides_extra = list(metadata.provides_extra)

    return WheelMetadata(
        name=metadata.name,
        version=metadata.version,
        requires_python=requires_python,
        requires_dist=requires_dist,
        provides_extra=provides_extra,
        metadata_version=metadata.metadata_version,
        dynamic=metadata.dynamic,
    )


def cache_deps_from_metadata(
    provider: Provider,
    cache_key: tuple[str, Version],
    metadata: WheelMetadata,
) -> None:
    """Classify a parsed metadata's requirements and cache the base deps.

    ``metadata`` may have been parsed from METADATA text, declared by a
    materialised source, or built from a complete ``dependencies`` override.

    Every marker is evaluated against the base environment here. Patch
    boundaries that require an extra are recorded on demand. Splitting the optional
    requirements across the extras that select them is left to
    :class:`ExtraDepsMap`.  Direct-URL requirements are the exception: whether
    one is refused now or deferred depends on which extras name it.
    """
    metadata = _effective_metadata(provider, cache_key, metadata)
    _reject_incompatible_python(provider, cache_key, metadata)

    package = cache_key[0]
    provider.metadata_cache[cache_key] = metadata

    provided_extras: set[str] | None = None
    base_deps: dict[str, VersionRange] = {}
    deferred_url_extras: dict[str, list[tuple[Requirement, str]]] = {}

    for req in metadata.requires_dist:
        url = req.url
        if url is not None:
            # Only direct URLs need the extra names before an extra is selected.
            if provided_extras is None:
                provided_extras = metadata.normalized_extras()

            _handle_url_dep(
                provider, package, req, url, provided_extras, deferred_url_extras
            )
        elif _requirement_gating(provider, req) == "base":
            _add_base_dep(req, base_deps, provider.specifier_ranges)

    provider.deps_cache[cache_key] = base_deps
    provider.defer_extra_deps(cache_key)
    provider.deferred_url_extras[cache_key] = deferred_url_extras


def _handle_url_dep(
    provider: Provider,
    package: str,
    req: Requirement,
    url: str,
    provided_extras: set[str],
    deferred_url_extras: dict[str, list[tuple[Requirement, str]]],
) -> None:
    """Refuse a direct-URL requirement, or record it against its extras.

    An excluded requirement is dropped. For a requirement selected through
    extras, record which extras select it so the URL is refused only when
    one of those extras is requested.
    """
    if req.marker is not None:
        provider.consulted_markers.add(req.marker)
    req_extras = classify_requirement(provider, req, provided_extras)
    if req_extras is None:
        return

    if _url_dep_is_active(provider, package, req_extras):
        refuse_url_dep(provider, package, req.name, url)
    else:
        for extra_name in req_extras:
            deferred_url_extras.setdefault(extra_name, []).append((req, url))


class ExtraDepsMap(Mapping[tuple[str, Version], dict[str, dict[str, VersionRange]]]):
    """Per-release ``{extra: {name: range}}``, split out on first read.

    One read splits one release, so ``items()`` and ``values()`` would split
    every parsed release at once.  A key appears as soon as
    :func:`cache_deps_from_metadata` has classified that release, so
    membership still tells a parsed release from an unparsed one and testing
    it splits nothing.

    A view over the provider's store rather than the store itself;
    :attr:`Provider.extra_deps_map` builds a fresh one per read.
    """

    def __init__(
        self,
        provider: Provider,
        extra_deps: dict[
            tuple[str, Version], dict[str, dict[str, VersionRange]] | None
        ],
    ) -> None:
        self._provider = provider
        self._extra_deps = extra_deps

    @override
    def __getitem__(
        self, cache_key: tuple[str, Version]
    ) -> dict[str, dict[str, VersionRange]]:
        built = self._extra_deps[cache_key]
        if built is None:
            built = self._extra_deps[cache_key] = _build_extra_deps(
                self._provider, cache_key
            )
        return built

    @override
    def __contains__(self, cache_key: object) -> bool:
        return cache_key in self._extra_deps

    @override
    def __iter__(self) -> Iterator[tuple[str, Version]]:
        return iter(self._extra_deps)

    @override
    def __len__(self) -> int:
        return len(self._extra_deps)


def _build_extra_deps(
    provider: Provider, cache_key: tuple[str, Version]
) -> dict[str, dict[str, VersionRange]]:
    """Split a parsed release's extra-gated requirements by the extras selecting them.

    Reuse the cached base marker results and record any patch boundaries
    deferred until an extra is requested. :func:`_handle_url_dep` already
    checked direct URL requirements when it read the metadata.
    """
    metadata = provider.metadata_cache[cache_key]
    provided_extras = metadata.normalized_extras()
    extra_deps_map: dict[str, dict[str, VersionRange]] = {
        e: {} for e in provided_extras
    }

    for req in metadata.requires_dist:
        marker = req.marker
        if req.url is not None or marker is None:
            continue

        provider.consulted_markers.add(marker)
        if _requirement_gating(provider, req) != "extra":
            continue

        matched = _marker_matched_extras(provider, marker, id(marker), provided_extras)
        if matched:
            _add_extra_dep(req, matched, extra_deps_map, provider.specifier_ranges)

    return extra_deps_map


def _url_dep_is_active(provider: Provider, package: str, req_extras: set[str]) -> bool:
    """Whether a direct-URL dep must be refused at base-metadata time.

    A base dep (no extra gating) is always active. An extra-gated dep is active
    only when the user requested one of its extras at the root; otherwise its
    refusal defers to the per-extra path.
    """
    if not req_extras:
        return True
    return any((package, extra) in provider.root_extras for extra in req_extras)


def refuse_url_dep(provider: Provider, package: str, dependency: str, url: str) -> None:
    """Check VCS policy before reporting the unsupported dependency."""
    admit_vcs_url(url, provider.vcs_config)
    msg = (
        f"{package} declares a Git URL for {dependency}. "
        "Nab cannot resolve Git URLs in package dependency metadata."
    )
    raise NotImplementedError(msg)


def target_dep_signature(
    provider: Provider,
    cache_key: tuple[str, Version],
    metadata: WheelMetadata,
) -> TargetDepSignature:
    """Project ``metadata`` to a target-effective dependency signature.

    Returns ``(base_deps, extra_deps_map, url_buckets)``, compared with ``!=``
    to tell two wheels of one version apart by the dependencies they impose on
    this target rather than by raw text.  Each requirement is classified the way
    the resolver classifies deps, so a marker both wheels evaluate the same
    folds away. Ranges use :func:`add_classified_dep`, so ordering,
    whitespace, and specifier syntax normalize equally. This writes no
    marker cache or ``consulted_markers`` entry: see
    :func:`classify_dependency`.

    ``cache_key`` is the release the wheel was served as, not whatever the
    wheel declares for itself.  The per-package override is applied first, so a
    ``provides-extra`` override is compared in the same view the resolver pins
    from.  A complete ``dependencies`` override takes the skip-fetch path in
    :meth:`nab_provider.provider.Provider.get_dependencies` and never reaches
    here. ``Requires-Python`` controls admission, not the
    dependency edges a lock records.

    Unlike :func:`cache_deps_from_metadata`, a direct-URL dep is bucketed rather
    than routed through :func:`refuse_url_dep`: the pick already refused its own
    URL deps, so a sibling's URL dep is a divergence to report.
    """
    metadata = _effective_metadata(provider, cache_key, metadata)
    provided_extras = metadata.normalized_extras()
    base_deps: dict[str, VersionRange] = {}
    extra_deps_map: dict[str, dict[str, VersionRange]] = {
        e: {} for e in provided_extras
    }
    url_buckets: dict[str | None, set[tuple[str, frozenset[str], str]]] = {}
    for req in metadata.requires_dist:
        req_extras = classify_dependency(
            req.marker, provider.prepared_environment, provided_extras
        )
        if req_extras is None:
            continue
        if req.url is not None:
            entry = (canonicalize_name(req.name), frozenset(req.extras), req.url)
            for key in req_extras or (None,):
                url_buckets.setdefault(key, set()).add(entry)
            continue
        add_classified_dep(
            req, req_extras, base_deps, extra_deps_map, provider.specifier_ranges
        )
    return (base_deps, extra_deps_map, url_buckets)


def _variant_wheels(
    provider: Provider, key: tuple[str, Version], wheels: list[WheelFile]
) -> set[str]:
    """Find distinct install choices on a declared target."""
    target = provider.target
    tags = provider.wheel_tags
    if target is None or tags is None or target.platform_spec is None:
        return set()

    package, version = key
    policy = provider.effective_dist_policy(
        package, version, provider.serving_index(package)
    )
    if policy is DistPolicy.SDIST_ONLY:
        return set()

    # Match pick_metadata_wheel's sidecar preference within each variant.
    ordered = sorted(wheels, key=lambda wheel: not wheel.has_metadata)
    return {
        wheel.filename for wheel in tags.variant_wheels(target.platform_spec, ordered)
    }


def _variant_metadata(
    provider: Provider, key: tuple[str, Version], wheel: WheelFile
) -> WheelMetadata:
    """Require the metadata of a wheel an installer can select on another build."""
    package, version = key
    text = _read_wheel_metadata(provider, package, str(version), wheel)
    if text is None:
        msg = (
            f"Cannot verify dependencies of {wheel.filename}. Pin the target ABI"
            " or deployment version, or supply a dependencies override."
        )
        raise SiblingMetadataDivergenceError(msg)

    try:
        metadata = _parsed_metadata(provider, key, text)
    except ValueError as exc:
        msg = f"Invalid metadata for {wheel.filename}: {exc}"
        raise MetadataError(msg) from exc

    _reject_foreign_metadata(key, metadata)
    _reject_incompatible_python(
        provider, key, _effective_metadata(provider, key, metadata)
    )

    return metadata


def check_sibling_metadata_divergence(
    provider: Provider,
    versions: Sequence[tuple[Version, DistFile]],
    package: str,
    version: Version,
) -> bool:
    """Compare wheels that can win on separate builds, plus resident ties.

    The provider has already parsed the chosen wheel. An optional tie check
    uses only resident text. A wheel preferred on another covered build needs
    its own metadata even when that requires a read.
    """
    tags = provider.wheel_tags
    _, _, normalized = provider.split_and_normalize(package)
    indexed = version_dists(provider, normalized, versions)
    pick = indexed.picked.get(version)
    if not isinstance(pick, WheelFile):
        return False

    wheels = _sibling_wheels(provider, indexed, version, tags)
    if len(wheels) <= 1:
        return False

    sig_key = (normalized, version)
    index = provider.coordinator.index
    eligible = [wheel for wheel in wheels if pick.yanked or not wheel.yanked]
    variants = _variant_wheels(provider, sig_key, eligible)
    pick_key = None if tags is None else tags.wheel_rank(pick.filename)
    pick_text = _resident_wheel_text(index, normalized, str(version), pick)
    pick_sig: TargetDepSignature | None = None
    for sibling in eligible:
        if sibling is pick:
            continue

        sibling_sig: TargetDepSignature | None
        if sibling.filename in variants:
            metadata = _variant_metadata(provider, sig_key, sibling)

            # A marker absent from the first wheel may split the Python minor.
            provider.consulted_markers.update(
                req.marker for req in metadata.requires_dist if req.marker is not None
            )
            sibling_sig = target_dep_signature(provider, sig_key, metadata)
        elif pick_text is not None and _wheels_tie(tags, pick_key, sibling.filename):
            sibling_sig = _tie_sibling_signature(provider, index, sig_key, sibling)
            if sibling_sig is None:
                continue
        else:
            continue

        if pick_sig is None:
            # Local wheels have no resident sidecar, but the provider has already
            # parsed the chosen wheel by the time it checks alternative builds.
            selected = (
                _parsed_metadata(provider, sig_key, pick_text)
                if pick_text is not None
                else provider.metadata_cache[sig_key]
            )
            pick_sig = target_dep_signature(provider, sig_key, selected)

        if pick_sig == sibling_sig:
            continue

        labels = _divergent_dep_labels(pick_sig, sibling_sig)
        msg = (
            f"{package} {version} wheels {pick.filename} and {sibling.filename}"
            f" declare different dependencies for this target ({', '.join(labels)})."
            " Pin the target ABI or deployment version, or supply a"
            " dependencies override."
        )
        raise SiblingMetadataDivergenceError(msg)

    return pick_sig is not None


def _sibling_wheels(
    provider: Provider,
    indexed: VersionDists,
    version: Version,
    tags: TagSet | None,
) -> list[WheelFile]:
    """Return the candidate wheels of ``version`` when there are several.

    ``sibling_wheels`` holds only the versions publishing more than one wheel,
    so a version missing from it ties nothing and answers empty.
    """
    wheels = indexed.sibling_wheels.get(version)
    if wheels is None:
        return []
    if tags is None:
        # The pick came off the same narrowing, so it is one of these.
        return _python_axis_narrowed(provider.target, wheels)
    return wheels


def _tie_sibling_signature(
    provider: Provider,
    index: InMemoryIndex,
    sig_key: tuple[str, Version],
    sibling: WheelFile,
) -> TargetDepSignature | None:
    """Project a tie sibling's own metadata, or None to skip the sibling.

    Skipped for the reasons :func:`_tie_sibling_metadata` lists, and when a
    marker's version will not convert: a marker holds its version as a string
    until it is evaluated against an environment, so it fails here instead of
    at the parse.

    A marker nothing decides arrives here as an
    :class:`~nab_provider.targets.environment.UnevaluableMarkerError` and propagates:
    skipping would answer the version from the pick alone, which is the
    disagreement this check exists to catch.
    """
    package, version = sig_key
    metadata = _tie_sibling_metadata(provider, index, package, version, sibling)
    if metadata is None:
        return None
    try:
        return target_dep_signature(provider, sig_key, metadata)
    except UnevaluableMarkerError:
        raise
    except ValueError:
        return None


def _tie_sibling_metadata(
    provider: Provider,
    index: InMemoryIndex,
    package: str,
    version: Version,
    sibling: WheelFile,
) -> WheelMetadata | None:
    """Parse a resident tie sibling's own METADATA, or None to skip it.

    Skipped when the text is not resident, does not parse, declares a
    different release, or its effective Requires-Python excludes the target.
    Tags rank by :pep:`425` and say nothing about the Python floor, so a tie
    sibling can still declare a Requires-Python an installer would reject for
    this target, and a sibling declaring another release is no candidate for
    this one at all; comparing either would false-crash a version an installer
    resolves fine.  A per-package override wins over the parsed floor.
    """
    text = _resident_wheel_text(index, package, str(version), sibling)
    if text is None:
        return None
    try:
        metadata = parse_metadata(text)
    except ValueError:
        return None
    if not _declares_served_release((package, version), metadata):
        return None
    target = provider.target
    override_rp = provider.effective_requires_python(package, version)
    spec = (
        SpecifierSet(override_rp)
        if override_rp is not None
        else metadata.requires_python
    )
    if (
        target is not None
        and spec is not None
        and not target.admits_requires_python(spec)
    ):
        return None
    return metadata


def _resident_wheel_text(
    index: InMemoryIndex, package: str, version: str, wheel: WheelFile
) -> str | None:
    """Return a wheel's own resident METADATA text, or None if not in hand.

    Reads only the slot the wheel's text would occupy: a bare remote wheel's
    own URL (rung 4), else its sidecar URL.  A local wheel keeps no text in the
    index and reads back None.  Sdist-origin text never stands in for a wheel.
    """
    if is_bare_remote_wheel(wheel):
        url = wheel.url
    elif wheel.metadata_url is not None:
        url = wheel.metadata_url
    else:
        return None
    text, from_sdist = index.get_metadata_with_origin(package, version, url)
    return None if from_sdist else text


def _wheels_tie(
    tags: TagSet | None,
    pick_key: tuple[int, tuple[int, str]] | None,
    sibling_filename: str,
) -> bool:
    """Whether the target gives this wheel the same rank as the pick."""
    if tags is None:
        return True
    sibling_key = tags.wheel_rank(sibling_filename)
    return sibling_key is not None and sibling_key == pick_key


def _python_axis_narrowed(
    target: ResolveTarget | None, wheels: list[WheelFile]
) -> list[WheelFile]:
    """Keep the wheels the target's Python axis admits, all of them if none.

    A marker overlay cannot rebuild the platform tags, but the target still
    names a Python: whichever ``python_version`` and ``implementation_name``
    the overlay leaves in force.  A wheel built for another interpreter is a
    choice no installer on that Python makes, so it neither answers for the
    version's dependencies nor ties the wheel that does.  The
    ``Requires-Python`` guard in :func:`_tie_sibling_metadata` cannot do this
    work: a release publishing one wheel per interpreter declares one
    ``Requires-Python`` spanning them all, so it admits every sibling.

    Admitting nothing decides nothing, so every wheel stands: the pick keeps
    its listing-order fallback, and the tie set keeps the pick's siblings
    rather than disarming the divergence check over a pick this target cannot
    install either.  Without a target nothing has said which Python the
    resolve is for, so again every wheel stands.
    """
    if target is None:
        return wheels
    admitted = [
        wheel
        for wheel in wheels
        if python_axis_accepts(
            target.python_version, target.implementation, wheel.filename
        )
    ]
    return admitted or wheels


def _divergent_dep_labels(
    pick_sig: TargetDepSignature, sibling_sig: TargetDepSignature
) -> list[str]:
    """Return sorted labels for the signature entries that differ."""
    pick_flat = _flatten_signature(pick_sig)
    sibling_flat = _flatten_signature(sibling_sig)
    return sorted(
        label
        for label in pick_flat.keys() | sibling_flat.keys()
        if pick_flat.get(label) != sibling_flat.get(label)
    )


def _flatten_signature(signature: TargetDepSignature) -> dict[str, object]:
    """Flatten a target-dep signature to labelled values for a diff.

    Base deps, per-extra dep maps, and URL buckets each become one entry.
    """
    base_deps, extra_deps_map, url_buckets = signature
    flat: dict[str, object] = {}
    for name, rng in base_deps.items():
        flat[f"base:{name}"] = rng
    for extra, deps in extra_deps_map.items():
        flat[f"extra:{extra}"] = deps
    for key, entries in url_buckets.items():
        flat[f"url:{key}"] = entries
    return flat


def _specifier_range(
    specifier: SpecifierSet, ranges: dict[str, VersionRange]
) -> VersionRange:
    """Return the range ``specifier`` accepts, memoized in ``ranges``.

    Keyed by the specifier text: hashing a ``SpecifierSet`` instead would
    canonicalize every version it holds on each lookup.
    """
    if not specifier:
        # A bare dependency enters the solver without arbitrary-string admission.
        return VersionRange.full(admit_arbitrary=False)

    key = str(specifier)
    cached = ranges.get(key)
    if cached is None:
        cached = specifier.to_range()
        ranges[key] = cached
    return cached


def add_classified_dep(
    req: Requirement,
    req_extras: set[str],
    base_deps: dict[str, VersionRange],
    extra_deps_map: dict[str, dict[str, VersionRange]],
    specifier_ranges: dict[str, VersionRange],
) -> None:
    """Add a classified requirement to the appropriate dep set."""
    if req_extras:
        _add_extra_dep(req, req_extras, extra_deps_map, specifier_ranges)
    else:
        _add_base_dep(req, base_deps, specifier_ranges)


def _add_base_dep(
    req: Requirement,
    base_deps: dict[str, VersionRange],
    specifier_ranges: dict[str, VersionRange],
) -> None:
    """Add an ungated requirement to ``base_deps``.

    A name appearing on several ``Requires-Dist`` lines is intersected
    into one range.
    """
    name = canonicalize_name(req.name)
    dep_range = _specifier_range(req.specifier, specifier_ranges)

    existing = base_deps.get(name)
    base_deps[name] = dep_range if existing is None else existing & dep_range
    for dep_extra in sorted(req.extras):
        base_deps[join_extra(name, dep_extra)] = VersionRange.full(
            admit_arbitrary=False
        )


def _add_extra_dep(
    req: Requirement,
    req_extras: set[str],
    extra_deps_map: dict[str, dict[str, VersionRange]],
    specifier_ranges: dict[str, VersionRange],
) -> None:
    """Add a requirement to the dep set of each extra in ``req_extras``.

    A name appearing on several ``Requires-Dist`` lines of one extra is
    intersected into one range.
    """
    name = canonicalize_name(req.name)
    dep_range = _specifier_range(req.specifier, specifier_ranges)

    for extra_name in req_extras:
        edeps = extra_deps_map[extra_name]
        existing = edeps.get(name)
        edeps[name] = dep_range if existing is None else existing & dep_range
        for dep_extra in sorted(req.extras):
            edeps[join_extra(name, dep_extra)] = VersionRange.full(
                admit_arbitrary=False
            )
