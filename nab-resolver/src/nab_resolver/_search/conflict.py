"""Conflict resolution and backtracking for the PubGrub resolver.

Owns the conflict-resolution loop, the most-recent-satisfier
search, the always-learn force-resolution check, the targeted
backtrack queue, and the catastrophic restart handler.

Reference: https://github.com/dart-lang/pub/blob/master/doc/solver.md#conflict-resolution
"""

from __future__ import annotations

__lazy_modules__ = (
    "nab_resolver._search.incompat_index",
    "nab_resolver._search.partial_solution",
    "nab_resolver.errors",
    "nab_resolver.root",
    "nab_resolver.types",
)

from typing import TYPE_CHECKING

from ..errors import ResolutionInvariantError, ResolutionStalledError
from ..root import ROOT
from ..types import Incompatibility, IncompatibilityCause
from .incompat_index import add_incompatibility
from .partial_solution import PartialSolution

if TYPE_CHECKING:
    from ..resolver import Resolver
    from ..types import PackageType, Term, VersionType
    from .partial_solution import Assignment


__all__ = [
    "apply_targeted_backtrack",
    "conflict_credit_target",
    "conflict_resolution",
    "find_most_recent_satisfier",
    "force_targeted_backtrack",
    "is_terminal_incompatibility",
    "maybe_restart",
    "maybe_targeted_backtrack",
    "recompute_previous_level",
    "try_force_resolution_step",
    "update_culprit_counts",
]


# Soundness check for try_force_resolution_step: a single-term
# incompatibility must resolve to >= 2 terms to keep the eliminated
# package's conditioning.
_SINGLE_TERM = 1
_MIN_RESOLVED_TERMS = 2

# Lowest decision level a targeted-backtrack can land above without
# removing ROOT (decided at level 1 in _add_root_requirements).
_TARGETED_BT_MIN_LEVEL = 2

# Each resolution step replaces the satisfier's term with terms satisfied
# strictly earlier, so the most recent satisfier moves down the trail every
# step and one step per trail entry bounds a coherent loop.  The multiplier is
# headroom over that bound and the floor covers short trails, so only a state
# that has stopped making progress reaches the budget.
_STEPS_PER_TRAIL_ENTRY = 4
_MIN_CONFLICT_STEPS = 32


def conflict_resolution(
    resolver: Resolver[PackageType, VersionType],
    conflict: Incompatibility[PackageType, VersionType],
) -> Incompatibility[PackageType, VersionType]:
    """Learn a new incompatibility and backjump to the appropriate level.

    Implements PubGrub's conflict resolution algorithm: resolve
    backwards through the assignment trail combining incompatibilities
    until the learned clause has at most one term at the current
    decision level.

    Raises ``ResolutionError`` when the conflict proves the requirements
    unsatisfiable, and also when the loop exceeds its step budget, which
    signals a resolver bug rather than an unsatisfiable input.

    Reference: https://github.com/dart-lang/pub/blob/master/doc/solver.md#conflict-resolution
    """
    is_derived = False
    step_budget = max(
        _MIN_CONFLICT_STEPS,
        resolver.solution.trail_length * _STEPS_PER_TRAIL_ENTRY,
    )

    for _ in range(step_budget):
        if is_terminal_incompatibility(conflict):
            break

        satisfier, term, previous_level = find_most_recent_satisfier(
            resolver.solution, conflict
        )
        can_backjump = (
            satisfier.is_decision or previous_level != satisfier.decision_level
        )

        if can_backjump:
            step = try_force_resolution_step(resolver, conflict, satisfier, term)
            if step is not None:
                conflict, satisfier, term, previous_level = step
                is_derived = True

        resolver.observer.on_conflict_step(
            conflict,
            satisfier_package=satisfier.package,
            satisfier_is_decision=satisfier.is_decision,
            satisfier_level=satisfier.decision_level,
            previous_level=previous_level,
            can_backjump=can_backjump,
        )

        if can_backjump:
            if is_derived:
                add_incompatibility(resolver, conflict)
                resolver.stats.incompatibilities_learned += 1
                resolver.observer.on_learned(conflict)

            backjump_target = _backjump_level(resolver, satisfier, previous_level)
            if backjump_target == 0:
                break

            from_level = resolver.solution.decision_level
            resolver.solution.backtrack(backjump_target)
            resolver.stats.backjumps += 1
            resolver.observer.on_backjump(from_level, backjump_target)

            # Count only one package per conflict so it gets decided first
            # after restart and its dependencies constrain the culprit.
            resolver.stats.package_conflict_counts[
                conflict_credit_target(satisfier)
            ] += 1
            resolver.priority_epoch += 1

            update_culprit_counts(
                resolver,
                conflict,
                satisfier,
                queue_backtrack=backjump_target <= previous_level,
            )

            return conflict

        # Can't backjump yet: resolve with the satisfier's cause.
        cause = satisfier.cause
        if cause is None:
            msg = (
                f"missing derivation cause for {satisfier.package!r} "
                f"at trail index {satisfier.trail_index}"
            )
            raise ResolutionInvariantError(msg, incompatibility=conflict)

        is_derived = True
        conflict = Incompatibility(
            _prior_cause(conflict, cause, term.package),
            cause=IncompatibilityCause.DERIVED,
            cause_left=conflict,
            cause_right=cause,
        )

    else:
        stalled_message = (
            f"Conflict resolution made no progress in {step_budget} steps. "
            f"This is a resolver bug. Stalled on {conflict!r}"
        )
        raise ResolutionStalledError(stalled_message, incompatibility=conflict)

    from .report import explain_failure  # noqa: PLC0415 - format only terminal proofs.

    raise explain_failure(
        conflict,
        resolver.provider.narrow_for_display,
        resolver.format_range,
    )


def _backjump_level(
    resolver: Resolver[PackageType, VersionType],
    satisfier: Assignment[PackageType, VersionType],
    previous_level: int,
) -> int:
    """Undo the last satisfier while keeping the other satisfied terms."""
    solution = resolver.solution

    # Leave short searches and jumps to the root alone. Use the same
    # conflict threshold as the other targeted backtracking heuristic.
    if (
        resolver.stats.conflicts >= resolver.TARGETED_BT_MIN_CONFLICTS
        and previous_level > 1
    ):
        # Before the first assignment to this package, the other terms
        # still hold and this one can propagate. Keep the prefix if the
        # ordinary jump would discard more of it than it retains.
        first = solution.assignments_for(satisfier.package)[0]
        before_package = first.decision_level - 1
        if before_package > 2 * previous_level:
            return before_package

    if satisfier.is_decision and previous_level >= satisfier.decision_level:
        return satisfier.decision_level - 1
    return max(0, min(previous_level, solution.decision_level))


def update_culprit_counts(
    resolver: Resolver[PackageType, VersionType],
    incompatibility: Incompatibility[PackageType, VersionType],
    satisfier: Assignment[PackageType, VersionType],
    *,
    queue_backtrack: bool = True,
) -> None:
    """Credit other packages in the conflict and queue repeated culprits."""
    terms = incompatibility.terms
    if len(terms) == 1 and satisfier.cause is not None:
        # The only term is the satisfier's own. Look in its cause for
        # the earlier decisions that forced it.
        terms = satisfier.cause.terms

    # Preserve the first mention of each package for the backtrack queue.
    culprit_packages: dict[PackageType, None] = {}
    for term in terms:
        package = term.package
        if package is ROOT or package == satisfier.package:
            continue
        culprit_packages[package] = None

    threshold = resolver.CULPRIT_THRESHOLD
    for package in culprit_packages:
        resolver.stats.package_culprit_counts[package] += 1
        resolver.priority_epoch += 1
        count = resolver.stats.package_culprit_counts[package]

        # A second jump could discard the prefix we just kept.
        if (
            queue_backtrack
            and count >= threshold
            and count % threshold == 0
            and package not in resolver.pending_targeted_backtrack
        ):
            resolver.pending_targeted_backtrack.append(package)


def conflict_credit_target(
    satisfier: Assignment[PackageType, VersionType],
) -> PackageType:
    """Return the package whose decision receives the conflict credit.

    A positive term over a decided package used to be satisfied only by the
    decision itself, so the credit landed on the package whose decision
    triggered the conflict.  A widened parent term is often already
    satisfied by the earlier derivation propagated from its dependency
    clause; crediting the derivation's own package then starves the
    promotion heuristics, while crediting both packages over-promotes the
    whole cluster past the backjump horizon.  The clause's depending parent
    receives the one credit instead.
    """
    if satisfier.is_decision or satisfier.cause is None:
        return satisfier.package
    if satisfier.cause.cause is not IncompatibilityCause.DEPENDENCY:
        return satisfier.package
    parent = satisfier.cause.terms[0].package
    if parent == satisfier.package:
        return satisfier.package
    return parent


def try_force_resolution_step(
    resolver: Resolver[PackageType, VersionType],
    incompatibility: Incompatibility[PackageType, VersionType],
    satisfier: Assignment[PackageType, VersionType],
    satisfier_term: Term[PackageType, VersionType],
) -> (
    tuple[
        Incompatibility[PackageType, VersionType],
        Assignment[PackageType, VersionType],
        Term[PackageType, VersionType],
        int,
    ]
    | None
):
    """Resolve a single-term NO_VERSIONS clause after a soundness check.

    Standard PubGrub backjumps to root for single-term clauses, losing the
    supporting decisions; resolving once with the satisfier's cause exposes
    them so later propagation can skip the bad decision.

    Return the clause and its checked satisfier and backjump level.
    Return ``None`` when the resolved clause collapses to <2 terms (the
    eliminated package's conditioning would be lost) or when it is not
    assert-eligible.
    """
    if (
        satisfier.is_decision
        or len(incompatibility.terms) != _SINGLE_TERM
        or satisfier.cause is None
    ):
        return None

    resolved_terms = _prior_cause(
        incompatibility, satisfier.cause, satisfier_term.package
    )
    if len(resolved_terms) < _MIN_RESOLVED_TERMS:
        return None

    forced = Incompatibility(
        resolved_terms,
        cause=IncompatibilityCause.DERIVED,
        cause_left=incompatibility,
        cause_right=satisfier.cause,
    )

    forced_recent, forced_term, forced_prev_level = find_most_recent_satisfier(
        resolver.solution, forced
    )
    forced_can_backjump = (
        forced_recent.is_decision or forced_prev_level != forced_recent.decision_level
    )
    if not forced_can_backjump:
        return None

    return forced, forced_recent, forced_term, forced_prev_level


def _prior_cause(
    incompatibility: Incompatibility[PackageType, VersionType],
    satisfier_cause: Incompatibility[PackageType, VersionType],
    shared_package: PackageType,
) -> list[Term[PackageType, VersionType]]:
    """Compute the prior cause by resolving two incompatibilities.

    Follows pubgrub-rs's prior_cause: for the shared package, union
    the terms (and drop if the union is a tautology). For other shared
    packages, intersect the terms. For packages in only one side,
    keep as-is.

    Reference: https://github.com/pubgrub-rs/pubgrub
    """
    incompat_terms: dict[PackageType, Term[PackageType, VersionType]] = {
        term.package: term for term in incompatibility.terms
    }
    cause_terms: dict[PackageType, Term[PackageType, VersionType]] = {
        term.package: term for term in satisfier_cause.terms
    }

    result: list[Term[PackageType, VersionType]] = []

    # Resolving the shared package drops it when the union covers every version.
    incompat_shared = incompat_terms.pop(shared_package, None)
    cause_shared = cause_terms.pop(shared_package, None)
    if incompat_shared is not None and cause_shared is not None:
        unioned = incompat_shared.union(cause_shared)
        if unioned is not None:
            result.append(unioned)
    elif incompat_shared is not None:
        result.append(incompat_shared)
    elif cause_shared is not None:
        result.append(cause_shared)

    # Retain the left clause's order followed by terms unique to the cause.
    for package, term in incompat_terms.items():
        other = cause_terms.pop(package, None)
        result.append(term if other is None else term.intersect(other))

    result.extend(cause_terms.values())
    return result


def find_most_recent_satisfier(
    solution: PartialSolution[PackageType, VersionType],
    incompatibility: Incompatibility[PackageType, VersionType],
) -> tuple[Assignment[PackageType, VersionType], Term[PackageType, VersionType], int]:
    """Find the most recently assigned satisfier across all terms.

    Returns ``(satisfier, term, previous_satisfier_level)``.  The previous
    level is the highest among the other terms' satisfiers and bounds how
    far back the resolver can jump.  Refined when the satisfier is partial
    (earlier assignments also contributed).
    """
    latest: (
        tuple[Assignment[PackageType, VersionType], Term[PackageType, VersionType]]
        | None
    ) = None
    previous_level = 1  # root's level

    for term in incompatibility.terms:
        satisfier = solution.satisfier(term)
        if satisfier is None:
            msg = f"no trail assignment satisfies {term!r} in the reported conflict"
            raise ResolutionInvariantError(msg, incompatibility=incompatibility)

        if latest is None or satisfier.trail_index > latest[0].trail_index:
            if latest is not None:
                # The displaced satisfier now counts toward the backjump bound.
                previous_level = max(previous_level, latest[0].decision_level)
            latest = satisfier, term
        else:
            previous_level = max(previous_level, satisfier.decision_level)

    if latest is None:
        msg = "cannot find a trail assignment for an empty incompatibility"
        raise ResolutionInvariantError(msg, incompatibility=incompatibility)

    satisfier, term = latest
    previous_level = recompute_previous_level(solution, satisfier, term, previous_level)
    return satisfier, term, previous_level


def recompute_previous_level(
    solution: PartialSolution[PackageType, VersionType],
    satisfier: Assignment[PackageType, VersionType],
    satisfier_term: Term[PackageType, VersionType],
    current_previous_level: int,
) -> int:
    """Refine previous_level when the satisfier is partial.

    The satisfier's own assertion (the negated cause term) may cover only
    part of the term; the trail must then also exclude the difference
    ``own & ~term``, so the level of the earliest assignment that does is
    folded in.
    """
    if satisfier.cause is None:
        return current_previous_level

    cause_term = None
    for term in satisfier.cause.terms:
        if term.package == satisfier_term.package:
            cause_term = term
            break
    if cause_term is None:
        return current_previous_level

    own_term = cause_term.negate()
    difference = own_term.intersect(satisfier_term.negate())
    if difference.constraint.is_empty:
        return current_previous_level

    difference_satisfier = solution.satisfier(difference.negate())
    if difference_satisfier is not None:
        return max(current_previous_level, difference_satisfier.decision_level)
    return current_previous_level


def is_terminal_incompatibility(
    incompatibility: Incompatibility[PackageType, VersionType],
) -> bool:
    """Check whether this incompatibility proves resolution is impossible."""
    return all(term.package is ROOT for term in incompatibility.terms)


def maybe_targeted_backtrack(
    resolver: Resolver[PackageType, VersionType],
) -> PackageType | None:
    """Run :func:`apply_targeted_backtrack` when its conditions hold.

    Pending must be non-empty and total conflicts must reach
    ``TARGETED_BT_MIN_CONFLICTS``. Pending culprits persist.
    """
    if (
        resolver.pending_targeted_backtrack
        and resolver.stats.conflicts >= resolver.TARGETED_BT_MIN_CONFLICTS
    ):
        return apply_targeted_backtrack(resolver)
    return None


def maybe_restart(
    resolver: Resolver[PackageType, VersionType],
    restart_threshold: int,
    restarts_remaining: int,
) -> tuple[int, int, bool]:
    """Restart the solver if any package crossed ``restart_threshold``.

    Returns ``(new_threshold, new_remaining, restarted)``.  Preserves
    ``incompatibilities`` and ``package_conflict_counts`` across restart.
    """
    if restarts_remaining <= 0:
        return restart_threshold, restarts_remaining, False

    max_count = max(resolver.stats.package_conflict_counts.values(), default=0)
    if max_count < restart_threshold:
        return restart_threshold, restarts_remaining, False

    resolver.stats.restarts += 1
    resolver.solution = PartialSolution(
        range_type=resolver.range_type,
        contradiction_epoch=resolver.solution.contradiction_epoch + 1,
    )
    resolver.solution.decide_root(resolver.root_version)
    resolver.decision_queue.clear()
    resolver.pending_targeted_backtrack.clear()
    resolver.stats.targeted_backtracks = 0

    return restart_threshold * 2, restarts_remaining - 1, True


def force_targeted_backtrack(
    resolver: Resolver[PackageType, VersionType], packages: list[PackageType]
) -> PackageType | None:
    """Apply a targeted back-track before the normal threshold.

    Used when the provider supplies direct evidence that the named
    packages are culprits. Bumps each package's culprit count past the
    dominant-culprit threshold, queues it, and applies immediately.

    Returns the back-jumped package, or ``None`` if the back-track did
    not move the decision level.
    """
    if not packages:
        return None

    threshold = resolver.CULPRIT_THRESHOLD
    for package in packages:
        current = resolver.stats.package_culprit_counts[package]
        if current < threshold:
            resolver.stats.package_culprit_counts[package] = threshold
            resolver.priority_epoch += 1
        if package not in resolver.pending_targeted_backtrack:
            resolver.pending_targeted_backtrack.append(package)

    return apply_targeted_backtrack(resolver)


def apply_targeted_backtrack(
    resolver: Resolver[PackageType, VersionType],
) -> PackageType | None:
    """Backtrack to before the earliest pending-culprit assignment.

    Picks the smallest decision-level among queued culprits' first assignments
    (decision OR derivation; derivations count too so propagated culprits in
    cluster conflicts still trigger a backtrack) and jumps to one before it.
    Capped at ``MAX_TARGETED_BACKTRACKS`` per restart segment.

    Level-1 assignments are skipped to preserve ROOT.
    """
    if resolver.stats.targeted_backtracks >= resolver.MAX_TARGETED_BACKTRACKS:
        resolver.pending_targeted_backtrack.clear()
        return None

    target_level = resolver.solution.decision_level
    triggering_package: PackageType | None = None

    for package in resolver.pending_targeted_backtrack:
        package_entries = resolver.solution.assignments_for(package)
        # Use the package's earliest non-level-1 assignment: jumping
        # further than that would just undo unrelated work.
        for assignment in package_entries:
            if assignment.decision_level < _TARGETED_BT_MIN_LEVEL:
                continue
            candidate = assignment.decision_level - 1
            if candidate < target_level:
                target_level = candidate
                triggering_package = package
            break

    resolver.pending_targeted_backtrack.clear()
    if triggering_package is None:
        return None

    resolver.solution.backtrack(target_level)
    resolver.stats.targeted_backtracks += 1
    return triggering_package
