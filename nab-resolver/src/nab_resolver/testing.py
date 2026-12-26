"""Reusable conformance checks for providers and complete dependency resolutions."""

from __future__ import annotations

from collections import Counter
from copy import copy
from itertools import product
from math import prod
from types import MappingProxyType
from typing import TYPE_CHECKING, Generic, TypeVar

from ._compat import override
from .errors import ResolutionError, ResolutionTerminatedError
from .resolver import BaseProvider, Resolver
from .types import VersionType

_PackageType = TypeVar("_PackageType", bound="Hashable")

if TYPE_CHECKING:
    from collections.abc import Callable, Hashable, Mapping, Sequence

    from .resolver import ResolverProvider, Solution
    from .types import DecisionPriority, Incompatibility, RangeProtocol

    _ProbeState = Callable[[ResolverProvider[_PackageType, VersionType]], object]
    _Requirements = Mapping[_PackageType, RangeProtocol[VersionType]]
    _DependencyGraph = Mapping[
        _PackageType, Mapping[VersionType, _Requirements[_PackageType, VersionType]]
    ]
    _Membership = Mapping[_PackageType, frozenset[VersionType]]
    _OracleGraph = Mapping[
        _PackageType, Mapping[VersionType, _Membership[_PackageType, VersionType]]
    ]

__all__ = [
    "ProviderConformanceError",
    "ProviderScenario",
    "check_provider",
    "check_provider_scenarios",
    "check_resolution_scenarios",
]

# Two roots and their shared dependency need three package keys.
_SCENARIO_PACKAGE_COUNT = 3
_SCENARIO_VERSION_COUNT = 2


class ProviderScenario(Generic[_PackageType, VersionType]):
    """A named graph, required packages and optional constraints for one check."""

    __slots__ = ("constraints", "graph", "name", "requirements")

    def __init__(
        self,
        name: str,
        requirements: _Requirements[_PackageType, VersionType],
        graph: _DependencyGraph[_PackageType, VersionType],
        *,
        constraints: _Requirements[_PackageType, VersionType] | None = None,
    ) -> None:
        """Copy the fixture mappings before giving them to a provider factory."""
        self.name = name
        self.requirements: _Requirements[_PackageType, VersionType] = MappingProxyType(
            dict(requirements)
        )

        copied_constraints: dict[_PackageType, RangeProtocol[VersionType]] = {}
        if constraints is not None:
            copied_constraints.update(constraints)
        self.constraints: _Requirements[_PackageType, VersionType] = MappingProxyType(
            copied_constraints
        )

        # Copy each mapping level while retaining immutable range values.
        copied_graph: dict[
            _PackageType,
            Mapping[VersionType, _Requirements[_PackageType, VersionType]],
        ] = {}
        for package, versions in graph.items():
            copied_versions: dict[
                VersionType, _Requirements[_PackageType, VersionType]
            ] = {}
            for version, dependencies in versions.items():
                copied_versions[version] = MappingProxyType(dict(dependencies))
            copied_graph[package] = MappingProxyType(copied_versions)
        self.graph: _DependencyGraph[_PackageType, VersionType] = MappingProxyType(
            copied_graph
        )


class ProviderConformanceError(ValueError):
    """The observed result or provider behavior disagrees with the named fixture."""

    def __init__(self, scenario: str, detail: str) -> None:
        """Identify the scenario whose contract failed."""
        super().__init__(scenario, detail)
        self.scenario = scenario
        self.detail = detail

    @override
    def __str__(self) -> str:
        """Show the failing fixture and the observation that violated its contract."""
        return f"{self.scenario}: {self.detail}"


def _compare(scenario: str, detail: str, *, expected: object, observed: object) -> None:
    """Show the differing observations to the provider implementer."""
    if observed != expected:
        msg = f"{detail}: expected {expected!r}, observed {observed!r}"
        raise ProviderConformanceError(scenario, msg)


def _membership(
    requirements: _Requirements[_PackageType, VersionType],
    graph: _DependencyGraph[_PackageType, VersionType],
) -> dict[_PackageType, frozenset[VersionType]]:
    """Snapshot range membership over every version supplied by the fixture."""
    return {
        package: frozenset(
            version for version in graph.get(package, {}) if version in allowed
        )
        for package, allowed in requirements.items()
    }


def _range_membership(
    allowed: RangeProtocol[VersionType], versions: Sequence[VersionType]
) -> tuple[bool, ...]:
    """Snapshot an input range without retaining mutable keys or range state."""
    return tuple(version in allowed for version in versions)


class _FixtureMembership(Generic[_PackageType, VersionType]):
    """Independent membership facts retained across all provider calls."""

    __slots__ = ("constraints", "graph", "requirements")

    def __init__(
        self,
        graph: _OracleGraph[_PackageType, VersionType],
        requirements: _Membership[_PackageType, VersionType],
        constraints: _Membership[_PackageType, VersionType],
    ) -> None:
        self.graph = graph
        self.requirements = requirements
        self.constraints = constraints


def _fixture_membership(
    fixture: ProviderScenario[_PackageType, VersionType],
) -> _FixtureMembership[_PackageType, VersionType]:
    """Copy range meaning into immutable sets before the provider can change it."""
    # Store keys rather than ranges, so mutations cannot also rewrite the oracle.
    graph = {
        package: {
            version: _membership(dependencies, fixture.graph)
            for version, dependencies in versions.items()
        }
        for package, versions in fixture.graph.items()
    }
    return _FixtureMembership[_PackageType, VersionType](
        graph,
        _membership(fixture.requirements, fixture.graph),
        _membership(fixture.constraints, fixture.graph),
    )


def _checked_singleton(
    range_type: type[RangeProtocol[VersionType]],
    version: VersionType,
    versions: Sequence[VersionType],
) -> RangeProtocol[VersionType]:
    """Keep bad range constructors from changing both the input and its oracle."""
    singleton = range_type.singleton(version)

    if frozenset(item for item in versions if item in singleton) != frozenset(
        (version,)
    ):
        message = "range singleton does not preserve version membership"
        raise ValueError(message)
    return singleton


def _check_range_type(
    range_type: type[RangeProtocol[VersionType]],
    versions: Sequence[VersionType],
) -> None:
    """Refuse range backends that misrepresent the supplied fixture keys."""
    empty = range_type.empty()
    full = range_type.full()

    if any(version in empty or version not in full for version in versions):
        message = "range empty/full does not preserve version membership"
        raise ValueError(message)

    for version in versions:
        _checked_singleton(range_type, version, versions)


def _reachable_if_valid(
    selection: Mapping[_PackageType, VersionType],
    requirements: _Membership[_PackageType, VersionType],
    graph: _OracleGraph[_PackageType, VersionType],
    constraints: _Membership[_PackageType, VersionType],
) -> set[_PackageType] | None:
    """Return the reachable packages, or None if a pin violates a requirement."""
    pending = list(requirements.items())
    visited: set[_PackageType] = set()

    while pending:
        package, allowed = pending.pop()
        if package not in selection or selection[package] not in allowed:
            return None

        version = selection[package]
        if package in constraints and version not in constraints[package]:
            return None

        if package not in visited:
            visited.add(package)
            pending.extend(graph[package][version].items())

    return visited


def _has_solution(
    requirements: _Membership[_PackageType, VersionType],
    graph: _OracleGraph[_PackageType, VersionType],
    constraints: _Membership[_PackageType, VersionType],
) -> bool:
    """Try every combination of fixture versions, without querying a provider."""
    domains = {
        package: tuple(versions) for package, versions in graph.items() if versions
    }

    # An empty selection is valid when there are no roots.
    return any(
        _reachable_if_valid(
            dict(zip(domains, choices, strict=True)), requirements, graph, constraints
        )
        is not None
        for choices in product(*domains.values())
    )


class _QueryAnswer(Generic[_PackageType, VersionType]):
    """Retain one choice until its pending clauses and backtrack requests are read."""

    __slots__ = ("available", "chosen", "package")

    def __init__(
        self, package: _PackageType, chosen: VersionType | None, *, available: bool
    ) -> None:
        self.package = package
        self.chosen = chosen
        self.available = available


class _WidenedDependencies(Generic[_PackageType, VersionType]):
    """Retain a widened fact until another version is actually chosen."""

    __slots__ = ("allowed", "dependencies", "package")

    def __init__(
        self,
        package: _PackageType,
        allowed: RangeProtocol[VersionType],
        dependencies: _Membership[_PackageType, VersionType],
    ) -> None:
        self.package = package
        self.allowed = allowed
        self.dependencies = dependencies


class _CheckingProvider(BaseProvider[_PackageType, VersionType]):
    """Observe real resolver calls without inventing partial-solution context."""

    def __init__(
        self,
        provider: ResolverProvider[_PackageType, VersionType],
        *,
        scenario: ProviderScenario[_PackageType, VersionType],
        expected: _FixtureMembership[_PackageType, VersionType],
        versions: Sequence[VersionType],
        probe_state: _ProbeState[_PackageType, VersionType] | None,
    ) -> None:
        self.provider = provider
        self.scenario = scenario
        self.expected = expected
        self.versions = versions
        self.probe_state = probe_state

        self._answer: _QueryAnswer[_PackageType, VersionType] | None = None
        self._pending = False
        self._known: dict[_PackageType, set[VersionType]] = {}
        self._hashes: list[tuple[VersionType, int]] = []
        self._retained: list[
            tuple[
                _Requirements[_PackageType, VersionType],
                _Membership[_PackageType, VersionType],
            ]
        ] = []
        self._widened: list[_WidenedDependencies[_PackageType, VersionType]] = []

    def _check_retained(self) -> None:
        """Check earlier answers while the provider's resolution is still active."""
        for version, original in self._hashes:
            _compare(
                self.scenario.name,
                "candidate hash changed",
                expected=original,
                observed=hash(version),
            )

        for actual, recorded in self._retained:
            _compare(
                self.scenario.name,
                "returned dependency mapping was mutated",
                expected=recorded,
                observed=_membership(actual, self.scenario.graph),
            )

    def _record_choice(
        self,
        package: _PackageType,
        version: VersionType,
        allowed: RangeProtocol[VersionType],
    ) -> None:
        """Record a real choice and compare it with earlier widened facts."""
        if version not in allowed:
            msg = (
                f"chosen version outside query for {package!r}: "
                f"{version!r} is outside {allowed!r}"
            )
            raise ProviderConformanceError(self.scenario.name, msg)
        if version not in self.expected.graph.get(package, {}):
            msg = f"chosen version outside fixture for {package!r}: {version!r}"
            raise ProviderConformanceError(self.scenario.name, msg)

        self._known.setdefault(package, set()).add(version)
        self._hashes.append((version, hash(version)))

        # Only choices seen in this resolution prove that a version is selectable.
        for widened in self._widened:
            if (
                widened.package == package
                and version in widened.allowed
                and widened.dependencies != self.expected.graph[package][version]
            ):
                msg = f"widening merges unequal dependencies for {package!r}"
                raise ProviderConformanceError(self.scenario.name, msg)

    def has_satisfying_version(
        self, package: _PackageType, version_range: RangeProtocol[VersionType]
    ) -> bool:
        """Probe availability without changing owner-selected decision state."""
        self._check_retained()

        before = None if self.probe_state is None else self.probe_state(self.provider)
        input_membership = _range_membership(version_range, self.versions)
        available = self.provider.has_satisfying_version(package, version_range)

        _compare(
            self.scenario.name,
            "availability probe mutated its range",
            expected=input_membership,
            observed=_range_membership(version_range, self.versions),
        )
        if self.probe_state is not None:
            _compare(
                self.scenario.name,
                "availability probe changed decision state",
                expected=before,
                observed=self.probe_state(self.provider),
            )
        self._check_retained()

        return available

    def choose_version(
        self, package: _PackageType, version_range: RangeProtocol[VersionType]
    ) -> VersionType | None:
        """Retain a real choice until its pending work has been read."""
        # Extra availability probes use the solver's actual context and range.
        available = self.has_satisfying_version(package, version_range)
        input_membership = _range_membership(version_range, self.versions)
        chosen = self.provider.choose_version(package, version_range)

        _compare(
            self.scenario.name,
            "candidate query mutated its range",
            expected=input_membership,
            observed=_range_membership(version_range, self.versions),
        )
        self._check_retained()

        if chosen is not None:
            self._record_choice(package, chosen, version_range)
        self._answer = _QueryAnswer[_PackageType, VersionType](
            package, chosen, available=available
        )

        return chosen

    @override
    def consume_pending_clauses(
        self,
    ) -> list[Incompatibility[_PackageType, VersionType]]:
        """Forward clauses and record whether they replace an absence."""
        clauses = self.provider.consume_pending_clauses()

        self._pending = bool(clauses)

        return clauses

    @override
    def consume_force_backtrack_targets(self) -> list[_PackageType]:
        """Check availability agreement after all pending work is known."""
        targets = self.provider.consume_force_backtrack_targets()

        answer = self._answer
        pending = self._pending
        self._answer = None
        self._pending = False

        if answer is None or (answer.chosen is None and (pending or targets)):
            return targets

        if answer.available != (answer.chosen is not None):
            msg = (
                f"availability probe disagrees for {answer.package!r}: "
                f"reported {answer.available}, chose {answer.chosen!r}"
            )
            raise ProviderConformanceError(self.scenario.name, msg)

        return targets

    def get_dependencies(
        self, package: _PackageType, version: VersionType
    ) -> Mapping[_PackageType, RangeProtocol[VersionType]]:
        """Compare real metadata reads and retain their mappings during this solve."""
        self._check_retained()

        actual = self.provider.get_dependencies(package, version)
        captured = _membership(actual, self.scenario.graph)
        if captured != self.expected.graph[package][version]:
            msg = f"wrong dependencies for {(package, version)!r}"
            raise ProviderConformanceError(self.scenario.name, msg)

        self._retained.append((actual, captured))

        # Repeated reads happen after the real decision, with its original hints.
        repeated = self.provider.get_dependencies(package, version)
        if _membership(repeated, self.scenario.graph) != captured:
            msg = f"dependencies changed for {(package, version)!r}"
            raise ProviderConformanceError(self.scenario.name, msg)

        self._retained.append((repeated, captured))
        self._check_retained()

        return actual

    def widen_decision(
        self, package: _PackageType, version: VersionType
    ) -> RangeProtocol[VersionType] | None:
        """Compare widened facts with versions actually chosen in this resolution."""
        widened = self.provider.widen_decision(package, version)
        if widened is not None:
            if version not in widened:
                msg = f"widening excludes decision for {package!r}"
                raise ProviderConformanceError(self.scenario.name, msg)

            dependencies = self.expected.graph[package][version]
            for known in self._known.get(package, ()):
                if (
                    known in widened
                    and dependencies != self.expected.graph[package][known]
                ):
                    msg = f"widening merges unequal dependencies for {package!r}"
                    raise ProviderConformanceError(self.scenario.name, msg)

            self._widened.append(_WidenedDependencies(package, widened, dependencies))
        self._check_retained()

        return widened

    @override
    def narrow_for_display(
        self, package: _PackageType, constraint: RangeProtocol[VersionType]
    ) -> RangeProtocol[VersionType]:
        """Preserve observed version membership in real error reports."""
        known = (
            tuple(self._known.get(package, ()))
            if package in self.scenario.graph
            else tuple(self.versions)
        )
        original = _range_membership(constraint, known)
        shown = self.provider.narrow_for_display(package, constraint)

        # Returning the same mutated object must not change both sides of the check.
        if _range_membership(shown, known) != original:
            msg = f"display narrowing changes membership for {package!r}"
            raise ProviderConformanceError(self.scenario.name, msg)
        if _range_membership(constraint, known) != original:
            msg = f"display narrowing mutated input for {package!r}"
            raise ProviderConformanceError(self.scenario.name, msg)
        self._check_retained()

        return shown

    @override
    def begin_decision_scan(self) -> Callable[[_PackageType], bool] | None:
        return self.provider.begin_decision_scan()

    @override
    def is_ready(self, package: _PackageType) -> bool:
        return self.provider.is_ready(package)

    def prioritize(
        self,
        package: _PackageType,
        version_range: RangeProtocol[VersionType],
        conflict_counts: Mapping[_PackageType, int],
        culprit_counts: Mapping[_PackageType, int] | None = None,
    ) -> DecisionPriority:
        return self.provider.prioritize(
            package, version_range, conflict_counts, culprit_counts
        )

    @override
    def receive_partial_solution_hint(
        self,
        positive_ranges: Mapping[_PackageType, RangeProtocol[VersionType]],
        decisions: Mapping[_PackageType, VersionType],
    ) -> None:
        self.provider.receive_partial_solution_hint(positive_ranges, decisions)

    def receive_decision_scan_hint(
        self,
        positive_ranges: Mapping[_PackageType, RangeProtocol[VersionType]],
        decisions: Mapping[_PackageType, VersionType],
    ) -> None:
        # This documented hook is optional for structural providers.
        hint = getattr(self.provider, "receive_decision_scan_hint", None)
        if hint is not None:
            hint(positive_ranges, decisions)


def _check_solution(
    scenario: str,
    solution: Solution[_PackageType, VersionType],
    requirements: _Membership[_PackageType, VersionType],
    graph: _OracleGraph[_PackageType, VersionType],
    constraints: _Membership[_PackageType, VersionType],
) -> None:
    """Check the result's pins, reachable packages, edges and roots independently."""
    reachable = _reachable_if_valid(solution.pins, requirements, graph, constraints)
    if reachable is None:
        msg = f"solution violates fixture requirements: pins {solution.pins!r}"
        raise ProviderConformanceError(scenario, msg)

    _compare(
        scenario,
        "solution includes unreachable packages",
        expected=reachable,
        observed=solution.pins.keys(),
    )

    # Installers may visit dependencies in different orders. Each edge occurs once.
    edges = Counter(
        (package, child)
        for package in reachable
        for child in graph[package][solution.pins[package]]
    )
    _compare(
        scenario,
        "solution edges differ from fixture dependencies",
        expected=edges,
        observed=Counter(solution.edges),
    )
    _compare(
        scenario,
        "solution roots differ from input order",
        expected=tuple(requirements),
        observed=solution.roots,
    )


class _ResolutionQuery(Generic[_PackageType, VersionType]):
    """Keep the original root membership for one resolution attempt."""

    __slots__ = ("membership", "scenario")

    def __init__(
        self,
        scenario: ProviderScenario[_PackageType, VersionType],
        membership: _Membership[_PackageType, VersionType],
    ) -> None:
        self.scenario = scenario
        self.membership = membership

    def check(
        self,
        solution: Solution[_PackageType, VersionType] | None,
        expected: _FixtureMembership[_PackageType, VersionType],
        *,
        error: ResolutionError | None = None,
    ) -> None:
        """Validate a plan or verify that no assignment could work."""
        if solution is not None:
            _check_solution(
                self.scenario.name,
                solution,
                self.membership,
                expected.graph,
                expected.constraints,
            )
        elif _has_solution(self.membership, expected.graph, expected.constraints):
            source = "provider" if error is not None else "resolver"
            msg = f"{source} rejected a satisfiable fixture"
            raise ProviderConformanceError(self.scenario.name, msg) from error


def _resolution_queries(
    fixture: ProviderScenario[_PackageType, VersionType],
    expected: _FixtureMembership[_PackageType, VersionType],
    range_type: type[RangeProtocol[VersionType]],
    versions: Sequence[VersionType],
) -> list[_ResolutionQuery[_PackageType, VersionType]]:
    """Vary root order and isolate each version without reinterpreting inputs."""
    original = _ResolutionQuery(fixture, expected.requirements)

    # Only the roots vary. All queries can share the read-only graph and constraints.
    reordered = copy(fixture)
    reordered.requirements = MappingProxyType(
        dict(reversed(tuple(fixture.requirements.items())))
    )
    reversed_membership = dict(reversed(tuple(expected.requirements.items())))
    queries = [original, _ResolutionQuery(reordered, reversed_membership), original]

    # Singleton roots expose omissions hidden by another feasible alternative.
    for package, choices in fixture.graph.items():
        for version in choices:
            scenario = copy(fixture)
            scenario.requirements = MappingProxyType(
                {package: _checked_singleton(range_type, version, versions)}
            )
            membership: dict[_PackageType, frozenset[VersionType]] = {
                package: frozenset((version,))
            }
            queries.append(_ResolutionQuery(scenario, membership))

    return queries


def _check_fixture(
    scenario: ProviderScenario[_PackageType, VersionType],
    expected: _FixtureMembership[_PackageType, VersionType],
    query: _ResolutionQuery[_PackageType, VersionType],
) -> None:
    """Check both the original fixture and the current query's roots."""
    current = _fixture_membership(scenario)
    _compare(
        scenario.name,
        "fixture metadata changed",
        expected=expected.graph,
        observed=current.graph,
    )
    _compare(
        scenario.name,
        "fixture requirements changed",
        expected=expected.requirements,
        observed=current.requirements,
    )
    _compare(
        scenario.name,
        "fixture constraints changed",
        expected=expected.constraints,
        observed=current.constraints,
    )

    # Reordered and singleton queries have separate roots. A callback can
    # change them without touching the original fixture.
    if query.scenario is not scenario:
        _compare(
            scenario.name,
            "fixture requirements changed",
            expected=query.membership,
            observed=_membership(query.scenario.requirements, query.scenario.graph),
        )


def check_provider(
    factory: Callable[
        [ProviderScenario[_PackageType, VersionType]],
        ResolverProvider[_PackageType, VersionType],
    ],
    scenario: ProviderScenario[_PackageType, VersionType],
    *,
    range_type: type[RangeProtocol[VersionType]],
    root_version: VersionType,
    max_combinations: int,
    probe_state: _ProbeState[_PackageType, VersionType] | None = None,
) -> None:
    """Check one small, independently specified fixture against a provider.

    The graph defines the candidate versions and their unchanging dependencies.
    factory receives each query's roots and constraints and returns a fresh provider.
    Contract failures raise ProviderConformanceError with the scenario name.
    max_combinations limits search before the provider is called.
    probe_state may return an independent snapshot of decision state; exclude
    permitted cache and diagnostic changes from that snapshot.
    """
    # Bound the work before calling the provider. Only a conflict needs enumeration.
    expected = _fixture_membership(scenario)
    combinations = prod(
        len(versions) for versions in expected.graph.values() if versions
    )
    if combinations > max_combinations:
        message = (
            f"fixture needs {combinations} combinations, exceeding the budget "
            f"of {max_combinations}"
        )
        raise ValueError(message)

    supplied_versions = tuple(
        dict.fromkeys(
            (
                root_version,
                *(
                    version
                    for choices in scenario.graph.values()
                    for version in choices
                ),
            )
        )
    )
    _check_range_type(range_type, supplied_versions)

    queries = _resolution_queries(scenario, expected, range_type, supplied_versions)
    for query in queries:
        _check_fixture(scenario, expected, query)

        # Provider state belongs to one resolution; shared caches belong to its factory.
        provider = _CheckingProvider(
            factory(query.scenario),
            scenario=query.scenario,
            expected=expected,
            versions=supplied_versions,
            probe_state=probe_state,
        )
        resolver = Resolver[_PackageType, VersionType](
            provider, range_type=range_type, root_version=root_version
        )
        try:
            solution = resolver.solve(
                query.scenario.requirements, query.scenario.constraints
            )
        except ResolutionTerminatedError:
            raise
        except ResolutionError as error:
            if error.incompatibility is None:
                raise

            query.check(None, expected, error=error)
        else:
            query.check(solution, expected)

        _check_fixture(scenario, expected, query)


def _scenarios(
    packages: Sequence[_PackageType],
    versions: tuple[VersionType, ...],
    range_type: type[RangeProtocol[VersionType]],
) -> tuple[ProviderScenario[_PackageType, VersionType], ...]:
    """Build a bounded suite from the caller's package and version key types."""
    packages = tuple(packages)
    if (
        len(packages) != _SCENARIO_PACKAGE_COUNT
        or len(versions) != _SCENARIO_VERSION_COUNT
        or len(set(packages)) != len(packages)
        or len(set(versions)) != len(versions)
    ):
        message = "provide three distinct package keys and two distinct version keys"
        raise ValueError(message)

    _check_range_type(range_type, versions)

    first_package, second_package, third_package = packages
    first_version, second_version = versions
    any_version = range_type.full()
    first_only = range_type.singleton(first_version)
    second_only = range_type.singleton(second_version)

    no_dependencies: dict[_PackageType, RangeProtocol[VersionType]] = {}
    first_dependency: dict[_PackageType, RangeProtocol[VersionType]] = {
        first_package: first_only
    }
    second_dependency: dict[_PackageType, RangeProtocol[VersionType]] = {
        second_package: first_only
    }
    second_alternative: dict[_PackageType, RangeProtocol[VersionType]] = {
        second_package: second_only
    }
    third_dependency: dict[_PackageType, RangeProtocol[VersionType]] = {
        third_package: first_only
    }
    any_second_version: dict[_PackageType, RangeProtocol[VersionType]] = {
        second_package: any_version
    }
    # Version catalogues keep each scenario graph to two mapping levels.
    requires_second: dict[VersionType, _Requirements[_PackageType, VersionType]] = {
        first_version: second_dependency
    }
    requires_third: dict[VersionType, _Requirements[_PackageType, VersionType]] = {
        first_version: third_dependency
    }
    requires_first: dict[VersionType, _Requirements[_PackageType, VersionType]] = {
        first_version: first_dependency
    }
    requires_second_alternative: dict[
        VersionType, _Requirements[_PackageType, VersionType]
    ] = {first_version: second_alternative}
    requires_any_second: dict[VersionType, _Requirements[_PackageType, VersionType]] = {
        first_version: any_second_version
    }
    leaf_versions: dict[VersionType, _Requirements[_PackageType, VersionType]] = {
        first_version: no_dependencies
    }
    two_leaf_versions: dict[VersionType, _Requirements[_PackageType, VersionType]] = {
        first_version: no_dependencies,
        second_version: no_dependencies,
    }
    alternating_dependencies: dict[
        VersionType, _Requirements[_PackageType, VersionType]
    ] = {first_version: second_dependency, second_version: second_alternative}
    equal_dependencies: dict[VersionType, _Requirements[_PackageType, VersionType]] = {
        first_version: second_dependency,
        second_version: second_dependency,
    }

    return (
        ProviderScenario[_PackageType, VersionType]("empty", {}, {}),
        ProviderScenario[_PackageType, VersionType](
            "missing", {first_package: any_version}, {}
        ),
        ProviderScenario[_PackageType, VersionType](
            "chain",
            {first_package: any_version},
            {
                first_package: requires_second,
                second_package: leaf_versions,
            },
        ),
        ProviderScenario[_PackageType, VersionType](
            "diamond",
            {first_package: any_version, second_package: any_version},
            {
                first_package: requires_third,
                second_package: requires_third,
                third_package: leaf_versions,
            },
        ),
        ProviderScenario[_PackageType, VersionType](
            "cycle",
            {first_package: any_version},
            {
                first_package: requires_second,
                second_package: requires_first,
            },
        ),
        ProviderScenario[_PackageType, VersionType](
            "conflicting roots",
            {first_package: first_only, third_package: first_only},
            {
                first_package: requires_second,
                third_package: requires_second_alternative,
                second_package: two_leaf_versions,
            },
        ),
        ProviderScenario[_PackageType, VersionType](
            "backtracking",
            {first_package: any_version, third_package: first_only},
            {
                first_package: alternating_dependencies,
                third_package: requires_second,
                second_package: two_leaf_versions,
            },
        ),
        ProviderScenario[_PackageType, VersionType](
            "reverse backtracking",
            {first_package: any_version, third_package: first_only},
            {
                first_package: alternating_dependencies,
                third_package: requires_second_alternative,
                second_package: two_leaf_versions,
            },
        ),
        ProviderScenario[_PackageType, VersionType](
            "pinned root",
            first_dependency,
            {first_package: two_leaf_versions},
        ),
        ProviderScenario[_PackageType, VersionType](
            "constraint",
            {first_package: any_version},
            {
                first_package: requires_any_second,
                second_package: two_leaf_versions,
            },
            constraints=second_dependency,
        ),
        ProviderScenario[_PackageType, VersionType](
            "unused constraint",
            first_dependency,
            {
                first_package: leaf_versions,
                second_package: leaf_versions,
            },
            constraints={second_package: range_type.empty()},
        ),
        ProviderScenario[_PackageType, VersionType](
            "equal dependencies",
            {first_package: any_version},
            {
                first_package: equal_dependencies,
                second_package: leaf_versions,
            },
        ),
    )


def check_provider_scenarios(
    factory: Callable[
        [ProviderScenario[_PackageType, VersionType]],
        ResolverProvider[_PackageType, VersionType],
    ],
    *,
    packages: Sequence[_PackageType],
    versions: Sequence[VersionType],
    range_type: type[RangeProtocol[VersionType]],
    probe_state: _ProbeState[_PackageType, VersionType] | None = None,
) -> None:
    """Run reusable resolution scenarios using the caller's key and range types.

    Supply three distinct package keys and two distinct version keys.
    The range class must preserve empty, full and singleton membership for them.
    factory receives each scenario and returns a fresh provider for it.
    Checks include conflicts, backtracking, cycles, constraints, repeated solves,
    metadata stability and any widening offered by the provider.
    """
    version_keys = tuple(versions)
    for scenario in _scenarios(packages, version_keys, range_type):
        check_provider(
            factory,
            scenario,
            range_type=range_type,
            # The virtual root has its own key, so any valid version works.
            root_version=version_keys[0],
            max_combinations=_SCENARIO_VERSION_COUNT**_SCENARIO_PACKAGE_COUNT,
            probe_state=probe_state,
        )


def check_resolution_scenarios(
    solve: Callable[
        [ProviderScenario[_PackageType, VersionType]],
        Solution[_PackageType, VersionType] | None,
    ],
    *,
    packages: Sequence[_PackageType],
    versions: Sequence[VersionType],
    range_type: type[RangeProtocol[VersionType]],
) -> None:
    """Check an installer's complete plans against the provider scenarios.

    Supply three distinct package keys and two distinct version keys.
    Solve each query independently. Return a Solution on success and None only
    for an unsatisfiable query. Exceptions from the installer propagate.
    """
    version_keys = tuple(versions)
    for scenario in _scenarios(packages, version_keys, range_type):
        expected = _fixture_membership(scenario)
        queries = _resolution_queries(scenario, expected, range_type, version_keys)
        for query in queries:
            solution = solve(query.scenario)
            query.check(solution, expected)
            _check_fixture(scenario, expected, query)
