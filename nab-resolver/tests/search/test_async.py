"""Decision preparation for providers that fetch data on an event loop."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

import pytest

from nab_resolver._compat import override
from nab_resolver.errors import ResolutionError, ResolutionLimitError
from nab_resolver.ranges import Range
from nab_resolver.resolver import Reschedule, Resolver
from nab_resolver.types import RangeProtocol, RootRequirement

from ..solver_fixtures import DictProvider, Graph


class Listings(DictProvider):
    """Populate the graph on demand and record the snapshot at each wait."""

    def __init__(self) -> None:
        self.loaded: Graph = {}
        super().__init__(self.loaded)
        self.requests: list[tuple[str, RangeProtocol[int]]] = []
        self.decisions: Mapping[str, int] = {}
        self.snapshots: list[dict[str, int]] = []

    @override
    def receive_partial_solution_hint(
        self,
        positive_ranges: Mapping[str, RangeProtocol[int]],
        decisions: Mapping[str, int],
    ) -> None:
        self.decisions = decisions

    async def prepare(self, package: str, allowed: RangeProtocol[int]) -> None:
        await asyncio.sleep(0)
        self.requests.append((package, allowed))
        self.snapshots.append(dict(self.decisions))
        self.loaded[package] = {
            "app": {2: {"lib": Range.at_least(2)}, 1: {"lib": Range.full()}},
            "lib": {1: {}},
        }.get(package, {})

    @override
    def choose_version(
        self, package: str, version_range: RangeProtocol[int]
    ) -> int | None:
        name, allowed = self.requests[-1]
        assert name == package
        assert allowed is version_range

        return super().choose_version(package, version_range)


@pytest.mark.parametrize("dynamic", [False, True])
def test_prepare_before_choice_and_after_backjump(*, dynamic: bool) -> None:
    listings = Listings()
    generation = (lambda: 0) if dynamic else None
    resolver = Resolver(listings, availability_generation=generation)
    roots = [RootRequirement("app", Range[int].full(), "app")]
    constraints = {"app": Range[int].at_most(2)}

    solution = asyncio.run(
        resolver.solve_async(roots, constraints, prepare=listings.prepare)
    )

    assert solution.pins == {"app": 1, "lib": 1}
    assert solution.edges == (("app", "lib"),)
    assert solution.roots == ("app",)
    assert resolver.stats.backjumps == 1
    assert [name for name, _ in listings.requests] == ["app", "lib", "app", "lib"]
    assert 2 not in listings.requests[2][1]
    assert listings.snapshots == [{}, {"app": 2}, {}, {"app": 1}]

    reference = Resolver(
        DictProvider(listings.loaded), availability_generation=generation
    )
    assert reference.solve(roots, constraints) == solution
    assert reference.stats == resolver.stats


def test_prepare_receives_only_reachable_constraints() -> None:
    listings = Listings()
    resolver = Resolver(listings)
    constraints = {"app": Range.singleton(1), "unused": Range.singleton(4)}

    solution = asyncio.run(
        resolver.solve_async(
            {"app": Range.full()}, constraints, prepare=listings.prepare
        )
    )

    assert solution.pins == {"app": 1, "lib": 1}
    assert listings.requests == [("app", Range.singleton(1)), ("lib", Range.full())]


def test_missing_package_and_empty_request() -> None:
    listings = Listings()
    resolver = Resolver(listings)

    with pytest.raises(ResolutionError, match="missing"):
        asyncio.run(
            resolver.solve_async({"missing": Range.full()}, prepare=listings.prepare)
        )

    solution = asyncio.run(resolver.solve_async({}, prepare=listings.prepare))

    assert not solution.pins
    assert listings.requests == [("missing", Range.full())]


def test_round_limit_survives_preparation() -> None:
    listings = Listings()
    resolver = Resolver(listings, max_iterations=1)

    with pytest.raises(ResolutionLimitError):
        asyncio.run(
            resolver.solve_async({"app": Range.full()}, prepare=listings.prepare)
        )

    assert listings.requests == [("app", Range.full())]


@pytest.mark.parametrize("failure", [OSError("offline"), asyncio.CancelledError()])
def test_interrupted_preparation_does_not_decide(failure: BaseException) -> None:
    listings = Listings()
    resolver = Resolver(listings)

    async def interrupt(package: str, allowed: RangeProtocol[int]) -> None:
        await listings.prepare(package, allowed)
        raise failure

    async def run() -> None:
        # Python 3.10 can replace CancelledError when it crosses a task boundary.
        with pytest.raises(type(failure)) as raised:
            await resolver.solve_async({"lib": Range.full()}, prepare=interrupt)

        assert raised.value is failure

    asyncio.run(run())

    assert resolver.stats.decisions == 1  # Only the virtual root.

    solution = asyncio.run(
        resolver.solve_async({"lib": Range.full()}, prepare=listings.prepare)
    )

    assert solution.pins == {"lib": 1}


def test_reentrant_solve_cannot_replace_suspended_state() -> None:
    listings = Listings()
    resolver = Resolver(listings)

    async def prepare(package: str, allowed: RangeProtocol[int]) -> None:
        with pytest.raises(RuntimeError, match="separate resolver"):
            resolver.solve({})
        with pytest.raises(RuntimeError, match="separate resolver"):
            await resolver.solve_async({}, prepare=listings.prepare)

        await listings.prepare(package, allowed)

    solution = asyncio.run(resolver.solve_async({"lib": Range.full()}, prepare=prepare))

    assert solution.pins == {"lib": 1}


def test_prepare_can_refresh_a_pending_priority() -> None:
    ordered: list[str] = []
    ranked: list[str] = []

    class Provider(DictProvider):
        ready: str | None = None

        @override
        def prioritize(
            self,
            package: str,
            version_range: RangeProtocol[int],
            conflict_counts: Mapping[str, int],
            culprit_counts: Mapping[str, int] | None = None,
        ) -> int:
            ranked.append(package)
            return 0 if self.ready == package else 1

    async def prepare(package: str, allowed: RangeProtocol[int]) -> list[str] | None:
        ordered.append(package)
        if package == "first":
            provider.ready = "last"
            return ["last"]

        return None

    full = Range[int].full()
    roots = {"first": full, "middle": full, "last": full}
    provider = Provider({name: {1: {}} for name in roots})

    solution = asyncio.run(Resolver(provider).solve_async(roots, prepare=prepare))

    assert solution.roots == tuple(roots)
    assert ordered == ["first", "last", "middle"]
    assert ranked.count("last") == 2
    assert ranked.count("middle") == 1


@pytest.mark.parametrize("dynamic", [False, True])
def test_reschedule_keeps_decisions_and_refreshes_priorities(*, dynamic: bool) -> None:
    full = Range[int].full()
    roots = {"first": full, "lib": full, "middle": full, "last": full}
    graph: Graph = {
        "first": {1: {}},
        "lib": {2: {}, 1: {}},
        "middle": {1: {"lib": Range.singleton(1)}},
        "last": {1: {}},
    }
    requests: list[str] = []

    class Provider(DictProvider):
        waiting = False

        @override
        def prioritize(
            self,
            package: str,
            version_range: RangeProtocol[int],
            conflict_counts: Mapping[str, int],
            culprit_counts: Mapping[str, int] | None = None,
        ) -> int:
            return 0 if self.waiting and package == "last" else 1

        @override
        def is_ready(self, package: str) -> bool:
            return not self.waiting or package != "lib"

    provider = Provider(graph)

    async def prepare(
        package: str, allowed: RangeProtocol[int]
    ) -> Reschedule[str] | None:
        requests.append(package)
        if package == "lib" and not provider.waiting:
            assert 2 in allowed
            provider.waiting = True
            return Reschedule(["last"])

        return None

    resolver = Resolver(
        provider, availability_generation=(lambda: 0) if dynamic else None
    )
    solution = asyncio.run(resolver.solve_async(roots, prepare=prepare))

    assert requests == ["first", "lib", "last", "middle", "lib"]
    assert solution.pins == dict.fromkeys(roots, 1)
    assert resolver.stats.decisions == 5
    assert resolver.stats.backjumps == 0


def test_rescheduling_uses_the_round_budget() -> None:
    provider = DictProvider({"app": {1: {}}})
    resolver = Resolver(provider, max_iterations=2)

    async def prepare(package: str, allowed: RangeProtocol[int]) -> Reschedule[str]:
        return Reschedule()

    with pytest.raises(ResolutionLimitError):
        asyncio.run(resolver.solve_async({"app": Range.full()}, prepare=prepare))

    assert resolver.stats.rounds == 2
    assert resolver.stats.decisions == 1  # Only the virtual root.
