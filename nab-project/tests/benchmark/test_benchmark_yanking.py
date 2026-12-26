"""Standard and canary runners preserve original pins for production admission."""

from __future__ import annotations

import sys
from contextlib import nullcontext
from functools import partial
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from packaging.version import Version

from benchmarks.project import canary, scenarios
from benchmarks.project._shared import solve
from benchmarks.project._shared.config import (
    YankStats,
    build_benchmark_config,
    build_benchmark_provider,
    build_benchmark_resolver_inputs,
    parse_requirements,
    retry_yanked_resolution,
)
from benchmarks.project._shared.host import BenchmarkHost, BenchmarkTimeout
from nab_provider.targets.model import ResolveTarget
from nab_provider.yanked.search import YankSearchProvider
from nab_resolver.errors import (
    ResolutionInvariantError,
    ResolutionLimitError,
    ResolutionStalledError,
    ResolutionTerminatedError,
)
from nab_resolver.resolver import Resolver
from nab_resolver.types import Incompatibility, IncompatibilityCause

from ..yanked_releases import make_release_coordinator

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from nab_provider.errors import YankAdmissionRequiredError
    from nab_provider.fetch_port import FetchPort
    from nab_provider.provider import Provider
    from nab_resolver.types import (
        PackageType,
        RangeProtocol,
        RootRequirement,
        VersionType,
    )

pytestmark = pytest.mark.benchmark

SOLVER_COUNTERS = (
    "decisions",
    "conflicts",
    "backjumps",
    "restarts",
    "incompatibilities_learned",
)


def _run(
    monkeypatch: pytest.MonkeyPatch,
    runner: str,
    coordinator: FetchPort,
    roots: list[str],
    constraint: str | None = None,
) -> tuple[bool, str | None, Mapping[str, float]]:
    """Use the real retry path in each runner with an in-memory index."""
    monkeypatch.setattr(
        solve, "FetchCoordinator", Mock(return_value=nullcontext(coordinator))
    )
    monkeypatch.setattr(solve, "HttpxAsyncTransport", object)
    host = BenchmarkHost(ResolveTarget.for_host(), sys.version, None)
    config = build_benchmark_config(indexes=[], trust_unverified_sdist_deps=False)
    requirements = parse_requirements(roots)
    constraints = parse_requirements([constraint]) if constraint else None

    if runner == "scenarios":
        report = scenarios.resolve_scenario(
            requirements, constraints, config=config, target=host.target, host=host
        )
        outcome = report["result"]
        return outcome["success"], outcome["error"], report["stats"]

    run = canary.run_one(
        requirements, constraints, config=config, target=host.target, host=host
    )
    return (
        run["success"],
        run["error"],
        {
            name: run[name]
            for name in (*SOLVER_COUNTERS, "yanked_proxy_rounds", "wall_time_seconds")
        },
    )


@pytest.mark.parametrize(
    "error_type",
    [ResolutionLimitError, ResolutionInvariantError, ResolutionStalledError],
)
def test_benchmark_termination_does_not_start_yanked_fallback(
    error_type: type[ResolutionTerminatedError],
) -> None:
    port = make_release_coordinator([("dep", "1", False, []), ("dep", "1", True, [])])
    inputs = build_benchmark_resolver_inputs(parse_requirements(["dep==1"]), None)
    factory = partial(
        build_benchmark_provider,
        port,
        config=build_benchmark_config(indexes=[], trust_unverified_sdist_deps=False),
        target=ResolveTarget.for_host(),
        inputs=inputs,
    )
    provider = factory()
    provider.fetch_versions("dep")
    provider.yank_admissions = {("dep", Version("1")): ()}
    provider.get_dependencies("dep", Version("1"))
    provider.yank_admissions = {}
    assert provider.has_withdrawn_alternative()
    prepared = list(port.calls_to("request_metadata"))
    resolver = Resolver(provider)
    error = error_type(
        "resolution stopped",
        Incompatibility([], cause=IncompatibilityCause.NO_VERSIONS),
    )

    with pytest.raises(error_type) as caught:
        retry_yanked_resolution(provider, resolver, factory, inputs, error, YankStats())

    assert caught.value is error
    assert port.calls_to("request_metadata") == prepared


@pytest.mark.parametrize("runner", ["scenarios", "canary"])
@pytest.mark.parametrize(
    ("dependency", "constraint", "requested", "success"),
    [
        ("dep==1", None, None, True),
        ("dep==1", None, "dep>=1", False),
        ("dep>=1", "dep==1", "dep>=1", True),
        ("dep>=1", None, "dep>=1", False),
        ("dep==1.*", None, "dep>=1", False),
        ("dep>=1,<=1", None, "dep>=1", False),
    ],
)
def test_runners_admit_only_original_exact_pins(
    runner: str,
    dependency: str,
    constraint: str | None,
    requested: str | None,
    success: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proxy_decisions: list[int] = []
    original_resolve = YankSearchProvider.resolve

    def counted_resolve(
        self: YankSearchProvider,
        *,
        withdrawal: YankAdmissionRequiredError | None = None,
    ) -> tuple[dict[str, Version], Provider]:
        """Record decisions from the real admission solve, including failures."""
        try:
            return original_resolve(self, withdrawal=withdrawal)
        finally:
            proxy_decisions.append(self.stats.decisions)

    monkeypatch.setattr(YankSearchProvider, "resolve", counted_resolve)
    coordinator = make_release_coordinator(
        [("app", "1", False, [dependency]), ("dep", "1", True, [])]
    )
    roots = [requested, "app"] if requested is not None else ["app"]

    accepted, error, stats = _run(monkeypatch, runner, coordinator, roots, constraint)

    assert accepted is success, error
    assert stats["yanked_proxy_rounds"] > 0
    assert len(proxy_decisions) == 1
    assert stats["decisions"] >= proxy_decisions[0]
    if not success:
        assert error is not None
        assert "YankAdmissionRequiredError" not in error
        assert all(
            call[0] != "dep" for call in coordinator.calls_to("request_metadata")
        )


@pytest.mark.parametrize("runner", ["scenarios", "canary"])
def test_retry_counters_include_every_actual_solve(
    runner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Mock(side_effect=[1.0, 2.1234])
    monkeypatch.setattr(solve, "monotonic", clock)
    observed: list[dict[str, int]] = []
    original_resolve = Resolver.resolve

    def counted_resolve(
        self: Resolver[PackageType, VersionType],
        requirements: Mapping[PackageType, RangeProtocol[VersionType]]
        | Sequence[RootRequirement[PackageType, VersionType]],
        constraints: Mapping[PackageType, RangeProtocol[VersionType]] | None = None,
    ) -> dict[PackageType, VersionType]:
        """Snapshot actual counters before the benchmark aggregates into them."""
        assert clock.call_count == 1
        try:
            return original_resolve(self, requirements, constraints)
        finally:
            stats = self.stats
            observed.append(
                {
                    "decisions": stats.decisions,
                    "conflicts": stats.conflicts,
                    "backjumps": stats.backjumps,
                    "restarts": stats.restarts,
                    "incompatibilities_learned": stats.incompatibilities_learned,
                }
            )

    monkeypatch.setattr(Resolver, "resolve", counted_resolve)
    releases = [
        (f"noise{i}", str(version), False, []) for i in range(5) for version in (1, 2)
    ]
    releases.extend(
        [
            ("app", "1", False, ["left", "right"]),
            ("left", "1", False, ["leaf==1"]),
            ("right", "1", False, ["leaf==2"]),
            ("leaf", "1", False, []),
            ("leaf", "2", False, []),
            ("yanked", "1", True, []),
        ]
    )
    coordinator = make_release_coordinator(releases)

    roots = [*(f"noise{i}" for i in range(5)), "app", "yanked==1"]

    success, _, stats = _run(monkeypatch, runner, coordinator, roots)

    assert not success
    assert clock.call_count == 2
    assert stats["wall_time_seconds"] == 1.123
    assert len(observed) > 1
    assert sum(row["decisions"] for row in observed[1:]) > 0
    for name in SOLVER_COUNTERS:
        assert stats[name] == sum(row[name] for row in observed), (
            name,
            stats,
            observed,
        )


@pytest.mark.parametrize("runner", ["scenarios", "canary"])
def test_timeout_is_a_failed_run_but_interruption_propagates(
    monkeypatch: pytest.MonkeyPatch, runner: str
) -> None:
    coordinator = make_release_coordinator([])
    resolve = Mock(side_effect=[BenchmarkTimeout("time limit"), KeyboardInterrupt()])
    monkeypatch.setattr(Resolver, "resolve", resolve)

    success, error, counts = _run(monkeypatch, runner, coordinator, [])

    assert not success
    assert error == "BenchmarkTimeout: time limit"
    assert counts["yanked_proxy_rounds"] == 0

    with pytest.raises(KeyboardInterrupt):
        _run(monkeypatch, runner, coordinator, [])
