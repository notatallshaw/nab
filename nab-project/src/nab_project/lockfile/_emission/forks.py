"""Project package selection conditions across conflict forks."""

from __future__ import annotations

__lazy_modules__ = (
    "collections",
    "itertools",
    "nab_project.lockfile._emission.markers",
)

from collections import defaultdict
from itertools import product
from typing import TYPE_CHECKING, TypeAlias

from nab_candidates.records import Record

from .markers import (
    GatedMarker,
    env_disjunction,
    parsed_marker,
    selection_marker,
    with_gate,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from collections.abc import Set as AbstractSet

    from packaging.markers import Marker

    from ..model import PinShape, TargetLock

    PinGroup: TypeAlias = tuple[PinShape, list[str]]


# A hashable environment (see env_signatures), a set of (kind, name)
# selection members, and the key a fork is indexed under.
EnvSignature: TypeAlias = "tuple[tuple[str, str], ...]"
_Members: TypeAlias = "frozenset[tuple[str, str]]"
_ForkKey: TypeAlias = "tuple[EnvSignature, _Members]"
_PeerLookupKey: TypeAlias = "tuple[EnvSignature, _Members, tuple[int, ...]]"

_NO_MEMBERS: _Members = frozenset()
_PROJECTION_CACHE_MIN_UNITS = 1_024
_PROJECTION_CACHE_UNITS_PER_FORK = 8
# Table entries, tuple keys and record fields receive conservative reference allowances.
_PEER_CACHE_FIXED_UNITS = 12
_CONDITION_CACHE_FIXED_UNITS = 6


class ForkAxes(Record):
    """The declared conflict sets a lock's forks vary along.

    ``exclusion_groups`` are the ``(kind, name)`` member sets an install
    context may activate at most one member of, restricted to the members
    the resolve forked over (:func:`forked_exclusion_groups`).  ``forks``
    indexes every target by its environment and its selection, which is how
    :func:`_project_fork` walks one set's members with the other sets
    held fixed.  ``markers`` is each fork's environment-free selection condition,
    which does not vary by package. The next mapping records each fork's
    :attr:`~nab_project.lockfile.model.TargetLock.package_gates` as sets.
    ``env_rows`` is the values the declared environments pin, or ``None``
    when the factoring has no table to read (:func:`_emission_scope`).
    """

    __match_args__ = (
        "exclusion_groups",
        "forks",
        "targets",
        "env_signatures",
        "markers",
        "gates",
        "env_rows",
        "target_environments",
    )
    __slots__ = (*__match_args__, "environment_markers")

    exclusion_groups: tuple[AbstractSet[tuple[str, str]], ...]
    forks: Mapping[_ForkKey, str]
    targets: Mapping[str, TargetLock]
    env_signatures: Mapping[str, EnvSignature]
    markers: Mapping[str, str]
    gates: Mapping[tuple[str, str], _Members]
    env_rows: tuple[Mapping[str, str], ...] | None
    environment_markers: dict[tuple[str, ...], Marker]
    target_environments: Mapping[str, str] | None

    def __init__(
        self,
        exclusion_groups: tuple[AbstractSet[tuple[str, str]], ...],
        forks: Mapping[_ForkKey, str],
        targets: Mapping[str, TargetLock],
        env_signatures: Mapping[str, EnvSignature],
        markers: Mapping[str, str],
        gates: Mapping[tuple[str, str], _Members],
        env_rows: tuple[Mapping[str, str], ...] | None,
        target_environments: Mapping[str, str] | None = None,
    ) -> None:
        self.exclusion_groups = exclusion_groups
        self.forks = forks
        self.targets = targets
        self.env_signatures = env_signatures
        self.markers = markers
        self.gates = gates
        self.env_rows = env_rows
        self.target_environments = target_environments
        self.environment_markers = {}

    def environment_marker(self, labels: Sequence[str]) -> Marker:
        """Reuse a validated environment marker within this emission."""
        key = tuple(labels)
        try:
            return self.environment_markers[key]
        except KeyError:
            if self.target_environments is None:
                texts = [
                    self.targets[label].target.environment_marker_string
                    for label in labels
                ]
            else:
                texts = [self.target_environments[label] for label in labels]
            marker = env_disjunction(texts, self.env_rows)
            self.environment_markers[key] = marker
            return marker


class _Projection(Record):
    """One package's marker shape at one fork.

    ``dropped`` are the selection members whose clauses fall away. The
    membership condition stands in for the fork's own clauses
    once they do (:func:`_merged_fork_gate`).
    """

    __slots__ = __match_args__ = ("dropped", "gate")

    dropped: _Members
    gate: _Members

    def __init__(self, dropped: _Members, gate: _Members) -> None:
        self.dropped = dropped
        self.gate = gate


class _ProjectionPeers:
    """Fork labels and the conflict members varied by one projection candidate."""

    __slots__ = ("erased", "labels", "retained")

    def __init__(self, erased: _Members, labels: tuple[str, ...]) -> None:
        self.erased = erased
        self.labels = labels
        self.retained = False


class _ProjectionMemo:
    """Reuse peer lookups and conditions within a bound on retained references."""

    __slots__ = ("axes", "conditions", "member_axes", "peer_cache", "remaining")

    def __init__(self, axes: ForkAxes, budget: int) -> None:
        self.axes = axes
        self.remaining = budget
        self.peer_cache: dict[_PeerLookupKey, _ProjectionPeers | None] = {}
        self.conditions: dict[tuple[str, _ProjectionPeers], _Members | None] = {}
        self.member_axes: tuple[tuple[tuple[str, str], ...], ...] | None = None

        units = len(axes.exclusion_groups) + sum(
            len(group) for group in axes.exclusion_groups
        )
        if self._reserve(units):
            self.member_axes = tuple(
                tuple(sorted(group)) for group in axes.exclusion_groups
            )

    def _reserve(self, units: int) -> bool:
        """Account for retained containers and their member or peer references."""
        if units > self.remaining:
            return False

        self.remaining -= units
        return True

    def peers(
        self,
        signature: EnvSignature,
        held: _Members,
        groups: tuple[int, ...],
        erased: _Members,
    ) -> _ProjectionPeers | None:
        """Return all candidate peers, or None if any point lacks a fork."""
        key = (signature, held, groups)
        if key in self.peer_cache:
            return self.peer_cache[key]

        members = self.member_axes
        choices = (
            (tuple(sorted(self.axes.exclusion_groups[index])) for index in groups)
            if members is None
            else (members[index] for index in groups)
        )
        units = _PEER_CACHE_FIXED_UNITS + len(held) + len(groups) + len(erased)
        labels = []
        for swap in product(*choices):
            label = self.axes.forks.get((signature, held | frozenset(swap)))
            if label is None:
                if self._reserve(units):
                    self.peer_cache[key] = None
                return None
            labels.append(label)

        peers = _ProjectionPeers(erased, tuple(labels))
        if self._reserve(units + len(labels)):
            peers.retained = True
            self.peer_cache[key] = peers
        return peers

    def condition(self, name: str, peers: _ProjectionPeers) -> _Members | None:
        """Return the package's common condition across these peer forks."""
        key = (name, peers)
        if peers.retained and key in self.conditions:
            return self.conditions[key]

        result = _merged_fork_gate(self.axes, name, peers.labels, peers.erased)
        # Condition keys retain this record, so its payload must already be counted.
        if peers.retained and self._reserve(
            _CONDITION_CACHE_FIXED_UNITS + len(result or ())
        ):
            self.conditions[key] = result
        return result


def fork_index(
    targets: Mapping[str, TargetLock],
    env_signatures: Mapping[str, EnvSignature],
) -> dict[_ForkKey, str]:
    """Index every target by its environment and its selection.

    A conflict-forked environment holds one target per point of the
    cartesian product across the engaged sets, so this is the lookup that
    answers "which fork agrees with this one everywhere but here".
    """
    return {
        (env_signatures[label], frozenset(lock.target.selection)): label
        for label, lock in targets.items()
    }


def forked_exclusion_groups(
    exclusion_groups: Sequence[AbstractSet[tuple[str, str]]],
    targets: Mapping[str, TargetLock],
) -> tuple[AbstractSet[tuple[str, str]], ...]:
    """Restrict each declared conflict set to the members a fork selects.

    A set forks only over the members the run selected, so a declared
    member the selection omits has no fork for :func:`_project_fork` to
    swap in and no place in the lock's ``extras`` or ``dependency-groups``
    arrays for an install context to activate.
    """
    forked = frozenset(
        member for lock in targets.values() for member in lock.target.selection
    )
    return tuple(group & forked for group in exclusion_groups)


def build_marker(
    name: str,
    labels: Sequence[str],
    env_fork_counts: Mapping[tuple[tuple[str, str], ...], int],
    env_base_names: Mapping[tuple[tuple[str, str], ...], frozenset[str]],
    axes: ForkAxes,
    projections: Mapping[tuple[str, str], _Projection],
) -> tuple[GatedMarker, ...]:
    """Return markers for ``labels``, split by membership condition.

    For each environment the package appears in, the contribution is
    the membership-free env-only marker when the package is present in
    every fork of that env AND ``env_base_names`` lists it as a base
    dep there; otherwise the contribution is the OR of the per-fork
    membership-carrying markers.  The result is the OR of those
    contributions, or ``None`` when the package covers every target
    AND every env collapsed to its env-only marker, which is every
    package of a single-target lock.

    A dep required by every member of an ``at-most-one`` set but not
    by the base is absent from ``env_base_names``, so it keeps the
    membership OR and does not install when no member is selected.
    An environment with no base-name set (no conflict fork ran) adds no
    membership condition.

    A membership contribution carries the fork's positive selection AND
    the negation of every co-member of the conflict sets it selects from
    (``"cpu" in extras and "gpu" not in extras``), so the forks are
    mutually exclusive in the marker itself: a PEP 751 consumer that never
    reads ``[tool.nab].conflicts`` still installs at most one fork.  See
    :func:`selection_marker`.

    The selection is projected per package first: a conflict set the
    package does not vary over contributes no clause, so with two sets
    engaged a dep reached through one of them names only that one and
    still installs for a selection that leaves the other set empty.  See
    :func:`fork_projections`.  The projection makes several forks render
    the same contribution, which is emitted once.

    A package carries selectors from every install context reaching it
    (see :attr:`~nab_project.lockfile.model.TargetLock.package_gates`), joined
    by ``and`` onto each contribution. No extra condition is needed when
    the fork marker already asserts a selector. An env collapses only
    when its forks agree on the rest. The collapsed entry carries their
    union, so a package reached through its own member in one fork and a
    non-conflicting extra in another installs for either. When it covers
    every target, every env collapsed, and every env selects it the same
    way, the env clauses are dropped and the selection stands alone: a
    selection is a property of the install context, not of the platform,
    so ``"cli" in extras`` needs no platform clause.
    """
    targets = axes.targets
    by_env: defaultdict[tuple[tuple[str, str], ...], list[str]] = defaultdict(list)
    for label in labels:
        by_env[axes.env_signatures[label]].append(label)

    gates = {label: targets[label].package_gates.get(name, ()) for label in labels}

    # The package is unconditional only when it covers every target AND
    # every environment collapsed to its env-only marker. A member-only
    # dep present in all forks of an env keeps the membership OR, so it
    # is not unconditional even at full coverage.
    labels_by_gate: defaultdict[tuple[tuple[str, str], ...], list[str]] = defaultdict(
        list
    )
    labels_by_condition: defaultdict[str, list[str]] = defaultdict(list)
    unconditional = len(labels) >= len(targets)
    for signature, env_labels in by_env.items():
        is_base = _is_base(name, signature, env_fork_counts, env_base_names)
        agreed_gate = (
            len({_shared_gate(targets[label], gates[label]) for label in env_labels})
            == 1
        )

        collapses = len(env_labels) >= env_fork_counts[signature] and is_base

        if collapses and agreed_gate:
            merged = _merge_gates(gates[label] for label in env_labels)
            labels_by_gate[merged].append(env_labels[0])
            continue

        # Forks with different conditions agree on what they share,
        # and a base dep is present in all of them, so the shared part
        # holds whichever fork the install context picks, including none.
        if collapses:
            shared = _common_gate(gates[label] for label in env_labels)
            if shared:
                labels_by_gate[shared].append(env_labels[0])

        for label, condition in _fork_contributions(
            axes, projections, name, env_labels
        ):
            labels_by_condition[condition].append(label)
        unconditional = False

    # At full coverage, an agreed selector needs no environment clause.
    if unconditional and len(labels_by_gate) == 1:
        gate, env_labels = next(iter(labels_by_gate.items()))
        # Omitted clauses still need their original marker validation.
        axes.environment_marker(env_labels)
        return (GatedMarker(None, gate),)

    parts = tuple(
        GatedMarker(axes.environment_marker(env_labels), gate)
        for gate, env_labels in labels_by_gate.items()
    )
    parts += tuple(
        GatedMarker(
            axes.environment_marker(env_labels),
            (),
            parsed_marker(condition) if condition else None,
        )
        for condition, env_labels in labels_by_condition.items()
    )
    return parts


def _fork_contributions(
    axes: ForkAxes,
    projections: Mapping[tuple[str, str], _Projection],
    name: str,
    env_labels: Sequence[str],
) -> list[tuple[str, str]]:
    """Pair each projected selection condition with its contributing environment."""
    contributions: list[tuple[str, str]] = []
    for label in env_labels:
        target = axes.targets[label].target
        projection = projections[name, label]
        text = (
            axes.markers[label]
            if not projection.dropped
            else selection_marker(target, axes.exclusion_groups, projection.dropped)
        )
        kept = frozenset(target.selection) - projection.dropped
        condition = with_gate(text, _fork_gate(kept, projection.gate))
        contributions.append((label, condition))
    return contributions


def fork_projections(
    axes: ForkAxes,
    pin_groups: Mapping[str, Sequence[PinGroup]],
    env_fork_counts: Mapping[EnvSignature, int],
    env_base_names: Mapping[EnvSignature, frozenset[str]],
) -> dict[tuple[str, str], _Projection]:
    """Return, per (package, fork), the selection clauses its marker can drop.

    Every fork starts free to drop its whole selection and
    :func:`_project_fork` keeps only what the fork space justifies.  The
    dependency edges then narrow it: an entry that fires where one of its
    own dependencies does not is a lock that cannot be installed, so a
    package keeps every member its dependencies at that fork keep.  The
    allowances only shrink, so the loop settles.
    """
    same_pin: dict[tuple[str, str], frozenset[str]] = {}
    edges: dict[tuple[str, str], frozenset[str]] = {}
    for name, groups in pin_groups.items():
        for _, labels in groups:
            group = frozenset(labels)
            declared = frozenset(
                dep
                for peer in labels
                for dep in axes.targets[peer].dependencies.get(name, ())
            )
            for label in labels:
                same_pin[name, label] = group
                edges[name, label] = declared

    limits = {key: frozenset(axes.targets[key[1]].target.selection) for key in same_pin}
    projections: dict[tuple[str, str], _Projection] = {}
    memo = _ProjectionMemo(
        axes,
        max(
            _PROJECTION_CACHE_MIN_UNITS,
            _PROJECTION_CACHE_UNITS_PER_FORK * len(axes.targets),
        ),
    )
    dependents: dict[tuple[str, str], set[tuple[str, str]]] | None = None
    stale = set(same_pin)
    while stale:
        changed: set[tuple[str, str]] = set()
        for name, label in stale:
            key = (name, label)
            previous = projections[key] if dependents is not None else None
            current = _project_fork(
                axes,
                name,
                label,
                limits[name, label],
                same_pin[name, label],
                memo,
                is_base=_is_base(
                    name, axes.env_signatures[label], env_fork_counts, env_base_names
                ),
            )
            projections[key] = current
            if previous is not None and previous.dropped != current.dropped:
                changed.add(key)

        # Unchanged dependency drops are already reflected in the current limits.
        affected = (
            limits.keys()
            if dependents is None
            else {parent for child in changed for parent in dependents.get(child, ())}
        )
        stale = set()
        for name, label in affected:
            key = (name, label)
            narrowed = limits[key] & _dependency_drops(
                axes, projections, label, edges[key]
            )
            if narrowed != limits[key]:
                stale.add(key)
                limits[key] = narrowed
        if stale and dependents is None:
            dependents = _fork_dependents(edges)
    return projections


def _fork_dependents(
    edges: Mapping[tuple[str, str], AbstractSet[str]],
) -> dict[tuple[str, str], set[tuple[str, str]]]:
    """Index parents by dependency and fork for later synchronous rounds."""
    parents: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    for key, dependencies in edges.items():
        for dependency in dependencies:
            parents[dependency, key[1]].add(key)
    return parents


def _dependency_drops(
    axes: ForkAxes,
    projections: Mapping[tuple[str, str], _Projection],
    label: str,
    declared: AbstractSet[str],
) -> _Members:
    """Return the members every dependency an entry declares drops at one fork.

    :func:`_dependency_entries` unions the edges over the entry's forks,
    so an edge only one fork has still rides on the whole entry; a fork
    that does not carry that dependency at all can drop nothing.
    """
    shared = frozenset(axes.targets[label].target.selection)
    for dep in declared:
        projection = projections.get((dep, label))
        shared &= projection.dropped if projection is not None else _NO_MEMBERS
    return shared


def _project_fork(
    axes: ForkAxes,
    name: str,
    label: str,
    limit: _Members,
    same_pin: frozenset[str],
    memo: _ProjectionMemo,
    *,
    is_base: bool,
) -> _Projection:
    """Return the clauses one fork's entry for ``name`` can drop.

    A conflict set is irrelevant to a package when swapping the fork's
    member of that set for any other member, every other set held fixed,
    leaves the package at the same pin reached the same way.
    Conjoining such a set's clauses narrows the entry to the forks that
    vary something the package does not depend on, so a selection naming
    a member of one set alone matches no entry and the package silently
    does not install.

    Each candidate checks every fork combination for the sets considered so far.
    Two sets can each preserve this fork's pin but select a different pin together.
    Dropping both would leave two entries of one package overlapping.
    """
    own_gate = axes.gates.get((name, label), _NO_MEMBERS)
    selection = frozenset(axes.targets[label].target.selection)
    signature = axes.env_signatures[label]

    dropped: _Members = frozenset()
    gate = own_gate
    varying: tuple[int, ...] = ()
    erased = _NO_MEMBERS
    for index, group in enumerate(axes.exclusion_groups):
        member = group & selection & limit
        if len(member) != 1:
            continue

        candidate = (*varying, index)
        candidate_erased = frozenset(group) if not varying else erased.union(group)
        peers = memo.peers(
            signature, selection - candidate_erased, candidate, candidate_erased
        )
        if peers is None or not same_pin.issuperset(peers.labels):
            continue

        merged = memo.condition(name, peers)
        if merged is None:
            continue
        varying = candidate
        erased = candidate_erased
        dropped = dropped.union(member)
        gate = merged

    # A member-only package with nothing left to name would fire in the
    # no-member install context, where a dep the base does not require
    # must not install.
    if not is_base and not gate and not selection - dropped:
        return _Projection(frozenset(), own_gate)
    return _Projection(dropped, gate)


def _merged_fork_gate(
    axes: ForkAxes,
    name: str,
    peers: Sequence[str],
    erased: _Members,
) -> _Members | None:
    """Return the shared selector set, or ``None`` when forks disagree.

    Dropping a set replaces the fork's own condition with one holding at
    every peer fork: the part naming nothing in the dropped
    sets, plus every dropped member that reaches the package in the forks
    that select it. Forks share it only when each carries exactly that
    set. A difference between peers rules out dropping the selection.
    """
    gates = {peer: axes.gates.get((name, peer), _NO_MEMBERS) for peer in peers}

    # An empty condition installs the package whichever of its
    # members are selected (:func:`_merge_gates`), which no clause stands
    # in for, so peer forks mixing the two cannot project.
    if len({bool(gate) for gate in gates.values()}) != 1:
        return None

    residual = gates[peers[0]] - erased
    carried = frozenset(member for gate in gates.values() for member in gate & erased)
    for peer, gate in gates.items():
        if gate != residual | (carried & set(axes.targets[peer].target.selection)):
            return None
    return residual | carried


def _is_base(
    name: str,
    signature: EnvSignature,
    env_fork_counts: Mapping[EnvSignature, int],
    env_base_names: Mapping[EnvSignature, frozenset[str]],
) -> bool:
    """Say whether an environment's base pass reached ``name``.

    When no base pass ran for the env (the signature is missing), treat
    the dep as base only if no fork ran either; with forks but no base
    attribution, base status is unknowable and the safe answer is to keep
    the membership OR.
    """
    base_names = env_base_names.get(signature)
    if base_names is None:
        return env_fork_counts[signature] == 1
    return name in base_names


def _shared_gate(
    lock: TargetLock, gate: tuple[tuple[str, str], ...]
) -> tuple[tuple[str, str], ...]:
    """Return the selectors the fork's own selection does not supply.

    Two forks of one environment share a condition when these selectors
    agree. Each fork's own member necessarily differs, and
    :func:`_merge_gates` folds it back in.
    """
    return tuple(sorted(set(gate) - set(lock.target.selection)))


def _fork_gate(
    kept: AbstractSet[tuple[str, str]], gate: AbstractSet[tuple[str, str]]
) -> tuple[tuple[str, str], ...]:
    """Return selectors to conjoin onto one fork's membership marker.

    A condition naming a member still asserted by the fork is already
    satisfied there. The whole condition is omitted instead of narrowing
    marker to its other selections. A member whose clause the
    projection dropped asserts nothing, so it does not count.
    """
    if gate & kept:
        return ()
    return tuple(sorted(gate))


def _common_gate(
    gates: Iterable[tuple[tuple[str, str], ...]],
) -> tuple[tuple[str, str], ...]:
    """Return selectors shared by every fork of one environment.

    Each condition is a disjunction. A member shared by all conditions
    reaches the package whichever fork the install context selects.
    """
    common: set[tuple[str, str]] | None = None
    for gate in gates:
        common = set(gate) if common is None else common & set(gate)
    return tuple(sorted(common or ()))


def _merge_gates(
    gates: Iterable[tuple[tuple[str, str], ...]],
) -> tuple[tuple[str, str], ...]:
    """OR the per-fork selector sets for one collapsing environment.

    A fork with an empty set installs the package whenever its own
    member is selected, so the merged set is empty too.
    """
    merged: set[tuple[str, str]] = set()
    for gate in gates:
        if not gate:
            return ()
        merged |= set(gate)
    return tuple(sorted(merged))


def target_signatures(
    targets: Mapping[str, TargetLock],
) -> dict[str, tuple[tuple[str, str], ...]]:
    """Map each target label to a hashable signature of its environment.

    Two labels share an environment (they differ only by conflict-fork
    selection) when their marker environments are equal, so the sorted
    items form a stable, hashable key.
    """
    return {
        label: tuple(sorted(lock.target.marker_env.items()))
        for label, lock in targets.items()
    }
