"""Deliver current solver snapshots before ordering and availability refresh."""

from collections.abc import Mapping

import pytest

from nab_resolver._compat import override
from nab_resolver.ranges import Range
from nab_resolver.resolver import BaseProvider, Resolver
from nab_resolver.root import ROOT
from nab_resolver.types import RangeProtocol

from ..solver_fixtures import DictProvider


class HintProvider(BaseProvider[int, int]):
    """Expose one parent's pin before an unrelated root is selected."""

    def __init__(self) -> None:
        self.decisions: Mapping[int, int] = {}
        self.hints: list[Mapping[int, int]] = []
        self.queries: list[int] = []
        self.priority_calls = 0

    @override
    def receive_partial_solution_hint(
        self,
        positive_ranges: Mapping[int, RangeProtocol[int]],
        decisions: Mapping[int, int],
    ) -> None:
        self.decisions = decisions
        self.hints.append(decisions)

    def choose_version(
        self, package: int, version_range: RangeProtocol[int]
    ) -> int | None:
        self.queries.append(package)
        return 1 if 1 in version_range else None

    def has_satisfying_version(
        self, package: int, version_range: RangeProtocol[int]
    ) -> bool:
        return 1 in version_range

    def get_dependencies(self, package: int, version: int) -> dict[int, Range[int]]:
        return {20: Range[int].singleton(1)} if package == 10 else {}

    def prioritize(
        self,
        package: int,
        version_range: RangeProtocol[int],
        conflict_counts: Mapping[int, int],
        culprit_counts: Mapping[int, int] | None = None,
    ) -> int:
        self.priority_calls += 1
        return int(package != 10 and not (package == 20 and 10 in self.decisions))

    def widen_decision(self, package: int, version: int) -> None:
        return None


@pytest.mark.parametrize("dynamic", [False, True])
def test_new_parent_pin_precedes_unpinned_competitor(*, dynamic: bool) -> None:
    provider = HintProvider()
    resolver = Resolver(
        provider, availability_generation=(lambda: 0) if dynamic else None
    )
    result = resolver.solve({10: Range[int].singleton(1), 30: Range[int].full()})
    assert result.pins == {10: 1, 20: 1, 30: 1}
    assert provider.queries == ([10, 20, 30] if dynamic else [10, 30, 20])
    assert [set(hint) for hint in provider.hints] == [
        set(),
        {10},
        {10, 20} if dynamic else {10, 30},
    ]


def test_deferred_refresh_reads_the_current_snapshot() -> None:
    provider = HintProvider()
    observations: list[bool] = []
    resolvers: list[Resolver[int, int]] = []

    def generation() -> int:
        if resolvers and resolvers[0].solution.undecided_packages():
            observations.append(provider.decisions == resolvers[0].solution.decisions())
        return 0

    resolver = Resolver(provider, availability_generation=generation)
    resolvers.append(resolver)
    resolver.solve({10: Range[int].singleton(1), 30: Range[int].full()})
    assert observations
    assert all(observations)


def test_empty_solve_delivers_no_hint_or_query() -> None:
    provider = HintProvider()
    resolver = Resolver(provider, availability_generation=lambda: 0)
    assert resolver.solve({}).pins == {}
    assert provider.hints == []
    assert provider.queries == []


class SnapshotProvider(DictProvider):
    """Retain both hint types across advancement and backtracking."""

    def __init__(self) -> None:
        super().__init__({"app": {2: {"missing": Range.singleton(1)}, 1: {}}})
        self.choice_hints: list[
            tuple[Mapping[str, RangeProtocol[int]], Mapping[str, int]]
        ] = []
        self.scan_hints: list[
            tuple[Mapping[str, RangeProtocol[int]], Mapping[str, int]]
        ] = []

    @override
    def receive_partial_solution_hint(
        self,
        positive_ranges: Mapping[str, RangeProtocol[int]],
        decisions: Mapping[str, int],
    ) -> None:
        self.choice_hints.append((positive_ranges, decisions))

    def receive_decision_scan_hint(
        self,
        positive_ranges: Mapping[str, RangeProtocol[int]],
        decisions: Mapping[str, int],
    ) -> None:
        self.scan_hints.append((positive_ranges, decisions))


@pytest.mark.parametrize("scan", [False, True], ids=["choose", "scan"])
def test_provider_hints_keep_real_package_keys_after_backtracking(
    *, scan: bool
) -> None:
    provider = SnapshotProvider()
    resolver = Resolver(provider)

    solution = resolver.solve({"app": Range.full()})

    assert resolver.stats.backjumps > 0
    assert solution.pins == {"app": 1}
    hints = provider.scan_hints if scan else provider.choice_hints
    retained_ranges, retained_decisions = next(
        (ranges, decisions) for ranges, decisions in hints if decisions.get("app") == 2
    )
    assert dict(retained_decisions.items()) == {"app": 2}
    assert len(retained_decisions) == 1
    assert tuple(retained_decisions) == ("app",)
    assert retained_ranges["app"] == Range.singleton(2)
    assert dict(retained_ranges.items()) == {
        "app": Range.singleton(2),
        "missing": Range.singleton(1),
    }
    assert all(ROOT not in snapshot for pair in hints for snapshot in pair)
