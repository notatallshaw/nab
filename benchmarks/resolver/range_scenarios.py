"""Benchmark ``nab_resolver.Range`` through the resolver that defaults to it.

Usage:
    python -m benchmarks.resolver.range_scenarios
    python -m benchmarks.resolver.range_scenarios --scenario conflict-free-fanout
    python -m benchmarks.resolver.range_scenarios --repeats 9 --json out.json

``Range`` is what ``Resolver`` and ``PartialSolution`` fall back to when a
consumer passes no ``range_type``, and nab-project always passes packaging's
``VersionRange``, so nothing in nab's other benchmark suites runs it. A change
to Range's algebra can win on one graph shape and lose on another, so three
regimes run here: ``wrong-package-backtracking`` drives the set predicates and
the differences that fragment a range, ``conflict-free-fanout`` is almost all
membership tests against single-interval ranges, and
``satisfied-ceiling-fanin`` puts every ``relation`` question the resolver asks
on a requirement that already holds, so all of them answer SUBSET.

The report counts Range calls, including hash calls that had to compute a hash,
and records the number of intervals in each range tested for membership. Each
scenario also reports its solution digest and search counts. Check those before
comparing CPU times. The number of calls to ``__hash__`` can vary between Python
versions. See the adjacent README for the workloads and examples.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import statistics
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict
from unittest.mock import patch

from nab_resolver.ranges import Range
from nab_resolver.resolver import BaseProvider, Resolver

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from typing import Concatenate, ParamSpec, TypeVar

    from nab_resolver.resolver import ResolverStats
    from nab_resolver.types import RangeProtocol

    _Operands = ParamSpec("_Operands")
    _RangeResult = TypeVar("_RangeResult")

# package -> version -> dependency -> required range.
Graph = dict[str, dict[int, dict[str, Range[int]]]]

FANOUT_RELEASES = 50
DEFAULT_REPEATS = 5

# The release the fan-in's anchor caps its hub at, leaving every other
# dependent's cap above it and so already satisfied.
FANIN_SUPPORTED = 200

# Hub releases every dependent excludes, which is what leaves the hub's range
# in several intervals rather than one.
FANIN_YANKED = (3, 8, 13, 18, 23)

# The Range methods worth counting: the set predicates, the operators an
# implementation might answer them with, and the equality and hash a dict keyed
# by ranges calls.
COUNTED_METHODS = (
    "__and__",
    "__contains__",
    "__eq__",
    "__hash__",
    "__invert__",
    "__or__",
    "__sub__",
    "is_disjoint",
    "is_subset",
    "relation",
)


def wrong_package_backtracking_graph(releases: int) -> Graph:
    """Build the graph where every root but the oldest is unsatisfiable.

    Root ``k`` wants ``left k`` and ``right k-1``, which pin different versions
    of one shared package, so the resolver works its way down from the newest
    root and conflicts on the way.
    """
    graph: Graph = {"root": {}, "left": {}, "right": {}, "shared": {}}
    for index in range(1, releases + 1):
        lagging = max(1, index - 1)
        graph["shared"][index] = {}
        graph["left"][index] = {"shared": Range.singleton(index)}
        graph["right"][lagging] = {"shared": Range.singleton(lagging)}
        graph["root"][index] = {
            "left": Range.singleton(index),
            "right": Range.singleton(lagging),
        }
    return graph


def conflict_free_fanout_graph(packages: int) -> Graph:
    """Build one root depending on ``packages`` leaves of ``FANOUT_RELEASES`` each.

    Nothing depends on anything else, so no range ever gains a second interval
    and the resolve is dominated by membership tests during prioritization.
    """
    root: dict[str, Range[int]] = {}
    graph: Graph = {"root": {1: root}}
    for index in range(packages):
        name = f"p{index}"
        graph[name] = {version: {} for version in range(1, FANOUT_RELEASES + 1)}
        root[name] = Range.at_least(2)
    return graph


def _hub_ceiling(cap: int) -> Range[int]:
    """Return ``hub <= cap`` with the yanked releases cut out of it."""
    ceiling = Range[int].at_most(cap)
    for yanked in FANIN_YANKED:
        ceiling -= Range.singleton(yanked)
    return ceiling


def satisfied_ceiling_fanin_graph(dependents: int) -> Graph:
    """Build one root over ``dependents`` packages that all cap a single hub.

    ``anchor`` is the only package with one release, so the provider's
    prioritization decides it first and the hub's range is settled before any
    other dependent is looked at. Every remaining requirement caps the hub
    above that, at its own release, so every ``relation`` the resolver asks
    answers SUBSET, against a range the yanked releases have cut into
    ``len(FANIN_YANKED) + 1`` intervals.
    """
    releases = FANIN_SUPPORTED + dependents
    graph: Graph = {
        "root": {1: {}},
        "hub": {version: {} for version in range(1, releases + 1)},
        "anchor": {1: {"hub": _hub_ceiling(FANIN_SUPPORTED)}},
    }

    root = graph["root"][1]
    root["anchor"] = Range.at_least(1)

    for index in range(dependents):
        name = f"d{index}"
        ceiling = _hub_ceiling(FANIN_SUPPORTED + 1 + index)
        graph[name] = {version: {"hub": ceiling} for version in range(1, 3)}
        root[name] = Range.at_least(1)

    return graph


@dataclass(frozen=True)
class Scenario:
    """One graph shape and the size the standard run builds it at."""

    id: str
    size: int
    build: Callable[[int], Graph]


SCENARIOS = (
    Scenario("wrong-package-backtracking", 64, wrong_package_backtracking_graph),
    Scenario("conflict-free-fanout", 120, conflict_free_fanout_graph),
    Scenario("satisfied-ceiling-fanin", 1000, satisfied_ceiling_fanin_graph),
)


class GraphProvider(BaseProvider[str, int]):
    """Answer from an in-memory graph, newest release first."""

    def __init__(self, graph: Graph) -> None:
        """Index ``graph``'s releases newest first for the version scans."""
        self._graph = graph
        self._newest_first = {
            package: sorted(releases, reverse=True)
            for package, releases in graph.items()
        }

    def choose_version(
        self, package: str, version_range: RangeProtocol[int]
    ) -> int | None:
        """Return the newest release of ``package`` inside ``version_range``."""
        for version in self._newest_first.get(package, ()):
            if version in version_range:
                return version
        return None

    def has_satisfying_version(
        self, package: str, version_range: RangeProtocol[int]
    ) -> bool:
        """Return whether any release of the package satisfies the requested range."""
        return any(v in version_range for v in self._newest_first.get(package, ()))

    def get_dependencies(self, package: str, version: int) -> Mapping[str, Range[int]]:
        """Return the recorded dependency ranges for one release."""
        return self._graph.get(package, {}).get(version, {})

    def prioritize(
        self,
        package: str,
        version_range: RangeProtocol[int],
        conflict_counts: Mapping[str, int],
        culprit_counts: Mapping[str, int] | None = None,
    ) -> int:
        """Decide the package with the fewest releases still in range first."""
        del conflict_counts, culprit_counts
        return sum(1 for v in self._newest_first.get(package, ()) if v in version_range)

    def widen_decision(self, package: str, version: int) -> None:
        """Keep the exact singleton: nothing here widens a decision."""
        del package, version


def solution_digest(solution: Mapping[str, int]) -> str:
    """Identify a solution by its contents, so two separate runs can be compared.

    A change to ``Range`` that reaches a different answer agrees with itself on
    every repeat, so nothing inside one run can see it.
    """
    lines = "\n".join(
        f"{package} {version}" for package, version in sorted(solution.items())
    )
    return hashlib.sha256(lines.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class Resolution:
    """One resolve: the solution, the search counters, and the range type used."""

    solution: dict[str, int]
    stats: ResolverStats[str]
    range_type: str

    @property
    def digest(self) -> str:
        """Short stable identity for the solution this resolve reached."""
        return solution_digest(self.solution)

    @property
    def search_counts(self) -> dict[str, int]:
        """The search counters included in the JSON report."""
        return {
            "rounds": self.stats.rounds,
            "decisions": self.stats.decisions,
            "conflicts": self.stats.conflicts,
        }

    def check_repeat(self, repeated: Resolution, scenario: str) -> None:
        """Require the same pins, rounds, decisions and conflicts for each run."""
        if repeated.solution != self.solution:
            msg = f"{scenario}: repeated resolve selected a different solution"
            raise RuntimeError(msg)
        if repeated.search_counts != self.search_counts:
            msg = f"{scenario}: repeated resolve reported different search counts"
            raise RuntimeError(msg)


def resolve_once(graph: Graph) -> Resolution:
    """Resolve ``graph`` with every ``Resolver`` argument left at its default.

    The range type is read back off the resolver rather than declared, so a
    report cannot claim to have exercised ``Range`` when it did not.
    """
    resolver: Resolver[str, int] = Resolver(GraphProvider(graph))
    solution = resolver.resolve({"root": Range[int].full()})
    range_type = resolver.range_type
    return Resolution(
        solution=solution,
        stats=resolver.stats,
        range_type=f"{range_type.__module__}.{range_type.__qualname__}",
    )


@dataclass
class IntervalCensus:
    """Intervals per receiver, counted over every membership test."""

    tests: int = 0
    intervals: int = 0
    largest: int = 0

    def record(self, count: int) -> None:
        """Fold in one membership test against a range of ``count`` intervals."""
        self.tests += 1
        self.intervals += count
        self.largest = max(self.largest, count)

    @property
    def mean(self) -> float:
        """Mean intervals per membership test, or zero when none ran."""
        return self.intervals / self.tests if self.tests else 0.0


@dataclass
class RangeTraffic:
    """What one resolve asked of ``Range``."""

    counts: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(COUNTED_METHODS, 0)
    )
    census: IntervalCensus = field(default_factory=IntervalCensus)
    # Calls that found the hash memo empty and so walked the intervals.
    hash_misses: int = 0


def _count_calls(
    traffic: RangeTraffic,
    name: str,
    original: Callable[Concatenate[Range[int], _Operands], _RangeResult],
) -> Callable[Concatenate[Range[int], _Operands], _RangeResult]:
    """Count calls without changing the operation's arguments or result."""

    def counted(
        self: Range[int], /, *args: _Operands.args, **kwargs: _Operands.kwargs
    ) -> _RangeResult:
        traffic.counts[name] += 1
        if name == "__contains__":
            traffic.census.record(len(self._intervals))
        elif name == "__hash__" and self._hash == 0:
            traffic.hash_misses += 1

        return original(self, *args, **kwargs)

    return counted


def resolve_with_counters(graph: Graph) -> tuple[Resolution, RangeTraffic]:
    """Return the solution, search counts and Range calls from one resolve."""
    traffic = RangeTraffic()

    # Restore Range's methods before the first timed run, even if the resolve fails.
    with ExitStack() as patches:
        for name in COUNTED_METHODS:
            counted = _count_calls(traffic, name, getattr(Range, name))
            patches.enter_context(patch.object(Range, name, counted))
        resolution = resolve_once(graph)
    return resolution, traffic


@dataclass(frozen=True)
class Measurement:
    """One scenario's resolve, its Range traffic, and its CPU samples."""

    scenario: Scenario
    resolution: Resolution
    traffic: RangeTraffic
    cpu_seconds: list[float]

    @property
    def median_cpu(self) -> float:
        """Median process CPU seconds across the timed repeats."""
        return statistics.median(self.cpu_seconds)


def measure(scenario: Scenario, repeats: int) -> Measurement:
    """Warm up one scenario, count its Range calls, then time ``repeats`` solves.

    The counted resolve is not the first against this graph, so the hash misses
    it reports come from the ranges a resolve builds rather than from the
    graph's own literals.

    All solves must agree on the selected versions and reported search counters.
    """
    graph = scenario.build(scenario.size)
    warmup = resolve_once(graph)
    resolution, traffic = resolve_with_counters(graph)
    resolution.check_repeat(warmup, scenario.id)

    cpu_seconds = []
    for _ in range(repeats):
        start = time.process_time()
        repeated = resolve_once(graph)
        cpu_seconds.append(time.process_time() - start)
        resolution.check_repeat(repeated, scenario.id)

    return Measurement(scenario, resolution, traffic, cpu_seconds)


class _ScenarioReport(TypedDict):
    id: str
    size: int
    range_type: str
    digest: str
    search: dict[str, int]
    range_calls: dict[str, int]
    hash_misses: int
    intervals: dict[str, int | float]
    cpu_seconds: list[float]


class RangeReport(TypedDict):
    """The interpreter and measurements for one suite invocation."""

    schema: int
    python: str
    repeats: int
    scenarios: list[_ScenarioReport]


def build_report(measurements: Sequence[Measurement], repeats: int) -> RangeReport:
    """Assemble the JSON report for a finished run."""
    return {
        "schema": 1,
        "python": platform.python_version(),
        "repeats": repeats,
        "scenarios": [
            {
                "id": measurement.scenario.id,
                "size": measurement.scenario.size,
                "range_type": measurement.resolution.range_type,
                "digest": measurement.resolution.digest,
                "search": measurement.resolution.search_counts,
                "range_calls": measurement.traffic.counts,
                "hash_misses": measurement.traffic.hash_misses,
                "intervals": {
                    "max": measurement.traffic.census.largest,
                    "mean": measurement.traffic.census.mean,
                },
                "cpu_seconds": measurement.cpu_seconds,
            }
            for measurement in measurements
        ],
    }


def _print_summary(measurements: Sequence[Measurement]) -> None:
    """Print one row per scenario, then the Range calls behind each row."""
    print(
        "scenario                   size digest       rounds decisions conflicts"
        " intervals_max intervals_mean median_ms"
    )
    for measurement in measurements:
        stats = measurement.resolution.stats
        census = measurement.traffic.census
        print(
            f"{measurement.scenario.id:<26}"
            f" {measurement.scenario.size:>4}"
            f" {measurement.resolution.digest:<12}"
            f" {stats.rounds:>6}"
            f" {stats.decisions:>9}"
            f" {stats.conflicts:>9}"
            f" {census.largest:>13}"
            f" {census.mean:>14.2f}"
            f" {measurement.median_cpu * 1000:>9.2f}"
        )

    print()
    for measurement in measurements:
        calls = " ".join(
            f"{name}={count}"
            for name, count in sorted(measurement.traffic.counts.items())
        )
        misses = measurement.traffic.hash_misses
        print(f"{measurement.scenario.id}: {calls} hash_misses={misses}")


def main(argv: list[str] | None = None) -> None:
    """Run the selected scenarios against the resolver's default range type."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", action="append", default=[])
    parser.add_argument("--repeats", type=int, default=DEFAULT_REPEATS)
    parser.add_argument("--json", type=Path)
    args = parser.parse_args(argv)
    if args.repeats < 1:
        parser.error("--repeats must be at least 1")

    requested = set(args.scenario)
    unknown = requested - {scenario.id for scenario in SCENARIOS}
    if unknown:
        parser.error(f"unknown --scenario values: {sorted(unknown)}")

    selected = [
        scenario for scenario in SCENARIOS if not requested or scenario.id in requested
    ]
    measurements = [measure(scenario, args.repeats) for scenario in selected]

    _print_summary(measurements)
    if args.json is not None:
        report = build_report(measurements, args.repeats)
        args.json.write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n"
        )


if __name__ == "__main__":
    main()
