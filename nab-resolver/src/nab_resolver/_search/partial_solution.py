"""Partial solution: ordered assignment list with decision levels.

The partial solution is a chronological trail of assignments.  Each
assignment constrains a package's allowed versions and is either a
decision (the resolver picks a specific version to try) or a
derivation (a constraint deduced by unit propagation).

Each decision opens a new "decision level".  Backtracking removes
all assignments above a target level, which is cheaper than copying
the entire state on every decision.

Reference: https://github.com/dart-lang/pub/blob/master/doc/solver.md#partial-solution
"""

from __future__ import annotations

__lazy_modules__ = (
    "collections",
    "itertools",
    "nab_resolver.errors",
    "nab_resolver.root",
    "operator",
    "weakref",
)

import operator
from collections import defaultdict
from collections.abc import Mapping
from enum import Enum, auto
from itertools import islice
from typing import TYPE_CHECKING, Final, Generic, TypeVar, cast, overload
from weakref import ref

from .._compat import override
from ..errors import ResolutionInvariantError
from ..ranges import Range
from ..root import ROOT
from ..types import PackageType, RangeFactory, RangeProtocol, VersionType

if TYPE_CHECKING:
    from collections.abc import (
        Callable,
        Hashable,
        ItemsView,
        Iterable,
        Iterator,
        Sequence,
    )
    from collections.abc import Set as AbstractSet
    from typing import Literal, TypeAlias

    from ..types import Incompatibility, Term

    _RangeOperation: TypeAlias = Callable[
        [RangeProtocol[VersionType], RangeProtocol[VersionType]],
        RangeProtocol[VersionType],
    ]


__all__ = [
    "Assignment",
    "PartialSolution",
]


# An entry in the range-algebra memo pins both of its operands, so this cap
# bounds what the memo retains, not just how large it gets.  It sits below
# what a large resolve fills, trading a little hit rate for a memo that clears
# instead of holding every operand to the end.
RANGE_OP_MEMO_MAX = 2_048


class _SnapshotState(Enum):
    """Distinguish an uncaptured key from one absent when the snapshot was taken."""

    UNSET = auto()
    ABSENT = auto()


_UNSET: Final[Literal[_SnapshotState.UNSET]] = _SnapshotState.UNSET
_ABSENT: Final[Literal[_SnapshotState.ABSENT]] = _SnapshotState.ABSENT

_SnapshotValue = TypeVar("_SnapshotValue")
_Fallback = TypeVar("_Fallback")


class _Snapshot(Mapping[PackageType, _SnapshotValue]):
    """A read-only view of one of the solution's maps, pinned to one moment.

    Reads fall through to the live map, so nothing is copied up front.
    Before the solution changes a package's entry it calls :meth:`freeze`,
    which records the value this view has to keep.
    """

    __slots__ = ("__weakref__", "_live", "_shadow", "_size", "_start")

    def __init__(self, live: dict[PackageType, _SnapshotValue]) -> None:
        self._live: dict[PackageType, _SnapshotValue] = live
        self._size = len(live)
        self._shadow: dict[
            PackageType, _SnapshotValue | Literal[_SnapshotState.ABSENT]
        ] = {}
        self._start = 0

        # The initial root decision leads both maps for the life of the solve.
        # Exclude that entry from iteration and keep lookups on the shadow path.
        if live:
            first = next(iter(live))
            if first is ROOT:
                self._start = 1
                self._shadow[first] = _ABSENT

    def freeze(self, package: PackageType) -> None:
        """Keep the package's current value before the live map moves on."""
        if package not in self._shadow:
            self._shadow[package] = self._live.get(package, _ABSENT)

    def detach(self) -> None:
        """Take a copy of the live map, so later changes need no freezing.

        Backtracking rewrites most of the map at once, where one copy beats
        recording each package on its way out.
        """
        self._live = self._frozen_map()
        self._shadow = {}
        self._size -= self._start
        self._start = 0

    def _frozen_map(self) -> dict[PackageType, _SnapshotValue]:
        """Copy the original entries in insertion order."""
        frozen = self._live.copy()
        for package, value in self._shadow.items():
            if value is _ABSENT:
                frozen.pop(package, None)
            else:
                frozen[package] = value
        return frozen

    @override
    def __getitem__(self, package: PackageType) -> _SnapshotValue:
        frozen = self._shadow.get(package, _UNSET)
        if frozen is _UNSET:
            return self._live[package]
        if frozen is _ABSENT:
            raise KeyError(package)
        return frozen

    # A mapping accepts lookups by any key, including keys of another type.
    @overload
    def get(self, package: object, /) -> _SnapshotValue | None: ...
    @overload
    def get(
        self, package: object, /, default: _SnapshotValue | _Fallback
    ) -> _SnapshotValue | _Fallback: ...
    @override
    def get(
        self, package: object, /, default: _SnapshotValue | _Fallback | None = None
    ) -> _SnapshotValue | _Fallback | None:
        """Return the package's value as of the snapshot, else ``default``.

        A missing package is common during lookahead. The inherited
        ``Mapping.get`` raises and catches ``KeyError`` on each miss.
        """
        # Some Mapping stubs accept any lookup key, while dict.get asks for
        # the package type. Both dictionaries only read this key.
        key = cast("PackageType", package)
        frozen = self._shadow.get(key, _UNSET)
        if frozen is _UNSET:
            return self._live.get(key, default)
        if frozen is _ABSENT:
            return default
        return frozen

    @override
    def __contains__(self, package: object) -> bool:
        if package in self._shadow:
            # A decision for version zero still counts as present.
            return self.get(package, _ABSENT) is not _ABSENT

        return package in self._live

    @override
    def __iter__(self) -> Iterator[PackageType]:
        """Iterate over the keys present when the snapshot was taken."""
        # New keys are appended until backtracking detaches the map. Copy its
        # original prefix so the iterator can outlive the next assignment.
        return iter(tuple(islice(self._live, self._start, self._size)))

    @override
    def items(self) -> ItemsView[PackageType, _SnapshotValue]:
        """Keep the entries stable while an iterator is suspended between decisions."""
        return self._frozen_map().items()

    @override
    def __len__(self) -> int:
        return self._size - self._start


def _take_snapshot(
    live: dict[PackageType, _SnapshotValue],
    holders: list[ref[_Snapshot[PackageType, _SnapshotValue]]],
) -> _Snapshot[PackageType, _SnapshotValue]:
    """Snapshot ``live`` and hold a weak reference to it in ``holders``.

    Entries whose snapshot the caller has since released are dropped on the way.
    """
    snapshot = _Snapshot(live)
    holders[:] = [holder for holder in holders if holder() is not None]
    holders.append(ref(snapshot))
    return snapshot


def _detach_snapshots(
    holders: list[ref[_Snapshot[PackageType, _SnapshotValue]]],
) -> None:
    """Detach every outstanding snapshot from the map it reads through."""
    for holder in holders:
        snapshot = holder()
        if snapshot is not None:
            snapshot.detach()

    # Detached snapshots own their maps and need no further updates.
    holders.clear()


# Every field in declaration order.  ``__slots__`` holds the same names sorted,
# so equality, the repr and ``__match_args__`` read this one instead.
_ASSIGNMENT_FIELDS: Final = (
    "package",
    "accumulated_range",
    "decision_level",
    "is_decision",
    "trail_index",
    "version",
    "cause",
    "positive",
    "cum_positive",
    "cum_negative",
)


class Assignment(Generic[PackageType, VersionType]):
    """A single entry in the partial solution trail."""

    __slots__ = (
        "accumulated_range",
        "cause",
        "cum_negative",
        "cum_positive",
        "decision_level",
        "is_decision",
        "package",
        "positive",
        "trail_index",
        "version",
    )

    __match_args__ = _ASSIGNMENT_FIELDS

    package: PackageType
    """Which package this assignment constrains."""

    accumulated_range: RangeProtocol[VersionType]
    """The cumulative range for this package at the time of assignment."""

    decision_level: int
    """The decision depth when this assignment was made."""

    is_decision: bool
    """True if this is a version choice; False if derived by propagation."""

    trail_index: int
    """Chronological position in the assignment trail."""

    version: VersionType | None
    """The chosen version (only set for decisions)."""

    cause: Incompatibility[PackageType, VersionType] | None
    """The incompatibility that forced this derivation (only for derivations)."""

    positive: bool
    """Whether this constrains the package positively or negatively."""

    cum_positive: RangeProtocol[VersionType] | None
    """Latest positive accumulated range for the package as of this entry."""

    cum_negative: RangeProtocol[VersionType] | None
    """Latest negative accumulated range for the package as of this entry."""

    def __init__(  # noqa: PLR0913, PLR0917 - one parameter per field
        self,
        package: PackageType,
        accumulated_range: RangeProtocol[VersionType],
        decision_level: int,
        is_decision: bool,  # noqa: FBT001
        trail_index: int = 0,
        version: VersionType | None = None,
        cause: Incompatibility[PackageType, VersionType] | None = None,
        positive: bool = True,  # noqa: FBT001, FBT002
        cum_positive: RangeProtocol[VersionType] | None = None,
        cum_negative: RangeProtocol[VersionType] | None = None,
    ) -> None:
        """Record one trail entry."""
        self.package = package
        self.accumulated_range = accumulated_range
        self.decision_level = decision_level
        self.is_decision = is_decision

        self.trail_index = trail_index
        self.version = version
        self.cause = cause
        self.positive = positive
        self.cum_positive = cum_positive
        self.cum_negative = cum_negative

    @override
    def __eq__(self, other: object) -> bool:
        """Compare every field."""
        if not isinstance(other, Assignment):
            return NotImplemented
        return tuple(getattr(self, name) for name in _ASSIGNMENT_FIELDS) == tuple(
            getattr(other, name) for name in _ASSIGNMENT_FIELDS
        )

    __hash__ = None  # type: ignore[assignment]

    @override
    def __repr__(self) -> str:
        """Return a debug representation, fields in declaration order."""
        fields = ", ".join(
            f"{name}={getattr(self, name)!r}" for name in _ASSIGNMENT_FIELDS
        )
        return f"{type(self).__qualname__}({fields})"


class PartialSolution(Generic[PackageType, VersionType]):
    """Tracks the resolver's current partial solution as a decision trail.

    This is the PubGrub equivalent of a SAT solver's assignment trail.
    Unit propagation reads the trail, package index and effective ranges
    directly. The partial solution maintains all three together.
    """

    def __init__(
        self,
        range_type: type[RangeFactory[VersionType]] = Range,
        *,
        contradiction_epoch: int = 0,
    ) -> None:
        """Initialize an empty partial solution.

        ``contradiction_epoch`` carries on from a solution this one replaces,
        so a stamp taken against the old trail cannot look current against the
        new one.
        """
        self._contradiction_epoch = contradiction_epoch
        self._range_type = range_type
        self.assignments: list[Assignment[PackageType, VersionType]] = []
        self._decision_level = 0
        self._positive_ranges: dict[PackageType, RangeProtocol[VersionType]] = {}
        self._negative_ranges: dict[PackageType, RangeProtocol[VersionType]] = {}
        self._decided_versions: dict[PackageType, VersionType] = {}

        # Incrementally maintained as set(positive) - set(decided).
        self._undecided: set[PackageType] = set()
        # The decision queue can visit this member directly on a one-key refresh.
        self.last_required_package: PackageType | None = None

        # Packages whose effective range or decided state moved since the last
        # drain.
        self._changed: set[PackageType] = set()

        # Memoises positive - negative per package.
        self.effective_range_cache: dict[PackageType, RangeProtocol[VersionType]] = {}

        # Per-package index of trail entries; lets satisfier() avoid the full scan.
        self.assignments_by_package: defaultdict[
            PackageType, list[Assignment[PackageType, VersionType]]
        ] = defaultdict(list)

        # Weak references to the snapshots still outstanding.
        self._range_snapshots: list[
            ref[_Snapshot[PackageType, RangeProtocol[VersionType]]]
        ] = []
        self._decision_snapshots: list[ref[_Snapshot[PackageType, VersionType]]] = []

        # Results of the range algebra the trail replays, keyed by operand
        # identity.  A key is only sound while both its operands are alive, so
        # the list beside the memo holds them and the two clear together.
        self._range_ops: dict[
            tuple[int, int, _RangeOperation[VersionType]], RangeProtocol[VersionType]
        ] = {}
        self._range_op_operands: list[RangeProtocol[VersionType]] = []

    @property
    def decision_level(self) -> int:
        """Return the current decision depth."""
        return self._decision_level

    @property
    def contradiction_epoch(self) -> int:
        """Return the epoch a contradicted term stays contradicted for.

        It advances on any assignment that empties a package's range: an empty
        range is both a subset of and disjoint from every constraint, so terms
        on that package stop reading as contradicted.  A rollback leaves it
        alone, because a stamp names the trail entry that contradicted its
        clause, and removing that entry already retires the stamp.
        """
        return self._contradiction_epoch

    @property
    def trail_length(self) -> int:
        """Return the number of assignments currently on the trail."""
        return len(self.assignments)

    def assignments_for(
        self, package: PackageType
    ) -> Sequence[Assignment[PackageType, VersionType]]:
        """Return the chronological assignment trail for ``package``.

        Read-only view; callers must not mutate the result.
        """
        entries = self.assignments_by_package.get(package)
        if entries is None:
            return ()
        return entries

    def _combine(
        self,
        op: _RangeOperation[VersionType],
        left: RangeProtocol[VersionType],
        right: RangeProtocol[VersionType],
    ) -> RangeProtocol[VersionType]:
        """Apply ``op`` to two ranges, reusing the result for a repeated pair.

        Backtracking replays the trail from the same stored range objects, so
        the same operands recur and the memo returns the object the first pass
        built.  Reuse preserves the value because :class:`RangeProtocol`
        requires immutable ranges.
        """
        key = (id(left), id(right), op)
        memo = self._range_ops
        hit = memo.get(key)
        if hit is not None:
            return hit

        result: RangeProtocol[VersionType] = op(left, right)
        if len(memo) >= RANGE_OP_MEMO_MAX:
            memo.clear()
            self._range_op_operands.clear()
        memo[key] = result
        self._range_op_operands.append(left)
        self._range_op_operands.append(right)
        return result

    @overload
    def get(
        self, package: PackageType, default: None = None
    ) -> RangeProtocol[VersionType] | None: ...
    @overload
    def get(
        self, package: PackageType, default: RangeProtocol[VersionType]
    ) -> RangeProtocol[VersionType]: ...
    def get(
        self, package: PackageType, default: RangeProtocol[VersionType] | None = None
    ) -> RangeProtocol[VersionType] | None:
        """Get the combined allowed range for a package, or the default if unassigned.

        Computes ``positive - negative``, cached per package.
        """
        cached = self.effective_range_cache.get(package)
        if cached is not None:
            return cached

        # Backtracking invalidates the cache but retains the surviving trail prefix.
        entries = self.assignments_for(package)
        if not entries:
            return default

        effective = self._range_at(entries[-1])
        self.effective_range_cache[package] = effective
        return effective

    def _range_at(
        self, assignment: Assignment[PackageType, VersionType]
    ) -> RangeProtocol[VersionType]:
        """Recover the effective range when this assignment was recorded."""
        positive = assignment.cum_positive
        negative = assignment.cum_negative
        if positive is None:
            if negative is None:
                msg = (
                    f"assignment {assignment.trail_index} for {assignment.package!r} "
                    "has no recorded range"
                )
                raise ResolutionInvariantError(msg)
            return ~negative

        if negative is None:
            return positive
        return self._combine(operator.sub, positive, negative)

    def _record_assignment(
        self, assignment: Assignment[PackageType, VersionType]
    ) -> RangeProtocol[VersionType]:
        """Index the trail entry and make its effective range current."""
        package = assignment.package
        effective = self._range_at(assignment)
        self.assignments.append(assignment)
        self.assignments_by_package[package].append(assignment)

        self.effective_range_cache[package] = effective
        self._changed.add(package)
        if effective.is_empty:
            self._contradiction_epoch += 1
        return effective

    def decide_root(
        self, version: Hashable
    ) -> tuple[PackageType, RangeProtocol[VersionType]]:
        """Open level one with the virtual root and return its clause inputs."""
        # Only the root can use a key and version outside the provider's
        # domain. It stays decided and both kinds of snapshot omit it.
        root = cast("PackageType", ROOT)
        return root, self.decide(root, cast("VersionType", version))

    def decide(
        self, package: PackageType, version: VersionType
    ) -> RangeProtocol[VersionType]:
        """Record a decision and return the exact range stored for it."""
        self._decision_level += 1
        exact_range = self._range_type.singleton(version)

        self._freeze_ranges(package)
        self._freeze_decisions(package)
        self._positive_ranges[package] = exact_range
        self._decided_versions[package] = version
        self._undecided.discard(package)

        assignment: Assignment[PackageType, VersionType] = Assignment(
            package=package,
            accumulated_range=exact_range,
            decision_level=self._decision_level,
            is_decision=True,
            trail_index=len(self.assignments),
            version=version,
            positive=True,
            cum_positive=exact_range,
            cum_negative=self._negative_ranges.get(package),
        )
        self._record_assignment(assignment)
        return exact_range

    def derive(
        self,
        package: PackageType,
        constraint: RangeProtocol[VersionType],
        *,
        positive: bool,
        cause: Incompatibility[PackageType, VersionType],
    ) -> RangeProtocol[VersionType]:
        """Record a derivation from unit propagation.

        A package's first derivation of a sign has nothing to fold into, so it
        records ``constraint`` itself.

        Return the newly computed effective range, including any exclusions.

        See: https://github.com/dart-lang/pub/blob/master/doc/solver.md#unit-propagation
        """
        if positive:
            # Positive derivation narrows the package's allowed range.
            current = self._positive_ranges.get(package)
            new_range = (
                constraint
                if current is None
                else self._combine(operator.and_, current, constraint)
            )
            self._freeze_ranges(package)
            self._positive_ranges[package] = new_range
            if current is None:
                self._undecided.add(package)
                self.last_required_package = package
        else:
            # Negative derivation accumulates excluded versions.
            excluded = self._negative_ranges.get(package)
            new_range = (
                constraint
                if excluded is None
                else self._combine(operator.or_, excluded, constraint)
            )
            self._negative_ranges[package] = new_range

        assignment = Assignment(
            package=package,
            accumulated_range=new_range,
            decision_level=self._decision_level,
            is_decision=False,
            trail_index=len(self.assignments),
            cause=cause,
            positive=positive,
            cum_positive=self._positive_ranges.get(package),
            cum_negative=self._negative_ranges.get(package),
        )
        return self._record_assignment(assignment)

    def backtrack(self, target_level: int) -> None:
        """Remove all assignments above target_level.

        Non-chronological backjumping: skips past irrelevant decision levels
        directly to the cause of the conflict.  A package that loses entries is
        rebuilt from its last survivor, which already carries that package's
        ``cum_positive`` and ``cum_negative``.
        See: https://github.com/dart-lang/pub/blob/master/doc/solver.md#conflict-resolution
        """
        self.last_required_package = None
        _detach_snapshots(self._range_snapshots)
        _detach_snapshots(self._decision_snapshots)

        self._decision_level = target_level
        if not self.assignments or self.assignments[-1].decision_level <= target_level:
            return

        # Trail levels never decrease, so removed assignments form a suffix.
        changed_packages: dict[PackageType, None] = {}
        assignments = self.assignments
        while assignments and assignments[-1].decision_level > target_level:
            changed_packages[assignments.pop().package] = None

        # Untouched packages keep their cached state.
        self._changed.update(changed_packages)
        for package in changed_packages:
            self.effective_range_cache.pop(package, None)
            entries = self.assignments_by_package[package]
            if entries[0].decision_level > target_level:
                entries.clear()
                del self.assignments_by_package[package]
                self._positive_ranges.pop(package, None)
                self._negative_ranges.pop(package, None)
                self._decided_versions.pop(package, None)
                self._undecided.discard(package)
            else:
                decision_popped = False
                while entries[-1].decision_level > target_level:
                    if entries.pop().is_decision:
                        decision_popped = True
                self._update_package_state_after_backtrack(
                    package, entries, decision_popped=decision_popped
                )

    def _update_package_state_after_backtrack(
        self,
        package: PackageType,
        entries: list[Assignment[PackageType, VersionType]],
        *,
        decision_popped: bool,
    ) -> None:
        """Restore a package's state from its last surviving entry.

        ``decide`` and ``derive`` stamp each entry with the package's positive
        and negative ranges as of that entry, and a backtrack keeps a prefix of
        the entries, so the last survivor already carries both.  A package holds
        at most one decision at a time, so its decided version stands unless the
        pop reached the decision itself.
        """
        tail = entries[-1]
        last_pos = tail.cum_positive
        last_neg = tail.cum_negative

        if last_pos is None:
            self._positive_ranges.pop(package, None)
        else:
            self._positive_ranges[package] = last_pos

        if last_neg is None:
            self._negative_ranges.pop(package, None)
        else:
            self._negative_ranges[package] = last_neg

        if decision_popped:
            self._decided_versions.pop(package, None)

        if last_pos is not None and package not in self._decided_versions:
            self._undecided.add(package)
        else:
            self._undecided.discard(package)

    def decisions(self) -> Mapping[PackageType, VersionType]:
        """Return the provider's selected packages and their versions.

        Read-only, and pinned: later decisions and backtracking do not reach it.
        """
        return _take_snapshot(self._decided_versions, self._decision_snapshots)

    def _freeze_decisions(self, package: PackageType) -> None:
        """Preserve the package's decided version in outstanding snapshots."""
        for holder in self._decision_snapshots:
            snapshot = holder()
            if snapshot is not None:
                snapshot.freeze(package)

    def _freeze_ranges(self, package: PackageType) -> None:
        """Preserve the package's positive range in outstanding snapshots."""
        for holder in self._range_snapshots:
            snapshot = holder()
            if snapshot is not None:
                snapshot.freeze(package)

    def mark_for_rescan(self, packages: Iterable[PackageType]) -> None:
        """Include new provider information in the next decision scan."""
        self._changed.update(packages)

    def take_changed_packages(self) -> set[PackageType]:
        """Return the packages that need another decision scan, then reset.

        This includes changes to effective ranges, decisions and provider
        priorities since the last call, including changes during backtracking.
        """
        changed = self._changed
        self._changed = set()
        return changed

    def undecided_packages(self) -> AbstractSet[PackageType]:
        """Return packages with positive constraints but no decision yet.

        Packages with only negative derivations (learned exclusions) are not
        yet known to be required.  This is the live set, not a copy: callers
        must not mutate it, and the solution must not change while one iterates
        it.
        """
        return self._undecided

    def has_positive_constraint(self, package: PackageType) -> bool:
        """Return True if the package has a positive constraint or decision."""
        return package in self._positive_ranges or package in self._decided_versions

    def positive_ranges(self) -> Mapping[PackageType, RangeProtocol[VersionType]]:
        """Return each provider package's positive range.

        Read-only, and pinned: later derivations and backtracking do not reach it.
        """
        return _take_snapshot(self._positive_ranges, self._range_snapshots)

    def positive_range(self, package: PackageType) -> RangeProtocol[VersionType] | None:
        """Return the package's accumulated positive range, or None if unset."""
        return self._positive_ranges.get(package)

    def _satisfied_at(
        self,
        assignment: Assignment[PackageType, VersionType],
        term: Term[PackageType, VersionType],
        *,
        is_positive: bool,
    ) -> bool:
        """Whether the trail up to and including ``assignment`` satisfies term.

        Positive terms need a positive assignment first; negatives alone
        only exclude versions.
        """
        if is_positive and assignment.cum_positive is None:
            return False
        return term.satisfies(self._range_at(assignment))

    def satisfier(
        self, term: Term[PackageType, VersionType]
    ) -> Assignment[PackageType, VersionType] | None:
        """Find the earliest assignment that causes the term to be satisfied.

        The effective range only narrows along the trail, so ``term.satisfies``
        is monotonic: once an entry satisfies the term, every later one does
        too.  That lets a binary search replace the linear scan.
        See: https://github.com/dart-lang/pub/blob/master/doc/solver.md#conflict-resolution
        """
        entries = self.assignments_by_package.get(term.package, ())
        count = len(entries)
        if count == 0:
            return None

        is_positive = term.is_positive()
        if not self._satisfied_at(entries[count - 1], term, is_positive=is_positive):
            return None

        low, high = 0, count - 1
        while low < high:
            mid = (low + high) // 2
            if self._satisfied_at(entries[mid], term, is_positive=is_positive):
                high = mid
            else:
                low = mid + 1
        return entries[low]
