"""Unit propagation for the PubGrub resolver.

When an incompatibility has all but one term satisfied, the
remaining term's negation is derived (unit rule).  This module
owns that loop plus the per-term/per-incompatibility evaluators
that classify each term as SATISFIED, CONTRADICTED, or UNDETERMINED.

Reference: https://github.com/dart-lang/pub/blob/master/doc/solver.md#unit-propagation
"""

from __future__ import annotations

__lazy_modules__ = ("collections",)

from collections import deque
from typing import TYPE_CHECKING

from ..types import IncompatibilityState, SetRelation, Term

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ..resolver import Resolver
    from ..types import Incompatibility, PackageType, RangeProtocol, VersionType

# Bound once so the hot paths load a module global instead of a class attribute.
_SATISFIED_REL = SetRelation.SATISFIED
_CONTRADICTED_REL = SetRelation.CONTRADICTED
_UNDETERMINED_REL = SetRelation.UNDETERMINED
_CONTRADICTED_STATE = IncompatibilityState.CONTRADICTED
_CONFLICT_STATE = IncompatibilityState.CONFLICT

__all__ = [
    "classify_relation",
    "evaluate_incompatibility",
    "term_relation",
    "unit_propagation",
]

# Upper bound on relation_cache size; cleared on overflow to bound memory.
RELATION_CACHE_MAX = 100_000

# A probe that misses builds its key for nothing, and on a conflict-heavy
# resolve most probes miss.  So the memo runs only while its hit rate over a
# window of probes pays for the key, and a longer window re-samples it later in
# case the resolve changes shape.
RELATION_GATE_WINDOW = 4_096
RELATION_GATE_MIN_HITS = 1_024
RELATION_GATE_RECHECK = 65_536

# Upper bound on the address-keyed token memo, cleared on overflow together
# with the range objects it holds alive.  A larger cap wipes less often and so
# holds on to more ranges, which costs peak memory.
RANGE_ID_MEMO_MAX = 8_192


def unit_propagation(
    resolver: Resolver[PackageType, VersionType],
    changed_package: object,
) -> Incompatibility[PackageType, VersionType] | None:
    """Propagate constraints from incompatibilities.

    When an incompatibility has all but one term satisfied, the
    remaining term's negation is derived (unit rule). Returns a
    conflicting incompatibility if all terms are satisfied, or
    None if propagation completes without conflict.

    A contradicted term stays contradicted while its package's range only
    narrows.  Ranges only narrow until a backtrack, and a backtrack removes a
    suffix of the trail, so each clause records the trail entry that was its
    contradicting package's latest when the contradiction was read, and is
    skipped while that entry survives and its package has a nonempty range.
    An emptied range reads as both subset and disjoint. The contradiction
    epoch tells us when to recheck the range of the package that settled
    each clause.

    Reference: https://github.com/dart-lang/pub/blob/master/doc/solver.md#unit-propagation
    """
    propagation_queue: deque[PackageType] = deque()
    in_queue: set[PackageType] = set()

    solution = resolver.solution
    stamps = resolver.clause_contradicted_by
    trail = solution._assignments  # noqa: SLF001 - same package
    by_package = solution._assignments_by_package  # noqa: SLF001
    effective_ranges = solution._effective_range_cache  # noqa: SLF001
    epoch = solution.contradiction_epoch
    incompatibilities = resolver.incompatibilities

    related_indices: Sequence[int] = resolver.package_to_incompatibilities.get(
        changed_package, ()
    )
    while True:
        for incompatibility_index in related_indices:
            # A surviving stamp still holds after an unrelated range empties.
            stamp = stamps[incompatibility_index]
            if (
                stamp is not None
                and stamp[1] < len(trail)
                and trail[stamp[1]] is stamp[0]
                and (
                    stamp[2] == epoch
                    or (
                        (current := effective_ranges.get(stamp[0].package)) is not None
                        and not current.is_empty
                    )
                )
            ):
                continue

            incompatibility = incompatibilities[incompatibility_index]
            evaluation, decisive = _evaluate(resolver, incompatibility)

            if decisive is None:
                # Every term satisfied, or two or more still undetermined.
                if evaluation is _CONFLICT_STATE:
                    return incompatibility
                continue

            if evaluation is _CONTRADICTED_STATE:
                held = by_package[decisive.package][-1]
                stamps[incompatibility_index] = (held, held.trail_index, epoch)
                continue

            negated_term = decisive.negate()
            changed = _derive_term(resolver, negated_term, incompatibility)
            # An empty derived range voids earlier contradiction stamps.
            epoch = solution.contradiction_epoch
            if changed and negated_term.package not in in_queue:
                propagation_queue.append(negated_term.package)
                in_queue.add(negated_term.package)

        if propagation_queue:
            package = propagation_queue.popleft()
            in_queue.discard(package)
            related_indices = resolver.package_to_incompatibilities.get(package, ())
        elif resolver.unchecked_provider_clauses:
            # A new clause may mention none of this round's changed packages.
            # Leave later clauses queued if this one triggers a backjump.
            related_indices = (resolver.unchecked_provider_clauses.popleft(),)
        else:
            return None


def _evaluate(
    resolver: Resolver[PackageType, VersionType],
    incompatibility: Incompatibility[PackageType, VersionType],
) -> tuple[IncompatibilityState | None, Term[PackageType, VersionType] | None]:
    """Evaluate a clause and return the term that decided it.

    ``(CONTRADICTED, term)`` names the contradicted term, ``(None, term)``
    the single undetermined term, ``(CONFLICT, None)`` a satisfied clause and
    ``(None, None)`` two or more undetermined terms.
    """
    undetermined_term: Term[PackageType, VersionType] | None = None

    for term in incompatibility.terms:
        relation = term_relation(resolver, term)
        if relation is _SATISFIED_REL:
            continue
        if relation is _CONTRADICTED_REL:
            return _CONTRADICTED_STATE, term
        if undetermined_term is not None:
            return None, None
        undetermined_term = term

    if undetermined_term is not None:
        return None, undetermined_term

    return _CONFLICT_STATE, None


def _derive_term(
    resolver: Resolver[PackageType, VersionType],
    term: Term[PackageType, VersionType],
    cause: Incompatibility[PackageType, VersionType],
) -> bool:
    """Record the derivation and notify the observer when its range changes."""
    before = resolver.solution.get(term.package)
    after = resolver.solution.derive(
        term.package, term.constraint, positive=term.is_positive(), cause=cause
    )
    if before != after:
        resolver.stats.derivations += 1
        resolver.observer.on_derivation(
            term.package, positive=term.is_positive(), cause=cause
        )
        return True
    return False


def evaluate_incompatibility(
    resolver: Resolver[PackageType, VersionType],
    incompatibility: Incompatibility[PackageType, VersionType],
) -> IncompatibilityState | Term[PackageType, VersionType] | None:
    """Evaluate an incompatibility against the current partial solution.

    Returns:
      ``IncompatibilityState.CONFLICT``: all terms satisfied
      ``IncompatibilityState.CONTRADICTED``: some term is contradicted
      ``Term``: exactly one undetermined term (unit propagation candidate)
      ``None``: two or more undetermined terms (nothing to do yet)
    """
    state, term = _evaluate(resolver, incompatibility)
    return term if state is None else state


def _intern_range(
    resolver: Resolver[PackageType, VersionType], range_: RangeProtocol[VersionType]
) -> int:
    """Return the token for ``range_``, minting one the first time it is seen.

    Equal ranges share a token, so the relation cache keys on range value
    rather than on identity.  The address memo the caller reads first is only
    sound while the object it answers for is alive, so ``interned_ranges``
    holds on to every range that memo records.
    """
    tokens = resolver.range_tokens
    token = tokens.get(range_)
    if token is None:
        token = resolver.next_range_token
        resolver.next_range_token = token + 1
        tokens[range_] = token

    id_tokens = resolver.range_token_by_id
    if len(id_tokens) >= RANGE_ID_MEMO_MAX:
        id_tokens.clear()
        resolver.interned_ranges.clear()
    id_tokens[id(range_)] = token
    resolver.interned_ranges.append(range_)

    return token


def _resample_relation_gate(resolver: Resolver[PackageType, VersionType]) -> None:
    """Judge the window of probes that just ended and open the next one.

    While the memo is on, the window counts hits, and too few switch the memo
    off and drop the entries it collected.  While it is off, the window is only
    the wait before the memo is tried again.
    """
    window = RELATION_GATE_WINDOW
    if not resolver.relation_cache_on:
        resolver.relation_cache_on = True
    elif resolver.relation_gate_hits < RELATION_GATE_MIN_HITS:
        resolver.relation_cache_on = False
        resolver.relation_cache.clear()
        window = RELATION_GATE_RECHECK

    resolver.relation_gate_hits = 0
    resolver.relation_gate_probes_left = window


def term_relation(
    resolver: Resolver[PackageType, VersionType], term: Term[PackageType, VersionType]
) -> SetRelation:
    """Check how the partial solution relates to this term.

    A term can only be satisfied or contradicted when the package has a
    positive constraint; without one it might not participate in the
    solution (negative terms are trivially true for absent packages).

    See: https://github.com/dart-lang/pub/blob/master/doc/solver.md#term
    """
    assignment = resolver.solution.get(term.package)
    if assignment is None:
        return _UNDETERMINED_REL

    positive = term.is_positive()
    constraint = term.constraint

    # key stays None while the memo is off, so a miss below stores nothing.
    key = None
    result = None
    if resolver.relation_cache_on:
        # Both lookups stay inline because most probes hit while the memo is
        # on; only a miss pays for the call into _intern_range.
        id_tokens = resolver.range_token_by_id
        assignment_token = id_tokens.get(id(assignment))
        if assignment_token is None:
            assignment_token = _intern_range(resolver, assignment)
        constraint_token = id_tokens.get(id(constraint))
        if constraint_token is None:
            constraint_token = _intern_range(resolver, constraint)

        key = (positive, assignment_token, constraint_token)
        result = resolver.relation_cache.get(key)

    if result is None:
        relation = assignment.relation(constraint)
        result = classify_relation(
            term, subset=relation.is_subset, disjoint=relation.is_disjoint
        )

        # A hit must not write this counter, so it is charged here and not above.
        probes_left = resolver.relation_gate_probes_left - 1
        resolver.relation_gate_probes_left = probes_left

        if key is not None:
            cache = resolver.relation_cache
            if len(cache) >= RELATION_CACHE_MAX:
                cache.clear()
            cache[key] = result

        # Nothing hits while the memo is off, so the recheck wait runs its
        # full length.
        if probes_left <= resolver.relation_gate_hits:
            _resample_relation_gate(resolver)
    else:
        resolver.relation_gate_hits += 1

    needs_positive = (positive and result is _SATISFIED_REL) or (
        not positive and result is _CONTRADICTED_REL
    )
    if needs_positive and not resolver.solution.has_positive_constraint(term.package):
        return _UNDETERMINED_REL

    return result


def classify_relation(
    term: Term[PackageType, VersionType],
    *,
    subset: bool,
    disjoint: bool,
) -> SetRelation:
    """Classify a term from the assignment's relation to its constraint.

    ``subset`` and ``disjoint`` describe the assignment against
    ``term.constraint``, as returned by ``RangeProtocol.relation``.

    Positive term: satisfied when the assignment is a subset of the
    constraint; contradicted when the two are disjoint.
    Negative term: the two swap, since a negative term forbids the
    constraint's versions.
    """
    if term.is_positive():
        satisfied, contradicted = subset, disjoint
    else:
        satisfied, contradicted = disjoint, subset

    if satisfied:
        return _SATISFIED_REL
    if contradicted:
        return _CONTRADICTED_REL
    return _UNDETERMINED_REL
