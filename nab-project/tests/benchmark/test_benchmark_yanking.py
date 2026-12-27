"""Standard and canary runners preserve original pins for production admission."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING

import pytest
from packaging.version import Version

from benchmarks.project import canary, scenarios
from benchmarks.project._shared.config import build_benchmark_config, parse_requirements
from nab_provider.index.files import WheelFile
from nab_provider.targets.model import ResolveTarget
from nab_provider.yanked.files import mark_yanked
from nab_provider.yanked.search import YankSearchProvider
from nab_resolver.errors import (
    ResolutionInvariantError,
    ResolutionLimitError,
    ResolutionStalledError,
    ResolutionTerminatedError,
)
from nab_resolver.resolver import Resolver
from nab_resolver.types import Incompatibility, IncompatibilityCause
from nab_test_support.coordinator import make_coordinator

from ..yanked_releases import make_release_coordinator

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from nab_provider.errors import YankAdmissionRequiredError
    from nab_provider.provider import Provider
    from nab_provider.testing import FakeFetchPort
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


@pytest.mark.parametrize("runner", ["scenarios", "canary"])
@pytest.mark.parametrize(
    "error_type",
    [ResolutionLimitError, ResolutionInvariantError, ResolutionStalledError],
)
def test_benchmark_termination_does_not_start_yanked_fallback(
    runner: str, error_type: type[ResolutionTerminatedError]
) -> None:
    module = canary if runner == "canary" else scenarios
    port = make_release_coordinator([("dep", "1", False, []), ("dep", "1", True, [])])
    inputs = module.build_benchmark_resolver_inputs(
        parse_requirements(["dep==1"]), None
    )
    factory = partial(
        module.build_benchmark_provider,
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
        module.retry_yanked_resolution(
            provider, resolver, factory, inputs, error, module.YankStats()
        )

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
    module = canary if runner == "canary" else scenarios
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
    files = {}
    metadata = {}
    for name, declarations in (("app", (dependency,)), ("dep", ())):
        wheel = WheelFile(
            filename=f"{name}-1-py3-none-any.whl",
            url=f"https://index.test/{name}-1.whl",
            version="1",
            requires_python=None,
            has_metadata=True,
            upload_time=None,
        )
        files[name] = [
            mark_yanked(wheel, reason="withdrawn") if name == "dep" else wheel
        ]
        metadata[wheel.metadata_url] = (
            f"Metadata-Version: 2.2\nName: {name}\nVersion: 1\n"
            + "".join(f"Requires-Dist: {req}\n" for req in declarations)
            + "\n"
        )
    coordinator = make_coordinator(listings=files, metadata_by_url=metadata)

    @contextmanager
    def opened_coordinator(
        *_args: object, **_kwargs: object
    ) -> Generator[FakeFetchPort, None, None]:
        yield coordinator

    monkeypatch.setattr(module, "FetchCoordinator", opened_coordinator)
    monkeypatch.setattr(module, "HttpxAsyncTransport", object)
    host = module.BenchmarkHost.current(None)
    config = build_benchmark_config(indexes=[], trust_unverified_sdist_deps=False)
    requirements = parse_requirements(
        [requested, "app"] if requested is not None else ["app"]
    )
    constraints = parse_requirements([constraint]) if constraint else None
    execute = module.resolve_scenario if runner == "scenarios" else module.run_one
    result = execute(
        requirements, constraints, config=config, target=host.target, host=host
    )
    outcome = result["result"] if runner == "scenarios" else result
    stats = result["stats"] if runner == "scenarios" else result

    assert outcome["success"] is success, outcome.get("error")
    assert stats["yanked_proxy_rounds"] > 0
    assert len(proxy_decisions) == 1
    assert stats["decisions"] >= proxy_decisions[0]
    if not success:
        assert "YankAdmissionRequiredError" not in outcome["error"]
        assert all(
            "dep-1.whl" not in str(call)
            for call in coordinator.calls_to("request_metadata")
        )


@pytest.mark.parametrize("runner", ["scenarios", "canary"])
def test_retry_counters_include_every_actual_solve(
    runner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = canary if runner == "canary" else scenarios
    observed: list[dict[str, int]] = []
    original_resolve = Resolver.resolve

    def counted_resolve(
        self: Resolver[PackageType, VersionType],
        requirements: Mapping[PackageType, RangeProtocol[VersionType]]
        | Sequence[RootRequirement[PackageType, VersionType]],
        constraints: Mapping[PackageType, RangeProtocol[VersionType]] | None = None,
    ) -> dict[PackageType, VersionType]:
        """Snapshot actual counters before the benchmark aggregates into them."""
        try:
            return original_resolve(self, requirements, constraints)
        finally:
            observed.append(
                {name: getattr(self.stats, name) for name in SOLVER_COUNTERS}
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

    @contextmanager
    def opened_coordinator(
        *_args: object, **_kwargs: object
    ) -> Generator[FakeFetchPort, None, None]:
        yield coordinator

    monkeypatch.setattr(module, "FetchCoordinator", opened_coordinator)
    monkeypatch.setattr(module, "HttpxAsyncTransport", object)
    host = module.BenchmarkHost.current(None)
    config = build_benchmark_config(indexes=[], trust_unverified_sdist_deps=False)
    requirements = parse_requirements(
        [*(f"noise{i}" for i in range(5)), "app", "yanked==1"]
    )
    execute = module.resolve_scenario if runner == "scenarios" else module.run_one
    result = execute(requirements, None, config=config, target=host.target, host=host)
    outcome = result["result"] if runner == "scenarios" else result
    stats = result["stats"] if runner == "scenarios" else result

    assert not outcome["success"]
    assert len(observed) > 1
    assert sum(row["decisions"] for row in observed[1:]) > 0
    for name in SOLVER_COUNTERS:
        assert stats[name] == sum(row[name] for row in observed), (
            name,
            stats,
            observed,
        )
