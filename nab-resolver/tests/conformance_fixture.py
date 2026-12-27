"""Run the public provider checks on a small graph of integer versions."""

from collections.abc import Mapping
from math import prod

from nab_resolver._compat import override
from nab_resolver.ranges import Range
from nab_resolver.testing import ProviderScenario, check_provider
from nab_resolver.types import RangeProtocol

from .solver_fixtures import DictProvider, Graph


class FixtureProvider(DictProvider):
    """Adapt a finite fixture with ordinary newest-first candidate ordering."""

    def __init__(self, graph: Graph) -> None:
        super().__init__(graph)
        self.graph = graph

    @override
    def has_satisfying_version(
        self, package: str, version_range: RangeProtocol[int]
    ) -> bool:
        return self.choose_version(package, version_range) is not None

    @override
    def get_dependencies(
        self, package: str, version: int
    ) -> Mapping[str, RangeProtocol[int]]:
        return self.graph[package][version]

    @override
    def prioritize(
        self,
        package: str,
        version_range: RangeProtocol[int],
        conflict_counts: Mapping[str, int],
        culprit_counts: Mapping[str, int] | None = None,
    ) -> int:
        return len(self.graph.get(package, {}))


def check_fixture(
    graph: Graph,
    provider: type[FixtureProvider] = FixtureProvider,
    *,
    constraints: dict[str, Range[int]] | None = None,
) -> None:
    """Exercise one test provider through the public third-party check."""
    scenario = ProviderScenario[str, int](
        "custom", {"app": Range.full()}, graph, constraints=constraints
    )
    check_provider(
        lambda _scenario: provider(graph),
        scenario,
        range_type=Range,
        root_version=0,
        max_combinations=prod(max(1, len(versions)) for versions in graph.values()),
    )
