"""Detect incompatible direct dependency groups before a project resolve."""

from __future__ import annotations

__lazy_modules__ = (
    "itertools",
    "nab_provider.marker_holds",
    "nab_provider.target",
    "nab_resolver.errors",
    "packaging.markers",
    "packaging.ranges",
    "packaging.utils",
)

import itertools
from collections import defaultdict
from contextlib import suppress
from typing import TYPE_CHECKING, Final

from packaging.markers import Marker
from packaging.ranges import VersionRange
from packaging.utils import canonicalize_name

from nab_candidates.records import HashableRecord
from nab_provider.marker_holds import dependency_marker_holds
from nab_provider.target import (
    MicroBoundaries,
    NonIntervalMarkerError,
    micro_boundaries,
)
from nab_resolver.errors import ResolutionError

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from packaging.requirements import Requirement

    from nab_provider.target import ResolveTarget

__all__ = ["check_group_disjointness", "selection_targets"]


def selection_targets(
    targets: Sequence[ResolveTarget], markers: Sequence[Marker]
) -> Sequence[ResolveTarget]:
    """Check each patch slice that can change the selected declarations."""
    if not markers:
        return targets

    slices: list[ResolveTarget] = []
    for target in targets:
        if not target.is_minor_interval:
            slices.append(target)
            continue

        boundaries = MicroBoundaries()
        for marker in markers:
            # Planning may see a branch the solver never reaches. The engine
            # reports unsupported markers if it consults them.
            with suppress(NonIntervalMarkerError):
                boundaries = boundaries.merge(micro_boundaries(target, (marker,)))

        if target.micro_clauses and (
            boundaries.versions or boundaries.local_comparisons
        ):
            restriction = Marker(" and ".join(target.micro_clauses))
            # The splitter works over the whole minor. Keep only the parts
            # inside the original slice after adding its boundaries.
            boundaries = boundaries.merge(micro_boundaries(target, (restriction,)))
            slices.extend(
                part
                for part in boundaries.slices(target)
                if restriction.evaluate_prepared(part.marker_env)
            )
        else:
            slices.extend(boundaries.slices(target))
    return slices


def _group_package_ranges(
    requirements: list[Requirement], environment: Mapping[str, str]
) -> tuple[dict[str, VersionRange], dict[str, list[str]]]:
    """Fold one group's direct requirements into per-package ranges.

    Filter markers, canonicalise names, and intersect ranges as in
    :func:`nab_provider.resolver_inputs.build_resolver_inputs`. Skip URL
    requirements and retain requirement strings for conflict messages.
    """
    ranges: dict[str, VersionRange] = {}
    sources: dict[str, list[str]] = defaultdict(list)
    for req in requirements:
        if req.marker is not None and not dependency_marker_holds(
            req.marker, environment
        ):
            continue
        if req.url is not None:
            continue

        name = str(canonicalize_name(req.name))
        # A bare requirement enters without arbitrary-string admission, so
        # subset and equality checks stay consistent with algebra-derived
        # full-bounded terms. The accumulator identity keeps admission, so
        # === literals survive their first intersection.
        previous = ranges.get(name, VersionRange.full())
        term = (
            req.specifier.to_range()
            if req.specifier
            else VersionRange.full(admit_arbitrary=False)
        )
        ranges[name] = previous & term
        sources[name].append(str(req))
    return ranges, sources


class _SelfEmptyGroup(HashableRecord):
    """One group whose own requirements on a package leave no version."""

    __slots__ = __match_args__ = ("group", "package", "reqs")

    group: Final[str]
    package: Final[str]
    reqs: Final[str]

    def __init__(self, group: str, package: str, reqs: str) -> None:
        self.group = group
        self.package = package
        self.reqs = reqs


class _GroupConflict(HashableRecord):
    """One direct group-vs-group conflict on a single package.

    Group names are stored sorted so the conflict has a stable identity.
    """

    __slots__ = __match_args__ = (
        "left_group",
        "right_group",
        "package",
        "left_req",
        "right_req",
    )

    left_group: Final[str]
    right_group: Final[str]
    package: Final[str]
    left_req: Final[str]
    right_req: Final[str]

    def __init__(
        self,
        left_group: str,
        right_group: str,
        package: str,
        left_req: str,
        right_req: str,
    ) -> None:
        self.left_group = left_group
        self.right_group = right_group
        self.package = package
        self.left_req = left_req
        self.right_req = right_req


def _find_group_conflicts(
    per_group: Mapping[str, list[Requirement]],
    environment: Mapping[str, str],
) -> tuple[list[_SelfEmptyGroup], list[_GroupConflict]]:
    """Find contradictions within and between groups on this environment."""
    self_empty: list[_SelfEmptyGroup] = []

    # Index satisfiable ranges by package so only groups that share one are paired.
    # Group order keeps the two names in each diagnostic stable.
    requirers: defaultdict[str, list[tuple[str, VersionRange, list[str]]]] = (
        defaultdict(list)
    )
    for group in sorted(per_group):
        ranges, sources = _group_package_ranges(per_group[group], environment)
        for package, package_range in ranges.items():
            if package_range.is_empty:
                self_empty.append(
                    _SelfEmptyGroup(group, package, ", ".join(sources[package]))
                )
                continue

            requirers[package].append((group, package_range, sources[package]))

    conflicts: list[_GroupConflict] = []
    for package, group_ranges in requirers.items():
        for left, right in itertools.combinations(group_ranges, 2):
            left_group, left_range, left_sources = left
            right_group, right_range, right_sources = right
            if (left_range & right_range).is_empty:
                conflicts.append(
                    _GroupConflict(
                        left_group=left_group,
                        right_group=right_group,
                        package=package,
                        left_req=", ".join(left_sources),
                        right_req=", ".join(right_sources),
                    )
                )

    return self_empty, conflicts


def _tuple_scope(labels: set[str], targets: Sequence[ResolveTarget]) -> str:
    """List affected target labels when the plan has multiple targets."""
    if len(targets) == 1:
        return ""
    return f" for tuple(s) {', '.join(sorted(labels))}"


def check_group_disjointness(
    per_group: Mapping[str, list[Requirement]],
    targets: Sequence[ResolveTarget],
) -> None:
    """Raise on a group that cannot hold on its own, or on a conflicting pair.

    Report a finding on any target, including a patch slice of a bare minor.
    """
    markers = [
        requirement.marker
        for requirements in per_group.values()
        for requirement in requirements
        if requirement.url is None and requirement.marker is not None
    ]
    targets = selection_targets(targets, markers)
    self_empty: dict[_SelfEmptyGroup, set[str]] = defaultdict(set)
    affected: dict[_GroupConflict, set[str]] = defaultdict(set)
    for target in targets:
        empty_groups, conflicts = _find_group_conflicts(per_group, target.marker_env)
        for empty in empty_groups:
            self_empty[empty].add(target.label)
        for conflict in conflicts:
            affected[conflict].add(target.label)

    if not self_empty and not affected:
        return

    clauses: list[str] = []
    for empty in sorted(self_empty, key=lambda e: (e.group, e.package)):
        where = _tuple_scope(self_empty[empty], targets)
        clauses.append(
            f"Dependency group {empty.group!r} has conflicting requirements on"
            f" {empty.package!r}{where}: {empty.reqs}."
        )

    for conflict in sorted(
        affected,
        key=lambda c: (c.left_group, c.right_group, c.package),
    ):
        where = _tuple_scope(affected[conflict], targets)
        clauses.append(
            f"Dependency groups {conflict.left_group!r} and"
            f" {conflict.right_group!r} conflict on {conflict.package!r}{where}:"
            f" group {conflict.left_group!r} requires {conflict.left_req} but group"
            f" {conflict.right_group!r} requires {conflict.right_req}."
        )

    raise ResolutionError("; ".join(clauses))
