"""Tests for the deterministic benchmark fixture and semantic contracts."""

from __future__ import annotations

import contextlib
import json
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from packaging.pylock import PackageWheel, Pylock
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from benchmarks.project import deterministic_smoke as smoke
from nab_project._compat import override
from nab_project.inputs import ResolveInputs
from nab_project.lockfile.model import IndexPin, TargetLock, WheelArtifact
from nab_project.resolve import ResolveResult, TargetResult
from nab_resolver.errors import ResolutionLimitError

pytestmark = pytest.mark.benchmark


@dataclass(frozen=True, slots=True)
class _LockValidationCase:
    """A valid fixture lock plus everything needed to re-validate a mutated copy."""

    lock: Pylock
    result: ResolveResult
    config: ResolveInputs
    requirements: Sequence[Requirement]
    distributions: Sequence[smoke.Distribution]
    fixture: Path
    expected: Mapping[str, Mapping[str, str]]

    @property
    def first_wheel(self) -> PackageWheel:
        """Each fixture package carries exactly one wheel."""
        wheels = self.lock.packages[0].wheels
        assert wheels is not None

        (wheel,) = wheels
        return wheel

    def validate(self, lock: Pylock) -> dict[str, dict[str, str]]:
        return smoke.validate_nab_lock(
            lock,
            self.result,
            self.config,
            self.requirements,
            self.distributions,
            self.fixture,
        )


@pytest.fixture(scope="module")
def smoke_index(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Materialize the fixture once for every test that only reads it.

    Writing the corpus is the module's largest single cost, and the suite already
    refuses to run against a tree that changed underneath it, so sharing one root
    is safe. Tests about materialization or storage identity build their own.
    """
    distributions, expected_digest = smoke.load_fixture()
    index = tmp_path_factory.mktemp("deterministic-smoke") / "index"
    smoke.materialize_fixture(index, distributions, expected_digest)
    return index


@pytest.fixture(scope="module")
def basic_lock_case(smoke_index: Path) -> _LockValidationCase:
    """Build the lock the basic scenario should produce, without resolving for it.

    Assembling the pins by hand gives the rejection cases a lock they can corrupt
    one field at a time, and keeps a resolver regression from showing up here as a
    validator failure.
    """
    distributions, _expected_digest = smoke.load_fixture()
    fixture = smoke_index

    basic = smoke.load_scenarios()[0]
    prepared = smoke.prepare_scenario(basic, fixture)
    target = prepared.targets[0]
    fixture_distributions: dict[tuple[str, str], smoke.Distribution] = {
        (canonicalize_name(item.name), item.version): item for item in distributions
    }

    pins: dict[str, IndexPin] = {}
    resolved_versions: dict[str, Version] = {}
    for name, version in prepared.expected[target.label].items():
        wheel = next(
            (fixture / "packages").glob(
                f"{name.replace('-', '_')}-{version}-py3-none-any.whl"
            )
        )
        distribution = fixture_distributions[(name, version)]
        pins[name] = IndexPin(
            name=name,
            version=version,
            index=fixture.resolve().as_uri(),
            wheels=(
                WheelArtifact(
                    filename=wheel.name,
                    url=wheel.resolve().as_uri(),
                    hashes=(("sha256", smoke.file_sha256(wheel)),),
                    size=wheel.stat().st_size,
                    local_path=wheel.resolve(),
                ),
            ),
            requires_python=distribution.requires_python,
        )
        resolved_versions[name] = Version(version)

    # The basic scenario's only edge, stated here so the emitted lock has
    # something for the edge checks to disagree with.
    target_lock = TargetLock(
        target=target,
        pins=pins,
        dependencies={"nab-smoke-basic": ("nab-smoke-basic-leaf",)},
        base_dependencies={"nab-smoke-basic": ("nab-smoke-basic-leaf",)},
    )
    result = ResolveResult(
        targets=(target,),
        target_results=[
            TargetResult(
                target=target,
                success=True,
                pins=resolved_versions,
                lock=target_lock,
            )
        ],
    )

    lock = smoke.build_pylock(
        smoke.build_lock_input(result, inputs=prepared.config),
        lock_dir=fixture,
    )
    return _LockValidationCase(
        lock=lock,
        result=result,
        config=prepared.config,
        requirements=prepared.requirements,
        distributions=distributions,
        fixture=fixture,
        expected=prepared.expected,
    )


# One corruption per helper, each breaking a different clause of the lock
# contract. test_nab_lock_validation_rejects_corrupted_locks runs them all.


def _replace_lock_package(
    lock: Pylock, package_index: int, **changes: object
) -> Pylock:
    packages = list(lock.packages)
    packages[package_index] = replace(packages[package_index], **changes)
    return replace(lock, packages=tuple(packages))


def _missing_environments(case: _LockValidationCase) -> Pylock:
    return replace(case.lock, environments=())


def _duplicate_package(case: _LockValidationCase) -> Pylock:
    first = case.lock.packages[0]
    return replace(case.lock, packages=(first, *case.lock.packages))


def _external_index(case: _LockValidationCase) -> Pylock:
    return _replace_lock_package(
        case.lock,
        0,
        index="https://example.invalid/simple",
    )


def _external_artifact(case: _LockValidationCase) -> Pylock:
    """Point the wheel one directory above the fixture, keeping its filename."""
    first_wheel = case.first_wheel
    outside = case.fixture.parent / first_wheel.filename
    artifact = (
        replace(first_wheel, url=outside.as_uri())
        if first_wheel.url is not None
        else replace(first_wheel, path=str(outside))
    )
    return _replace_lock_package(case.lock, 0, wheels=(artifact,))


def _invalid_hash(case: _LockValidationCase) -> Pylock:
    first_wheel = case.first_wheel
    wheel = replace(first_wheel, hashes={"sha256": "0" * 64})
    return _replace_lock_package(case.lock, 0, wheels=(wheel,))


def _missing_dependencies(case: _LockValidationCase) -> Pylock:
    packages = tuple(
        replace(package, dependencies=None) for package in case.lock.packages
    )
    return replace(case.lock, packages=packages)


def _extra_dependency_field(
    case: _LockValidationCase, name: str, value: object
) -> Pylock:
    """Add a field beside `name` in the first dependency entry that has one."""
    index, entries = next(
        (index, package.dependencies)
        for index, package in enumerate(case.lock.packages)
        if package.dependencies
    )
    first, *remaining = entries
    dependency = {**first, name: value}
    return _replace_lock_package(
        case.lock,
        index,
        dependencies=(dependency, *remaining),
    )


def _dependency_version(case: _LockValidationCase) -> Pylock:
    return _extra_dependency_field(case, "version", "0.0.0")


def _dependency_source(case: _LockValidationCase) -> Pylock:
    return _extra_dependency_field(
        case,
        "source",
        {"index": "https://example.invalid"},
    )


def _unknown_dependency_field(case: _LockValidationCase) -> Pylock:
    return _extra_dependency_field(case, "unknown", value=True)


def _listing_arrival_states(packages: Sequence[str]) -> dict[str, tuple[str, ...]]:
    """Listing sets to land before a resolve, from none of them up to all of them.

    Landing a prefix leaves the rest in flight, so each state hands the priority
    scan a different view of what has arrived without changing anything the
    resolver is asked to solve. The empty state repeats because it is the one a
    user gets, and the one whose package order the machine's timing settles.
    """
    quarter = len(packages) // 4
    counts = (0, 0, 0, quarter, 2 * quarter, 3 * quarter, len(packages))
    return {
        f"run{index}-landed-{count}": tuple(packages[:count])
        for index, count in enumerate(counts)
    }


def test_fixture_is_content_addressed_and_reusable(tmp_path: Path) -> None:
    distributions, expected_digest = smoke.load_fixture()
    fixture = tmp_path / "index"

    first = smoke.materialize_fixture(fixture, distributions, expected_digest)
    second = smoke.materialize_fixture(fixture, distributions, expected_digest)

    assert first == second == expected_digest
    assert len(distributions) == 226


def test_fixture_access_distinguishes_storage_but_accepts_symlink_aliases(
    tmp_path: Path,
) -> None:
    distributions, expected_digest = smoke.load_fixture()
    first = tmp_path / "first"
    second = tmp_path / "second"
    smoke.materialize_fixture(first, distributions, expected_digest)
    smoke.materialize_fixture(second, distributions, expected_digest)
    alias = tmp_path / "alias"
    alias.symlink_to(first, target_is_directory=True)

    first_access = smoke.fixture_access_identity(
        first, expected_digest, mode="caller-materialized"
    )
    alias_access = smoke.fixture_access_identity(
        alias, expected_digest, mode="caller-materialized"
    )
    second_access = smoke.fixture_access_identity(
        second, expected_digest, mode="caller-materialized"
    )

    assert smoke.fixture_digest(first) == smoke.fixture_digest(second)
    assert alias_access == first_access
    assert second_access != first_access
    assert second_access["resolved_root"] != first_access["resolved_root"]
    assert second_access["stat_manifest_sha256"] != first_access["stat_manifest_sha256"]


@pytest.mark.parametrize("state", ["missing", "empty"])
def test_materialized_fixture_validation_rejects_missing_or_empty_storage(
    tmp_path: Path,
    state: str,
) -> None:
    root = tmp_path / "fixture"
    if state == "empty":
        root.mkdir()

    with pytest.raises(smoke.SmokeContractError, match=r"does not exist|empty"):
        smoke.validate_materialized_fixture(
            root,
            "0" * 64,
            mode="caller-materialized",
        )


def test_suite_rejects_same_bytes_recreated_at_the_same_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    distributions, expected_digest = smoke.load_fixture()
    fixture = tmp_path / "fixture"
    smoke.materialize_fixture(fixture, distributions, expected_digest)
    replaced = False

    # Same bytes, same path, different inode. Only the stat manifest can tell.
    def replace_fixture(*_args: object) -> dict[str, str]:
        nonlocal replaced
        if not replaced:
            fixture.rename(tmp_path / "original-fixture")
            smoke.materialize_fixture(fixture, distributions, expected_digest)
            replaced = True
        return {"id": "basic"}

    monkeypatch.setattr(smoke, "run_scenario", replace_fixture)

    with pytest.raises(smoke.SmokeContractError, match="storage changed"):
        smoke.run_suite(
            fixture,
            [smoke.load_scenarios()[0]],
            runs=1,
            fixture_sha256=expected_digest,
        )


def test_performance_scenarios_use_scaled_batches_and_two_warmups() -> None:
    scenarios = smoke.load_scenarios()

    assert {
        scenario.id: (scenario.warmups, scenario.batch_size)
        for scenario in scenarios
        if scenario.lane == "performance"
    } == {
        "pip-deep-backtracking": (2, 8),
        "pip-deep-backtracking-unsatisfiable": (2, 8),
        "deep-backjump": (2, 8),
        "universal-aligned": (2, 192),
    }


def test_scenarios_use_product_defaults_except_declared_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenarios = {scenario.id: scenario for scenario in smoke.load_scenarios()}

    assert {
        scenario.id: scenario.resolution.value
        for scenario in scenarios.values()
        if scenario.resolution is not None
    } == {
        "strategy-lowest": "lowest",
        "strategy-lowest-direct": "lowest-direct",
    }
    assert {
        scenario.id: scenario.align_across_targets
        for scenario in scenarios.values()
        if scenario.align_across_targets is not None
    } == {"universal-independent": False}

    highest = smoke.prepare_scenario(scenarios["strategy-highest"], tmp_path)
    independent = smoke.prepare_scenario(scenarios["universal-independent"], tmp_path)
    assert highest.config.resolution.value == "highest"
    assert highest.align_across_targets is True
    assert independent.config.resolution.value == "highest"
    assert independent.align_across_targets is False

    resolve = Mock(return_value=ResolveResult(targets=()))
    monkeypatch.setattr(
        smoke, "FetchCoordinator", Mock(return_value=contextlib.nullcontext())
    )
    monkeypatch.setattr(smoke, "Urllib3AsyncTransport", object)
    monkeypatch.setattr(smoke, "resolve_with_coordinator", resolve)

    # No listings to warm, so the stub coordinator is never asked for one.
    smoke._resolve_once(highest, ())
    smoke._resolve_once(independent, ())

    # A scenario that declares nothing must reach the resolver with the argument
    # absent, so the suite tracks the shipped default instead of restating it.
    default_call, explicit_call = resolve.call_args_list
    assert "align_across_targets" not in default_call.kwargs
    assert explicit_call.kwargs["align_across_targets"] is False


def test_cli_preserves_manifest_order_and_can_only_materialize(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fixture = tmp_path / "fixture"
    output = tmp_path / "report.json"
    selected: list[str] = []

    def run_suite(
        _fixture: Path,
        scenarios: Sequence[smoke.Scenario],
        _runs: int,
        _digest: str,
    ) -> dict[str, object]:
        selected.extend(scenario.id for scenario in scenarios)
        return {"schema": 1, "scenarios": []}

    monkeypatch.setattr(smoke, "run_suite", run_suite)

    # Requested out of manifest order, to show the report follows the manifest
    # rather than the command line.
    smoke.main(
        [
            "--fixture-dir",
            str(fixture),
            "--scenario",
            "strategy-lowest",
            "--scenario",
            "basic-highest",
            "--json",
            str(output),
        ],
    )
    assert selected == ["basic-highest", "strategy-lowest"]
    assert json.loads(output.read_text(encoding="utf-8"))["schema"] == 1

    materialized = tmp_path / "materialized-only"
    smoke.main(
        [
            "--fixture-dir",
            str(materialized),
            "--materialize-only",
        ],
    )
    printed = capsys.readouterr().out
    assert str(materialized) in printed
    assert smoke.fixture_digest(materialized) == smoke.load_fixture()[1]
    assert selected == ["basic-highest", "strategy-lowest"]


@pytest.mark.timeout(30)
def test_basic_highest_local_coordinator_completes_bounded(smoke_index: Path) -> None:
    fixture = smoke_index
    basic = next(
        scenario
        for scenario in smoke.load_scenarios()
        if scenario.id == "basic-highest"
    )

    # The timeout is the assertion: an offline coordinator that waits on a network
    # response would otherwise hang here rather than fail.
    result = smoke.run_scenario(basic, fixture, runs=1)
    expected = {target.target: target.pins for target in basic.expected}

    assert result["pins_per_target"] == expected
    assert result["lock_projection_per_target"] == expected


def test_await_listings_dispatches_every_request_before_waiting() -> None:
    """Every listing is requested first, then every one is awaited.

    Waiting is what takes fetch timing out of the measurement, and dispatching
    the whole set before the first wait is what keeps the reads overlapping.
    Neither shows up in a resolve that happens to run on an idle machine, so
    both are pinned here instead.
    """
    requested: list[str] = []

    class _Event:
        def __init__(self) -> None:
            self.requests_at_wait: int | None = None

        def wait(self) -> None:
            self.requests_at_wait = len(requested)

    events: list[_Event] = []

    class _Coordinator:
        def request_listing(self, package: str) -> _Event:
            requested.append(package)
            event = _Event()
            events.append(event)
            return event

    smoke._await_listings(_Coordinator(), ("beta", "alpha", "gamma"))

    assert requested == ["beta", "alpha", "gamma"]
    assert [event.requests_at_wait for event in events] == [3, 3, 3]


def test_pins_hold_however_the_listings_arrive(smoke_index: Path) -> None:
    """Repeating one resolve reaches the same pins from any listing arrival state.

    A resolve races its own fetches. The priority scan sorts a package whose
    listing has not landed behind the ones that have, so package order, and with
    it the decision and conflict counts, follows whichever listings the fetcher
    thread delivered first. Landing every listing before the resolve is right
    for a timing harness and wrong here: the race is what a user resolving
    against a real index gets, and the pins are the part they depend on. So this
    keeps the race, layers further arrival states on top of it, and compares
    only the pins. The counters move between these runs and are not the property
    under test.

    Comparing against the scenario's declared pins rather than against the first
    run keeps the assertion from being an equality between a value and itself.
    """
    distributions, _digest = smoke.load_fixture()

    # deep-backjump carries a competitor at every level, so which listings have
    # landed decides how much of the graph the search walks.
    backjump = next(
        scenario
        for scenario in smoke.load_scenarios()
        if scenario.id == "deep-backjump"
    )
    prepared = smoke.prepare_scenario(backjump, smoke_index)
    packages = smoke._reachable_listing_packages(
        smoke._fixture_dependency_names(distributions),
        smoke._scenario_root_names(prepared),
    )

    observed: dict[str, dict[str, dict[str, str]]] = {}
    for label, landed in _listing_arrival_states(packages).items():
        result, _elapsed = smoke._resolve_once(prepared, landed)
        observed[label] = smoke._pins(result)

    expected = smoke._expected(backjump)
    assert observed == dict.fromkeys(observed, expected)


def test_a_scenario_prefetches_only_the_listings_it_can_reach(tmp_path: Path) -> None:
    """The prefetch set follows the scenario's own graph, not the whole manifest.

    The walk is blind to specifiers and markers, so a dependency only some
    environment activates still counts as reachable.
    """
    distributions, _digest = smoke.load_fixture()
    dependencies = smoke._fixture_dependency_names(distributions)

    def prefetched(scenario_id: str) -> tuple[str, ...]:
        scenario = next(
            scenario
            for scenario in smoke.load_scenarios()
            if scenario.id == scenario_id
        )
        prepared = smoke.prepare_scenario(scenario, tmp_path)
        return smoke._reachable_listing_packages(
            dependencies, smoke._scenario_root_names(prepared)
        )

    # Every package the fixture publishes, so the sets below have a denominator.
    assert len(dependencies) == 34

    assert prefetched("pip-deep-backtracking") == (
        "nab-smoke-pip-a",
        "nab-smoke-pip-b",
        "nab-smoke-pip-c",
    )

    # nab-smoke-extra-speed sits behind an extra and nab-smoke-marker-leaf
    # behind a Python marker, and both are still reached.
    assert prefetched("extra-and-python-marker") == (
        "nab-smoke-extra-app",
        "nab-smoke-extra-base",
        "nab-smoke-extra-speed",
        "nab-smoke-marker-leaf",
    )


def test_the_walk_seeds_constraints_and_unions_across_releases(tmp_path: Path) -> None:
    """Two widenings the corpus does not exercise on its own.

    The one scenario with constraints constrains a package it already
    requires, and the one package whose dependencies vary across releases
    omits a name another edge reaches anyway, so dropping either rule leaves
    all 11 prefetch sets untouched. A scenario that needed one would
    under-fetch in silence, so pin both directly.
    """

    releases = (
        smoke.Distribution(name="Fixture_Pkg", version="1.0", dependencies=("early",)),
        smoke.Distribution(
            name="fixture-pkg", version="2.0", dependencies=("late>=2",)
        ),
    )
    assert smoke._fixture_dependency_names(releases) == {
        "fixture-pkg": frozenset({"early", "late"})
    }

    ceiling = next(
        scenario
        for scenario in smoke.load_scenarios()
        if scenario.id == "constraint-ceiling"
    )
    prepared = smoke.prepare_scenario(ceiling, tmp_path)
    widened = replace(
        prepared,
        config=prepared.config.replace(constraints=("nab-smoke-pip-a<2.0.0",)),
    )

    assert set(smoke._scenario_root_names(widened)) == {
        "nab-smoke-constrained",
        "nab-smoke-pip-a",
    }


def test_no_scenario_asks_for_a_listing_its_prefetch_left_out(
    smoke_index: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every listing a resolve requests was already landed before it started.

    Under-fetching does not fail loudly: the resolve blocks on the fetcher
    instead, and the priority scan then orders packages by whichever listing
    arrived first, which is what drifts the recorded search counters. So the
    property is coverage, taken from what the resolver asks for rather than
    from the walk that produced the set.
    """
    distributions, _digest = smoke.load_fixture()
    dependencies = smoke._fixture_dependency_names(distributions)
    requested: list[str] = []

    class _RecordingCoordinator(smoke.FetchCoordinator):
        """A real coordinator that records the listings it is asked for."""

        @override
        def request_listing(
            self, package: str, *, speculative: bool = False
        ) -> threading.Event:
            requested.append(package)
            return super().request_listing(package, speculative=speculative)

    monkeypatch.setattr(smoke, "FetchCoordinator", _RecordingCoordinator)

    uncovered: dict[str, set[str]] = {}
    for scenario in smoke.load_scenarios():
        prepared = smoke.prepare_scenario(scenario, smoke_index)
        packages = smoke._reachable_listing_packages(
            dependencies, smoke._scenario_root_names(prepared)
        )
        requested.clear()
        smoke._resolve_once(prepared, packages)
        missing = set(requested) - set(packages)
        if missing:
            uncovered[scenario.id] = missing

    assert uncovered == {}


def test_asyncio_wakeup_preflight_reports_restricted_execution() -> None:
    calls = 0

    def accepted() -> None:
        nonlocal calls
        calls += 1

    def denied() -> None:
        raise PermissionError(1, "Operation not permitted")

    smoke._validate_asyncio_wakeup_transport(probe=accepted)
    assert calls == 1
    with pytest.raises(
        smoke.SmokeContractError,
        match=(
            "socketpair transport required by asyncio cross-thread wakeups:"
            " PermissionError \\(errno 1\\)"
        ),
    ):
        smoke._validate_asyncio_wakeup_transport(probe=denied)


def test_every_smoke_scenario_satisfies_its_contract(smoke_index: Path) -> None:
    _distributions, expected_digest = smoke.load_fixture()
    fixture = smoke_index

    # Two batches of two exercise warmups and repeatability. The CLI uses
    # larger batches to measure elapsed time.
    scenarios = [
        replace(scenario, warmups=1, batch_size=2)
        if scenario.lane == "performance"
        else scenario
        for scenario in smoke.load_scenarios()
    ]

    report = smoke.run_suite(
        fixture,
        scenarios,
        runs=2,
        fixture_sha256=expected_digest,
    )

    results = {item["id"]: item for item in report["scenarios"]}
    assert len(results) == 11
    assert {
        item["id"] for item in report["scenarios"] if item["lane"] == "performance"
    } == {
        "pip-deep-backtracking",
        "pip-deep-backtracking-unsatisfiable",
        "deep-backjump",
        "universal-aligned",
    }
    assert {item["build_policy"] for item in results.values()} == {"never"}

    for result in results.values():
        rows = result["search_per_target"]
        assert sorted(row["target"] for row in rows) == result["targets"]
        assert result["search"] == {
            "decisions": sum(row["decisions"] for row in rows),
            "rounds": sum(row["rounds"] for row in rows),
            "conflicts": sum(row["conflicts"] for row in rows),
            "backjumps": sum(row["backjumps"] for row in rows),
        }

        # One fetch reading per measured resolve, and every reading identical:
        # a resolve that saw a different slice of the index is not a repeat.
        expected_fetch_samples = (
            result["measured_resolves"] if result["lane"] == "performance" else 1
        )
        assert all(
            len(target["distributions_seen"]) == expected_fetch_samples
            and len(target["metadata_fetched"]) == expected_fetch_samples
            and len(set(target["distributions_seen"])) == 1
            and len(set(target["metadata_fetched"])) == 1
            for target in rows
        )

        if result["outcome"] == "satisfiable":
            assert result["pins_per_target"] == result["lock_projection_per_target"]
            assert result["lock_validation"] == (
                "exact PEP 751 domain, fixture sources, wheels, hashes, and edges"
            )
        else:
            assert result["lock_projection_per_target"] is None
            assert result["lock_validation"] is None
            assert all(not pins for pins in result["pins_per_target"].values())
            assert all(
                failure["type"] == "ResolutionError"
                and failure["has_incompatibility"] is True
                for failure in result["failures_per_target"].values()
            )

        timing = result["wall_time_ns"]
        if result["lane"] == "semantic":
            assert result["sample_count"] == 0
            assert timing is None
        else:
            assert result["sample_count"] == 2
            assert timing is not None
            assert len(timing["aggregate_samples"]) == 2
            assert all(
                len(sample) == result["batch_size"]
                and all(value > 0 for value in sample)
                for sample in timing["raw_inner_samples"]
            )

    # Exact counters, so a change in how the solver walks these graphs surfaces
    # here rather than inside a wall-clock number.
    assert results["pip-deep-backtracking"]["search"] == {
        "decisions": 27,
        "rounds": 73,
        "conflicts": 23,
        "backjumps": 23,
    }
    assert results["pip-deep-backtracking-unsatisfiable"]["search"] == {
        "decisions": 25,
        "rounds": 73,
        "conflicts": 25,
        "backjumps": 24,
    }
    # These hold only because _resolve_once lands every listing first; a
    # resolve racing its own fetches walks this graph differently.
    assert results["deep-backjump"]["search"] == {
        "decisions": 85,
        "rounds": 105,
        "conflicts": 19,
        "backjumps": 19,
    }
    assert results["universal-aligned"]["search"] == {
        "decisions": 20,
        "rounds": 20,
        "conflicts": 0,
        "backjumps": 0,
    }
    assert len(results["universal-aligned"]["targets"]) == 4

    assert report["schema"] == 1
    assert report["fixture_sha256"] == report["fixture_sha256_after"]
    assert report["fixture_access"] == report["fixture_access_after"]
    assert report["fixture_access"]["resolved_root"] == str(fixture.resolve())


def test_scenario_and_fixture_contracts_reject_malformed_inputs(
    tmp_path: Path,
) -> None:

    # Each case edits the shipped manifest rather than hand-writing a stub, so a
    # rename in the real file breaks the test instead of quietly bypassing it.
    scenarios = (smoke.BENCHMARKS_DIR / "smoke" / "scenarios.toml").read_text(
        encoding="utf-8"
    )

    unknown = tmp_path / "unknown.toml"
    unknown.write_text(
        scenarios.replace('mode = "specific"', 'mode = "specific"\nunknown = true', 1),
        encoding="utf-8",
    )
    with pytest.raises(smoke.SmokeContractError, match="unknown keys"):
        smoke.load_scenarios(unknown)

    non_boolean = tmp_path / "non-boolean.toml"
    non_boolean.write_text(
        scenarios.replace(
            "align-across-targets = false",
            'align-across-targets = "false"',
        ),
        encoding="utf-8",
    )
    with pytest.raises(smoke.SmokeContractError, match="must be a boolean"):
        smoke.load_scenarios(non_boolean)

    semantic_timing = tmp_path / "semantic-timing.toml"
    semantic_timing.write_text(
        scenarios.replace(
            'lane = "semantic"',
            'lane = "semantic"\nwarmups = 1',
            1,
        ),
        encoding="utf-8",
    )
    with pytest.raises(smoke.SmokeContractError, match="cannot set timing"):
        smoke.load_scenarios(semantic_timing)

    boolean_batch = tmp_path / "boolean-batch.toml"
    boolean_batch.write_text(
        scenarios.replace("batch-size = 8", "batch-size = true", 1),
        encoding="utf-8",
    )
    with pytest.raises(smoke.SmokeContractError, match="positive integer"):
        smoke.load_scenarios(boolean_batch)

    wrong_container = tmp_path / "wrong-container.toml"
    wrong_container.write_text(
        'scenario = "not an array"\n[suite]\nschema = 1\n',
        encoding="utf-8",
    )
    with pytest.raises(smoke.SmokeContractError, match="array of tables"):
        smoke.load_scenarios(wrong_container)

    # A name is turned into a filename during materialization, so one carrying
    # path separators has to be rejected while it is still a manifest value.
    path_shaped_name = tmp_path / "path-shaped-name.toml"
    fixture = (smoke.BENCHMARKS_DIR / "smoke" / "fixture.toml").read_text(
        encoding="utf-8"
    )
    path_shaped_name.write_text(
        fixture.replace(
            'name = "nab-smoke-basic"',
            'name = "../nab-smoke-basic"',
            1,
        ),
        encoding="utf-8",
    )
    with pytest.raises(smoke.SmokeContractError, match="distribution name"):
        smoke.load_fixture(path_shaped_name)


@pytest.mark.parametrize("kind", ["[]", "{}"])
def test_fixture_family_requires_a_known_kind(tmp_path: Path, kind: str) -> None:
    fixture = tmp_path / "fixture.toml"
    digest = "a" * 64
    fixture.write_text(
        f'[fixture]\nschema = 1\nsha256 = "{digest}"\n'
        f'[[family]]\nkind = {kind}\nprefix = "family"\nsize = 2\n',
        encoding="utf-8",
    )

    with pytest.raises(smoke.SmokeContractError, match=r"family\[0\]\.kind"):
        smoke.load_fixture(fixture)


def test_nab_lock_validation_accepts_the_fixture_lock(
    basic_lock_case: _LockValidationCase,
) -> None:
    assert basic_lock_case.validate(basic_lock_case.lock) == basic_lock_case.expected


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        pytest.param(_missing_environments, "target cells", id="missing-environments"),
        pytest.param(
            _duplicate_package,
            "duplicate artifact records",
            id="duplicate-package",
        ),
        pytest.param(_external_index, "non-fixture index", id="external-index"),
        pytest.param(
            _external_artifact,
            "outside the fixture",
            id="external-artifact",
        ),
        pytest.param(_invalid_hash, "SHA-256", id="invalid-wheel-hash"),
        pytest.param(
            _missing_dependencies,
            "emitted lock edges differ",
            id="missing-dependencies",
        ),
        pytest.param(
            _dependency_version,
            "identify exactly one package",
            id="wrong-dependency-version",
        ),
        pytest.param(
            _dependency_source,
            "identify exactly one package",
            id="unknown-source-field",
        ),
        pytest.param(
            _unknown_dependency_field,
            "identify exactly one package",
            id="unknown-dependency-field",
        ),
    ],
)
def test_nab_lock_validation_rejects_corrupted_locks(
    basic_lock_case: _LockValidationCase,
    mutate: Callable[[_LockValidationCase], Pylock],
    message: str,
) -> None:
    corrupted = mutate(basic_lock_case)
    with pytest.raises(smoke.SmokeContractError, match=message):
        basic_lock_case.validate(corrupted)


def test_file_url_helper_round_trips_and_rejects_nonlocal_urls(
    tmp_path: Path,
) -> None:
    artifact = (tmp_path / "fixture wheel.whl").resolve()

    assert smoke._artifact_location(artifact.as_uri(), tmp_path) == artifact
    assert smoke._artifact_location(str(artifact), tmp_path) == artifact
    with pytest.raises(smoke.SmokeContractError, match="fixture file URL"):
        smoke._artifact_location("https://example.invalid/wheel.whl", tmp_path)
    with pytest.raises(smoke.SmokeContractError, match="fixture file URL"):
        smoke._artifact_location("file://remotehost/wheel.whl", tmp_path)


@pytest.mark.parametrize("field", ["version", "index", "wheels"])
def test_nab_lock_validation_accepts_standard_dependency_identity(
    basic_lock_case: _LockValidationCase, field: str
) -> None:
    case = basic_lock_case
    child_name = next(
        package.dependencies[0]["name"]
        for package in case.lock.packages
        if package.dependencies
    )
    child = next(
        package
        for package in case.lock.to_dict()["packages"]
        if package["name"] == child_name
    )
    qualified = _extra_dependency_field(case, field, child[field])
    assert case.validate(qualified) == case.expected


def test_nab_lock_validation_accepts_a_source_only_dependency_reference(
    basic_lock_case: _LockValidationCase,
) -> None:
    case = basic_lock_case
    index, entries = next(
        (index, package.dependencies)
        for index, package in enumerate(case.lock.packages)
        if package.dependencies
    )
    first, *remaining = entries
    child = next(
        package
        for package in case.lock.to_dict()["packages"]
        if package["name"] == first["name"]
    )
    qualified = _replace_lock_package(
        case.lock, index, dependencies=({"wheels": child["wheels"]}, *remaining)
    )
    assert case.validate(qualified) == case.expected


@pytest.mark.parametrize("fault", ["diagnostic", "duplicate"])
def test_unsatisfiable_cases_require_one_proof_per_target(
    smoke_index: Path, fault: str
) -> None:
    scenario = next(
        case for case in smoke.load_scenarios() if case.outcome == "unsatisfiable"
    )
    prepared = smoke.prepare_scenario(scenario, smoke_index)
    distributions, _ = smoke.load_fixture()
    result, _ = smoke._resolve_once(prepared, ())
    (failure,) = result.target_results
    assert failure.error is not None
    assert failure.error.incompatibility is not None

    if fault == "diagnostic":
        # A stopped solve can carry a diagnostic graph without proving a conflict.
        error = ResolutionLimitError("round limit", failure.error.incompatibility)
        rows = [TargetResult(target=failure.target, success=False, error=error)]
    else:
        rows = [failure, failure]

    invalid = ResolveResult(targets=result.targets, target_results=rows)
    with pytest.raises(smoke.SmokeContractError):
        smoke._validate_observation(prepared, invalid, distributions, smoke_index)


@pytest.fixture
def measured_scenario(
    smoke_index: Path,
) -> tuple[smoke.Scenario, smoke._ScenarioObservation]:
    scenario = replace(
        smoke.load_scenarios()[0], lane="performance", warmups=1, batch_size=2
    )
    prepared = smoke.prepare_scenario(scenario, smoke_index)
    distributions, _ = smoke.load_fixture()
    first = smoke._observe_scenario(prepared, distributions, smoke_index, ())
    return scenario, first


def test_measurements_preserve_batch_order_and_exclude_warmups(
    smoke_index: Path,
    monkeypatch: pytest.MonkeyPatch,
    measured_scenario: tuple[smoke.Scenario, smoke._ScenarioObservation],
) -> None:
    scenario, first = measured_scenario
    samples = [replace(first, elapsed_ns=duration) for duration in (41, 43, 1, 2, 3, 4)]
    observe = Mock(side_effect=samples)
    monkeypatch.setattr(smoke, "_observe_scenario", observe)

    report = smoke.run_scenario(scenario, smoke_index, runs=2)

    assert observe.call_count == 6
    assert report["measured_resolves"] == 4
    assert report["wall_time_ns"] == {
        "raw_inner_samples": [[1, 2], [3, 4]],
        "aggregate_samples": [3, 7],
        "median": 5,
        "minimum": 3,
        "maximum": 7,
    }


@pytest.mark.parametrize(("index", "field"), [(1, "fetch"), (2, "search"), (4, "pins")])
def test_repeats_reject_drift_inside_a_batch(
    smoke_index: Path,
    monkeypatch: pytest.MonkeyPatch,
    measured_scenario: tuple[smoke.Scenario, smoke._ScenarioObservation],
    index: int,
    field: str,
) -> None:
    scenario, first = measured_scenario
    observations = [first] * 6
    if field == "fetch":
        ((seen, fetched),) = first.fetch_counts
        changed = replace(first, fetch_counts=((seen + 1, fetched),))
    elif field == "search":
        (search,) = first.search
        changed = replace(
            first, search=({**search, "decisions": search["decisions"] + 1},)
        )
    else:
        changed = replace(first, pins={})

    observations[index] = changed
    monkeypatch.setattr(smoke, "_observe_scenario", Mock(side_effect=observations))

    with pytest.raises(smoke.SmokeContractError, match="varied across repeated runs"):
        smoke.run_scenario(scenario, smoke_index, runs=2)
