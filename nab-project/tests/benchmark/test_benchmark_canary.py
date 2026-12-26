"""Tests for the canary benchmark contract."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from packaging.version import Version

from benchmarks.project import canary
from benchmarks.project._shared import host as benchmark_host
from benchmarks.project._shared import solve
from benchmarks.project._shared.config import build_benchmark_config, parse_requirements
from benchmarks.project._shared.datetime import parse_datetime
from nab_provider.index.config import (
    DEFAULT_INDEX_NAME,
    DEFAULT_INDEX_URL,
    IndexConfig,
    SimpleSerialization,
)
from nab_provider.stats import ProviderStats
from nab_resolver.resolver import ResolverStats

if TYPE_CHECKING:
    from typing_extensions import Unpack

    from benchmarks.project._shared.scenario import PreparedRun

pytestmark = pytest.mark.benchmark


# The keys run_one emits from outside the resolver and provider stats.
_NON_STAT_KEYS = frozenset(
    {"settings", "success", "error", "packages", "wall_time_seconds"}
)


def _observation(
    *,
    success: bool = True,
    decisions: int = 1,
    distributions_seen: int = 0,
    metadata_fetched: int = 0,
    packages: int = 0,
    conflicts: int = 0,
    backjumps: int = 0,
    wall_time_seconds: float = 0.0,
) -> solve.Observation:
    return solve.Observation(
        choices={f"pkg{n}": Version("1") for n in range(packages)},
        error=None if success else "resolution failed",
        search=ResolverStats(
            decisions=decisions, conflicts=conflicts, backjumps=backjumps
        ),
        provider=ProviderStats(
            distributions_seen=distributions_seen, metadata_fetched=metadata_fetched
        ),
        yanked_proxy_rounds=0,
        wall_time_seconds=wall_time_seconds,
    )


def test_wall_timeout_noops_without_posix_alarm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host_module = benchmark_host
    monkeypatch.delattr(host_module.signal, "SIGALRM", raising=False)
    monkeypatch.delattr(host_module.signal, "alarm", raising=False)
    host = canary.BenchmarkHost.current(canary.WALL_TIMEOUT_S)

    assert host.wall_timeout_seconds is None
    with host.wall_timeout():
        pass


def test_wall_timeout_installs_and_restores_alarm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host_module = benchmark_host
    previous_handler = object()
    handlers: list[tuple[int, object]] = []
    alarms: list[int] = []

    def fake_signal(signum: int, handler: object) -> object:
        handlers.append((signum, handler))
        return previous_handler

    def fake_alarm(seconds: int) -> None:
        alarms.append(seconds)

    monkeypatch.setattr(host_module.signal, "SIGALRM", 14, raising=False)
    monkeypatch.setattr(host_module.signal, "signal", fake_signal)
    monkeypatch.setattr(host_module.signal, "alarm", fake_alarm, raising=False)
    host = canary.BenchmarkHost.current(canary.WALL_TIMEOUT_S)

    def trigger_timeout() -> None:
        with host.wall_timeout():
            assert alarms == [canary.WALL_TIMEOUT_S]
            timeout_handler = handlers[0][1]
            assert callable(timeout_handler)
            timeout_handler(14, None)

    assert issubclass(benchmark_host.BenchmarkTimeout, BaseException)
    assert not issubclass(benchmark_host.BenchmarkTimeout, Exception)
    with pytest.raises(benchmark_host.BenchmarkTimeout, match="wall-clock budget"):
        trigger_timeout()

    assert alarms == [canary.WALL_TIMEOUT_S, 0]
    assert len(handlers) == 2
    assert handlers[0][0] == 14
    assert handlers[1] == (14, previous_handler)


@pytest.mark.parametrize(
    ("resolution", "expected"),
    [
        (None, "highest"),
        ("highest", "highest"),
        ("lowest", "lowest"),
        ("lowest-direct", "lowest-direct"),
    ],
)
def test_canary_uses_scenario_resolution(
    monkeypatch: pytest.MonkeyPatch,
    resolution: str | None,
    expected: str,
) -> None:
    monkeypatch.setattr(canary, "solve", Mock(return_value=_observation()))
    scenario: dict[str, object] = {"python_version": "3.11", "requirements": []}
    if resolution is not None:
        scenario["resolution"] = resolution

    runs, _ = canary.median_run(scenario, 1, scenario_name="example")

    assert [run["settings"]["resolution"] for run in runs] == [expected]


def test_canary_rejects_unknown_resolution() -> None:
    with pytest.raises(
        ValueError,
        match=r"example: resolution must be one of.*got 'middle'",
    ):
        canary.median_run(
            {
                "python_version": "3.11",
                "requirements": [],
                "resolution": "middle",
            },
            1,
            scenario_name="example",
        )


def test_canary_rejects_supported_marker_build_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = canary.BenchmarkHost.current(canary.WALL_TIMEOUT_S)
    current_system = host.target.marker_env["platform_system"]
    required_system = "Windows" if current_system != "Windows" else "Linux"

    monkeypatch.setattr(
        canary, "solve", Mock(side_effect=AssertionError("unexpected solve"))
    )
    scenario = {
        "python_version": "3.11",
        "requirements": ["demo"],
        "platform_system": required_system,
        "build_packages": ["demo"],
    }

    with pytest.raises(
        ValueError,
        match=(
            "example: build_packages cannot be combined "
            "with a marker environment overlay"
        ),
    ):
        canary.median_run(scenario, 1, scenario_name="example", host=host)


@pytest.mark.parametrize("nested", [False, True])
def test_canary_runs_a_platform_overlay_by_default(
    monkeypatch: pytest.MonkeyPatch,
    nested: bool,
) -> None:
    host = canary.BenchmarkHost.current(canary.WALL_TIMEOUT_S)
    current_system = host.target.marker_env["platform_system"]
    required_system = "Windows" if current_system != "Windows" else "Linux"

    monkeypatch.setattr(canary, "solve", Mock(return_value=_observation()))
    scenario: dict[str, object] = {"python_version": "3.11", "requirements": []}
    if nested:
        scenario["marker_environment"] = {"platform_system": required_system}
    else:
        scenario["platform_system"] = required_system

    runs, _ = canary.median_run(scenario, 1, host=host)

    (run,) = runs
    target = run["settings"]["target"]
    assert target["marker_environment"]["platform_system"] == required_system
    assert target["tags_faithful"] is False


def test_canary_skips_an_explicit_host_requirement_with_unfaithful_tags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = canary.BenchmarkHost.current(canary.WALL_TIMEOUT_S)
    current_system = host.target.marker_env["platform_system"]
    required_system = "Windows" if current_system != "Windows" else "Linux"

    monkeypatch.setattr(
        canary, "solve", Mock(side_effect=AssertionError("unexpected solve"))
    )
    runs, summary = canary.median_run(
        {
            "python_version": "3.11",
            "requirements": [],
            "marker_environment": {"platform_system": required_system},
            "requires_matching_host": True,
        },
        1,
        host=host,
    )

    assert runs == []
    assert summary == {
        "skipped": "marker environment requires wheel tags from a different host"
    }


def test_canary_rejects_an_invalid_target_marker_declaration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        canary, "solve", Mock(side_effect=AssertionError("unexpected solve"))
    )

    with pytest.raises(ValueError, match="no supported platform"):
        canary.median_run(
            {
                "python_version": "3.11",
                "requirements": [],
                "platform_system": "Linuz",
            },
            1,
            scenario_name="example",
        )


def test_canary_filters_root_markers_with_the_admitted_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = canary.BenchmarkHost.current(canary.WALL_TIMEOUT_S)
    host_python = host.target.marker_env["python_version"]
    scenario_python = "3.10" if host_python != "3.10" else "3.11"
    monkeypatch.setattr(canary, "solve", Mock(return_value=_observation(packages=1)))

    runs, _ = canary.median_run(
        {
            "python_version": scenario_python,
            "requirements": [
                f"selected; python_version == '{scenario_python}'",
                f"excluded; python_version != '{scenario_python}'",
            ],
        },
        1,
        scenario_name="example",
        host=host,
    )

    (run,) = runs
    settings = run["settings"]
    assert settings["target"]["marker_environment"]["python_version"] == scenario_python
    assert settings["direct_packages"] == ["selected"]


def test_canary_explicit_resolution_overrides_declared_strategy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(canary, "solve", Mock(return_value=_observation()))

    runs, _ = canary.median_run(
        {
            "python_version": "3.11",
            "requirements": [],
            "resolution": "highest",
        },
        1,
        scenario_name="example",
        resolution_override=canary.ResolutionStrategy.LOWEST,
    )

    assert [run["settings"]["resolution"] for run in runs] == ["lowest"]


def test_canary_prepares_inputs_and_summarizes_repeated_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = canary.BenchmarkHost.current(canary.WALL_TIMEOUT_S)
    observations = [
        _observation(
            decisions=1,
            distributions_seen=9,
            metadata_fetched=3,
            packages=1,
            conflicts=7,
            backjumps=4,
            wall_time_seconds=0.1,
        ),
        _observation(
            success=False,
            decisions=9,
            distributions_seen=3,
            metadata_fetched=9,
            packages=0,
            conflicts=1,
            backjumps=8,
            wall_time_seconds=0.3,
        ),
        _observation(
            decisions=5,
            distributions_seen=6,
            metadata_fetched=6,
            packages=3,
            conflicts=4,
            backjumps=2,
            wall_time_seconds=0.2,
        ),
    ]
    calls: list[PreparedRun] = []
    run_one = canary.run_one

    def record_run(**inputs: Unpack[PreparedRun]) -> canary.CanaryRun:
        calls.append(inputs)
        return run_one(**inputs)

    monkeypatch.setattr(canary, "solve", Mock(side_effect=observations))
    monkeypatch.setattr(canary, "run_one", record_run)

    runs, summary = canary.median_run(
        {
            "python_version": "3.11",
            "requirements": ["demo>=1"],
            "constraints": ["support<3"],
            "datetime": "2025-01-02 03:04:05",
            "indexes": [
                {
                    "name": "private",
                    "url": "https://example.test/simple",
                    "serialization": "html",
                }
            ],
            "index_routes": [{"name": "demo", "index": "private"}],
            "build_packages": ["demo"],
            "resolution": "lowest-direct",
            "trust_unverified_sdist_deps": True,
        },
        3,
        scenario_name="example",
        host=host,
    )

    assert [run["decisions"] for run in runs] == [1, 9, 5]
    assert [run["success"] for run in runs] == [True, False, True]
    assert [run["wall_time_seconds"] for run in runs] == [0.1, 0.3, 0.2]
    assert summary == {
        "success_runs": "2/3",
        "median_decisions": 5,
        "median_distributions_seen": 6,
        "median_metadata_fetched": 6,
        "median_packages": 1,
        "median_conflicts": 4,
        "median_backjumps": 4,
        "median_wall": 0.2,
        "min_decisions": 1,
        "max_decisions": 9,
        "min_wall": 0.1,
        "max_wall": 0.3,
    }

    assert len(calls) == 3
    assert calls[1:] == [calls[0], calls[0]]

    inputs = calls[0]
    assert set(inputs["requirements"]) == {"demo"}
    constraints = inputs["constraints"]
    assert constraints is not None
    assert set(constraints) == {"support"}

    config = inputs["config"]
    assert config.uploaded_prior_to == parse_datetime("2025-01-02 03:04:05")
    assert config.indexes == (
        IndexConfig(
            "private",
            "https://example.test/simple",
            SimpleSerialization.HTML,
        ),
    )
    assert canary.index_routes(config) == {"demo": "private"}

    assert len(config.package_overrides) == 1
    assert config.package_overrides[0].build_policy is canary.BuildPolicy.BUILD_REMOTE
    assert config.resolution is canary.ResolutionStrategy.LOWEST_DIRECT
    assert config.trust_unverified_sdist_deps is True

    assert inputs["target"].marker_env["python_version"] == "3.11"
    assert inputs["host"] is host


def test_canary_configures_lowest_direct_roots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Distinct values catch a counter copied into the wrong report field.
    observation = solve.Observation(
        choices={
            "root": Version("1"),
            "root[feature]": Version("1"),
            "other": Version("1"),
        },
        error=None,
        search=ResolverStats(
            decisions=202,
            conflicts=203,
            backjumps=205,
            restarts=206,
            incompatibilities_learned=208,
        ),
        provider=ProviderStats(
            metadata_fetched=102, distributions_seen=108, look_ahead_rejections=121
        ),
        yanked_proxy_rounds=11,
        wall_time_seconds=0.125,
    )
    measure = Mock(return_value=observation)
    monkeypatch.setattr(canary, "solve", measure)

    requirements = parse_requirements(["Root[feature]", "Other==1"])
    constraints = parse_requirements(["root==1"])
    captured = canary.BenchmarkHost.current(canary.WALL_TIMEOUT_S)
    host = canary.BenchmarkHost(captured.target, captured.python_runtime, None)
    admission = host.target_for("3.11", {}, requires_matching_host=False)
    assert admission.target is not None
    config = build_benchmark_config(
        indexes=(
            IndexConfig(
                DEFAULT_INDEX_NAME,
                DEFAULT_INDEX_URL,
                SimpleSerialization.HTML,
            ),
        ),
        resolution=canary.ResolutionStrategy.LOWEST_DIRECT,
        trust_unverified_sdist_deps=False,
    )
    result = canary.run_one(
        requirements,
        constraints,
        config=config,
        target=admission.target,
        host=host,
    )

    measure.assert_called_once_with(
        requirements, constraints, config, admission.target, host
    )
    assert result["success"] is True
    assert result["packages"] == 2
    assert result["wall_time_seconds"] == 0.125

    counters = {
        key: value for key, value in result.items() if key not in _NON_STAT_KEYS
    }
    assert counters == {
        "yanked_proxy_rounds": 11,
        "decisions": 202,
        "conflicts": 203,
        "backjumps": 205,
        "restarts": 206,
        "incompatibilities_learned": 208,
        "metadata_fetched": 102,
        "distributions_seen": 108,
        "look_ahead_rejections": 121,
    }

    settings = result["settings"]
    assert settings["resolution"] == "lowest-direct"
    assert settings["dist_policy"] == "wheel-or-sdist"
    assert settings["build_policy"] == "never"
    assert settings["trust_unverified_sdist_deps"] is False
    assert settings["max_iterations"] == canary.DEFAULT_MAX_ITERATIONS
    assert settings["wall_timeout_seconds"] is None

    assert settings["runtime"]["python"] == sys.version
    assert settings["runtime"]["implementation"] == sys.implementation.name

    assert settings["direct_packages"] == ["other", "root"]
    assert settings["indexes"] == [
        {
            "name": DEFAULT_INDEX_NAME,
            "url": DEFAULT_INDEX_URL,
            "serialization": "html",
        }
    ]
    assert settings["target"]["marker_environment"]["python_version"] == "3.11"
    assert settings["target"]["wheel_tags_count"] > 0


@pytest.mark.parametrize("edited", [False, True])
def test_canary_main_records_v2_contract_for_one_checkout(
    edited: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(canary, "RESULTS_DIR", tmp_path)
    source = {"commit": "source-sha", "dirty": False, "diff_hash": None}
    ending_source = (
        {**source, "dirty": True, "diff_hash": "changed"} if edited else source
    )
    revisions = iter((source, ending_source))
    monkeypatch.setattr(canary, "get_git_source_state", lambda: next(revisions))
    scenario: dict[str, object] = {
        "requirements": [],
        "unsupported_reason": "test fixture",
    }
    input_hash = canary.scenario_input_hash("quick:requests", scenario)
    monkeypatch.setattr(canary, "find_scenario", Mock(return_value=scenario))

    if edited:
        with pytest.raises(SystemExit) as caught:
            canary.main(["--commit", "test", "--scenario", "quick:requests"])
        assert caught.value.code == 1
        assert not list((tmp_path / "test").glob("canary_*.json"))
        return

    canary.main(["--commit", "test", "--scenario", "quick:requests"])

    result_path = next((tmp_path / "test").glob("canary_*.json"))
    data = json.loads(result_path.read_text())
    assert data == {
        "requests": {
            "contract_version": canary.CANARY_CONTRACT_VERSION,
            "scenario": "quick:requests",
            "source": source,
            "input_hash": input_hash,
            "execution_hash": canary.scenario_execution_hash(input_hash, None),
            "input": scenario,
            "effective_settings": None,
            "runs": [],
            "summary": {"skipped": "test fixture"},
        }
    }


@pytest.mark.parametrize(
    ("scenario", "default_selection", "message"),
    [
        (
            {
                "unsupported_reason": "test fixture",
                "trust_unverified_sdist_deps": "false",
            },
            False,
            "quick:requests: trust_unverified_sdist_deps must be a boolean, got str",
        ),
        (
            {"unsupported_reason": "test fixture"},
            False,
            "quick:requests: missing required field 'requirements'",
        ),
        (
            {"requirements": "demo", "unsupported_reason": "test fixture"},
            False,
            "quick:requests: requirements must be a list, got str",
        ),
        (
            {"requirements": [""], "unsupported_reason": "test fixture"},
            False,
            "quick:requests: requirements[0] must be a non-empty string",
        ),
        (
            {"requirements": [""], "unsupported_reason": "test fixture"},
            True,
            "quick:requests: requirements[0] must be a non-empty string",
        ),
        (
            {
                "requirements": [],
                "unsupported_reason": "test fixture",
                "project_name": "demo-project",
                "project_extras": ["all"],
                "optional_dependencies": {"all": "demo"},
            },
            True,
            "quick:requests: optional_dependencies['all'] must be a list, got str",
        ),
        (
            {
                "requirements": [],
                "unsupported_reason": "test fixture",
                "vcs_require_pin": "false",
            },
            False,
            "quick:requests: vcs_require_pin must be a boolean, got str",
        ),
        (
            {
                "requirements": [],
                "unsupported_reason": "test fixture",
                "vcs_policy": "permit",
            },
            False,
            (
                "quick:requests: vcs_policy must be one of"
                " ['allow', 'block', 'declared'], got 'permit'"
            ),
        ),
        (
            {
                "requirements": [],
                "unsupported_reason": "test fixture",
                "vcs_allowed_schemes": {"git+https": False},
            },
            False,
            "quick:requests: vcs_allowed_schemes must be a list, got dict",
        ),
        (
            {
                "requirements": [],
                "unsupported_reason": "test fixture",
                "indexes": "private",
            },
            False,
            "quick:requests: indexes must be an array of tables, got str",
        ),
        (
            {
                "requirements": [],
                "unsupported_reason": "test fixture",
                "index_routes": "private",
            },
            False,
            "quick:requests: index_routes must be an array of tables, got str",
        ),
        (
            {
                "requirements": [],
                "unsupported_reason": "test fixture",
                "vcs_allowed_repos": {"https://example.test/repo": False},
            },
            True,
            "quick:requests: vcs_allowed_repos must be a list, got dict",
        ),
    ],
    ids=(
        "sdist-trust",
        "missing",
        "scalar",
        "empty-item",
        "default-empty-item",
        "default-project-metadata",
        "vcs-require-pin",
        "vcs-policy",
        "vcs-scheme-table",
        "indexes",
        "index-routes",
        "default-vcs-repo-table",
    ),
)
def test_canary_schema_validation_precedes_host_capture_and_result_creation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scenario: dict[str, object],
    default_selection: bool,
    message: str,
) -> None:
    results_dir = tmp_path / "results"
    monkeypatch.setattr(canary, "RESULTS_DIR", results_dir)
    monkeypatch.setattr(
        canary,
        "get_git_source_state",
        lambda: {"commit": "source-sha", "dirty": False, "diff_hash": None},
    )

    def fail_host(*_args: object, **_kwargs: object) -> object:
        pytest.fail("scenario validation reached host capture")

    monkeypatch.setattr(canary.BenchmarkHost, "current", classmethod(fail_host))
    monkeypatch.setattr(canary, "find_scenario", Mock(return_value=scenario))
    if default_selection:
        monkeypatch.setattr(
            canary,
            "load_canary_manifest",
            lambda: [canary.CanaryCase("quick:requests", None)],
        )
    argv = ["canary.py", "--commit", "test"]
    if not default_selection:
        argv.extend(("--scenario", "quick:requests"))

    with pytest.raises(SystemExit) as exc_info:
        canary.main(argv[1:])

    assert exc_info.value.code == 2
    assert message in capsys.readouterr().err
    assert not results_dir.exists()


def test_canary_main_preserves_v2_lowest_identity_and_effective_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(canary, "RESULTS_DIR", tmp_path)
    source = {"commit": "source-sha", "dirty": False, "diff_hash": None}
    monkeypatch.setattr(canary, "get_git_source_state", lambda: source)
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": ["demo"],
        "resolution": "highest",
    }
    monkeypatch.setattr(canary, "find_scenario", Mock(return_value=scenario))
    monkeypatch.setattr(canary, "solve", Mock(return_value=_observation(packages=1)))

    canary.main(
        ["--commit", "test", "--runs", "1", "--scenario", "quick:example@lowest"]
    )

    record = json.loads(next((tmp_path / "test").glob("canary_*.json")).read_text())[
        "example"
    ]
    expected_input = {**scenario, "resolution": "lowest"}
    expected_input_hash = canary.scenario_input_hash(
        "quick-lowest:example", expected_input
    )

    assert record["contract_version"] == 2
    assert record["scenario"] == "quick-lowest:example"
    assert record["input"] == expected_input

    assert record["input_hash"] == expected_input_hash
    (run,) = record["runs"]
    assert record["effective_settings"] == run["settings"]
    assert run["settings"]["resolution"] == "lowest"
    assert record["execution_hash"] == canary.scenario_execution_hash(
        expected_input_hash, run["settings"]
    )


def test_canary_input_hash_captures_executable_definition() -> None:
    scenario: dict[str, object] = {
        "requirements": ["a", "b"],
        "marker_environment": {"sys_platform": "linux", "os_name": "posix"},
    }
    reordered_mapping: dict[str, object] = {
        "marker_environment": {"os_name": "posix", "sys_platform": "linux"},
        "requirements": ["a", "b"],
    }
    digest = canary.scenario_input_hash("quick:example", scenario)

    assert digest == canary.scenario_input_hash("quick:example", reordered_mapping)
    assert digest != canary.scenario_input_hash("other:example", scenario)
    assert digest != canary.scenario_input_hash(
        "quick:example",
        {**scenario, "requirements": ["b", "a"]},
    )
    assert digest != canary.scenario_input_hash(
        "quick:example",
        {**scenario, "requirements": ["a", "c"]},
    )

    host = canary.BenchmarkHost.current(canary.WALL_TIMEOUT_S)
    settings = canary.effective_settings(
        {},
        build_benchmark_config(indexes=[], trust_unverified_sdist_deps=False),
        host.target,
        host,
    )
    actual = canary.scenario_execution_hash(digest, settings)
    settings["target"]["label"] += "-other"

    assert canary.scenario_execution_hash(digest, settings) != actual


@pytest.mark.parametrize(
    ("resolution", "expected_scenario", "expected_definition"),
    [
        ("highest", "quick:example", {"requirements": ["demo"]}),
        (
            "lowest",
            "quick-lowest:example",
            {"requirements": ["demo"], "resolution": "lowest"},
        ),
        (
            "lowest-direct",
            "quick-lowest-direct:example",
            {"requirements": ["demo"], "resolution": "lowest-direct"},
        ),
    ],
)
def test_canary_v2_identity_reconstructs_historical_clone_input(
    resolution: str,
    expected_scenario: str,
    expected_definition: dict[str, object],
) -> None:
    strategy = canary.ResolutionStrategy(resolution)

    identity = canary.canary_v2_identity(
        canary.CanaryCase("quick:example", strategy),
        {"requirements": ["demo"]},
        strategy,
    )

    assert identity.scenario == expected_scenario
    assert identity.definition == expected_definition
    if strategy is not canary.ResolutionStrategy.HIGHEST:
        assert next(iter(identity.definition)) == "resolution"


def test_canary_main_rejects_duplicate_output_labels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    results_dir = tmp_path / "results"
    monkeypatch.setattr(canary, "RESULTS_DIR", results_dir)
    monkeypatch.setattr(
        canary,
        "get_git_source_state",
        lambda: {"commit": "source-sha", "dirty": False, "diff_hash": None},
    )
    scenario = {"trust_unverified_sdist_deps": "false"}
    monkeypatch.setattr(canary, "find_scenario", Mock(return_value=scenario))

    with pytest.raises(SystemExit) as exc_info:
        canary.main(
            [
                "--commit",
                "test",
                "--scenario",
                "first:shared",
                "--scenario",
                "second:shared",
            ]
        )

    stderr = capsys.readouterr().err
    assert exc_info.value.code == 2
    assert "scenario names must be unique across selected files" in stderr
    assert "trust_unverified_sdist_deps" not in stderr
    assert not results_dir.exists()
