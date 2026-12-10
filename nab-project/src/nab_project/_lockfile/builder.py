"""Build a :class:`LockInput` from a finished resolve.

The provider's caches still hold the listings the resolver consumed
when this runs, so artefact hashes and per-file Requires-Python can
be read directly without a second fetch.  This module also owns the
``read_lockfile_anchor`` helper used by ``nab lock`` to keep
``P<n>D`` durations stable across re-locks.
"""

from __future__ import annotations

__lazy_modules__ = (
    "collections",
    "datetime",
    "hashlib",
    "nab_index.urls",
    "nab_project",
    "nab_project._lockfile.groups",
    "nab_project.paths",
    "nab_provider.digest",
    "nab_provider.errors",
    "nab_provider.extra_keys",
    "nab_provider.iso8601",
    "nab_provider.metadata",
    "nab_provider.policy",
    "nab_provider.records",
    "nab_resolver.diagnostics",
    "packaging.specifiers",
    "packaging.utils",
    "pathlib",
    "tomli",
    "urllib.parse",
)

import hashlib
import logging
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypeVar
from urllib.parse import quote

import tomli
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

from nab_index.urls import strip_userinfo
from nab_provider.digest import is_hex_digest
from nab_provider.errors import IndexAccessError
from nab_provider.extra_keys import split_extra
from nab_provider.iso8601 import parse_iso_datetime
from nab_provider.metadata import parse_metadata, validate_specifier_versions
from nab_provider.policy import DistPolicy
from nab_provider.records import SdistFile, WheelFile
from nab_provider.value import replace
from nab_resolver.diagnostics import DiagnosticMessage, Suggestion

from .. import toml_io
from ..paths import path_state
from .groups import BASE_MEMBER

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from packaging.utils import NormalizedName
    from packaging.version import Version

    from nab_provider.policy import ArchiveSource, LocalSource, VcsSource
    from nab_provider.records import IndexConfig
    from nab_provider.target import ResolveTarget

    from ..declarations import DependencyDeclaration
    from ..lockfile import (
        ArchivePin,
        IndexPin,
        LockInput,
        PinShape,
        SdistArtifact,
        TargetLock,
        VcsPin,
        WheelArtifact,
    )

    _ArtifactKey = tuple[
        str, str, tuple[tuple[str, str], ...], int | None, str | None, Path | None
    ]


logger = logging.getLogger(__name__)


__all__ = [
    "ArtifactMemo",
    "MissingHashError",
    "MissingSdistError",
    "MissingVcsCommitError",
    "attach_dependency_requirements",
    "build_target_lock",
    "collect_dependency_requirements",
    "read_lockfile_anchor",
    "require_artifact_hashes",
    "strip_userinfo",
    "validate_artifact_hashes",
]

_Artifact = TypeVar("_Artifact", "WheelArtifact", "SdistArtifact")


class _LockInputIndex(Protocol):
    """Protocol for the InMemoryIndex slice the builder reads."""

    def get_listing_index(self, package: str) -> str | None:
        """Return the configured index name that served ``package``."""
        ...

    def get_metadata_with_origin(
        self, package: str, version: str, metadata_url: str | None = None
    ) -> tuple[str | None, bool]:
        """Return cached metadata text and whether it came from an sdist."""
        ...


class _LockInputCoordinator(Protocol):
    """Protocol for the FetchCoordinator slice the builder reads."""

    @property
    def index(self) -> _LockInputIndex:
        """The index holding serving-index labels and cached metadata."""
        ...


class LockInputProvider(Protocol):
    """Structural protocol for the provider slice the builder reads.

    Mirrors the public surface :class:`~nab_provider.provider.Provider`
    exposes that :func:`build_target_lock` consumes; tests
    may supply a stub without inheriting the full Provider class.
    """

    @property
    def deps_cache(self) -> Mapping[tuple[str, Version], Mapping[str, object]]:
        """Direct dependencies per ``(canonical name, version)``."""
        ...

    @property
    def extra_deps_map(
        self,
    ) -> Mapping[tuple[str, Version], Mapping[str, Mapping[str, object]]]:
        """Per-extra dependencies per ``(canonical name, version)``."""
        ...

    @property
    def coordinator(self) -> _LockInputCoordinator:
        """Coordinator holding the cached index used for lock construction."""
        ...

    def local_source_for(self, canonical_name: str, /) -> LocalSource | None:
        """Return the configured LocalSource for ``canonical_name`` or None."""
        ...

    def vcs_source_for(self, canonical_name: str, /) -> VcsSource | None:
        """Return the configured VcsSource for ``canonical_name`` or None."""
        ...

    def archive_source_for(self, canonical_name: str, /) -> ArchiveSource | None:
        """Return the configured ArchiveSource for ``canonical_name`` or None."""
        ...

    def vcs_pin_for(self, canonical_name: str, /) -> str | None:
        """Return the resolved 40-char SHA captured during materialisation."""
        ...

    def dist_files_for(
        self, canonical_name: str, version: Version, /
    ) -> list[WheelFile | SdistFile]:
        """Return the listing slice that matches ``(canonical_name, version)``."""
        ...

    def effective_dist_policy(
        self, canonical_name: str, version: Version, index_name: str | None = None, /
    ) -> DistPolicy:
        """Return the effective :class:`DistPolicy` for ``canonical_name==version``."""
        ...

    def effective_requires_python(
        self, canonical_name: str, version: Version, /
    ) -> str | None:
        """Return the ``requires-python`` override for ``canonical_name==version``."""
        ...

    def tag_excluded_wheel_count(self, canonical_name: str, version: Version, /) -> int:
        """Return how many wheels the tag filter dropped at ``version``."""
        ...


class DependencyRequirementProvider(Protocol):
    """Provider declarations consumed only when the caller requests them."""

    def dependency_requirements_for(
        self,
        parent_name: str,
        parent_version: Version,
        selected_parent_extras: frozenset[str] = frozenset(),
    ) -> tuple[DependencyDeclaration, ...]:
        """Return active effective declarations for the selected release."""
        ...


class ArtifactMemo:
    """Lock artifacts shared by one resolve when their listing fields agree."""

    __slots__ = ("sdists", "wheels")

    def __init__(self) -> None:
        self.wheels: dict[_ArtifactKey, WheelArtifact] = {}
        self.sdists: dict[_ArtifactKey, SdistArtifact] = {}


class MissingHashError(ValueError):
    """A distribution chosen by the resolver has no usable hash.

    PEP 751 requires at least one hash per artefact.  When an index
    serves a wheel or sdist without a ``hashes`` map (rare on PyPI,
    common on file:// indexes), the lock writer cannot emit a
    spec-compliant entry.  Surface the failure with the offending
    package and filename so the user can either add a hash to their
    local index or exclude the package.
    """


class MissingSdistError(ValueError):
    """A ``sdist-only`` package's pinned version has no sdist.

    Under :attr:`~nab_provider.provider.DistPolicy.SDIST_ONLY` the
    resolver may read a wheel's metadata but the lock must pin only the
    sdist.  When the pinned version publishes wheels but no sdist, the
    wheels are dropped and nothing is left to pin.  Surface the package
    and version so the user can pick a version with an sdist or relax
    the policy, rather than emitting an empty package the spec rejects.
    """


class MissingVcsCommitError(ValueError):
    """A VCS source reached the lock writer without a resolved commit SHA.

    PEP 751 requires ``packages.vcs.commit-id`` to be an immutable
    identifier.  nab records the post-clone SHA on the provider during
    materialisation, before any version can be pinned, so a missing SHA
    here means a VCS source was pinned without being cloned.  Surface it
    loudly rather than emit a branch name or empty string as the commit
    id, which would silently produce a non-reproducible lock.
    """


def read_lockfile_anchor(
    path: Path, *, cache: toml_io.ReadCache | None = None
) -> datetime | None:
    """Return the ``[tool.nab].created-at`` timestamp from ``path`` if any.

    Returns ``None`` if TOML cannot be read or the timestamp is missing or invalid.
    Extracts provenance without validating the lockfile.
    Naive timestamps (no offset) are coerced to UTC.
    """
    if not path_state(path).should_read:
        return None
    try:
        data = toml_io.load_path(path, cache=cache)
    except (OSError, UnicodeDecodeError, tomli.TOMLDecodeError):
        return None
    nab = toml_io.tool_nab_section(data)
    raw = nab.get("created-at") if isinstance(nab, dict) else None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, str):
        try:
            dt = parse_iso_datetime(raw)
        except ValueError:
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return None


def build_target_lock(
    provider: LockInputProvider,
    target: ResolveTarget,
    pins: Mapping[str, Version],
    *,
    indexes: Sequence[IndexConfig] = (),
    resolved_keys: Iterable[str] = (),
    base_roots: Iterable[str] | None = None,
    selector_roots: Mapping[tuple[str, str], Iterable[str]] | None = None,
    artifacts: ArtifactMemo | None = None,
) -> TargetLock:
    """Build one target's :class:`~nab_project.lockfile.TargetLock`.

    ``provider`` is the :class:`Provider` that drove the resolve for
    ``target``; its caches still hold the listings the resolver
    consumed.  ``pins`` is the canonical-name -> :class:`Version`
    mapping returned by the resolver after extras keys have been
    stripped.

    ``resolved_keys`` is the full set of resolver result keys, including
    ``name[extra]`` proxies; it is read to find which extras activated
    so their edges join the forward dependency graph.

    ``base_roots`` and ``selector_roots`` are the resolver keys each
    install context requires directly: the project's own dependencies,
    and those of each selected extra and each selected group, keyed by
    its ``(kind, name)`` member.  :func:`_membership_gates` walks the
    resolve from each to find which contexts reach each package.  An
    empty ``base_roots`` is a project with no dependencies of its own, so
    it does not stand in for ``None``: omitting it while passing selector
    roots raises.

    When indexes are supplied, each index pin must name its serving index.
    A missing or unknown index raises LookupError. Without configured indexes,
    index pins use the default index URL.

    Artifacts follow each release's distribution policy.
    ``artifacts`` is the :class:`ArtifactMemo` the
    run's targets share; a call without one gets a memo of its own.
    """
    from ..lockfile import LocalPin, TargetLock

    if artifacts is None:
        artifacts = ArtifactMemo()

    if base_roots is None and selector_roots:
        msg = (
            "selector_roots need base_roots:"
            " without them every package looks selector-only"
        )
        raise ValueError(msg)

    index_urls = {index.name: index.url for index in indexes}
    lock_pins: dict[str, PinShape] = {}
    normalized_names: dict[str, NormalizedName] = {}
    for raw_name, version in pins.items():
        canonical = _lock_name(raw_name, normalized_names)
        pruned = provider.tag_excluded_wheel_count(canonical, version)
        if pruned:
            logger.debug(
                "%s==%s: %d wheel(s) omitted from lock by target tags",
                canonical,
                version,
                pruned,
            )

        local_source = provider.local_source_for(canonical)
        if local_source is not None:
            lock_pins[canonical] = LocalPin(
                name=canonical,
                version=str(version),
                path=str(Path(local_source.path).resolve()),
                editable=local_source.editable,
                subdirectory=local_source.subdirectory,
            )
            continue

        vcs_source = provider.vcs_source_for(canonical)
        if vcs_source is not None:
            lock_pins[canonical] = _vcs_pin_from_source(
                canonical,
                version,
                vcs_source,
                resolved_sha=provider.vcs_pin_for(canonical),
            )
            continue

        archive_source = provider.archive_source_for(canonical)
        if archive_source is not None:
            lock_pins[canonical] = _archive_pin_from_source(
                canonical, version, archive_source
            )
            continue

        lock_pins[canonical] = _index_pin_from_listing(
            provider, target, canonical, version, index_urls, artifacts
        )

    dependencies, base_dependencies = _forward_dependency_graph(
        provider, pins, resolved_keys, normalized_names=normalized_names
    )

    package_gates: dict[str, tuple[tuple[str, str], ...]] = {}
    if base_roots is not None:
        package_gates = _membership_gates(
            provider,
            pins,
            base_roots=base_roots,
            selector_roots=selector_roots or {},
        )

    return TargetLock(
        target=target,
        pins=lock_pins,
        dependencies=dependencies,
        base_dependencies=base_dependencies,
        package_gates=package_gates,
    )


def collect_dependency_requirements(
    provider: DependencyRequirementProvider,
    pins: Mapping[str, Version],
    resolved_keys: Iterable[str],
    dependencies: Mapping[str, tuple[str, ...]],
) -> dict[str, dict[str, tuple[DependencyDeclaration, ...]]]:
    """Return active declarations for the final dependency edges."""
    selected_extras = _extras_by_package(resolved_keys)
    declarations: dict[str, dict[str, tuple[DependencyDeclaration, ...]]] = {}

    for parent, children in dependencies.items():
        extras = selected_extras.get(parent, frozenset())
        requirements = provider.dependency_requirements_for(
            parent, pins[parent], extras
        )
        declarations[parent] = _declarations_by_child(requirements, children)

    return declarations


def attach_dependency_requirements(
    target: TargetLock,
    provider: DependencyRequirementProvider,
    pins: Mapping[str, Version],
    resolved_keys: Iterable[str],
) -> TargetLock:
    """Retain child declarations and requests for another extra on the same package."""
    # A parent can request another extra on itself. Ask for those declarations
    # in the same metadata read as its installed child edges.
    requested = {
        parent: (*children, parent) for parent, children in target.dependencies.items()
    }
    declarations = collect_dependency_requirements(
        provider, pins, resolved_keys, requested
    )
    self_extra_requirements = {}
    for parent, edges in declarations.items():
        nested = tuple(req for req in edges.pop(parent) if req.dependency_extras)
        if nested:
            self_extra_requirements[parent] = nested

    return replace(
        target,
        dependency_requirements=declarations,
        self_extra_requirements=self_extra_requirements,
    )


def _extras_by_package(resolved_keys: Iterable[str]) -> dict[str, frozenset[str]]:
    """Group extras from resolved keys by canonical package name."""
    extras: defaultdict[str, set[str]] = defaultdict(set)
    for key in resolved_keys:
        name, extra = split_extra(key)
        if extra is not None:
            extras[canonicalize_name(name)].add(extra)
    return {name: frozenset(values) for name, values in extras.items()}


def _declarations_by_child(
    requirements: Iterable[DependencyDeclaration], children: Sequence[str]
) -> dict[str, tuple[DependencyDeclaration, ...]]:
    """Keep and group declarations for the graph's child names."""
    grouped: defaultdict[str, list[DependencyDeclaration]] = defaultdict(list)

    for requirement in requirements:
        grouped[requirement.dependency_name].append(requirement)

    return {child: tuple(grouped[child]) for child in sorted(children)}


def _membership_gates(
    provider: LockInputProvider,
    pins: Mapping[str, Version],
    *,
    base_roots: Iterable[str],
    selector_roots: Mapping[tuple[str, str], Iterable[str]],
) -> dict[str, tuple[tuple[str, str], ...]]:
    """Name every install context that reaches each package.

    A selected extra or group is folded into the resolve that produces
    the lock, so its requirements pin packages a default install must not
    receive.  PEP 751 decides per package from ``packages.marker``, so a
    package has to name every context that reaches it; the writer turns
    each ``(kind, name)`` member into ``'name' in extras`` /
    ``'name' in dependency_groups``.  The project's own dependencies are
    one such context, recorded as
    :data:`~nab_project.lockfile.BASE_MEMBER` until the writer knows what to
    call it, so a package both they and a group reach installs for either.

    Reachability is over this target's resolved graph, so an extras proxy
    (an extra requiring ``pkg[fancy]`` while the project requires plain
    ``pkg``) conditions ``fancy`` additions but not ``pkg``.

    Empty roots on both sides produce no membership conditions. The lock
    has no selection or name for the project's own dependencies.
    """
    pinned = {canonicalize_name(name): version for name, version in pins.items()}

    reach: defaultdict[str, set[tuple[str, str]]] = defaultdict(set)
    for name in _reachable_names(provider, pinned, base_roots):
        reach[name].add(BASE_MEMBER)
    for member, roots in selector_roots.items():
        for name in _reachable_names(provider, pinned, roots):
            reach[name].add(member)
    return {name: tuple(sorted(members)) for name, members in reach.items()}


def _reachable_names(
    provider: LockInputProvider,
    pinned: Mapping[NormalizedName, Version],
    roots: Iterable[str],
) -> set[str]:
    """Return the pinned names reachable from ``roots`` at their pinned versions.

    The walk is over resolver keys, so a ``name[extra]`` root pulls in
    that extra's dependencies on top of the package's own.
    """
    reached: set[str] = set()
    seen: set[str] = set()
    stack = list(roots)
    extra_deps_map = provider.extra_deps_map

    while stack:
        key = stack.pop()
        if key in seen:
            continue
        seen.add(key)

        raw_name, extra = split_extra(key)
        canonical = canonicalize_name(raw_name)
        version = pinned.get(canonical)
        if version is None:
            continue
        reached.add(canonical)

        cache_key = (canonical, version)
        stack.extend(provider.deps_cache.get(cache_key, {}))
        if extra is not None:
            stack.extend(extra_deps_map.get(cache_key, {}).get(extra, {}))

    return reached


def _lock_name(
    name: str, normalized_names: dict[str, NormalizedName]
) -> NormalizedName:
    """Reuse a native string's normalized name within one target lock."""
    # Subclasses can customize dictionary key hashing and equality.
    if type(name) is not str:
        return canonicalize_name(name)

    normalized = normalized_names.get(name)
    if normalized is None:
        normalized = canonicalize_name(name)
        normalized_names[name] = normalized
    return normalized


def _forward_dependency_graph(
    provider: LockInputProvider,
    pins: Mapping[str, Version],
    resolved_keys: Iterable[str],
    *,
    normalized_names: dict[str, NormalizedName],
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    """Build the forward dependency graph among the locked packages.

    Returns ``(full, base)``.  ``full`` maps each pinned package to the
    canonical names of its direct dependencies that are themselves
    pinned; an activated extra (a ``name[extra]`` key in
    ``resolved_keys``) folds that extra's dependencies in.  ``base`` is
    the subset from each package's own metadata (``deps_cache``), before
    any extra is folded in, so it holds only the edges that fire
    regardless of which extra was activated.  Names not in ``pins`` are
    dropped from both so every edge points at a real ``[[packages]]``
    entry.
    """
    activated_extras: defaultdict[str, set[str]] = defaultdict(set)
    for key in resolved_keys:
        base, extra = split_extra(key)
        if extra is not None:
            activated_extras[_lock_name(base, normalized_names)].add(extra)

    pinned = {_lock_name(name, normalized_names) for name in pins}
    graph: dict[str, tuple[str, ...]] = {}
    base_graph: dict[str, tuple[str, ...]] = {}
    extra_deps_map = provider.extra_deps_map
    for raw_name, version in pins.items():
        canonical = _lock_name(raw_name, normalized_names)
        cache_key = (canonical, version)
        base_deps = {
            _lock_name(split_extra(dep)[0], normalized_names)
            for dep in provider.deps_cache.get(cache_key, {})
        }
        all_deps = set(base_deps)

        # Reading the per-extra map makes the provider split that release's
        # extras out, so ask only for a package with an activated extra.
        activated = activated_extras.get(canonical, ())
        if activated:
            extra_map = extra_deps_map.get(cache_key, {})
            for extra in activated:
                all_deps.update(
                    _lock_name(split_extra(dep)[0], normalized_names)
                    for dep in extra_map.get(extra, {})
                )

        base_deps &= pinned
        all_deps &= pinned
        # An umbrella extra (pkg[all] pulling pkg[graphviz]) can name its own
        # package; drop it so pkg is never an edge to itself.
        base_deps.discard(canonical)
        all_deps.discard(canonical)
        if all_deps:
            graph[canonical] = tuple(sorted(all_deps))
        if base_deps:
            base_graph[canonical] = tuple(sorted(base_deps))
    return graph, base_graph


def _index_pin_from_listing(
    provider: LockInputProvider,
    target: ResolveTarget,
    canonical: str,
    version: Version,
    index_urls: Mapping[str, str],
    artifacts: ArtifactMemo,
) -> IndexPin:
    """Build a pin with its serving index and effective Python requirement.

    Source-only policy records the sdist even when wheels supplied metadata.
    A Requires-Python override replaces the index value in admission and output.
    """
    from ..fetch import DEFAULT_INDEX_URL
    from ..lockfile import IndexPin, SdistArtifact, WheelArtifact

    files = list(provider.dist_files_for(canonical, version))
    serving = provider.coordinator.index.get_listing_index(canonical)
    override_rp = provider.effective_requires_python(canonical, version)
    dist_policy = provider.effective_dist_policy(canonical, version, serving)
    if dist_policy is DistPolicy.SDIST_ONLY:
        files = [f for f in files if not isinstance(f, WheelFile)]
        if not any(isinstance(f, SdistFile) for f in files):
            report = DiagnosticMessage(
                (
                    f"{canonical}=={version} has no sdist, but its dist-policy is "
                    "'sdist-only'"
                ),
                suggestions=(
                    Suggestion(
                        "pick a version that publishes an sdist or change "
                        f"dist-policy for {canonical}"
                    ),
                ),
            )
            raise MissingSdistError(report)

    elif dist_policy is DistPolicy.SDIST_IF_NEEDED and target.tags_faithful:
        compatible_wheels = [f for f in files if isinstance(f, WheelFile)]
        try:
            covered = target.covered_by_requires_python(
                _known_wheel_python_requirements(
                    provider.coordinator.index,
                    canonical,
                    version,
                    compatible_wheels,
                    override_rp,
                )
            )
        except (RecursionError, ValueError):
            # Keep the source archive when Python coverage cannot be established.
            covered = False
        if covered:
            files = list(compatible_wheels)

    wheels = tuple(
        _build_artifact(f, WheelArtifact, artifacts.wheels)
        for f in files
        if isinstance(f, WheelFile)
    )
    sdist_file = next((f for f in files if isinstance(f, SdistFile)), None)
    sdist = (
        _build_artifact(sdist_file, SdistArtifact, artifacts.sdists)
        if sdist_file is not None
        else None
    )

    requires_python = (
        override_rp if override_rp is not None else _common_requires_python(files)
    )

    index_url = DEFAULT_INDEX_URL
    if index_urls:
        if serving is None:
            msg = f"cannot lock {canonical}=={version}: no serving index was recorded"
            raise LookupError(msg)
        try:
            index_url = index_urls[serving]
        except KeyError as exc:
            msg = (
                f"cannot lock {canonical}=={version}: serving index {serving!r} "
                f"is missing from the configured indexes {tuple(index_urls)!r}"
            )
            raise LookupError(msg) from exc
    return IndexPin(
        name=canonical,
        version=str(version),
        index=strip_userinfo(index_url),
        sdist=sdist,
        wheels=wheels,
        requires_python=requires_python,
    )


def _known_wheel_python_requirements(
    index: _LockInputIndex,
    canonical: str,
    version: Version,
    wheels: Iterable[WheelFile],
    override: str | None,
) -> Iterable[SpecifierSet]:
    """Yield Python ranges that can prove wheel coverage for source omission."""
    for wheel in wheels:
        requirement = override if override is not None else wheel.requires_python
        if requirement is not None:
            yield SpecifierSet(requirement)
            continue

        # An absent listing hint proves nothing without this wheel's metadata.
        text, from_sdist = index.get_metadata_with_origin(
            canonical, str(version), wheel.metadata_url or wheel.url
        )
        if text is not None and not from_sdist:
            yield parse_metadata(text).requires_python or SpecifierSet()


def _build_artifact(
    source: WheelFile | SdistFile,
    cls: type[_Artifact],
    memo: dict[_ArtifactKey, _Artifact],
) -> _Artifact:
    """Build or reuse an artifact from the fields recorded in the lock."""
    # A content-addressed index can serve different wheel filenames at one URL.
    key = (
        source.filename,
        source.url,
        source.hashes,
        source.size,
        source.upload_time,
        source.local_path,
    )
    artifact = memo.get(key)
    if artifact is None:
        filename, url, hashes, size, upload_time, local_path = key
        lock_hashes = _filter_acceptable_hashes(hashes)
        if not hashes and local_path is not None:
            # Flat wheelhouses supply no hashes. Read only the selected files,
            # then reuse the digest across targets.
            lock_hashes = (("sha256", _hash_local_artifact(local_path)),)

        artifact = memo[key] = cls(
            filename=filename,
            url=strip_userinfo(url),
            hashes=lock_hashes,
            size=size,
            upload_time=_parse_upload_time(upload_time),
            local_path=local_path,
        )
    return artifact


def _hash_local_artifact(path: Path) -> str:
    """Compute a digest without loading the entire distribution into memory."""
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            while block := stream.read(128 * 1024):
                digest.update(block)
    except OSError as exc:
        msg = f"cannot hash local artifact {path}: {exc}"
        raise IndexAccessError(msg) from exc
    return digest.hexdigest()


def _parse_upload_time(raw: str | None) -> datetime | None:
    """Parse an index ``upload-time`` string to a UTC ``datetime``.

    Accepts the RFC 3339 form the Simple/JSON API serves (``Z`` or an
    explicit offset) and normalizes it to UTC (PEP 751 requires UTC for
    the emitted field). Returns ``None`` when the field is absent,
    unparseable, has no timezone, or lands outside the ``datetime``
    range once shifted to UTC; the timestamp is informational, so a bad
    value is dropped rather than fatal.
    """
    if raw is None:
        return None
    try:
        parsed = parse_iso_datetime(raw)
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return None


def _filter_acceptable_hashes(
    hashes: tuple[tuple[str, str], ...],
) -> tuple[tuple[str, str], ...]:
    """Return recorded sha256, sha384, and sha512 hashes in sorted order."""
    from ..lockfile import ACCEPTED_HASH_ALGORITHMS

    return tuple(
        (algo, digest)
        for algo, digest in sorted(hashes)
        if algo in ACCEPTED_HASH_ALGORITHMS
    )


def require_artifact_hashes(lock_input: LockInput) -> None:
    """Raise :class:`MissingHashError` if a pinned index artefact has no hash.

    PEP 751 requires at least one hash per artefact without restricting the algorithm.
    """
    from ..lockfile import IndexPin

    for lock in lock_input.targets.values():
        for pin in lock.pins.values():
            if not isinstance(pin, IndexPin):
                continue
            artefacts = (*pin.wheels, *((pin.sdist,) if pin.sdist is not None else ()))
            for artefact in artefacts:
                if not artefact.hashes:
                    msg = f"{pin.name}: artefact {artefact.filename!r} has no hash"
                    raise MissingHashError(msg)


def validate_artifact_hashes(
    artifact: str, hashes: tuple[tuple[str, str], ...]
) -> None:
    """Raise ``LockValidationError`` for empty or non-hexadecimal digests."""
    from ..lockfile import LockValidationError

    for algorithm, digest in hashes:
        if not is_hex_digest(digest):
            msg = f"{artifact}: {algorithm} digest must be non-empty hexadecimal text"
            raise LockValidationError(msg)


def _common_requires_python(files: Iterable[WheelFile | SdistFile]) -> str | None:
    """Return the package-level Requires-Python value, or ``None``.

    An artefact with no Requires-Python is unconstrained, so a single
    such artefact leaves the whole package unconstrained. Otherwise the
    value survives only when every artefact agrees.

    A value nab cannot use counts as unconstrained too, matching
    ``excluded_by_python``, which admits a dist on any Python when the
    specifier will not parse or its versions will not convert. So the
    lock writer always records a usable specifier or ``None``, and the
    pin is never over-constrained by an artefact whose floor nab could
    not read.
    """
    seen: set[str] = set()
    previous: tuple[str, int, int] | None = None
    for f in files:
        # Preserve property reads on record subclasses.
        if f.requires_python is None:
            return None
        requires_python = f.requires_python

        # An iterator can change parsing limits between records.
        context = (
            (requires_python, sys.get_int_max_str_digits(), sys.getrecursionlimit())
            if type(requires_python) is str and sys.version_info >= (3, 11)
            else None
        )
        if context is None or context != previous:
            try:
                validate_specifier_versions(SpecifierSet(requires_python))
            except ValueError:
                return None
            previous = context
        seen.add(f.requires_python)

    if len(seen) == 1:
        return next(iter(seen))

    return None


def _vcs_pin_from_source(
    canonical: str,
    version: Version,
    source: VcsSource,
    *,
    resolved_sha: str | None,
) -> VcsPin:
    """Build a :class:`VcsPin` from a :class:`VcsSource`.

    ``resolved_sha`` is the post-clone SHA recorded on the provider by
    :meth:`~nab_provider.provider.Provider.materialize_source`.  A VCS
    source cannot be pinned without first being materialised, so a
    ``None`` here is an internal invariant violation: raise
    :class:`MissingVcsCommitError` rather than emit a branch name or
    empty string as ``commit_id``.

    ``requested_revision`` is the URL's ``@<ref>``, kept only when it
    is a named ref that differs from ``commit_id`` (i.e. the user did
    not pin the bare SHA).  ``subdirectory`` carries the
    ``#subdirectory=`` fragment so an installer can locate the project
    inside the repo.

    ``bare_repo_url`` comes from ``parsed.repo_url``, which
    :meth:`VcsRequest.parse` has already separated from the ref and the
    fragment.  ``repo_url`` re-pins that bare URL to ``commit_id`` (the
    VCS prefix, ``@<sha>``, and any ``#subdirectory=`` fragment) so
    the requirements.txt line installs the locked commit, not the ref
    the user supplied.
    """
    from nab_provider.vcs_request import VcsRequest

    from ..lockfile import VcsPin

    if resolved_sha is None:
        msg = (
            f"{canonical}: VCS source pinned without a resolved commit SHA;"
            " materialize_source records the post-clone SHA before any"
            " version can be pinned, so this is an internal invariant"
            " violation"
        )
        raise MissingVcsCommitError(msg)
    parsed = VcsRequest.parse(source.url)
    # Keep the named ref only when it differs from the SHA (tag or branch case).
    requested_revision = (
        parsed.ref if parsed.ref and parsed.ref.lower() != resolved_sha else None
    )

    # Compose a pinned installable URL from the parsed pieces, not from source.url,
    # so credentials are stripped and the sha replaces any floating ref.
    bare_repo_url = strip_userinfo(parsed.repo_url)
    repo_url = f"{parsed.scheme}+{bare_repo_url}@{resolved_sha}"
    if parsed.subdirectory:
        repo_url += f"#subdirectory={quote(parsed.subdirectory, safe='/')}"

    return VcsPin(
        name=canonical,
        version=str(version),
        repo_url=repo_url,
        bare_repo_url=bare_repo_url,
        commit_id=resolved_sha,
        subdirectory=parsed.subdirectory or None,
        requested_revision=requested_revision,
        vcs_type=parsed.scheme,
    )


def _archive_pin_from_source(
    canonical: str,
    version: Version,
    source: ArchiveSource,
) -> ArchivePin:
    """Build an :class:`ArchivePin` from an :class:`ArchiveSource`.

    The URL, hashes, and subdirectory come from the source declaration,
    which config parse validated (a hash is required), so the pin records
    the exact archive the resolve used.  The URL is stripped of any
    credential userinfo, like every other pin, so a committed lockfile
    never carries a token.
    """
    from nab_provider.archive import ArchiveRequest

    from ..lockfile import ArchivePin

    request = ArchiveRequest.parse(source.url)
    return ArchivePin(
        name=canonical,
        version=str(version),
        url=strip_userinfo(request.url),
        hashes=request.hashes,
        subdirectory=request.subdirectory or None,
    )
