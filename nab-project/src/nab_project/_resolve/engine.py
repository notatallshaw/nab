"""The resolve engine: targets and forked requirements in, per-target pins out.

:func:`nab_project.resolve.resolve_with_coordinator` builds the
:class:`_EngineSettings` one run shares and calls in here; nothing here
imports it back, so a host can vendor the engine without it.
``tasks/check_engine_markersets.py`` walks from
:func:`_resolve_with_micro_narrowing` and keeps ``nab_markersets`` off
that path.
"""

from __future__ import annotations

__lazy_modules__ = (
    "collections",
    "functools",
    "itertools",
    "nab_candidates.admission",
    "nab_index.cache",
    "nab_project.lockfile.builder",
    "nab_project.lockfile.errors",
    "nab_project.lockfile.model",
    "nab_provider.errors",
    "nab_provider.policy",
    "nab_provider.provider",
    "nab_provider.ranges",
    "nab_provider.resolver_inputs",
    "nab_provider.target",
    "nab_resolver.diagnostics",
    "nab_resolver.errors",
    "nab_resolver.types",
    "packaging.utils",
    "time",
)

import itertools
import logging
import time
from collections import defaultdict
from functools import partial
from typing import TYPE_CHECKING, Any, Protocol, TypeAlias, TypedDict

from packaging.utils import canonicalize_name

from nab_candidates.admission import UnavailableMetadataError
from nab_candidates.records import Record
from nab_index.cache import ARCHIVE_BUCKET, VCS_BUCKET
from nab_provider.errors import (
    MetadataError,
    MissingExtraError,
    YankAdmissionRequiredError,
)
from nab_provider.policy import BuildPolicy, ResolutionStrategy
from nab_provider.provider import ListingFilterCache, Provider, join_extra, split_extra
from nab_provider.ranges import VersionRange
from nab_provider.resolver_inputs import ProxyConstraints, build_resolver_inputs
from nab_provider.target import MicroBoundaries, micro_boundaries
from nab_provider.value import FACTORY, FactoryDefault, factory_value, replace
from nab_resolver.diagnostics import Suggestion
from nab_resolver.errors import ResolutionError, ResolutionTerminatedError
from nab_resolver.resolver import Resolver, ResolverObserver
from nab_resolver.types import IncompatibilityCause, RootRequirement

from .._compat import override
from ..diagnostics import ResolutionMessage
from ..lockfile.builder import (
    ArtifactMemo,
    attach_dependency_requirements,
    build_target_lock,
)
from ..lockfile.errors import LockValidationError
from ..lockfile.model import IndexPin

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from pathlib import Path

    from packaging.markers import Marker
    from packaging.requirements import Requirement
    from packaging.version import Version

    from nab_provider.declarations import DependencyDeclaration
    from nab_provider.diagnostics import Diagnostic
    from nab_provider.resolver_inputs import MarkerHolds
    from nab_provider.sources.model import ArchiveMaterializations
    from nab_provider.target import ResolveTarget
    from nab_resolver.resolver import ResolverStats
    from nab_resolver.types import Incompatibility, RangeProtocol

    from ..inputs import ResolveInputs
    from ..lockfile.model import TargetLock
    from ..lockfile.preferences import SavedPreferences
    from .port import ProjectFetchPort


_logger = logging.getLogger(__name__)


# One environment, as a hashable key: two targets that differ only by
# their conflict-fork selection share it.
EnvSignature = tuple[tuple[str, str], ...]
_BuildContext: TypeAlias = tuple[
    EnvSignature, tuple[str, ...], tuple[tuple[str, str], ...]
]


class ProgressSink(Protocol):
    """What the engine reports resolve progress to.

    ``on_fetch`` is called from the fetcher thread and ``on_pin`` from the
    resolving thread.
    """

    def on_fetch(self) -> None:
        """Record that one package listing has been fetched."""

    def on_pin(self, decided: int) -> None:
        """Record the current count of decided (pinned) packages."""


class _ResolveObserver(ResolverObserver[str, "Version"]):
    """Log resolver decisions at DEBUG and drive an optional progress sink.

    A decision level is the count of packages currently decided, so a backjump
    lowers it.
    """

    def __init__(self, sink: ProgressSink | None) -> None:
        self._sink = sink

    @override
    def on_decision(self, package: str, version: Version, level: int) -> None:
        _logger.debug("pinned %s %s", package, version)
        if self._sink is not None:
            self._sink.on_pin(level)

    @override
    def on_backjump(self, from_level: int, to_level: int) -> None:
        _logger.debug("backjumped from level %d to %d", from_level, to_level)
        if self._sink is not None:
            self._sink.on_pin(to_level)


class _TrialDecisions(ResolverObserver[str, "Version"]):
    """Buffer decisions until an unchanged saved model is accepted."""

    def __init__(self, observer: ResolverObserver[str, Version]) -> None:
        """Keep the real observer outside the provisional trial."""
        self._observer = observer
        self._decisions: list[tuple[str, Version, int]] = []

    @override
    def on_decision(self, package: str, version: Version, level: int) -> None:
        self._decisions.append((package, version, level))

    def publish(self) -> None:
        """Deliver only the decisions of an accepted unchanged model."""
        for package, version, level in self._decisions:
            self._observer.on_decision(package, version, level)


class InstallContexts(Record):
    """A fork's requirements, split back into the contexts PEP 751 installs.

    ``project`` is the project's own dependencies, empty in a fork a
    declared conflict excluded them from.  ``selectors`` holds one
    requirement list per active extra and group, keyed by its
    ``(kind, name)`` member, the fork's own ``selection`` included.

    ``name_project`` is set when ``[tool.nab].base-group`` names the
    project's own dependencies.  The name has to mean the same thing in
    every lock it appears in, so the roots are walked even with nothing
    selected.
    """

    __slots__ = __match_args__ = ("project", "selectors", "name_project")

    project: tuple[Requirement, ...]
    selectors: Mapping[tuple[str, str], tuple[Requirement, ...]]
    name_project: bool

    def __init__(
        self,
        *,
        project: tuple[Requirement, ...] = (),
        selectors: Mapping[tuple[str, str], tuple[Requirement, ...]]
        | FactoryDefault = FACTORY,
        name_project: bool = False,
    ) -> None:
        self.project = project
        self.selectors = factory_value(selectors, dict)
        self.name_project = name_project


class ResolveFork(Record):
    """A conflict fork's resolver input: a selection and its requirements.

    ``selection`` is the conflicting members active in this fork, empty
    for an unforked resolve; ``requirements`` are the configured contexts
    this fork carries plus the groups and extras the selection activates.
    Each fork runs against every target with its ``selection`` stamped on,
    so the pins land under a distinct label.

    ``contexts`` is that same requirement list split into the install
    contexts the lock has to distinguish, ``None`` for a caller resolving
    a bare requirement list with no project to split.
    """

    __slots__ = __match_args__ = ("selection", "requirements", "contexts")

    selection: tuple[tuple[str, str], ...]
    requirements: tuple[Requirement, ...]
    contexts: InstallContexts | None

    def __init__(
        self,
        selection: tuple[tuple[str, str], ...],
        requirements: tuple[Requirement, ...],
        contexts: InstallContexts | None = None,
    ) -> None:
        self.selection = selection
        self.requirements = requirements
        self.contexts = contexts


class TargetResult(Record):
    """One target's resolve: its pins, or why it has none.

    ``lock`` is present exactly when the resolve succeeded.  ``consulted``
    is every marker the resolve read: root, constraint and dependency.
    """

    __match_args__ = (
        "target",
        "success",
        "pins",
        "error",
        "consulted",
        "lock",
        "decisions",
        "rounds",
        "conflicts",
        "backjumps",
        "metadata_fetched",
        "distributions_seen",
        "wall_time",
    )

    target: ResolveTarget
    success: bool
    pins: dict[str, Version]
    error: ResolutionError | None
    consulted: frozenset[Marker]
    lock: TargetLock | None
    decisions: int
    rounds: int
    conflicts: int
    backjumps: int
    metadata_fetched: int
    distributions_seen: int
    wall_time: float

    def __init__(  # noqa: PLR0913 - One argument per record field.
        self,
        *,
        target: ResolveTarget,
        success: bool,
        pins: dict[str, Version] | FactoryDefault = FACTORY,
        error: ResolutionError | None = None,
        consulted: frozenset[Marker] = frozenset(),
        lock: TargetLock | None = None,
        decisions: int = 0,
        rounds: int = 0,
        conflicts: int = 0,
        backjumps: int = 0,
        metadata_fetched: int = 0,
        distributions_seen: int = 0,
        wall_time: float = 0.0,
    ) -> None:
        self.target = target
        self.success = success
        self.pins = factory_value(pins, dict)
        self.error = error
        self.consulted = consulted
        self.lock = lock
        self.decisions = decisions
        self.rounds = rounds
        self.conflicts = conflicts
        self.backjumps = backjumps
        self.metadata_fetched = metadata_fetched
        self.distributions_seen = distributions_seen
        self.wall_time = wall_time

    def require_lock(self) -> TargetLock:
        """Return the resolved lock or raise the target's resolution error."""
        if self.error is not None:
            raise self.error
        if self.lock is None:
            message = f"No successful lock is available for target {self.target.label}"
            raise RuntimeError(message)
        return self.lock

    def dependency_requirements(
        self,
    ) -> Mapping[str, Mapping[str, tuple[DependencyDeclaration, ...]]]:
        """Return collected declarations, raising for a failed or uncollected target."""
        requirements = self.require_lock().dependency_requirements
        if requirements is None:
            message = (
                "Dependency requirements were not collected; "
                "resolve with include_dependency_requirements=True"
            )
            raise ValueError(message)
        return requirements


class ResolveResult(Record):
    """The finished resolve: one :class:`TargetResult` per target per fork.

    ``base_results`` and ``env_base_names`` are populated only when
    conflict forks ran: they record what a no-member resolve of each
    environment produced.  A failed base pass leaves ``env_base_names``
    incomplete, so it counts against :attr:`success`.
    """

    __match_args__ = ("targets", "target_results", "base_results", "env_base_names")

    targets: tuple[ResolveTarget, ...]
    target_results: list[TargetResult]
    base_results: list[TargetResult]
    env_base_names: dict[EnvSignature, frozenset[str]]

    def __init__(
        self,
        targets: tuple[ResolveTarget, ...],
        target_results: list[TargetResult] | FactoryDefault = FACTORY,
        base_results: list[TargetResult] | FactoryDefault = FACTORY,
        env_base_names: dict[EnvSignature, frozenset[str]] | FactoryDefault = FACTORY,
    ) -> None:
        self.targets = targets
        self.target_results = factory_value(target_results, list)
        self.base_results = factory_value(base_results, list)
        self.env_base_names = factory_value(env_base_names, dict)

    @property
    def success(self) -> bool:
        """Whether every target, and every base pass, resolved."""
        return all(tr.success for tr in self.every_result)

    @property
    def every_result(self) -> tuple[TargetResult, ...]:
        """Every per-target resolve, the base passes included."""
        return (*self.target_results, *self.base_results)

    def raise_for_failure(self) -> None:
        """Re-raise the first target's :class:`ResolutionError`, if any.

        For a caller with no per-target reporting (a build-env resolve),
        a failed target is a failed resolve.
        """
        for tr in self.every_result:
            if tr.error is not None:
                raise tr.error

    def merged_pins(self) -> dict[str, list[tuple[str, str]]]:
        """Collapse the per-target pins into ``{package: [(version, label)]}``.

        The labels are target ids, not PEP 508 markers.
        """
        out: defaultdict[str, list[tuple[str, str]]] = defaultdict(list)
        for tr in self.target_results:
            if not tr.success:
                continue
            for package, version in tr.pins.items():
                out[package].append((str(version), tr.target.label))
        return dict(out)


# Cap on the micro-narrowing fixpoint, so a graph that does not converge
# raises instead of hanging.
_MAX_MICRO_SPLIT_PASSES = 10

# Terms in a look-ahead grouped clause.
_BINARY_CLAUSE_TERMS = 2


def _resolve_with_micro_narrowing(
    targets: Sequence[ResolveTarget],
    fork_list: Sequence[ResolveFork],
    constraints: Sequence[Requirement],
    settings: _EngineSettings,
    preferences: Mapping[str, Version] | None,
    base_requirements: Sequence[Requirement] | None,
) -> ResolveResult:
    """Resolve ``targets``, then split any minor a marker cut and re-resolve.

    A consulted marker can cut a minor's micro line
    (``python_full_version < "3.10.2"``).  Resolving the minor once at its
    synthesized ``.0`` declares the whole minor by how ``.0`` read the
    clause, excluding the real interpreters above it; one target per micro
    slice lets each declare its own environment row and pins.

    Split points come from the markers a resolve consulted, so the loop
    re-splits until a pass finds no new boundary: a boundary above an
    earlier split appears only once that slice has resolved.  A target no
    marker cut is never re-resolved, host targets included, since they name
    a real micro.
    """
    result = _resolve_passes(
        targets, fork_list, constraints, settings, preferences, base_requirements
    )
    _reconcile_resolved_builds(
        result, fork_list, constraints, settings, base_requirements
    )
    boundaries = [MicroBoundaries() for _ in targets]
    combined = result
    remaining = _MAX_MICRO_SPLIT_PASSES
    while (grown := _grow_micro_boundaries(targets, boundaries, combined)) is not None:
        if remaining == 0:
            msg = (
                "environment micro-boundary splitting did not converge in"
                f" {_MAX_MICRO_SPLIT_PASSES} passes"
            )
            raise ResolutionError(msg)

        remaining -= 1
        boundaries = grown
        sliced = [
            cuts.slices(target)
            for target, cuts in zip(targets, boundaries, strict=True)
        ]
        combined = _resolve_slices(
            sliced,
            fork_list,
            constraints,
            settings,
            preferences,
            base_requirements,
            result,
        )
        _reconcile_resolved_builds(
            combined, fork_list, constraints, settings, base_requirements
        )
    return combined


def _resolve_slices(
    sliced: Sequence[Sequence[ResolveTarget]],
    fork_list: Sequence[ResolveFork],
    constraints: Sequence[Requirement],
    settings: _EngineSettings,
    preferences: Mapping[str, Version] | None,
    base_requirements: Sequence[Requirement] | None,
    first_pass: ResolveResult,
) -> ResolveResult:
    """Resolve every split target's slices, one pass per fork.

    A fork's pass walks the whole matrix in order, folding in an unsplit
    target's first-pass pins rather than resolving it again. Keep each such
    result even if its marker values also occur on a target that splits.
    """
    accumulated = dict(preferences or {})
    kept: list[TargetResult] = []
    results: list[TargetResult] = []
    for index, fork in enumerate(fork_list):
        # first_pass holds one contiguous run of results per fork, in order.
        fork_first = first_pass.target_results[
            index * len(sliced) : (index + 1) * len(sliced)
        ]

        for target_slices, first_result in zip(sliced, fork_first, strict=True):
            if len(target_slices) == 1:
                kept.append(first_result)
                accumulated = _threaded_preferences(
                    accumulated, [first_result], align=settings.align
                )
                continue

            fork_slices = [
                t.with_selection(fork.selection) if fork.selection else t
                for t in target_slices
            ]
            pass_results = _run_pass(
                fork_slices,
                fork.requirements,
                constraints,
                settings,
                accumulated,
                fork.contexts,
                parent_result=first_result,
            )

            results.extend(pass_results)
            accumulated = _threaded_preferences(
                accumulated, pass_results, align=settings.align
            )

    unsplit = [group[0] for group in sliced if len(group) == 1]
    all_slices = [t for group in sliced if len(group) > 1 for t in group]
    base_results = _base_pass(
        all_slices, base_requirements, constraints, settings, preferences or {}
    )
    if base_requirements is not None:
        # Keep base results by input position too: two builds can share markers.
        kept_base = [
            tr
            for group, tr in zip(sliced, first_pass.base_results, strict=True)
            if len(group) == 1
        ]
        base_results = kept_base + base_results

    return ResolveResult(
        targets=(*unsplit, *all_slices),
        target_results=kept + results,
        base_results=base_results,
        env_base_names=_base_names(base_results),
    )


def _grow_micro_boundaries(
    targets: Sequence[ResolveTarget],
    boundaries: Sequence[MicroBoundaries],
    result: ResolveResult,
) -> list[MicroBoundaries] | None:
    """Add the boundaries found in the latest resolve.

    Return None when the target slices are unchanged. A target's boundaries are
    gathered from every slice it currently has.
    """
    consulted_by_sig: dict[EnvSignature, set[Marker]] = defaultdict(set)
    for tr in result.every_result:
        # A stopped search gives no reason to retry at a different patch.
        if isinstance(tr.error, ResolutionTerminatedError):
            continue
        consulted_by_sig[env_signature(tr.target)] |= set(tr.consulted)

    grown: list[MicroBoundaries] = []
    changed = False
    for target, previous in zip(targets, boundaries, strict=True):
        found = previous
        previous_slices = previous.slices(target)
        for sliced in previous_slices:
            consulted = consulted_by_sig.get(env_signature(sliced), set())
            found = found.merge(micro_boundaries(target, consulted))
        if found != previous and found.slices(target) != previous_slices:
            changed = True
        grown.append(found)
    return grown if changed else None


def _resolve_passes(
    targets: Sequence[ResolveTarget],
    fork_list: Sequence[ResolveFork],
    constraints: Sequence[Requirement],
    settings: _EngineSettings,
    preferences: Mapping[str, Version] | None,
    base_requirements: Sequence[Requirement] | None,
) -> ResolveResult:
    """Resolve every fork against every target, plus the base pass.

    Pins thread forward across the whole run, fork boundaries included.
    """
    accumulated = dict(preferences or {})
    results: list[TargetResult] = []
    for fork in fork_list:
        fork_targets = [
            t.with_selection(fork.selection) if fork.selection else t for t in targets
        ]
        pass_results = _run_pass(
            fork_targets,
            fork.requirements,
            constraints,
            settings,
            accumulated,
            fork.contexts,
        )
        results.extend(pass_results)
        accumulated = _threaded_preferences(
            accumulated, pass_results, align=settings.align
        )

    base_results = _base_pass(
        targets, base_requirements, constraints, settings, preferences or {}
    )
    return ResolveResult(
        targets=tuple(targets),
        target_results=results,
        base_results=base_results,
        env_base_names=_base_names(base_results),
    )


def _base_pass(
    targets: Sequence[ResolveTarget],
    base_requirements: Sequence[Requirement] | None,
    constraints: Sequence[Requirement],
    settings: _EngineSettings,
    preferences: Mapping[str, Version],
) -> list[TargetResult]:
    """Resolve the no-member requirements per target, if there are any.

    The pass names the deps that install regardless of which member is chosen.
    """
    if base_requirements is None:
        return []

    results = _run_pass(
        list(targets), base_requirements, constraints, settings, preferences
    )

    for tr in results:
        if not tr.success:
            _logger.warning(
                "Base attribution skipped for tuple %s: %s",
                tr.target.label,
                tr.error,
            )

    return results


def _base_names(results: Sequence[TargetResult]) -> dict[EnvSignature, frozenset[str]]:
    """Collect the packages required without any conflict member."""
    return {
        env_signature(tr.target): frozenset(canonicalize_name(name) for name in tr.pins)
        for tr in results
        if tr.success
    }


def env_signature(target: ResolveTarget) -> EnvSignature:
    """Return ``target``'s environment as a hashable key."""
    return tuple(sorted(target.marker_env.items()))


class _EngineSettings(Record):
    """What every per-target resolve in one run shares."""

    __slots__ = __match_args__ = (
        "coordinator",
        "inputs",
        "source_root",
        "align",
        "reconcile_build_variants",
        "resolution",
        "marker_holds",
        "progress",
        "listing_filter_cache",
        "archive_materializations",
        "release_refused_wheels",
        "include_dependency_requirements",
        "lookahead_versions",
        "warned_dropped_markers",
        "artifacts",
        "preferred_names",
        "lock_preferences",
    )

    coordinator: ProjectFetchPort
    inputs: ResolveInputs

    # Where a declared VCS clone or archive extraction lands, ``None`` when
    # the project declares neither.
    source_root: Path | None

    align: bool
    reconcile_build_variants: bool
    resolution: ResolutionStrategy

    progress: ProgressSink | None

    # Safe to share: the coordinator and the policy config the pre-tag half
    # of the listing filter reads are fixed for the run.
    listing_filter_cache: ListingFilterCache

    archive_materializations: ArchiveMaterializations

    # Whether the wheel-tag filter may release what it refuses; see
    # ``resolve_with_coordinator``.
    release_refused_wheels: bool
    include_dependency_requirements: bool
    lookahead_versions: int | None

    # The (kind, text) pairs already reported, so an entry read once per
    # target per fork and again in the base pass warns once.
    warned_dropped_markers: set[tuple[str, str]]

    # Lock artifacts shared by the targets of one resolve.
    artifacts: ArtifactMemo
    preferred_names: set[str]
    lock_preferences: SavedPreferences | None

    def __init__(  # noqa: PLR0913 - One argument per record field.
        self,
        *,
        coordinator: ProjectFetchPort,
        inputs: ResolveInputs,
        source_root: Path | None,
        align: bool,
        reconcile_build_variants: bool = False,
        resolution: ResolutionStrategy,
        marker_holds: MarkerHolds,
        progress: ProgressSink | None = None,
        listing_filter_cache: ListingFilterCache | FactoryDefault = FACTORY,
        archive_materializations: ArchiveMaterializations | FactoryDefault = FACTORY,
        release_refused_wheels: bool = False,
        include_dependency_requirements: bool = False,
        lookahead_versions: int | None = None,
        warned_dropped_markers: set[tuple[str, str]] | FactoryDefault = FACTORY,
        artifacts: ArtifactMemo | FactoryDefault = FACTORY,
        preferred_names: set[str] | FactoryDefault = FACTORY,
        lock_preferences: SavedPreferences | None = None,
    ) -> None:
        self.coordinator = coordinator
        self.inputs = inputs
        self.source_root = source_root
        self.align = align
        self.reconcile_build_variants = reconcile_build_variants
        self.resolution = resolution
        self.marker_holds: MarkerHolds = marker_holds
        self.progress = progress
        self.listing_filter_cache = factory_value(
            listing_filter_cache, ListingFilterCache
        )
        self.archive_materializations = factory_value(archive_materializations, dict)
        self.release_refused_wheels = release_refused_wheels
        self.include_dependency_requirements = include_dependency_requirements
        self.lookahead_versions = lookahead_versions
        self.warned_dropped_markers = factory_value(warned_dropped_markers, set)
        self.artifacts = factory_value(artifacts, ArtifactMemo)
        self.preferred_names = factory_value(preferred_names, set)
        self.lock_preferences = lock_preferences


def _threaded_preferences(
    accumulated: dict[str, Version],
    results: Sequence[TargetResult],
    *,
    align: bool,
) -> dict[str, Version]:
    """Fold a pass's pins into the preferences the next pass starts from."""
    if not align:
        return accumulated
    for tr in results:
        if tr.success:
            accumulated.update(tr.pins)
    return accumulated


def _run_pass(
    targets: Sequence[ResolveTarget],
    requirements: Sequence[Requirement],
    constraints: Sequence[Requirement],
    settings: _EngineSettings,
    preferences: Mapping[str, Version],
    contexts: InstallContexts | None = None,
    *,
    parent_result: TargetResult | None = None,
) -> list[TargetResult]:
    """Resolve every target in ``targets`` once, in order.

    ``contexts`` splits ``requirements``; see :class:`InstallContexts`.
    """
    results: list[TargetResult] = []
    accumulated = dict(preferences)
    for target in targets:
        choices = accumulated
        if (
            parent_result is not None
            and parent_result.success
            and settings.align
            and settings.resolution is ResolutionStrategy.HIGHEST
            and target.marker_env == parent_result.target.marker_env
        ):
            # This slice has the same representative patch as the parent minor.
            # Use its pins where the current pass has no preference yet.
            choices = parent_result.pins | accumulated

        tr = _resolve_one_target(
            target, requirements, constraints, settings, choices, contexts
        )
        results.append(tr)
        accumulated = _threaded_preferences(accumulated, [tr], align=settings.align)
    return results


def _reconcile_resolved_builds(
    result: ResolveResult,
    forks: Sequence[ResolveFork],
    constraints: Sequence[Requirement],
    settings: _EngineSettings,
    base_requirements: Sequence[Requirement] | None,
) -> None:
    """Repair each install context after resolution and after patch refinement."""
    if not settings.reconcile_build_variants or not result.success:
        return

    for fork in forks:
        indexes = [
            index
            for index, item in enumerate(result.target_results)
            if item.target.selection == fork.selection
        ]
        group = [result.target_results[index] for index in indexes]
        _reconcile_build_results(
            group, fork.requirements, constraints, settings, fork.contexts
        )
        for index, item in zip(indexes, group, strict=True):
            result.target_results[index] = item
        if not all(item.success for item in group):
            return

    if base_requirements is not None:
        _reconcile_build_results(
            result.base_results, base_requirements, constraints, settings, None
        )
        result.env_base_names = _base_names(result.base_results)


def _same_build_selection(left: TargetResult, right: TargetResult) -> bool:
    """Compare selected versions and reachability, leaving artifacts to the writer."""
    if left.pins != right.pins:
        return False

    left_gates = left.require_lock().package_gates
    right_gates = right.require_lock().package_gates
    return all(
        frozenset(left_gates.get(name, ())) == frozenset(right_gates.get(name, ()))
        for name in left.pins
    )


def _shared_preferences(results: Sequence[TargetResult]) -> list[dict[str, Version]]:
    """Try resolved models, then a combination of their oldest selected versions."""
    choices: list[dict[str, Version]] = []
    for result in reversed(results):
        if result.pins not in choices:
            choices.append(result.pins)

    combined: dict[str, Version] = {}
    for result in results:
        for name, version in result.pins.items():
            combined[name] = min(combined.get(name, version), version)

    if combined not in choices:
        choices.append(combined)
    return choices


def _with_trial_cost(result: TargetResult, trial: TargetResult) -> TargetResult:
    """Keep the chosen model while accounting for every attempted resolve."""
    return replace(
        result,
        consulted=result.consulted | trial.consulted,
        decisions=result.decisions + trial.decisions,
        rounds=result.rounds + trial.rounds,
        conflicts=result.conflicts + trial.conflicts,
        backjumps=result.backjumps + trial.backjumps,
        metadata_fetched=result.metadata_fetched + trial.metadata_fetched,
        distributions_seen=result.distributions_seen + trial.distributions_seen,
        wall_time=result.wall_time + trial.wall_time,
    )


def _reconcile_build_results(
    results: list[TargetResult],
    requirements: Sequence[Requirement],
    constraints: Sequence[Requirement],
    settings: _EngineSettings,
    contexts: InstallContexts | None,
) -> None:
    """Retry differing selections only where standard markers cannot separate builds."""
    buckets: dict[_BuildContext, list[int]] = defaultdict(list)
    for index, result in enumerate(results):
        if result.success and result.target.platform_spec is not None:
            key = (
                env_signature(result.target),
                result.target.micro_clauses,
                result.target.selection,
            )
            buckets[key].append(index)

    for indexes in buckets.values():
        if len(indexes) == 1:
            continue
        group = [results[index] for index in indexes]
        if all(_same_build_selection(group[0], item) for item in group[1:]):
            continue

        repaired = _retry_build_group(
            group, requirements, constraints, settings, contexts
        )
        for index, item in zip(indexes, repaired, strict=True):
            results[index] = item
        if not all(item.success for item in repaired):
            return

        _report_build_reconciliation(group, repaired)


def _report_build_reconciliation(
    original: Sequence[TargetResult], repaired: Sequence[TargetResult]
) -> None:
    """Explain the shared-build search outcome without claiming a lock was written."""
    labels = ", ".join(item.target.label for item in original)
    if not all(_same_build_selection(repaired[0], item) for item in repaired[1:]):
        _logger.warning(
            "Could not find shared dependency selections for %s within the limited"
            " retries. A compatible selection may still exist. Try constraints"
            " selecting versions supported by every build, or lock each build"
            " separately.",
            labels,
        )
        return

    changes = []
    for before, after in zip(original, repaired, strict=True):
        if _same_build_selection(before, after):
            continue

        versions = [
            f"{name}: {before.pins.get(name, 'absent')}"
            f" -> {after.pins.get(name, 'absent')}"
            for name in sorted(before.pins.keys() | after.pins.keys())
            if before.pins.get(name) != after.pins.get(name)
        ]
        detail = ", ".join(versions) or "dependency-group reachability changed"
        changes.append(f"{before.target.label} ({detail})")

    _logger.warning(
        "Changed dependency selections to share a lock across %s because PEP 508"
        " markers cannot distinguish these builds: %s. Add constraints if you"
        " need different versions, or lock each build separately.",
        labels,
        "; ".join(changes),
    )


def _retry_build_group(
    group: list[TargetResult],
    requirements: Sequence[Requirement],
    constraints: Sequence[Requirement],
    settings: _EngineSettings,
    contexts: InstallContexts | None,
) -> list[TargetResult]:
    """Try observed version choices while retaining only compatible selections."""
    # Prior locks propose versions; they must not override this repair's choices.
    trial_settings = replace(settings, lock_preferences=None)
    accumulated = list(group)

    # Try each observed model once, plus their oldest-version combination.
    for preferences in _shared_preferences(group):
        trials: list[TargetResult] = []
        for index, item in enumerate(group):
            trial = _resolve_one_target(
                item.target,
                requirements,
                constraints,
                trial_settings,
                preferences,
                contexts,
            )
            accumulated[index] = _with_trial_cost(accumulated[index], trial)
            if isinstance(trial.error, ResolutionTerminatedError):
                accumulated[index] = replace(
                    accumulated[index], success=False, error=trial.error, lock=None
                )
                return accumulated

            trials.append(trial)

        if all(item.success for item in trials) and all(
            _same_build_selection(trials[0], item) for item in trials[1:]
        ):
            return [
                replace(previous, pins=trial.pins, lock=trial.lock)
                for previous, trial in zip(accumulated, trials, strict=True)
            ]

    return accumulated


def _make_target_provider(
    settings: _EngineSettings,
    target: ResolveTarget,
    resolver_requirements: dict[str, VersionRange],
    resolver_constraints: Mapping[str, VersionRange],
    root_extras: set[tuple[str, str]],
    preferences: Mapping[str, Version],
) -> Provider:
    """Construct the metadata provider from one target's active inputs and policies."""
    inputs = settings.inputs
    source_root = settings.source_root
    return Provider(
        settings.coordinator,
        target=target,
        root_requirements=resolver_requirements,
        constraints=resolver_constraints,
        root_extras=root_extras,
        uploaded_prior_to=inputs.uploaded_prior_to,
        dist_policy=inputs.dist_policy,
        metadata_policy=inputs.metadata_policy,
        allow_zip_sdists=inputs.allow_zip_sdists,
        build_policy=inputs.build_policy,
        defer_sdist_python_to_install=inputs.defer_sdist_python_to_install,
        package_overrides=inputs.package_overrides,
        index_overrides=inputs.index_overrides,
        trust_unverified_sdist_deps=inputs.trust_unverified_sdist_deps,
        assume_universal_deps=inputs.assume_universal_deps,
        assume_consistent_metadata=inputs.assume_consistent_metadata,
        cache_built_metadata=inputs.cache_built_metadata,
        vcs_config=inputs.vcs,
        local_sources=list(inputs.local_sources) or None,
        vcs_sources=list(inputs.vcs_sources) or None,
        vcs_cache_dir=source_root / VCS_BUCKET if source_root is not None else None,
        archive_sources=list(inputs.archive_sources) or None,
        archive_cache_dir=(
            source_root / ARCHIVE_BUCKET if source_root is not None else None
        ),
        decision_order=inputs.decision_order,
        resolution_strategy=settings.resolution,
        direct_packages=frozenset(
            name for name in resolver_requirements if split_extra(name)[1] is None
        ),
        preferences=dict(preferences),
        listing_filter_cache=settings.listing_filter_cache,
        archive_materializations=settings.archive_materializations,
        release_refused_wheels=settings.release_refused_wheels,
        defer_yanked=True,
        lookahead_versions=settings.lookahead_versions,
        root_metadata_versions=settings.coordinator.prefetch_settings.root_metadata_versions,
    )


def _new_target_resolver(
    provider: Provider, progress: ProgressSink | None
) -> Resolver[str, Version]:
    """Bind Nab's range backend and progress observer."""
    return Resolver(
        provider,
        observer=_ResolveObserver(progress),
        range_type=VersionRange,
        root_version="0",
        format_range=provider.format_range,
    )


def _preferred_hint(
    settings: _EngineSettings,
    preferences: Mapping[str, Version],
    requirements: Sequence[Requirement],
    constraints: Sequence[Requirement],
) -> dict[str, Version] | None:
    """Propose known package identifiers under the current alignment choices."""
    inputs = settings.inputs
    if (
        not settings.align
        or settings.resolution is not ResolutionStrategy.HIGHEST
        or inputs.local_sources
        or inputs.vcs_sources
        or inputs.archive_sources
        or any(req.url is not None for req in (*requirements, *constraints))
    ):
        return None

    result = {}
    for package in settings.preferred_names:
        base, _ = split_extra(package)
        version = preferences.get(base)
        if version is not None:
            result[package] = version
    return result or None


class _TargetAttempt:
    """Keep a trial's provider and solver together, replacing both on refusal."""

    __slots__ = ("_factory", "_progress", "pins", "prior_stats", "provider", "resolver")

    def __init__(
        self, factory: Callable[[], Provider], progress: ProgressSink | None
    ) -> None:
        """Start with a fresh provider and its bound solver."""
        self._factory = factory
        self._progress = progress
        self.provider = factory()
        self.resolver = _new_target_resolver(self.provider, progress)
        self.pins: dict[str, Version] | None = None
        self.prior_stats: _TargetStats | None = None

    def try_preferred(
        self,
        roots: Sequence[RootRequirement[str, Version]],
        constraints: Mapping[str, VersionRange],
        hint: Mapping[str, Version] | None,
        *,
        unchanged_only: bool = False,
        allow_new: bool = False,
    ) -> None:
        """Keep a validated model; discard trial state when it fails."""
        # Reject impossible unchanged trials before narrowing provider candidates.
        if hint is None or (
            unchanged_only
            and any(
                root.package not in hint or hint[root.package] not in root.constraint
                for root in roots
            )
        ):
            return

        # Package or index policy can depend on releases outside the prior model.
        if not allow_new:
            self.provider.prepare_preferred_releases(
                hint, unchanged_only=unchanged_only
            )

        # Publish decisions only after confirming the previously chosen versions.
        observer = self.resolver.observer
        decisions = _TrialDecisions(observer) if unchanged_only else None
        if decisions is not None:
            self.resolver.observer = decisions

        try:
            with self.provider.checking_preferred_metadata(aligned=allow_new):
                self.pins = self.resolver.try_resolve_preferred(
                    roots, hint, constraints, allow_new=allow_new
                )
        except ResolutionTerminatedError:
            raise
        except (
            ResolutionError,
            MetadataError,
            UnavailableMetadataError,
            MissingExtraError,
            YankAdmissionRequiredError,
        ):
            self.pins = None
        finally:
            self.resolver.observer = observer

        if decisions is not None and self.pins is not None:
            if any(
                version != hint.get(package, version)
                for package, version in self.pins.items()
            ):
                self.pins = None
            else:
                decisions.publish()

        # A refused trial has consumed both its provider and solver.
        if self.pins is None:
            self.prior_stats = _target_stats(self.resolver, self.provider)
            self.provider = self._factory()
            self.resolver = _new_target_resolver(self.provider, self._progress)


def _target_preferences(
    settings: _EngineSettings,
    target: ResolveTarget,
    contexts: InstallContexts | None,
    preferences: Mapping[str, Version],
) -> tuple[Mapping[str, Version], Mapping[str, Version] | None]:
    """Return version preferences and saved pins for this target's model trial."""
    if settings.lock_preferences is None:
        return preferences, None

    members = list(contexts.selectors if contexts is not None else target.selection)
    if settings.inputs.base_group is not None:
        members.append(("group", settings.inputs.base_group))

    # Project planning has already combined defaults and requested members.
    prior = settings.lock_preferences.versions_for(
        target, selection=members, default_groups=()
    )
    if not prior:
        return preferences, None

    merged = {**preferences, **prior}

    # Extend only when the aligned model preserves this target's prior pins.
    model_hint = (
        prior
        if any(
            preferences.get(package, version) != version
            for package, version in prior.items()
        )
        else merged
    )

    return merged, model_hint


def _resolve_one_target(
    target: ResolveTarget,
    requirements: Sequence[Requirement],
    constraints: Sequence[Requirement],
    settings: _EngineSettings,
    preferences: Mapping[str, Version],
    contexts: InstallContexts | None = None,
) -> TargetResult:
    """Run one single-environment resolve for ``target``."""
    inputs = settings.inputs
    environment = target.marker_env

    try:
        root_requirements, resolver_requirements, root_extras = build_resolver_inputs(
            requirements,
            inputs.vcs,
            environment=environment,
            marker_holds=settings.marker_holds,
            warned=settings.warned_dropped_markers,
        )
        constraint_inputs = build_resolver_inputs(
            constraints,
            inputs.vcs,
            environment=environment,
            marker_holds=settings.marker_holds,
            kind="constraint",
            warned=settings.warned_dropped_markers,
        )
        resolver_constraints = ProxyConstraints(constraint_inputs.ranges)
    except ResolutionError as exc:
        return TargetResult(
            target=target,
            success=False,
            error=exc,
            consulted=_consulted_markers(requirements, constraints),
        )

    preferences, model_hint = _target_preferences(
        settings, target, contexts, preferences
    )

    provider_factory = partial(
        _make_target_provider,
        settings,
        target,
        resolver_requirements,
        resolver_constraints,
        root_extras,
        preferences,
    )

    # A refused trial must not leave provider state in the fallback solver.
    attempt = _TargetAttempt(provider_factory, settings.progress)
    provider, resolver = attempt.provider, attempt.resolver

    _logger.debug("resolving %s", target.label)
    artifacts = settings.artifacts
    start = time.monotonic()
    prior_stats: _TargetStats | None = None

    try:
        full_listing = (
            inputs.build_policy is not BuildPolicy.NEVER
            or bool(inputs.package_overrides)
            or bool(inputs.index_overrides)
        )
        # Only preferences from this resolution can be extended on a full listing.
        if not full_listing or settings.lock_preferences is None:
            hint = _preferred_hint(
                settings,
                model_hint if model_hint is not None else preferences,
                requirements,
                constraints,
            )
            attempt.try_preferred(
                root_requirements,
                resolver_constraints,
                hint,
                unchanged_only=model_hint is not None or full_listing,
                allow_new=full_listing,
            )

        provider, resolver = attempt.provider, attempt.resolver
        prior_stats = attempt.prior_stats
        resolved_versions = attempt.pins

        try:
            if resolved_versions is None:
                with provider.postpone_withdrawn_blockers(
                    itertools.chain(requirements, constraints)
                ):
                    resolved_versions = resolver.resolve(
                        root_requirements, constraints=resolver_constraints
                    )
        except (YankAdmissionRequiredError, ResolutionError, MissingExtraError) as exc:
            if isinstance(exc, ResolutionError) and (
                isinstance(exc, ResolutionTerminatedError)
                or exc.incompatibility is None
                or not provider.has_withdrawn_alternative()
            ):
                raise
            if (
                isinstance(exc, MissingExtraError)
                and not provider.has_withdrawn_alternative()
            ):
                raise
            resolved_versions, provider = _resolve_yanked_target(
                provider,
                provider_factory,
                root_requirements,
                constraint_inputs.roots,
                (*requirements, *constraints),
                preferences,
                resolver.stats,
                withdrawal=exc if isinstance(exc, YankAdmissionRequiredError) else None,
            )
            artifacts = ArtifactMemo()

        # Extra proxies influence resolution but do not become lockfile pins.
        pins = {
            package: version
            for package, version in resolved_versions.items()
            if split_extra(package)[1] is None
        }
        _raise_for_source_python(provider, target, pins)
    except ResolutionError as exc:
        suggestions = _workspace_version_suggestions(exc, provider, inputs, target)
        _augment_resolution_error(exc, provider, suggestions)
        return TargetResult(
            target=target,
            success=False,
            error=exc,
            consulted=_consulted_markers(
                requirements, constraints, provider.consulted_markers
            ),
            wall_time=time.monotonic() - start,
            **_target_stats(resolver, provider, prior_stats),
        )

    elapsed = time.monotonic() - start

    base_roots, selector_roots = _install_context_roots(
        contexts, environment, settings.marker_holds
    )
    target_lock = build_target_lock(
        provider,
        target,
        pins,
        indexes=settings.coordinator.indexes,
        resolved_keys=resolved_versions,
        base_roots=base_roots,
        selector_roots=selector_roots,
        artifacts=artifacts,
    )

    if settings.include_dependency_requirements:
        target_lock = attach_dependency_requirements(
            target_lock, provider, pins, resolved_versions
        )

    if provider.yank_admissions:
        _warn_selected_yanks(provider, target_lock)

    settings.preferred_names.update(resolved_versions)
    stats = _target_stats(resolver, provider, prior_stats)
    _logger.info(
        "resolved %d packages for %s in %.2fs (%d distributions seen, %d fetched)",
        len(pins),
        target.label,
        elapsed,
        stats["distributions_seen"],
        stats["metadata_fetched"],
    )

    return TargetResult(
        target=target,
        success=True,
        pins=pins,
        consulted=_consulted_markers(
            requirements, constraints, provider.consulted_markers
        ),
        lock=target_lock,
        wall_time=elapsed,
        **stats,
    )


def _resolve_yanked_target(
    provider: Provider,
    factory: Callable[[], Provider],
    roots: Sequence[RootRequirement[str, Version]],
    constraint_roots: Sequence[RootRequirement[str, Version]],
    requirements: Sequence[Requirement],
    preferences: Mapping[str, Version],
    stats: ResolverStats[str],
    *,
    withdrawal: YankAdmissionRequiredError | None,
) -> tuple[dict[str, Version], Provider]:
    """Preserve the caller's active declarations when restarting with admission."""
    # Load the exact-file proof engine only for resolves that need admission.
    from nab_provider.yanked.search import YankSearchProvider  # noqa: PLC0415

    active = {root.origin for root in (*roots, *constraint_roots)}
    declarations = [req for req in requirements if str(req) in active]
    search = YankSearchProvider.from_requirements(
        provider,
        factory,
        roots,
        declarations,
        provider.constraints,
        preferences=preferences,
    )
    try:
        return search.resolve(withdrawal=withdrawal)
    finally:
        stats.rounds += search.stats.rounds
        stats.decisions += search.stats.decisions
        stats.conflicts += search.stats.conflicts
        stats.backjumps += search.stats.backjumps


def _warn_selected_yanks(provider: Provider, lock: TargetLock) -> None:
    """Report withdrawal reasons and grounded declarations for selected artifacts."""
    for (package, version), sources in sorted(provider.yank_admissions.items()):
        if not sources:
            msg = (
                f"{lock.target.label}: yanked release {package}=={version}"
                " has no admitting declaration"
            )
            raise LockValidationError(msg)
        pin = lock.pins.get(package)
        if not isinstance(pin, IndexPin):
            msg = (
                f"{lock.target.label}: expected an index pin"
                f" for yanked release {package}=={version}"
            )
            raise LockValidationError(msg)

        urls = {wheel.url.split("#", 1)[0] for wheel in pin.wheels}
        if pin.sdist is not None:
            urls.add(pin.sdist.url.split("#", 1)[0])
        reasons = sorted(
            {
                file.yanked
                for file in provider.dist_files_for(package, version)
                if isinstance(file.yanked, str) and file.url.split("#", 1)[0] in urls
            }
        )
        suffix = f": {'; '.join(reasons)}" if reasons else ""
        admission = f" (admitted by {'; '.join(sources)})"
        _logger.warning(
            "Selected yanked files for %s==%s%s%s", package, version, suffix, admission
        )


def _install_context_roots(
    contexts: InstallContexts | None,
    environment: Mapping[str, str],
    marker_holds: MarkerHolds,
) -> tuple[frozenset[str] | None, dict[tuple[str, str], frozenset[str]] | None]:
    """Return the lock writer's install-context roots for one target.

    ``(None, None)`` adds no conditions because no selection or
    project name exists. A requirement whose marker fails this
    target's environment is dropped, as the resolve dropped it.
    """
    if contexts is None or not (contexts.selectors or contexts.name_project):
        return None, None
    return (
        _root_keys(contexts.project, environment, marker_holds),
        {
            member: _root_keys(requirements, environment, marker_holds)
            for member, requirements in contexts.selectors.items()
        },
    )


def _root_keys(
    requirements: Sequence[Requirement],
    environment: Mapping[str, str],
    marker_holds: MarkerHolds,
) -> frozenset[str]:
    """Return the resolver keys ``requirements`` names directly.

    The same shape :func:`build_resolver_inputs` feeds the resolver: a
    canonical name per requirement, plus a ``name[extra]`` proxy key per
    requested extra, with marker-excluded requirements dropped.
    """
    keys: set[str] = set()
    for req in requirements:
        if req.marker is not None and not marker_holds(req.marker, environment):
            continue
        name = str(canonicalize_name(req.name))
        keys.add(name)
        keys.update(join_extra(name, extra) for extra in req.extras)
    return frozenset(keys)


def _consulted_markers(
    requirements: Sequence[Requirement],
    constraints: Sequence[Requirement],
    dependency_markers: Iterable[Marker] = (),
) -> frozenset[Marker]:
    """Every PEP 508 marker this resolve read.

    The provider records the dependency-graph markers; the roots and
    constraints are collected here, since their markers are evaluated
    before the provider exists.
    """
    consulted = set(dependency_markers)
    for req in itertools.chain(requirements, constraints):
        if req.marker is not None:
            consulted.add(req.marker)
    return frozenset(consulted)


class _TargetStats(TypedDict):
    """The counters a :class:`TargetResult` carries."""

    rounds: int
    decisions: int
    conflicts: int
    backjumps: int
    metadata_fetched: int
    distributions_seen: int


def _target_stats(
    resolver: Resolver[str, Version],
    provider: Provider,
    prior: _TargetStats | None = None,
) -> _TargetStats:
    """Return the resolver and provider counters for a :class:`TargetResult`."""
    stats: _TargetStats = {
        "rounds": resolver.stats.rounds,
        "decisions": resolver.stats.decisions,
        "conflicts": resolver.stats.conflicts,
        "backjumps": resolver.stats.backjumps,
        "metadata_fetched": provider.stats.metadata_fetched,
        "distributions_seen": provider.stats.distributions_seen,
    }
    if prior is not None:
        stats["rounds"] += prior["rounds"]
        stats["decisions"] += prior["decisions"]
        stats["conflicts"] += prior["conflicts"]
        stats["backjumps"] += prior["backjumps"]
        stats["metadata_fetched"] += prior["metadata_fetched"]
        stats["distributions_seen"] += prior["distributions_seen"]
    return stats


def _raise_for_source_python(
    provider: Provider,
    target: ResolveTarget,
    pins: Mapping[str, Version],
) -> None:
    """Check the final local, VCS, and archive pins against ``target``."""
    managed = (
        provider.local_sources.keys()
        | provider.vcs_sources.keys()
        | provider.archive_sources.keys()
    )
    if not managed:
        return
    for name, version in pins.items():
        normalized = canonicalize_name(name)
        if normalized not in managed:
            continue
        spec = provider.metadata_cache[(normalized, version)].requires_python
        if spec is not None and not target.admits_requires_python(spec):
            msg = (
                f"{normalized} {version} requires Python {spec} but the"
                f" {target.label} resolve targets Python {target.python_version}"
            )
            raise ResolutionError(msg)


def _workspace_version_suggestions(
    error: ResolutionError,
    provider: Provider,
    inputs: ResolveInputs,
    target: ResolveTarget,
) -> tuple[Suggestion, ...]:
    """Suggest a member exception only for a bound the workspace can change."""
    proof = error.incompatibility
    if (
        proof is None
        or isinstance(error, ResolutionTerminatedError)
        or not any(source.workspace_member_path for source in inputs.local_sources)
    ):
        return ()

    mismatched: dict[str, str] = {}
    strict: set[str] = set()
    for node in proof.walk():
        blocked = _blocked_workspace_member(node, provider, target)
        if blocked is None:
            continue

        name, path, version = blocked
        constraint = provider.constraints.get(name)
        if (
            constraint is not None and version not in constraint
        ) or not _can_relax_workspace_bound(node, provider, inputs):
            strict.add(name)
        else:
            mismatched[name] = path

    return tuple(
        Suggestion(
            "if the checkout has the required changes, set "
            f"`ignore-version-bounds = true` on workspace member {path!r}"
        )
        for name, path in mismatched.items()
        if name not in strict
    )


def _blocked_workspace_member(
    node: Incompatibility[str, Version], provider: Provider, target: ResolveTarget
) -> tuple[str, str, Version] | None:
    """Find an unflagged checkout excluded by a requirement in the proof."""
    if (
        node.cause
        not in (
            IncompatibilityCause.ROOT,
            IncompatibilityCause.DEPENDENCY,
        )
        or len(node.terms) != _BINARY_CLAUSE_TERMS
    ):
        return None

    dependency = node.terms[1]
    if dependency.is_positive():
        return None

    name = dependency.package
    source = provider.local_sources.get(name)
    if (
        source is None
        or source.workspace_member_path is None
        or name in (source.workspace_version_overrides or ())
    ):
        return None

    listing = provider.versions_cache.get(name)
    if not listing:
        return None

    version = listing[0][0]
    requires_python = provider.metadata_cache[(name, version)].requires_python
    if version in dependency.constraint or (
        requires_python is not None
        and not target.admits_requires_python(requires_python)
    ):
        return None

    return name, source.workspace_member_path, version


def _can_relax_workspace_bound(
    node: Incompatibility[str, Version], provider: Provider, inputs: ResolveInputs
) -> bool:
    if node.cause is IncompatibilityCause.ROOT:
        # Build-group requirements can share a root clause with runtime requirements.
        return (
            inputs.workspace_version_overrides is not None
            and inputs.build_group is None
        )

    name, _ = split_extra(node.terms[0].package)
    source = provider.local_sources.get(name)
    if source is None or source.workspace_member_path is None:
        return False

    # The proof's dependency clause came from the only local candidate.
    version = provider.versions_cache[name][0][0]
    return provider.effective_metadata_override(name, version)[0] is None


def _augment_resolution_error(
    exc: ResolutionError, provider: Provider, suggestions: tuple[Suggestion, ...] = ()
) -> None:
    """Attach short and verbose no-versions diagnostics to exc.

    Combine repeated packages' ranges before filtering permanent bans.
    Listing causes include the gaps named when the proof was rendered.
    """
    if isinstance(exc, ResolutionTerminatedError) or exc.incompatibility is None:
        return

    failed: dict[str, RangeProtocol[Version]] = {}
    for package, clause_range in _walk_no_versions_packages(exc.incompatibility):
        earlier = failed.get(package)
        failed[package] = clause_range if earlier is None else earlier | clause_range

    unavailable: dict[str, RangeProtocol[Version]] = {
        package: gap
        for package, gap in exc.unavailable_ranges.items()
        if isinstance(package, str)
    }
    for package, clause_range in _walk_no_versions_packages(
        exc.incompatibility, include_dependencies=False
    ):
        earlier = unavailable.get(package)
        unavailable[package] = (
            clause_range if earlier is None else earlier | clause_range
        )

    entries: list[tuple[str, Diagnostic]] = []
    for package, clause_range in failed.items():
        failed_range = clause_range
        availability_range = unavailable.get(package, clause_range)
        label = package
        if split_extra(package)[1] is not None:
            declared = provider.extra_requirement_range(package, exc.incompatibility)
            if declared is not None:
                failed_range = declared & failed_range
                availability_range = declared & availability_range
                if rendered := provider.format_range(declared):
                    label = f"{package} {rendered}"

        diagnostic = provider.get_no_versions_reason(
            package, failed_range, availability_range=availability_range
        )
        if diagnostic is not None:
            entries.append((label, diagnostic))

    if not entries and not suggestions:
        return

    message = ResolutionMessage(str(exc), tuple(entries), suggestions=suggestions)
    exc.args = (message,)
    exc.verbose_message = message.render(verbose=True)


def _rules_out_candidate(node: Incompatibility[Any, Any]) -> bool:
    """Whether ``node`` is a dependency clause ruling its own candidate out.

    A look-ahead group states the candidate's range against a blocker's, both
    positive.  A self-dependency names one package twice, so its terms merge
    into a single positive term.  The candidate is the first term either way.
    """
    if node.cause is not IncompatibilityCause.DEPENDENCY:
        return False

    terms = node.terms
    if len(terms) == _BINARY_CLAUSE_TERMS:
        return terms[0].is_positive() and terms[1].is_positive()
    return len(terms) == 1 and terms[0].is_positive()


def _walk_no_versions_packages(
    incompatibility: Incompatibility[Any, Any],
    *,
    include_dependencies: bool = True,
) -> list[tuple[str, RangeProtocol[Any]]]:
    """Collect package/range pairs from clauses that exclude candidates.

    Walk iteratively because backtracking can produce a deep cause graph.
    Exclude dependencies when collecting only availability domains.
    """
    out: list[tuple[str, RangeProtocol[Any]]] = []
    for node in incompatibility.walk():
        if node.cause is IncompatibilityCause.NO_VERSIONS:
            for term in node.terms:
                pkg = term.package
                if isinstance(pkg, str):
                    out.append((pkg, term.constraint))
        elif include_dependencies and _rules_out_candidate(node):
            candidate = node.terms[0]
            pkg = candidate.package
            if isinstance(pkg, str):
                out.append((pkg, candidate.constraint))

    return out
