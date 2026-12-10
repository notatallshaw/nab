"""Decision making for the PubGrub resolver.

Picks the next undecided package, asks the provider for a version,
and records ``NO_VERSIONS`` clauses or constraint clauses as needed.

Reference: https://github.com/dart-lang/pub/blob/master/doc/solver.md#decision-making
"""

from __future__ import annotations

__lazy_modules__ = (
    "nab_resolver._search.incompat_index",
    "nab_resolver.ranges",
    "nab_resolver.types",
)

from typing import TYPE_CHECKING, cast

from ..ranges import Range
from ..root import ROOT
from ..types import Incompatibility, IncompatibilityCause, RangeProtocol, Term
from .incompat_index import add_incompatibility

if TYPE_CHECKING:
    from collections.abc import Set as AbstractSet

    from ..resolver import Resolver, ResolverProvider
    from ..types import PackageType, VersionType
    from .decision_queue import DecisionKey

__all__ = [
    "absorb_pending_clauses",
    "absorb_redundant_requirement",
    "choose_package_to_decide",
    "choose_version",
    "record_contextual_no_versions",
    "record_no_versions",
    "refresh_provider_hint",
]


def choose_package_to_decide(
    resolver: Resolver[PackageType, VersionType],
    excluded: AbstractSet[PackageType] | None = None,
) -> PackageType | None:
    """Choose the next undecided package outside ``excluded``, or None.

    Prefers ``is_ready`` packages so resolution keeps making progress while
    other listings/metadata are still in flight.  ``begin_decision_scan`` marks
    the start of the scan so a provider fed by another thread can hold the
    state behind its sort key still, and may hand back a probe that lets the
    queue leave a still-waiting package's key alone. The queue keeps that key
    across scans, so one that moves without the solution or ``priority_epoch``
    moving is never read again.

    Dynamic queries recompute eligible keys after availability refresh.

    ``ROOT`` never turns up in the undecided set: it is decided at level 1, a
    targeted backtrack never aims lower, and conflict resolution raises rather
    than backjumping to level 0.
    """
    undecided = resolver.solution.undecided_packages()
    if excluded is not None and excluded:
        undecided = undecided - excluded
    if not undecided:
        if excluded is not None and resolver.solution.undecided_packages():
            resolver.provider.begin_decision_scan()
        return None

    # Readiness can depend on decisions changed by propagation or backtracking.
    scan_hint = getattr(resolver.provider, "receive_decision_scan_hint", None)
    if scan_hint is not None:
        scan_hint(
            resolver.solution.positive_ranges(),
            resolver.solution.decisions(),
        )

    key_inputs_arrived = resolver.provider.begin_decision_scan()

    conflict_counts = resolver.stats.package_conflict_counts
    culprit_counts = resolver.stats.package_culprit_counts
    get_range = resolver.solution.get
    any_range = resolver.fold_identity
    prioritize = resolver.provider.prioritize
    is_ready = resolver.provider.is_ready
    tiebreak_cache = resolver.tiebreak_cache
    root_order = resolver.root_package_order

    def sort_key(package: PackageType) -> DecisionKey:
        priority = prioritize(
            package,
            get_range(package, any_range),
            conflict_counts,
            culprit_counts,
        )
        ready_penalty = 0 if is_ready(package) else 1
        tiebreak = tiebreak_cache.get(package)
        if tiebreak is None:
            tiebreak = root_order.get(package)
            if tiebreak is None:
                tiebreak = (1, 0, str(package))
            tiebreak_cache[package] = tiebreak
        return (ready_penalty, priority, tiebreak)

    if bool(excluded):
        # The partial solution also holds ROOT, which is always decided.
        return cast("PackageType", min(undecided, key=sort_key))

    changed = resolver.solution.take_changed_packages()
    return resolver.decision_queue.pick(
        undecided,
        sort_key,
        changed,
        resolver.priority_epoch,
        key_inputs_arrived,
        resolver.solution.last_required_package,
    )


def choose_version(
    resolver: Resolver[PackageType, VersionType],
    package: PackageType,
    *,
    hinted_provider: ResolverProvider[PackageType, VersionType] | None = None,
) -> VersionType | None:
    """Ask the provider to pick a version within the allowed range.

    A user constraint narrows the acceptable range here rather than acting
    as an incompatibility: it restricts which version is picked but never
    forces the package into the solution. A provider already refreshed for
    this decision phase needs no second hint.
    """
    current_range = resolver.solution.get(package, resolver.fold_identity)
    constraint = resolver.constraints.get(package)
    if constraint is not None:
        current_range = current_range & constraint

    provider = resolver.provider
    if provider is not hinted_provider:
        refresh_provider_hint(resolver)
    return provider.choose_version(package, current_range)


def refresh_provider_hint(
    resolver: Resolver[PackageType, VersionType],
) -> ResolverProvider[PackageType, VersionType]:
    """Return the current provider, delivering snapshots unless its hint is a no-op."""
    provider = resolver.provider

    # The inherited no-op cannot read either snapshot.
    if provider is not resolver._hint_ignoring_provider:  # noqa: SLF001
        provider.receive_partial_solution_hint(
            resolver.solution.positive_ranges(),
            resolver.solution.decisions(),
        )

    return provider


def _normalize_terms(
    resolver: Resolver[PackageType, VersionType],
    incompatibility: Incompatibility[PackageType, VersionType],
) -> None:
    """Replace, in place, any term whose constraint is not a legal term range.

    A provider builds a pending clause's terms itself, so they reach the
    formula without the substitution a supplied range gets on the way in.
    """
    for index, term in enumerate(incompatibility.terms):
        constraint = resolver.as_term_range(term.constraint)
        if constraint is not term.constraint:
            incompatibility.terms[index] = Term(
                term.package, constraint, positive=term.is_positive()
            )


def absorb_pending_clauses(resolver: Resolver[PackageType, VersionType]) -> bool:
    """Drain provider-queued incompatibilities into the formula.

    Look-ahead providers push binary clauses like
    ``{candidate==v, blocking_decision==w}`` instead of relying on the
    broader ``NO_VERSIONS`` clause.  Returns True so the caller can suppress
    the default ``NO_VERSIONS`` clause this turn.
    """
    clauses = list(resolver.provider.consume_pending_clauses())
    if clauses and resolver.deferred is not None:
        resolver.deferred.clear()
    for incompatibility in clauses:
        _normalize_terms(resolver, incompatibility)
        index = add_incompatibility(resolver, incompatibility)
        resolver.unchecked_provider_clauses.append(index)
    return bool(clauses)


def absorb_redundant_requirement(
    resolver: Resolver[PackageType, VersionType],
    package: PackageType,
    requirement: RangeProtocol[VersionType],
    cause: Incompatibility[PackageType, VersionType],
) -> None:
    """Derive a requirement that refines a package's range without narrowing it.

    Unit propagation acts only on requirements that narrow a package's version
    set. When a version-set-redundant requirement still yields a different
    range, that difference is a refinement the range type carries (such as a
    pre-release opt-in), so derive it onto the package. The derivation rides the
    parent decision level, is undone on backtracking, and leaves every term
    relation unchanged, so nothing re-propagates.
    """
    positive = resolver.solution.positive_range(package)
    if positive is None:
        return

    # Plain ranges carry only their version set. Redundant requirements leave
    # that set unchanged.
    plain_range_type: type[object] = Range
    if type(positive) is plain_range_type and type(requirement) is plain_range_type:
        return

    # Intersect first: an unchanged range short-circuits before the costlier
    # subset test, which then separates a refinement from a narrowing.
    folded = positive & requirement
    if folded != positive and positive.is_subset(requirement):
        resolver.solution.derive(package, requirement, positive=True, cause=cause)
        resolver.stats.derivations += 1
        resolver.observer.on_derivation(package, positive=True, cause=cause)


def _constraint_hid_a_version(
    resolver: Resolver[PackageType, VersionType],
    package: PackageType,
    current_range: RangeProtocol[VersionType],
) -> bool:
    """Return whether a user constraint is why ``choose_version`` found nothing.

    ``choose_version`` already returned None over the constraint-narrowed range.
    Ask whether the un-narrowed ``current_range`` would still yield a version: a
    hit means the constraint clipped away what would otherwise have been chosen,
    so the constraint is the cause; a miss means the package fails on its own (no
    versions, or none satisfy the requirement) and the constraint is irrelevant.
    """
    return resolver.provider.has_satisfying_version(package, current_range)


def record_no_versions(
    resolver: Resolver[PackageType, VersionType],
    package: PackageType,
    *,
    had_pending: bool,
    deferrable: bool = True,
) -> None:
    """Defer a failed query or record its default absence clause.

    Skipped when the provider already supplied context-aware clauses;
    otherwise the broad clause would persist past the backjump that lifts
    the supporting decisions.
    """
    if had_pending:
        return
    if deferrable and resolver.deferred is not None:
        resolver.deferred.packages[package] = None
        return

    current_range = resolver.solution.get(package, resolver.term_top)
    resolver.observer.on_no_versions(package, current_range)

    constraint = resolver.constraints.get(package)
    constrained = constraint is not None and _constraint_hid_a_version(
        resolver, package, current_range
    )
    if constrained:
        cause = IncompatibilityCause.CONSTRAINT
        constraint_range = constraint
    else:
        cause = IncompatibilityCause.NO_VERSIONS
        constraint_range = None

    add_incompatibility(
        resolver,
        Incompatibility(
            [Term(package, current_range, positive=True)],
            cause=cause,
            constraint_range=constraint_range,
        ),
    )


def record_contextual_no_versions(
    resolver: Resolver[PackageType, VersionType], package: PackageType
) -> None:
    """Guard an exhausted availability query by its supporting decisions."""
    snapshot = resolver.solution.decisions()
    support = resolver.availability_support
    decisions = {
        name: version for name, version in snapshot.items() if name is not ROOT
    }
    packages = decisions if support is None else support(package, decisions)
    guards = [
        Term(name, resolver.range_type.singleton(decisions[name]), positive=True)
        for name in packages
    ]
    if not guards:
        record_no_versions(resolver, package, had_pending=False, deferrable=False)
        return

    current_range = resolver.solution.get(package) or resolver.term_top
    resolver.observer.on_no_versions(package, current_range)
    constraint = resolver.constraints.get(package)
    if constraint is None or not _constraint_hid_a_version(
        resolver, package, current_range
    ):
        constraint = None
    add_incompatibility(
        resolver,
        Incompatibility(
            [Term(package, current_range, positive=True), *guards],
            cause=IncompatibilityCause.CONTEXTUAL_NO_VERSIONS,
            constraint_range=constraint,
        ),
    )
