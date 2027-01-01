"""PubGrub dependency resolver.

Implements unit propagation, conflict resolution with clause learning, and
non-chronological backjumping.  PubGrub was designed by Natalie Weizenbaum
for Dart's pub, adapting CDCL (conflict-driven clause learning) from SAT
solving to version resolution.

The :mod:`nab_resolver._search` package owns the search phases. ``Resolver``
holds their shared state and coordinates each round. Integrations use
``resolve``, ``solve``, ``solve_async``, ``try_resolve_preferred``, and ``stats``.
Subclasses can provide their own round budget through ``iter_rounds``.

Specification: https://github.com/dart-lang/pub/blob/master/doc/solver.md
Original blog post: https://nex3.medium.com/pubgrub-2fb6470504f
Rust implementation: https://github.com/pubgrub-rs/pubgrub
"""

from __future__ import annotations

__lazy_modules__ = (
    "collections",
    "nab_resolver._search",
    "nab_resolver._search.decision_queue",
    "nab_resolver._search.partial_solution",
    "nab_resolver._search.solution",
    "nab_resolver.errors",
    "nab_resolver.root",
)

from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Final, Generic, Protocol

from ._compat import override
from ._search import decide, incompat_index, propagate
from ._search.decision_queue import DecisionQueue
from ._search.partial_solution import PartialSolution
from ._search.solution import build_solution_data
from .errors import ResolutionLimitError
from .ranges import Range
from .root import ROOT, RootPackage
from .types import (
    Incompatibility,
    IncompatibilityCause,
    IncompatibilityState,
    PackageType,
    RangeFactory,
    RangeProtocol,
    RootRequirement,
    SelfDependency,
    SetRelation,
    Term,
    VersionType,
)

if TYPE_CHECKING:
    from collections.abc import Generator, Hashable

    from ._search.partial_solution import Assignment
    from .types import DecisionPriority

__all__ = [
    "DEFAULT_MAX_ITERATIONS",
    "BaseProvider",
    "Reschedule",
    "Resolver",
    "ResolverObserver",
    "ResolverProvider",
    "ResolverStats",
    "Solution",
]

DEFAULT_MAX_ITERATIONS = 200_000


class Reschedule(Generic[PackageType]):
    """Ask an asynchronous solve to rank the pending packages again."""

    __slots__ = ("changed",)

    def __init__(self, changed: Iterable[PackageType] = ()) -> None:
        """Refresh the current package and any other keys in ``changed``."""
        self.changed = changed


_Ranges = Mapping[PackageType, RangeProtocol[VersionType]]
_Requirements = (
    _Ranges[PackageType, VersionType]
    | Sequence[RootRequirement[PackageType, VersionType]]
)
_Prepare = Callable[
    [PackageType, RangeProtocol[VersionType]],
    Awaitable[Iterable[PackageType] | Reschedule[PackageType] | None],
]


class Solution(Generic[PackageType, VersionType]):
    """Pins and dependency relationships from a finished resolution.

    ``pins`` maps every transitively reachable package to its decided
    version.  ``edges`` are distinct ``(parent, child)`` pairs in
    breadth-first order from ``roots``.  Both endpoints of each edge are
    keys of ``pins``.  ``roots`` are the packages the caller required
    directly, in requirement order.

    Immutable.  No ``__slots__``: pickle and ``copy`` restore a slotted
    instance by assignment, which :meth:`__setattr__` refuses.
    """

    __match_args__ = ("pins", "edges", "roots")

    pins: dict[PackageType, VersionType]
    edges: tuple[tuple[PackageType, PackageType], ...]
    roots: tuple[PackageType, ...]

    def __init__(
        self,
        pins: dict[PackageType, VersionType],
        edges: tuple[tuple[PackageType, PackageType], ...],
        roots: tuple[PackageType, ...],
    ) -> None:
        """Record the pins, edges and roots of a finished resolution."""
        object.__setattr__(self, "pins", pins)
        object.__setattr__(self, "edges", edges)
        object.__setattr__(self, "roots", roots)

    @override
    def __setattr__(self, name: str, value: object) -> None:
        """Refuse the write."""
        message = f"cannot assign to field {name!r}"
        raise AttributeError(message)

    @override
    def __delattr__(self, name: str) -> None:
        """Refuse the deletion."""
        message = f"cannot delete field {name!r}"
        raise AttributeError(message)

    @override
    def __eq__(self, other: object) -> bool:
        """Compare pins, edges and roots."""
        if not isinstance(other, Solution):
            return NotImplemented
        return (self.pins, self.edges, self.roots) == (
            other.pins,
            other.edges,
            other.roots,
        )

    @override
    def __hash__(self) -> int:
        """Hash pins, edges and roots together.

        Immutable and comparable, so it declares a hash; the ``pins`` dict
        makes the call itself raise :exc:`TypeError`.
        """
        return hash((self.pins, self.edges, self.roots))

    @override
    def __repr__(self) -> str:
        """Return a debug representation."""
        return (
            f"{type(self).__qualname__}(pins={self.pins!r}, "
            f"edges={self.edges!r}, roots={self.roots!r})"
        )


class ResolverProvider(Protocol[PackageType, VersionType]):
    """Interface for supplying version and dependency information.

    Version values must be hashable, with stable hashes consistent with equality.

    Providers whose readiness depends on selected candidates may implement
    ``receive_decision_scan_hint(positive_ranges, decisions)``. This optional
    callback receives current snapshots before ``begin_decision_scan`` and the
    readiness checks, including after backtracking. The maps contain provider
    package keys.

    Modeled after pubgrub-rs v0.3+ ``DependencyProvider``:
    https://docs.rs/pubgrub/latest/pubgrub/trait.DependencyProvider.html
    """

    def choose_version(
        self, package: PackageType, version_range: RangeProtocol[VersionType]
    ) -> VersionType | None:
        """Pick a version for package within version_range, or None."""
        ...

    def has_satisfying_version(
        self, package: PackageType, version_range: RangeProtocol[VersionType]
    ) -> bool:
        """Return whether ``choose_version`` would pick a version in ``version_range``.

        Providers must restore decision-affecting state but may retain evidence
        used only in failure diagnostics.
        """
        ...

    def get_dependencies(
        self, package: PackageType, version: VersionType
    ) -> Mapping[PackageType, RangeProtocol[VersionType]]:
        """Return ``{dependency_package: required_range}`` for this version.

        Asked only about a version ``choose_version`` returned, immediately
        after that decision is recorded.  The virtual root sentinel is never
        passed.

        The same pair is asked more than once: a backjump that re-decides a
        version asks again, and building the final :class:`Solution` asks once
        per pin.  Cache by package and version.

        During one resolution, every call for a package/version pair must
        describe the same dependencies. Returned mappings must remain unchanged
        until result construction finishes. Range values must be immutable.
        Providers may return fresh equal mappings.

        This stability requirement applies to dependency declarations, not to
        candidate eligibility. Prerelease and yank admission can depend on active
        requirements and host policy; check it before preparing candidates.
        """
        ...

    def begin_decision_scan(self) -> Callable[[PackageType], bool] | None:
        """Announce the start of one decision scan, and offer an arrival probe.

        The scan reads sort keys from ``prioritize`` and ``is_ready``, so both
        must answer from state that does not move until the next call.
        Providers whose answers depend on another thread freeze that state
        here; for providers with no such state this is a no-op.

        Keys are cached across scans.  A package's key is read again when its
        allowed range moves, when the counts passed to ``prioritize`` move, and
        on every scan while ``is_ready`` returns False.  A priority that moves
        for a reason only the provider can see fits none of those and may go
        unread, so a provider whose priority is still settling returns False
        from ``is_ready`` until it has.

        A returned probe replaces that every-scan re-read, and is a promise:
        while it answers False for a package, and that package's range and the
        counts you were last passed are unchanged, ``prioritize`` and
        ``is_ready`` must answer what they last answered.  Neither is called
        for the package meanwhile, over any number of consecutive scans, so a
        provider that starts its fetch inside ``prioritize`` would wait on a
        fetch it never begins.  Answering True is always safe.  Return ``None``
        to decline the probe and keep the every-scan re-read; a provider
        wrapping another returns the inner probe.
        """
        ...

    def prioritize(
        self,
        package: PackageType,
        version_range: RangeProtocol[VersionType],
        conflict_counts: Mapping[PackageType, int],
        culprit_counts: Mapping[PackageType, int] | None = None,
    ) -> DecisionPriority:
        """Return a sort key for deciding which package to resolve next.

        Lower values resolve first. Keys from one provider must be mutually
        comparable. ``conflict_counts`` tracks how often a
        decision on this package was discarded; ``culprit_counts`` tracks how
        often this package was decided earlier and caused another's decision
        to be discarded.
        """
        ...

    def is_ready(self, package: PackageType) -> bool:
        """Return True when the provider can answer cheaply for ``package``.

        Lets the resolver prefer ready packages while async fetches are still
        in flight.  Providers without an async layer should return True.

        Returning False also holds the package on the scan's re-read list, so a
        provider whose ``prioritize`` key is still moving keeps returning False
        until it settles.  A provider that returns a probe from
        ``begin_decision_scan`` gives that re-read up: while the probe answers
        False the key is not read at all.
        """
        ...

    def receive_partial_solution_hint(
        self,
        positive_ranges: Mapping[PackageType, RangeProtocol[VersionType]],
        decisions: Mapping[PackageType, VersionType],
    ) -> None:
        """Accept a snapshot of positive ranges and decisions.

        Called before choosing a version. With deferred availability, the
        provider receives the snapshot before its generation is read.
        Both maps contain provider package keys. ``decisions`` gives the chosen
        versions. Backtracking a decision also undoes its derivations, so
        providers can use decisions to explain why a candidate is blocked.
        """
        ...

    def consume_pending_clauses(
        self,
    ) -> list[Incompatibility[PackageType, VersionType]]:
        """Return incompatibilities the provider queued during ``choose_version``.

        Each returned clause is checked even if it describes only earlier decisions.
        Drained after every ``choose_version`` call.  When non-empty AND
        ``choose_version`` returned None, the resolver suppresses the default
        ``NO_VERSIONS`` clause (which would persist across backjumps) so the
        provider's context-aware clauses replace it.
        """
        ...

    def consume_force_backtrack_targets(self) -> list[PackageType]:
        """Return packages the provider wants force-backtracked.

        Drained after every ``choose_version`` call. When non-empty,
        the resolver bumps each package's culprit count past the
        demote threshold, queues it, and fires
        ``apply_targeted_backtrack`` without waiting for the normal
        conflict-count threshold.

        Providers without a force-backtrack signal return an empty list.
        """
        ...

    def widen_decision(
        self, package: PackageType, version: VersionType
    ) -> RangeProtocol[VersionType] | None:
        """Return a widened stand-in for ``version`` in dependency clauses, or None.

        Called at most once per decision, after ``get_dependencies``
        returned a non-empty mapping for ``version``, so a provider may
        answer from what that call cached.

        Soundness contract: the returned range must contain ``version``, and
        every version inside it that could ever be chosen for ``package`` in
        this resolution must have exactly the dependencies being recorded
        for ``version``; versions inside it that can never be selected are
        harmless. Versions excluded only by current admission policy still count
        if they could become selectable later. ``None`` keeps the exact singleton.
        Widening merges
        dependency clauses for adjacent rejected versions into contiguous
        ranges instead of one hole per version, and lets a single clause
        reject a whole run of same-dependency versions.
        """
        ...

    def narrow_for_display(
        self, package: PackageType, constraint: RangeProtocol[VersionType]
    ) -> RangeProtocol[VersionType]:
        """Map a possibly-widened ``constraint`` back onto known versions.

        Applied only to positive terms at error-render time, except that a
        ``NO_VERSIONS`` term keeps its stored range. The derivation state is never
        mutated. ``package`` may be the virtual root sentinel or another package
        outside the provider's namespace; return those constraints unchanged.

        Soundness contract: the result must hold the same known versions as
        ``constraint``. The renderer reports what a narrowing drops as a range
        holding no version, so dropping one that exists states a falsehood.
        """
        ...


class BaseProvider(Generic[PackageType, VersionType]):
    """Defaults for optional provider behavior.

    Supplies ``begin_decision_scan``, ``is_ready``,
    ``receive_partial_solution_hint``, ``consume_pending_clauses``,
    ``consume_force_backtrack_targets`` and ``narrow_for_display``, the six
    :class:`ResolverProvider` methods with nothing to do when there is no async
    layer, no queued clauses and no widening.  A subclass still owes
    ``choose_version``, ``has_satisfying_version``, ``get_dependencies``,
    ``prioritize`` and ``widen_decision``.

    Subclassing is optional; the resolver accepts anything that satisfies the
    protocol.  Nothing re-exports this, so import it as
    ``from nab_resolver.resolver import BaseProvider``.
    """

    def begin_decision_scan(self) -> Callable[[PackageType], bool] | None:
        """Freeze nothing and offer no probe: no state moves between scans."""
        return None

    def is_ready(self, package: PackageType) -> bool:
        """Report every package ready, since answers do not wait on a fetch."""
        del package
        return True

    def receive_partial_solution_hint(
        self,
        positive_ranges: Mapping[PackageType, RangeProtocol[VersionType]],
        decisions: Mapping[PackageType, VersionType],
    ) -> None:
        """Drop the snapshot: nothing here forward-checks against it.

        A provider that inherits this is not called, and the resolver does
        not build the two snapshots it would be handed.  Writing an
        equivalent no-op of your own pays for both.
        """
        del positive_ranges, decisions

    def consume_pending_clauses(
        self,
    ) -> list[Incompatibility[PackageType, VersionType]]:
        """Return no clauses: ``choose_version`` queues none."""
        return []

    def consume_force_backtrack_targets(self) -> list[PackageType]:
        """Return no targets: there is no force-backtrack signal to give."""
        return []

    def narrow_for_display(
        self, package: PackageType, constraint: RangeProtocol[VersionType]
    ) -> RangeProtocol[VersionType]:
        """Return the constraint unchanged, as a provider that never widens does.

        A subclass whose ``widen_decision`` widens overrides this as well, or
        its error text carries widened ranges instead of known versions.
        """
        del package
        return constraint


_BASE_PARTIAL_SOLUTION_HINT = BaseProvider.receive_partial_solution_hint


def _provider_with_inherited_hint(
    provider: ResolverProvider[PackageType, VersionType],
) -> ResolverProvider[PackageType, VersionType] | None:
    """Return ``provider`` when its hint is :class:`BaseProvider`'s no-op.

    Any other shape gives None, so anything that might read the hint keeps
    being called: an override on the class, an override on the instance, and
    a structural implementer.  A provider with no such method gives None as
    well, and so fails where the resolver calls it rather than here.
    """
    hint = getattr(provider, "receive_partial_solution_hint", None)
    if getattr(hint, "__func__", None) is _BASE_PARTIAL_SOLUTION_HINT:
        return provider
    return None


# Every counter in declaration order.  ``__slots__`` holds the same names
# sorted, so equality, the repr and ``__match_args__`` read this one instead.
_STAT_FIELDS: Final = (
    "rounds",
    "decisions",
    "conflicts",
    "derivations",
    "backjumps",
    "restarts",
    "targeted_backtracks",
    "incompatibilities_learned",
    "package_conflict_counts",
    "package_culprit_counts",
)


class ResolverStats(Generic[PackageType]):
    """Running statistics for resolution observability.

    Inspired by SAT solver statistics (MiniSat, CaDiCaL) which track
    decisions, conflicts, propagations, and restarts as standard metrics.
    See: https://minisat.se/MiniSat.html
    """

    __slots__ = (
        "backjumps",
        "conflicts",
        "decisions",
        "derivations",
        "incompatibilities_learned",
        "package_conflict_counts",
        "package_culprit_counts",
        "restarts",
        "rounds",
        "targeted_backtracks",
    )

    __match_args__ = _STAT_FIELDS

    rounds: int
    decisions: int
    conflicts: int
    derivations: int
    backjumps: int
    restarts: int
    targeted_backtracks: int
    incompatibilities_learned: int
    package_conflict_counts: defaultdict[PackageType, int]
    package_culprit_counts: defaultdict[PackageType, int]

    def __init__(  # noqa: PLR0913, PLR0917 - one parameter per counter
        self,
        rounds: int = 0,
        decisions: int = 0,
        conflicts: int = 0,
        derivations: int = 0,
        backjumps: int = 0,
        restarts: int = 0,
        targeted_backtracks: int = 0,
        incompatibilities_learned: int = 0,
        package_conflict_counts: defaultdict[PackageType, int] | None = None,
        package_culprit_counts: defaultdict[PackageType, int] | None = None,
    ) -> None:
        """Start every counter at the value given, zero and empty by default."""
        self.rounds = rounds
        self.decisions = decisions
        self.conflicts = conflicts
        self.derivations = derivations
        self.backjumps = backjumps
        self.restarts = restarts
        self.targeted_backtracks = targeted_backtracks
        self.incompatibilities_learned = incompatibilities_learned

        if package_conflict_counts is None:
            package_conflict_counts = defaultdict(int)
        if package_culprit_counts is None:
            package_culprit_counts = defaultdict(int)
        self.package_conflict_counts = package_conflict_counts
        self.package_culprit_counts = package_culprit_counts

    def accumulate_into(self, total: ResolverStats[Hashable]) -> None:
        """Add this resolve's counters to a total that can mix package key types."""
        total.rounds += self.rounds
        total.decisions += self.decisions
        total.conflicts += self.conflicts
        total.derivations += self.derivations
        total.backjumps += self.backjumps
        total.restarts += self.restarts
        total.targeted_backtracks += self.targeted_backtracks
        total.incompatibilities_learned += self.incompatibilities_learned

        for package, count in self.package_conflict_counts.items():
            total.package_conflict_counts[package] += count
        for package, count in self.package_culprit_counts.items():
            total.package_culprit_counts[package] += count

    @override
    def __eq__(self, other: object) -> bool:
        """Compare every counter."""
        if not isinstance(other, ResolverStats):
            return NotImplemented
        return tuple(getattr(self, name) for name in _STAT_FIELDS) == tuple(
            getattr(other, name) for name in _STAT_FIELDS
        )

    __hash__ = None  # type: ignore[assignment]

    @override
    def __repr__(self) -> str:
        """Return a debug representation."""
        counters = ", ".join(f"{name}={getattr(self, name)!r}" for name in _STAT_FIELDS)
        return f"{type(self).__qualname__}({counters})"


class ResolverObserver(Generic[PackageType, VersionType]):
    """Override methods to observe resolution events."""

    def on_decision(
        self, package: PackageType, version: VersionType, level: int
    ) -> None:
        """Handle a version decision event."""

    def on_derivation(
        self,
        package: PackageType,
        *,
        positive: bool,
        cause: Incompatibility[PackageType, VersionType],
    ) -> None:
        """Handle a derivation from unit propagation."""

    def on_conflict(
        self, incompatibility: Incompatibility[PackageType, VersionType]
    ) -> None:
        """Handle a conflict detection event."""

    def on_learned(
        self, incompatibility: Incompatibility[PackageType, VersionType]
    ) -> None:
        """Handle a learned incompatibility event."""

    def on_backjump(self, from_level: int, to_level: int) -> None:
        """Handle a backjump event."""

    def on_no_versions(
        self, package: PackageType, version_range: RangeProtocol[VersionType]
    ) -> None:
        """Handle a no-versions-available event."""

    def on_conflict_step(
        self,
        incompatibility: Incompatibility[PackageType, VersionType],
        *,
        satisfier_package: PackageType,
        satisfier_is_decision: bool,
        satisfier_level: int,
        previous_level: int,
        can_backjump: bool,
    ) -> None:
        """Handle one iteration of the conflict resolution loop."""


def _as_root_requirements(
    requirements: _Requirements[PackageType, VersionType],
) -> Sequence[RootRequirement[PackageType, VersionType]]:
    """Accept either shape ``Resolver.resolve`` takes and return the sequence."""
    if not isinstance(requirements, Mapping):
        return requirements

    # The parameters are spelled out because ``constraint`` is a contravariant
    # protocol, which gives the version parameter no inference site.
    return [
        RootRequirement[PackageType, VersionType](package, required_range)
        for package, required_range in requirements.items()
    ]


class _RecordedDependencies(Generic[PackageType, VersionType]):
    """Retain a parent range and refinement causes across repeated decisions."""

    __slots__ = ("parent_range", "refinement_causes")

    def __init__(
        self,
        parent_range: RangeProtocol[VersionType],
        refinement_causes: list[Incompatibility[PackageType, VersionType]],
    ) -> None:
        self.parent_range = parent_range
        self.refinement_causes = refinement_causes


class _PreferredModel(Generic[PackageType, VersionType]):
    """One trial's incoming requirements and queued version assignments."""

    __slots__ = ("chosen_ranges", "pending", "pins", "queued", "required")

    def __init__(self) -> None:
        self.required: dict[PackageType, RangeProtocol[VersionType]] = {}
        self.pending: list[PackageType] = []
        self.queued: set[PackageType] = set()
        self.pins: dict[PackageType, VersionType] = {}
        self.chosen_ranges: dict[PackageType, RangeProtocol[VersionType]] = {}


class Resolver(Generic[PackageType, VersionType]):
    """PubGrub dependency resolver.

    The main loop follows the PubGrub specification:
    1. Unit propagation: derive constraints from incompatibilities
    2. Conflict resolution: learn new incompatibilities and backjump
    3. Decision making: pick the next package and version to try

    Reference: https://github.com/dart-lang/pub/blob/master/doc/solver.md#the-algorithm
    """

    # Compared against one package's conflict count, not the total.
    _RESTART_THRESHOLD = 8
    _MAX_RESTARTS = 3

    # A package re-queues every multiple of CULPRIT_THRESHOLD so persistent
    # lock-step clusters keep getting pruned.  TARGETED_BT_MIN_CONFLICTS keeps
    # short scenarios from paying the backtrack tax.
    CULPRIT_THRESHOLD = 5
    TARGETED_BT_MIN_CONFLICTS = 30
    MAX_TARGETED_BACKTRACKS = 64

    def __init__(
        self,
        provider: ResolverProvider[PackageType, VersionType],
        observer: ResolverObserver[PackageType, VersionType] | None = None,
        max_iterations: int = DEFAULT_MAX_ITERATIONS,
        range_type: type[RangeFactory[VersionType]] = Range,
        root_version: Hashable = 1,
        format_range: Callable[[RangeProtocol[VersionType]], str] = str,
        *,
        availability_generation: Callable[[], int] | None = None,
        availability_support: Callable[
            [PackageType, Mapping[PackageType, VersionType]], Iterable[PackageType]
        ]
        | None = None,
    ) -> None:
        """Create a resolver with the given provider and optional observer.

        The ``root_version`` is a sentinel passed to ``range_type.singleton()``
        to build the virtual root package's range.  The default ``1``
        works for :class:`~nab_resolver.ranges.Range` (which accepts any
        comparable type) but a PEP 440 range type such as
        :class:`packaging.ranges.VersionRange` requires a parseable
        version string or :class:`~packaging.version.Version` here.

        ``availability_generation`` defers failed queries when candidate
        availability depends on current decisions.
        Its monotonically increasing result invalidates deferred queries when
        provider operations reveal candidates; reading it must not change
        availability. Missing packages are retried
        after other decisions, and an exhausted sweep records absence guarded
        by all current decisions. The provider must ensure such an absence
        remains true whenever those decisions and requirements hold, regardless
        of later cache population. Availability must not change asynchronously
        between the final generation check and clause recording. Omitting this
        callback keeps the static candidate-universe contract.
        With deferred availability, ``availability_support`` may return a
        subset of the current decisions whose versions suffice to rule out
        the unavailable package.

        ``format_range`` renders a constraint in a failure report.  It travels
        with ``range_type``: the default ``str`` reads well for
        :class:`~nab_resolver.ranges.Range`, while a range type whose ``str``
        is a debug representation needs its own.
        """
        self.provider = provider
        self.preferred_trial_consumed = False
        self._preparing = False
        self.availability_support = availability_support
        if availability_generation is not None:
            from ._search.deferred import DeferredChoices  # noqa: PLC0415 - dynamic availability only.

            self.deferred: DeferredChoices[PackageType] | None = DeferredChoices(
                availability_generation
            )
        else:
            self.deferred = None

        # Recording the provider rather than a flag keeps the answer tied to
        # the object it was asked about, so a provider swapped into
        # ``self.provider`` mid-resolve is not this one and is sent the hint.
        self._hint_ignoring_provider = _provider_with_inherited_hint(provider)

        self.observer: ResolverObserver[PackageType, VersionType] = (
            observer or ResolverObserver()
        )
        self.max_iterations = max_iterations
        self.range_type = range_type
        self.root_version = root_version
        self.format_range = format_range

        # The widest value the type expresses is the identity a caller folds
        # with, but a term needs a top its own difference agrees with, since
        # conflict resolution relies on ``x.is_subset((x - y) | y)``.
        self.fold_identity: RangeProtocol[VersionType] = range_type.full()
        self.term_top: RangeProtocol[VersionType] = ~range_type.empty()
        self._term_top_differs = self.fold_identity != self.term_top

        # as_term_range's answer per supplied range object, keyed by id() with
        # term_range_keepalive holding the keys alive. Uncapped, unlike
        # propagate's token memo: the keys are clause and decision ranges rather
        # than every propagation probe.
        self.term_range_by_id: dict[int, RangeProtocol[VersionType]] = {}
        self.term_range_keepalive: list[RangeProtocol[VersionType]] = []

        self.incompatibilities: list[Incompatibility[PackageType, VersionType]] = []
        self.package_to_incompatibilities = defaultdict[
            PackageType | RootPackage, list[int]
        ](list)

        # Per clause, the trail entry whose package contradicted one of its
        # terms, that entry's trail index, and the contradiction epoch it was
        # read in.  Unit propagation skips the clause while the entry stands.
        self.clause_contradicted_by: list[
            tuple[Assignment[PackageType, VersionType], int, int] | None
        ] = []
        self.unchecked_provider_clauses: deque[int] = deque()

        # Keyed by (package, dep_package, dep_constraint, dep_positive); used
        # to merge mergeable dependency clauses (pubgrub-rs's merge_dependents).
        self.dependency_index: dict[
            tuple[PackageType, PackageType, RangeProtocol[VersionType], bool], int
        ] = {}

        # Dependency clauses survive backtracking and restarts.
        self._recorded_dependencies: dict[
            tuple[PackageType, VersionType],
            _RecordedDependencies[PackageType, VersionType],
        ] = {}

        self.solution: PartialSolution[PackageType, VersionType] = PartialSolution(
            range_type=range_type
        )
        self.stats: ResolverStats[PackageType] = ResolverStats()

        self.constraints: _Ranges[PackageType, VersionType] = {}
        self.root_package_order: dict[PackageType, tuple[int, int, str]] = {}
        self.pending_targeted_backtrack: list[PackageType] = []

        # Memoises the tiebreak tuple in choose_package_to_decide.
        self.tiebreak_cache: dict[PackageType, tuple[int, int, str]] = {}

        # The undecided packages ordered by sort key. priority_epoch advances
        # when a count a key reads moves: the conflict and culprit counts, and
        # the provider's force-backtrack count. It invalidates every key.
        self.decision_queue: DecisionQueue[PackageType] = DecisionQueue()
        self.priority_epoch = 0

        # Memoises term_relation's pre-adjustment SetRelation, keyed by
        # (positive, assignment token, constraint token). Cleared on overflow.
        self.relation_cache: dict[tuple[bool, int, int], SetRelation] = {}

        # relation_cache_on goes off while the memo's hit rate does not pay for
        # the key it builds. A window of probes decides that: relation_gate_hits
        # counts its hits, relation_gate_probes_left is the window less its
        # misses, and a miss judges the window once the hits cover what is left.
        self.relation_cache_on = True
        self.relation_gate_hits = 0
        self.relation_gate_probes_left = propagate.RELATION_GATE_WINDOW

        # One token per distinct range, so a relation-cache probe compares ints
        # rather than bound structures. The counter never rewinds, so clearing
        # this table alone only strands relation_cache entries; it can never
        # point a live one at a different range.
        self.range_tokens: dict[RangeProtocol[VersionType], int] = {}
        self.next_range_token = 0

        # range_token_by_id is keyed by id(), and interned_ranges keeps those
        # objects alive so an address is never reused under a live entry, which
        # is why the two are wiped together.
        self.range_token_by_id: dict[int, int] = {}
        self.interned_ranges: list[RangeProtocol[VersionType]] = []

    def as_term_range(
        self, range_: RangeProtocol[VersionType]
    ) -> RangeProtocol[VersionType]:
        """Return the term constraint to record for a supplied range.

        Ranges admitting all of ``full()`` are narrowed to the term top while
        retaining metadata. Partial ranges that break the identity documented
        by :class:`~nab_resolver.types.RangeProtocol` still pass through.

        Memoised per supplied range object.
        """
        key = id(range_)
        result = self.term_range_by_id.get(key)
        if result is None:
            if range_ == self.fold_identity:
                result = self.term_top
            elif self._term_top_differs and self.fold_identity.is_subset(range_):
                # Intersection keeps metadata that structural equality distinguishes.
                result = range_ & self.term_top
            else:
                result = range_
            self.term_range_by_id[key] = result
            self.term_range_keepalive.append(range_)
        return result

    def resolve(
        self,
        requirements: _Requirements[PackageType, VersionType],
        constraints: _Ranges[PackageType, VersionType] | None = None,
    ) -> dict[PackageType, VersionType]:
        """Resolve requirements and return ``{package: version}``.

        The pins of :meth:`solve`, for a caller that has no use for the
        dependency graph.
        """
        return self.solve(requirements, constraints).pins

    def refresh_provider_hint(self) -> ResolverProvider[PackageType, VersionType]:
        """Send the provider its current package snapshots when it reads them."""
        provider = self.provider

        # The inherited no-op cannot read either snapshot.
        if provider is not self._hint_ignoring_provider:
            provider.receive_partial_solution_hint(
                self.solution.positive_ranges(), self.solution.decisions()
            )
        return provider

    def solve(
        self,
        requirements: _Requirements[PackageType, VersionType],
        constraints: _Ranges[PackageType, VersionType] | None = None,
    ) -> Solution[PackageType, VersionType]:
        """Resolve requirements and return the pins, roots, and edges.

        ``requirements`` is either one range per package, or a sequence of
        :class:`~nab_resolver.types.RootRequirement` when the caller has more
        than one requirement on a package and wants each named as written in
        the failure report.

        Constraints restrict a package's version range but do not cause
        it to be installed.  They are injected lazily: only when the
        resolver is about to decide a constrained package (meaning
        something already depends on it).

        A supplied range equal to ``range_type.full()`` is recorded as
        ``~range_type.empty()``, which may be strictly narrower; see
        :class:`~nab_resolver.types.RangeProtocol`.

        Raises ``ResolutionError`` if resolution fails.
        A limit does not prove unsatisfiability.
        """
        # Synchronous providers can answer each decision immediately.
        for _ in self._decisions(requirements, constraints):
            pass

        return self._build_result()

    async def solve_async(
        self,
        requirements: _Requirements[PackageType, VersionType],
        constraints: _Ranges[PackageType, VersionType] | None = None,
        *,
        prepare: _Prepare[PackageType, VersionType],
    ) -> Solution[PackageType, VersionType]:
        """Run :meth:`solve` with asynchronous preparation before each choice.

        Await ``prepare(package, allowed)`` after selecting a package and before
        asking the provider for a version. The range includes user constraints.
        Make the listing and the chosen version's dependencies available to the
        synchronous provider. A constraint failure can also require checking
        the listing against the original, wider range.

        If the wait changed the priority of other packages, return their
        keys so the next decision scan can refresh them. Otherwise return
        ``None``. Both answers commit to the selected package and range.

        Return :class:`Reschedule` to skip this choice and refresh its priority.
        The next round can pick the same package again. Each attempt counts
        toward ``max_iterations``, even when no version was chosen.

        Preparation may repeat after a backjump. Keep dependency answers stable
        throughout the search. Exceptions and cancellation propagate to the
        caller. Use a separate resolver for each concurrent solve.
        """
        decisions = self._decisions(requirements, constraints)
        reschedule: bool | None = None
        while True:
            try:
                package, allowed = decisions.send(reschedule)
            except StopIteration:
                break

            # Another solve would reset the decisions suspended at this await.
            self._preparing = True
            try:
                changed = await prepare(package, allowed)
                reschedule = None
                if changed is None:
                    continue

                if isinstance(changed, Reschedule):
                    reschedule = True
                    self.solution.mark_for_rescan((package,))
                    changed = changed.changed
                self.solution.mark_for_rescan(changed)
            finally:
                self._preparing = False

        return self._build_result()

    def _decisions(
        self,
        requirements: _Requirements[PackageType, VersionType],
        constraints: _Ranges[PackageType, VersionType] | None,
    ) -> Generator[tuple[PackageType, RangeProtocol[VersionType]], bool | None, None]:
        """Pause before each version choice, retaining the search across waits."""
        if self._preparing:
            message = "Use a separate resolver while another solve awaits preparation"
            raise RuntimeError(message)

        if self.preferred_trial_consumed:
            message = (
                "A preferred-model trial consumes its resolver and provider; "
                "create fresh ones"
            )
            raise RuntimeError(message)

        self._reset(constraints)
        self._add_root_requirements(_as_root_requirements(requirements))

        # Threshold doubles each restart (geometric schedule).
        restart_threshold = self._RESTART_THRESHOLD
        restarts_remaining = self._MAX_RESTARTS

        changed_package: PackageType | RootPackage = ROOT

        for _ in self.iter_rounds():
            self.stats.rounds += 1

            # Phase 1: Unit propagation.
            conflicting_incompatibility = propagate.unit_propagation(
                self, changed_package
            )

            if conflicting_incompatibility is not None:
                changed_package, restart_threshold, restarts_remaining = (
                    self._handle_conflict(
                        conflicting_incompatibility,
                        restart_threshold,
                        restarts_remaining,
                    )
                )
                continue

            # Phase 3: Decision making.
            deferred = self.deferred
            hinted_provider = (
                self.refresh_provider_hint()
                if deferred is not None and self.solution.undecided_packages()
                else None
            )

            if deferred is not None:
                deferred.refresh(self.stats.derivations, self.stats.decisions)
            next_package = decide.choose_package_to_decide(
                self, None if deferred is None else deferred.packages.keys()
            )
            if next_package is None:
                if deferred is not None and deferred.packages:
                    deferred.refresh(self.stats.derivations, self.stats.decisions)
                    if not deferred.packages:
                        continue

                    changed_package = next(iter(deferred.packages))
                    decide.record_contextual_no_versions(self, changed_package)
                    deferred.clear()
                    continue

                return

            allowed = decide.prepare_choice(self, next_package, hinted_provider)
            reschedule = yield next_package, allowed
            if reschedule is True:
                continue

            changed_package = self._decide_next(next_package, allowed)

        exceeded_message = f"Resolution exceeded {self.max_iterations} iterations"
        raise ResolutionLimitError(exceeded_message)

    def iter_rounds(self) -> Iterable[int]:
        """Yield at most ``max_iterations`` rounds for this solve."""
        return range(self.max_iterations)

    def try_resolve_preferred(
        self,
        requirements: _Requirements[PackageType, VersionType],
        preferred: Mapping[PackageType, VersionType],
        constraints: _Ranges[PackageType, VersionType] | None = None,
        *,
        allow_new: bool = False,
    ) -> dict[PackageType, VersionType] | None:
        """Check preferences and forced changes on a disposable solver and provider.

        A refusal returns None; discard both objects before ordinary resolution.
        An incoming requirement or constraint may force a different provider choice.
        With ``allow_new``, the provider can choose a version for a dependency
        absent from the preferences. Successful trials publish their decisions
        only after checking the complete model.
        """
        if self.preferred_trial_consumed or self.stats.decisions:
            message = (
                "Preferred-model validation requires a fresh resolver and provider"
            )
            raise RuntimeError(message)

        self.preferred_trial_consumed = True

        # Delay decision callbacks until the complete preferred model is proved.
        observer = self.observer
        self.observer = ResolverObserver()

        try:
            self._reset(constraints)
            roots = _as_root_requirements(requirements)
            self._add_root_requirements(roots)
            if propagate.unit_propagation(self, ROOT) is not None:
                return None

            result = self._grow_preferred_model(roots, preferred, allow_new=allow_new)
        finally:
            self.observer = observer

        if result is not None:
            for level, (package, version) in enumerate(result.items(), start=2):
                observer.on_decision(package, version, level)

        return result

    def _grow_preferred_model(
        self,
        roots: Sequence[RootRequirement[PackageType, VersionType]],
        preferred: Mapping[PackageType, VersionType],
        *,
        allow_new: bool,
    ) -> dict[PackageType, VersionType] | None:
        """Check the dependency closure and every emitted clause."""
        model: _PreferredModel[PackageType, VersionType] = _PreferredModel()

        for root in roots:
            constraint = self.as_term_range(root.constraint)
            previous = model.required.get(root.package)
            model.required[root.package] = (
                constraint if previous is None else previous & constraint
            )
            if root.package not in model.queued:
                model.pending.append(root.package)
                model.queued.add(root.package)

        # The queue grows as accepted packages introduce dependencies.
        for package in model.pending:
            if not self._accept_preferred_choice(
                model, package, preferred, allow_new=allow_new
            ):
                return None

        if not self._recheck_preferred_ranges(model):
            return None

        self.stats.rounds += 1
        if self.stats.rounds > self.max_iterations:
            return None

        contradicted = IncompatibilityState.CONTRADICTED
        if any(
            propagate.evaluate_incompatibility(self, clause) is not contradicted
            for clause in self.incompatibilities
        ):
            return None

        return model.pins

    def _accept_preferred_choice(
        self,
        model: _PreferredModel[PackageType, VersionType],
        package: PackageType,
        preferred: Mapping[PackageType, VersionType],
        *,
        allow_new: bool,
    ) -> bool:
        """Accept one actual provider choice and its declared dependencies."""
        self.stats.rounds += 1
        if self.stats.rounds >= self.max_iterations or (
            not allow_new and package not in preferred
        ):
            return False

        chosen = decide.choose_version(self, package)
        if chosen is None:
            return False

        # A different choice is allowed only when current constraints force it.
        expected = preferred.get(package, chosen)
        if chosen != expected:
            required = model.required[package]
            constraint = self.constraints.get(package)
            if constraint is not None:
                required = required & constraint
            if expected in required:
                return False

        if list(self.provider.consume_force_backtrack_targets()):
            return False

        decide.absorb_pending_clauses(self)
        exact = self.solution.decide(package, chosen)
        self.stats.decisions += 1
        model.pins[package] = chosen
        model.chosen_ranges[package] = model.required[package]

        dependencies = self.provider.get_dependencies(package, chosen)

        if list(self.provider.consume_force_backtrack_targets()):
            return False

        decide.absorb_pending_clauses(self)
        return self._add_preferred_dependencies(
            model, package, chosen, exact, dependencies
        )

    def _add_preferred_dependencies(
        self,
        model: _PreferredModel[PackageType, VersionType],
        package: PackageType,
        version: VersionType,
        exact: RangeProtocol[VersionType],
        dependencies: Mapping[PackageType, RangeProtocol[VersionType]],
    ) -> bool:
        """Derive actual dependency requirements without a search round."""
        for dependency, supplied in dependencies.items():
            dependency_range = self.as_term_range(supplied)
            previous = model.required.get(dependency)
            model.required[dependency] = (
                dependency_range if previous is None else previous & dependency_range
            )

            if dependency == package:
                if version not in dependency_range:
                    return False
                continue

            clause = Incompatibility(
                [
                    Term(package, exact, positive=True),
                    Term(dependency, dependency_range, positive=False),
                ],
                cause=IncompatibilityCause.DEPENDENCY,
            )
            # The derived range enforces this edge without a search clause.
            narrowed = self.solution.derive(
                dependency, dependency_range, positive=True, cause=clause
            )
            if narrowed.is_empty:
                return False

            if dependency not in model.queued:
                model.pending.append(dependency)
                model.queued.add(dependency)

        return True

    def _recheck_preferred_ranges(
        self, model: _PreferredModel[PackageType, VersionType]
    ) -> bool:
        """Check policy refinements introduced after a package was chosen."""
        for package, chosen in model.pins.items():
            final_range = model.required[package]
            if final_range == model.chosen_ranges[package]:
                continue

            constraint = self.constraints.get(package)
            if constraint is not None:
                final_range = final_range & constraint

            self.refresh_provider_hint()
            if self.provider.choose_version(package, final_range) != chosen:
                return False
            if list(self.provider.consume_force_backtrack_targets()):
                return False
            decide.absorb_pending_clauses(self)

        return True

    def _handle_conflict(
        self,
        conflicting_incompatibility: Incompatibility[PackageType, VersionType],
        restart_threshold: int,
        restarts_remaining: int,
    ) -> tuple[PackageType | RootPackage, int, int]:
        """Run conflict resolution, targeted backtrack, and restart phases."""
        from ._search import conflict  # noqa: PLC0415 - only needed for backtracking.

        if self.deferred is not None:
            self.deferred.clear()
        self.stats.conflicts += 1
        self.observer.on_conflict(conflicting_incompatibility)
        learned = conflict.conflict_resolution(self, conflicting_incompatibility)
        # Re-propagate from the learned clause's first package.
        changed_package: PackageType | RootPackage = learned.terms[0].package

        triggering = conflict.maybe_targeted_backtrack(self)
        if triggering is not None:
            changed_package = triggering

        restart_threshold, restarts_remaining, restarted = conflict.maybe_restart(
            self, restart_threshold, restarts_remaining
        )
        if restarted:
            changed_package = ROOT
        return changed_package, restart_threshold, restarts_remaining

    def _decide_next(
        self,
        next_package: PackageType,
        allowed: RangeProtocol[VersionType],
    ) -> PackageType:
        """Run the decision phase for ``next_package``. Return next changed package."""
        chosen_version = self.provider.choose_version(next_package, allowed)
        had_pending = decide.absorb_pending_clauses(self)

        # Provider-driven force back-track. When the provider returns
        # a tentative candidate and queues blockers, jump to the
        # blockers before the candidate is decided.
        force_targets = list(self.provider.consume_force_backtrack_targets())
        if force_targets:
            from ._search import conflict  # noqa: PLC0415 - provider requested backtracking.

            self.priority_epoch += 1
            triggering = conflict.force_targeted_backtrack(self, force_targets)
            if triggering is not None:
                if self.deferred is not None:
                    self.deferred.clear()
                return triggering

        if chosen_version is None:
            decide.record_no_versions(self, next_package, had_pending=had_pending)
            return next_package

        exact_range = self.solution.decide(next_package, chosen_version)
        self.stats.decisions += 1
        self.observer.on_decision(
            next_package, chosen_version, self.solution.decision_level
        )

        dependencies = self.provider.get_dependencies(next_package, chosen_version)
        if dependencies:
            self._record_dependency_clauses(
                next_package, chosen_version, exact_range, dependencies
            )
        return next_package

    def _record_dependency_clauses(
        self,
        package: PackageType,
        version: VersionType,
        exact_range: RangeProtocol[VersionType],
        dependencies: Mapping[PackageType, RangeProtocol[VersionType]],
    ) -> None:
        """Record dependency clauses or reapply their retained refinement causes."""
        widened = self.provider.widen_decision(package, version)
        parent_range = exact_range if widened is None else self.as_term_range(widened)
        record_key = (package, version)
        prior = self._recorded_dependencies.get(record_key)
        if prior is not None and (
            prior.parent_range is parent_range or prior.parent_range == parent_range
        ):
            for clause in prior.refinement_causes:
                dependency = clause.terms[1]
                decide.absorb_redundant_requirement(
                    self, dependency.package, dependency.constraint, clause
                )
            return

        record: _RecordedDependencies[PackageType, VersionType] = _RecordedDependencies(
            parent_range, []
        )
        for dependency_package, supplied_range in dependencies.items():
            dependency_range = self.as_term_range(supplied_range)
            if dependency_package == package:
                if version not in dependency_range:
                    # Keep the whole decision point. A literal requirement can
                    # distinguish equal versions such as 2 and 2.0 within it.
                    excluded = exact_range
                    if widened is not None:
                        outside = parent_range - dependency_range
                        excluded = (
                            outside if exact_range.is_subset(outside) else exact_range
                        )
                    incompat_index.add_incompatibility(
                        self,
                        SelfDependency(package, version, excluded, dependency_range),
                    )
                continue

            incompatibility = Incompatibility(
                [
                    Term(package, parent_range, positive=True),
                    Term(dependency_package, dependency_range, positive=False),
                ],
                cause=IncompatibilityCause.DEPENDENCY,
            )
            incompat_index.add_incompatibility(self, incompatibility)
            record.refinement_causes.append(incompatibility)
            decide.absorb_redundant_requirement(
                self, dependency_package, dependency_range, incompatibility
            )
        self._recorded_dependencies[record_key] = record

    def _build_result(self) -> Solution[PackageType, VersionType]:
        """Build the final result, including only reachable packages.

        Per the PubGrub spec, the solution must not contain extra packages:
        "all selected packages are transitively reachable from the root."
        """
        pins, edges, roots = build_solution_data(
            self.solution.decisions(),
            self.root_package_order,
            self.provider.get_dependencies,
        )
        return Solution(pins=pins, edges=edges, roots=roots)

    def _reset(
        self,
        constraints: _Ranges[PackageType, VersionType] | None,
    ) -> None:
        """Reset solver state for a new resolution."""
        if self.deferred is not None:
            self.deferred.clear()
        self.incompatibilities.clear()
        self.package_to_incompatibilities.clear()
        self.clause_contradicted_by.clear()
        self.unchecked_provider_clauses.clear()
        self.dependency_index.clear()
        self._recorded_dependencies.clear()
        self.solution = PartialSolution(range_type=self.range_type)
        self.stats = ResolverStats()

        self.constraints = constraints or {}
        self.root_package_order.clear()
        self.pending_targeted_backtrack.clear()
        self.tiebreak_cache.clear()
        self.decision_queue.clear()
        self.priority_epoch = 0
        self.relation_cache.clear()
        self.relation_cache_on = True
        self.relation_gate_hits = 0
        self.relation_gate_probes_left = propagate.RELATION_GATE_WINDOW
        self.range_tokens.clear()
        self.range_token_by_id.clear()
        self.interned_ranges.clear()
        self.term_range_by_id.clear()
        self.term_range_keepalive.clear()

        # Re-asked here, so a hook installed since the last resolve is honoured.
        self._hint_ignoring_provider = _provider_with_inherited_hint(self.provider)

    def _add_root_requirements(
        self, requirements: Sequence[RootRequirement[PackageType, VersionType]]
    ) -> None:
        """Decide the virtual root and record each requirement as its dependency."""
        root_package, root_range = self.solution.decide_root(self.root_version)
        self.stats.decisions += 1

        for idx, root in enumerate(requirements):
            term_range = self.as_term_range(root.constraint)
            root_clause: Incompatibility[PackageType, VersionType] = Incompatibility(
                [
                    Term(root_package, root_range, positive=True),
                    Term(root.package, term_range, positive=False),
                ],
                cause=IncompatibilityCause.ROOT,
                origin=root.origin,
            )
            incompat_index.append_incompatibility(self, root_clause)

            # First mention fixes the tiebreak, so naming a package twice
            # does not push its decision later.
            self.root_package_order.setdefault(root.package, (0, idx, ""))
