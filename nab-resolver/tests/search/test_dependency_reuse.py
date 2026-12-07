"""Dependency processing across decisions, restarts, and solves."""

from __future__ import annotations

from collections import UserDict
from collections.abc import ItemsView, Mapping

from nab_resolver._compat import override
from nab_resolver.ranges import Range
from nab_resolver.resolver import Resolver
from nab_resolver.types import IncompatibilityCause, RangeProtocol, SelfDependency

from ..solver_fixtures import DecisionLogObserver, DictProvider, LogEntry


class CountedDependencies(UserDict[str, RangeProtocol[int]]):
    """Count reads of requirement ranges without counting the final edge walk."""

    def __init__(self, dependencies: Mapping[str, RangeProtocol[int]]) -> None:
        super().__init__(dependencies)
        self.reads = 0

    @override
    def items(self) -> ItemsView[str, RangeProtocol[int]]:
        self.reads += 1
        return super().items()


class CountingProvider(DictProvider):
    """Return a new dependency mapping on every request for d at version 4."""

    def __init__(self, packages: dict[str, dict[int, dict[str, Range]]]) -> None:
        super().__init__(packages)
        self.returned_mappings: list[CountedDependencies] = []

    @override
    def get_dependencies(
        self, package: str, version: int
    ) -> Mapping[str, RangeProtocol[int]]:
        dependencies = super().get_dependencies(package, version)
        if (package, version) != ("d", 4):
            return dependencies

        counted = CountedDependencies(dependencies)
        self.returned_mappings.append(counted)
        return counted


class WideningProvider(CountingProvider):
    @override
    def widen_decision(self, package: str, version: int) -> RangeProtocol[int] | None:
        if (package, version) == ("d", 4) and len(self.returned_mappings) > 1:
            return Range.between(3, 5)
        return None


def backjump_packages() -> dict[str, dict[int, dict[str, Range]]]:
    """Decide d after b, then let c's requirement on b undo both decisions."""
    return {
        "b": {1: {}, 2: {}, 3: {}, 4: {}},
        "d": {version: {"e": Range.full()} for version in range(1, 5)},
        "c": {version: {"b": Range.singleton(1)} for version in range(1, 6)},
        "e": {1: {}},
    }


def test_a_repeated_decision_reuses_its_dependencies() -> None:
    provider = CountingProvider(backjump_packages())
    log: list[LogEntry] = []
    resolver = Resolver(provider, observer=DecisionLogObserver(log))
    roots = {name: Range.full() for name in ("b", "c", "d")}

    solution = resolver.solve(roots)

    assert solution.pins == {"b": 1, "c": 5, "d": 4, "e": 1}
    assert resolver.stats.backjumps >= 1
    assert log.count(("decide", "d", 4)) == 2
    assert [mapping.reads for mapping in provider.returned_mappings] == [1, 0, 0]


def test_a_wider_parent_range_requires_a_fresh_dependency_read() -> None:
    provider = WideningProvider(backjump_packages())
    resolver = Resolver(provider)
    roots = {name: Range.full() for name in ("b", "c", "d")}

    solution = resolver.solve(roots)

    assert solution.pins == {"b": 1, "c": 5, "d": 4, "e": 1}
    assert [mapping.reads for mapping in provider.returned_mappings] == [1, 1, 0]
    assert [
        clause.terms[0].constraint
        for clause in resolver.incompatibilities
        if clause.cause is IncompatibilityCause.DEPENDENCY
        and clause.terms[0].package == "d"
    ] == [Range.between(3, 5)]


def test_a_repeated_self_dependency_reuses_its_clause() -> None:
    first = CountedDependencies({"d": Range.singleton(3)})
    repeated = CountedDependencies(first)
    resolver = Resolver(DictProvider({}))

    resolver._record_dependency_clauses("d", 4, Range.singleton(4), first)
    resolver._record_dependency_clauses("d", 4, Range.singleton(4), repeated)

    assert first.reads == 1
    assert repeated.reads == 0
    (clause,) = resolver.incompatibilities
    assert isinstance(clause, SelfDependency)
    assert clause.dependency_range == Range.singleton(3)


def test_a_restart_reuses_processed_dependencies() -> None:
    # b and d are decided before a. Only a at version 1 can use b.
    packages = {
        "b": {1: {}},
        "d": {4: {"e": Range.full()}},
        "a": {version: {"b": Range.at_least(version)} for version in range(1, 11)},
        "e": {1: {}},
    }
    provider = CountingProvider(packages)
    log: list[LogEntry] = []
    resolver = Resolver(provider, observer=DecisionLogObserver(log))
    roots = {name: Range.full() for name in ("a", "b", "d")}

    solution = resolver.solve(roots)

    assert solution.pins == {"a": 1, "b": 1, "d": 4, "e": 1}
    assert resolver.stats.restarts >= 1
    assert log.count(("decide", "d", 4)) > 1
    assert sum(mapping.reads for mapping in provider.returned_mappings) == 1


def test_a_new_solve_uses_updated_dependencies() -> None:
    dependencies = {"e": Range.singleton(1)}
    provider = DictProvider({"d": {1: dependencies}, "e": {1: {}, 2: {}}})
    resolver = Resolver(provider)
    first = resolver.solve({"d": Range.full()})

    dependencies["e"] = Range.singleton(2)
    second = resolver.solve({"d": Range.full()})

    assert first.pins == {"d": 1, "e": 1}
    assert second.pins == {"d": 1, "e": 2}
