"""Contracts for the canonical benchmark corpus and explicit strategy matrix."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from inspect import signature
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from unittest.mock import Mock, patch

import pytest
from packaging.ranges import VersionRange
from packaging.tags import Tag
from packaging.version import Version

from benchmarks.project import canary, compare, profile_scenario, scenarios
from benchmarks.project._shared import config, solve
from benchmarks.project._shared.config import (
    build_benchmark_config,
    build_benchmark_resolver_inputs,
    parse_requirements,
)
from benchmarks.project._shared.datetime import parse_datetime
from benchmarks.project._shared.host import (
    BenchmarkHost,
    parse_target_marker_environment,
)
from benchmarks.project._shared.json import json_sha256
from nab_project import toml_writer
from nab_project.fetch.indexes import index_routes
from nab_project.toml_io import load_path, require_table
from nab_provider.index.config import IndexConfig, SimpleSerialization
from nab_provider.index.files import WheelFile
from nab_provider.provider import Provider
from nab_provider.sources.vcs_admission import VcsConfig, VcsPolicy
from nab_provider.stats import ProviderStats
from nab_provider.targets.model import ResolveTarget
from nab_resolver.resolver import ResolverStats
from nab_test_support.coordinator import make_coordinator

if TYPE_CHECKING:
    from typing_extensions import NotRequired, TypedDict, Unpack

    from benchmarks.project._shared.scenario import PreparedRun
    from benchmarks.project._shared.source import SourceState
    from benchmarks.project._shared.standard_result import StandardResult, StandardRun
    from nab_provider.testing import FakeFetchPort

    class _HostPlatform(TypedDict):
        system: str
        sys_platform: str
        machine: str
        os_name: str
        platform_tag: str
        implementation: NotRequired[str]


pytestmark = pytest.mark.benchmark

_STANDARD_FILES = 14
_STANDARD_SCENARIOS = 553
_RUNNABLE_SCENARIOS = 530
_UNSUPPORTED_SCENARIOS = 23
_TOTAL_EXECUTION_IDENTITIES = 1_659
_OUT_OF_SCOPE_ECOSYSTEM_SCENARIOS = {
    "ecosystem:dask-bottleneck-2024",
    "ecosystem:gradio-client-sync",
    "ecosystem:ray-llm-native-libs",
    "ecosystem:ray-train-tune-import",
}
# Keep the expected vocabulary independent of the validator's private set.
_LIVE_SCENARIO_SETTINGS = {
    "requirements",
    "constraints",
    "project_name",
    "project_extras",
    "optional_dependencies",
    "indexes",
    "index_routes",
    "build_packages",
    "trust_unverified_sdist_deps",
    "vcs_policy",
    "vcs_allowed_schemes",
    "vcs_allowed_repos",
    "vcs_require_pin",
    "python_version",
    "marker_environment",
    "platform_system",
    "resolution",
    "datetime",
    "requires_matching_host",
    "unsupported_reason",
}
_MARKER_BUILD_SCENARIOS = {
    "ai-stack:llama-index-experimental-gpt5",
    "ai-stack:open-r1",
    "forums:so-gluonts-mxnet-pin-68451898",
    "pip:pip-11760-torchgeo-min",
    "pip:pip-11760-torchgeo-nbconvert-pin",
    "pip:pip-9572-textract-pypdf2",
    "uv:uv-issue-13321-axolotl-stack",
}
_UNVERIFIED_SDIST_METADATA_SCENARIOS = {
    "ai-stack:rag-chroma-langchain",
    "ai-stack:streamlit-langchain",
}
_UNVERIFIED_SDIST_METADATA_REASON = "requires unverified sdist dependency metadata"
_MATCHING_HOST_MARKERS = {
    "uv:uv-issue-18527-flashinfer-jit-cache": {
        "implementation_name": "cpython",
        "os_name": "posix",
        "platform_machine": "x86_64",
        "platform_python_implementation": "CPython",
        "platform_system": "Linux",
        "sys_platform": "linux",
    },
    "uv:uv-tensorflow-macos": {
        "implementation_name": "cpython",
        "os_name": "posix",
        "platform_machine": "arm64",
        "platform_python_implementation": "CPython",
        "platform_system": "Darwin",
        "sys_platform": "darwin",
    },
    "uv:pywin32-windows-amd64-real-index": {
        "implementation_name": "cpython",
        "os_name": "nt",
        "platform_machine": "AMD64",
        "platform_python_implementation": "CPython",
        "platform_system": "Windows",
        "sys_platform": "win32",
    },
}
_CLEAN_SOURCE: SourceState = {"commit": "a" * 40, "dirty": False, "diff_hash": None}
_MANIFEST_FIELDS = {
    "benchmark_schema",
    "commit",
    "source_start",
    "source_end",
    "mode",
    "strategies",
    "settings",
    "corpus_hash",
    "corpus_files",
    "selected_files",
    "available_logical_keys",
    "selected_logical_keys",
    "completed_logical_keys",
    "unsupported_logical_keys",
    "requires_matching_host_logical_keys",
    "inapplicable_logical_keys",
    "available_execution_keys",
    "selected_execution_keys",
    "completed_execution_keys",
    "unsupported_execution_keys",
    "file_execution_keys",
    "complete",
}


def _host(
    *,
    system: str,
    sys_platform: str,
    machine: str,
    os_name: str,
    platform_tag: str,
    implementation: str = "cpython",
    wall_timeout_seconds: int | None = 120,
) -> BenchmarkHost:
    platform_implementation = "CPython" if implementation == "cpython" else "PyPy"
    interpreter = "cp312" if implementation == "cpython" else "pp312"
    abi = "cp312" if implementation == "cpython" else "pypy312_pp73"
    environment = {
        "implementation_name": implementation,
        "implementation_version": "3.12.0",
        "os_name": os_name,
        "platform_machine": machine,
        "platform_python_implementation": platform_implementation,
        "platform_release": "test-release",
        "platform_system": system,
        "platform_version": "test-version",
        "python_full_version": "3.12.0",
        "python_version": "3.12",
        "sys_platform": sys_platform,
    }
    target = ResolveTarget.for_host(
        env_source=lambda: environment,
        tags_source=lambda: iter(
            (Tag(interpreter, abi, platform_tag), Tag("py3", "none", "any"))
        ),
    )
    return BenchmarkHost(target, "test-runtime", wall_timeout_seconds)


def _linux_host() -> BenchmarkHost:
    """Return the common Linux x86-64 benchmark host used by wiring tests."""
    return _host(
        system="Linux",
        sys_platform="linux",
        machine="x86_64",
        os_name="posix",
        platform_tag="manylinux_2_17_x86_64",
    )


def _distinct_provider_stats() -> ProviderStats:
    """Return provider counters holding a different value in every field.

    Distinct values pin which counter each benchmark summary key reads.
    """
    return ProviderStats(
        listings_fetched=101,
        metadata_fetched=102,
        sdist_pkg_info_fetched=103,
        wheel_metadata_range_fetched=104,
        wheel_metadata_range_full_body=105,
        wheel_metadata_range_unsupported=106,
        wheel_metadata_range_missing=107,
        distributions_seen=108,
        wheels_seen=109,
        sdists_seen=110,
        excluded_by_python=111,
        excluded_by_time=112,
        excluded_by_dist_policy=113,
        excluded_by_build_policy=114,
        excluded_by_wheel_tags=115,
        excluded_versions_no_compatible_wheel=116,
        sdist_pyproject_fallbacks=117,
        get_dependencies_calls=118,
        choose_version_calls=119,
        prioritize_calls=120,
        look_ahead_rejections=121,
    )


def _distinct_resolver_stats() -> ResolverStats[str]:
    """Return resolver counters holding a different value in every field."""
    return ResolverStats(
        rounds=201,
        decisions=202,
        conflicts=203,
        derivations=204,
        backjumps=205,
        restarts=206,
        targeted_backtracks=207,
        incompatibilities_learned=208,
    )


def _expected_distinct_stats(packages_resolved: int) -> dict[str, int]:
    """Return the summary the distinct-counter helpers must produce.

    Spelled out rather than read back off those objects, so every key stays
    tied to the counter it names.
    """
    return {
        "yanked_proxy_rounds": 0,
        "rounds": 201,
        "decisions": 202,
        "conflicts": 203,
        "derivations": 204,
        "backjumps": 205,
        "restarts": 206,
        "incompatibilities_learned": 208,
        "listings_fetched": 101,
        "metadata_fetched": 102,
        "sdist_pkg_info_fetched": 103,
        "distributions_seen": 108,
        "wheels_seen": 109,
        "sdists_seen": 110,
        "excluded_by_python": 111,
        "excluded_by_time": 112,
        "excluded_by_dist_policy": 113,
        "excluded_by_build_policy": 114,
        "sdist_pyproject_fallbacks": 117,
        "get_dependencies_calls": 118,
        "choose_version_calls": 119,
        "prioritize_calls": 120,
        "look_ahead_rejections": 121,
        "packages_resolved": packages_resolved,
    }


def _wheel(package: str, version: str) -> WheelFile:
    """Return one universal wheel with sidecar metadata for benchmark tests."""
    return WheelFile(
        filename=f"{package}-{version}-py3-none-any.whl",
        url=f"https://example.test/{package}-{version}.whl",
        version=version,
        requires_python=None,
        has_metadata=True,
        upload_time=None,
        hashes=(("sha256", "a" * 64),),
    )


def _wheel_metadata(package: str, version: str, *fields: str) -> str:
    """Return wheel metadata with any additional fields requested by a test."""
    return "\n".join(
        (
            "Metadata-Version: 2.1",
            f"Name: {package}",
            f"Version: {version}",
            *fields,
            "",
            "",
        )
    )


def _sidecar(wheel: WheelFile) -> str:
    """Return the sidecar URL advertised by a benchmark-test wheel."""
    url = wheel.metadata_url
    assert url is not None
    return url


def _dropped_extra_coordinator() -> FakeFetchPort:
    """Return an index where aaa 3.0 no longer provides its x extra."""
    aaa_wheels = [_wheel("aaa", version) for version in ("1.0", "2.0", "3.0")]
    bbb_wheel = _wheel("bbb", "1.0")
    metadata = {
        _sidecar(wheel): _wheel_metadata(
            "aaa",
            wheel.version,
            "Provides-Extra: x",
            'Requires-Dist: bbb; extra == "x"',
        )
        for wheel in aaa_wheels[:2]
    }
    metadata[_sidecar(aaa_wheels[2])] = _wheel_metadata("aaa", "3.0")
    metadata[_sidecar(bbb_wheel)] = _wheel_metadata("bbb", "1.0")

    return make_coordinator(
        listings={"aaa": aaa_wheels, "bbb": [bbb_wheel]},
        metadata_by_url=metadata,
    )


def _runner_parity_scenario() -> dict[str, object]:
    """Return a scenario that exercises shared runner configuration."""
    return {
        "python_version": "3.11",
        "requirements": ["demo[feature]>=1"],
        "constraints": ["demo<2"],
        "datetime": "2025-06-01T00:00:00.1Z",
        "indexes": [
            {
                "name": "private",
                "url": "https://example.test/simple",
                "serialization": "html",
            },
        ],
        "index_routes": [
            {"name": "Demo_Pkg", "index": "private"},
            {"name": "Other.Package", "index": "private"},
        ],
        "build_packages": ["Zulu_Pkg", "alpha.pkg", "Demo-Pkg"],
        "resolution": "lowest-direct",
        "vcs_policy": "allow",
        "vcs_allowed_schemes": ["git+https"],
        "vcs_allowed_repos": ["https://example.test/project"],
        "vcs_require_pin": False,
        "project_name": "Demo_Project",
        "project_extras": ["All_Features", "Direct_Use"],
        "optional_dependencies": {
            "all.features": ["Project_Leaf>=2", "Second.Leaf"],
            "DIRECT-use": ["Another_Leaf==1"],
        },
    }


def _prepare_standard_scenario(
    scenario: dict[str, object],
    host: BenchmarkHost,
) -> scenarios.PreparedStandardExecution:
    """Prepare one standard scenario without running its resolver."""
    strategy = scenarios.ResolutionStrategy(
        scenario.get("resolution", scenarios.ResolutionStrategy.HIGHEST.value)
    )
    row = scenarios.StandardScenario("quick", "example", scenario)
    plan = scenarios.standard_run_plan([row], (strategy,), host)
    return scenarios.prepare_standard_execution(
        plan.executions[0],
        plan.targets_by_logical_key[row.logical_key],
        commit="run",
        source=_CLEAN_SOURCE.copy(),
        corpus_hash="f" * 64,
        settings_digest="settings",
    )


def _prepare_runner_parity(
    *,
    scenario: dict[str, object] | None = None,
) -> tuple[scenarios.PreparedStandardExecution, PreparedRun, PreparedRun]:
    """Prepare equivalent inputs through the three benchmark entry points."""
    scenario = _runner_parity_scenario() if scenario is None else scenario
    host = _linux_host()
    standard_execution = _prepare_standard_scenario(scenario, host)
    canary_execution = canary._prepare_canary_execution(
        scenario,
        scenario_name="example",
        resolution_override=None,
        host=host,
    )
    profile_inputs = profile_scenario.build_inputs("example", scenario, host=host)

    assert not isinstance(canary_execution, str)
    return standard_execution, canary_execution, profile_inputs


def _reject_before_admission(
    scenario: dict[str, object],
    error: type[Exception] | tuple[type[Exception], ...],
    message: str,
) -> None:
    host = _linux_host()
    with patch.object(
        BenchmarkHost,
        "target_for",
        side_effect=AssertionError("unexpected host admission"),
    ):
        with pytest.raises(error, match=re.escape(message)):
            canary._prepare_canary_execution(
                scenario,
                scenario_name="example",
                resolution_override=None,
                host=host,
            )

        with pytest.raises(error, match=re.escape(message)):
            profile_scenario.build_inputs("example", scenario, host=host)


def _assert_all_runners_reject_scenario(
    scenario: dict[str, object],
    error: type[Exception] | tuple[type[Exception], ...],
    message: str,
) -> None:
    """Check direct callers as well as the standard runner's planned input."""
    host = _linux_host()
    with pytest.raises(error, match=re.escape(message)):
        _prepare_standard_scenario(scenario, host)

    _reject_before_admission(scenario, error, message)


@dataclass(frozen=True, order=True, slots=True)
class _FilesystemEntry:
    name: str
    directory: Path = field(compare=False)
    kind: Literal["directory", "file"] = field(compare=False)

    @property
    def stem(self) -> str:
        return Path(self.name).stem

    @property
    def path(self) -> str:
        return str(self.directory / self.name)

    def resolve(self) -> Path:
        return self.directory.resolve() / self.name

    def is_symlink(self) -> bool:
        return False

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        del follow_symlinks
        return self.kind == "directory"

    def is_file(self, *, follow_symlinks: bool = True) -> bool:
        del follow_symlinks
        return self.kind == "file"


@dataclass(frozen=True, slots=True)
class _ScenarioDirectoryListing:
    directory: Path
    entries: tuple[_FilesystemEntry, ...]

    def glob(self, pattern: str) -> list[_FilesystemEntry]:
        assert pattern == "*.toml"
        return list(self.entries)

    def resolve(self) -> Path:
        return self.directory.resolve()


def _add_scanned_member(
    monkeypatch: pytest.MonkeyPatch,
    directory: Path,
    *,
    name: str,
    kind: Literal["directory", "file"],
) -> None:
    real_scandir = os.scandir
    member = _FilesystemEntry(name, directory, kind)

    @contextmanager
    def scandir(
        path: Path,
    ) -> Generator[list[os.DirEntry[str] | _FilesystemEntry], None, None]:
        with real_scandir(path) as entries:
            listed: list[os.DirEntry[str] | _FilesystemEntry] = list(entries)
        if Path(path) == directory:
            listed.append(member)
        yield listed

    monkeypatch.setattr(os, "scandir", scandir)


def _resolve_dropped_extra(
    monkeypatch: pytest.MonkeyPatch,
    constraint: str,
) -> StandardRun:
    """Resolve ``aaa[x]`` under ``constraint`` against the dropped-extra index.

    The provider and resolver are the real ones, so the summary carries the
    counters a resolve raised rather than fixture values.
    """
    coordinator = _dropped_extra_coordinator()

    monkeypatch.setattr(
        solve, "FetchCoordinator", Mock(return_value=nullcontext(coordinator))
    )
    monkeypatch.setattr(solve, "HttpxAsyncTransport", object)

    host = replace(_linux_host(), wall_timeout_seconds=None)
    admission = host.target_for("3.11", {}, requires_matching_host=False)
    assert admission.target is not None

    return scenarios.resolve_scenario(
        parse_requirements(["aaa[x]"]),
        parse_requirements([constraint]),
        config=build_benchmark_config(
            indexes=scenarios.DEFAULT_INDEXES,
            trust_unverified_sdist_deps=False,
        ),
        target=admission.target,
        host=host,
    )


def test_scenario_setting_validator_accepts_the_complete_live_vocabulary() -> None:
    config.validate_scenario_settings(
        "example",
        dict.fromkeys(_LIVE_SCENARIO_SETTINGS),
    )


def test_scenario_setting_validator_sorts_unknown_names() -> None:
    scenario: dict[str, object] = {
        "trust_unverified_sdist_dependencies": False,
        "output_directory": "results",
    }

    with pytest.raises(
        ValueError,
        match=re.escape(
            "example: unknown scenario settings: "
            "['output_directory', 'trust_unverified_sdist_dependencies']"
        ),
    ):
        config.validate_scenario_settings("example", scenario)


def _matching_host_rows() -> dict[str, scenarios.StandardScenario]:
    rows = scenarios.load_standard_corpus(scenarios.standard_scenario_files())
    return {
        row.logical_key: row
        for row in rows
        if row.definition.get("requires_matching_host") is True
    }


def _write_corpus(
    path: Path,
    *,
    requirement: str = "demo",
    include_other: bool = True,
) -> None:
    path.mkdir(exist_ok=True)
    (path / "quick.toml").write_text(
        f"""
[example]
python_version = "3.11"
requirements = ["{requirement}"]

[unsupported]
python_version = "3.11"
requirements = ["native-only"]
unsupported_reason = "requires a native system dependency"

[foreign-host]
python_version = "3.11"
requirements = []
platform_system = "Windows"
requires_matching_host = true
""".lstrip(),
        encoding="utf-8",
    )
    other = path / "other.toml"
    if include_other:
        other.write_text(
            """
[other]
python_version = "3.12"
requirements = ["other"]
""".lstrip(),
            encoding="utf-8",
        )
    else:
        other.unlink(missing_ok=True)


def _result_payload(expected_input: dict[str, object]) -> StandardResult:
    stats: dict[str, int | float] = dict.fromkeys(_expected_distinct_stats(0), 0)
    stats["packages_resolved"] = 1
    stats["wall_time_seconds"] = 0.01
    return {
        "input": deepcopy(expected_input),
        "result": {"success": True, "error": None, "pins": {"demo": "1.0"}},
        "stats": stats,
    }


def _example_result() -> StandardResult:
    prepared = _prepare_standard_scenario(
        {
            "python_version": "3.11",
            "requirements": ["demo"],
            "trust_unverified_sdist_deps": True,
        },
        _linux_host(),
    )
    return _result_payload(prepared.expected_input)


def _run_fake(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    matrix: bool,
    result_kind: str = "valid",
    end_source: SourceState | None = None,
    force: bool = False,
    select_quick: bool = True,
    requirement: str = "demo",
    include_other: bool = True,
) -> tuple[list[scenarios.StandardExecution], Path]:
    scenarios_dir = tmp_path / "scenarios"
    results_dir = tmp_path / "results"
    _write_corpus(
        scenarios_dir,
        requirement=requirement,
        include_other=include_other,
    )
    monkeypatch.setattr(scenarios, "SCENARIOS_DIR", scenarios_dir)
    monkeypatch.setattr(scenarios, "RESULTS_DIR", results_dir)
    final = _CLEAN_SOURCE if end_source is None else end_source
    monkeypatch.setattr(
        scenarios, "get_git_source_state", Mock(side_effect=[_CLEAN_SOURCE, final])
    )
    seen: list[scenarios.StandardExecution] = []
    captured_host = _linux_host()
    current = Mock(return_value=captured_host)
    monkeypatch.setattr(BenchmarkHost, "current", current)

    def process(
        execution: scenarios.StandardExecution,
        commit: str,
        *,
        force: bool,
        prepared: scenarios.PreparedStandardExecution,
        host: BenchmarkHost,
    ) -> None:
        del force
        assert host is captured_host
        seen.append(execution)
        if result_kind == "missing":
            return

        payload = _result_payload(prepared.expected_input)
        if result_kind == "malformed":
            payload["stats"] = {"wall_time_seconds": 0.01}
        if result_kind == "changed-input":
            payload["input"]["python_version"] = "3.10"

        output_path = results_dir / commit / execution.result_key
        output_path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(payload) + "\n"
        output_path.write_text(text, encoding="utf-8")
        if result_kind == "extra":
            (results_dir / commit / "extra.json").write_text(text, encoding="utf-8")
        if result_kind == "nested-special":
            nested = (
                results_dir / commit / "nested" / scenarios.STANDARD_MANIFEST_FILENAME
            )
            nested.parent.mkdir()
            nested.write_text(text, encoding="utf-8")

    monkeypatch.setattr(scenarios, "process_scenario", process)
    argv = ["--commit", "run"]
    if select_quick:
        argv.extend(("--toml", "quick"))
    if matrix:
        argv.append("--strategy-matrix")
    if force:
        argv.append("--force")

    scenarios.main(argv)

    current.assert_called_once_with(scenarios.SCENARIO_WALL_TIMEOUT_SECONDS)
    return seen, results_dir / "run" / scenarios.STANDARD_MANIFEST_FILENAME


def test_standard_corpus_is_one_canonical_definition_per_scenario() -> None:
    files = scenarios.standard_scenario_files()
    rows = scenarios.load_standard_corpus(files)

    assert len(files) == _STANDARD_FILES
    assert len(rows) == _STANDARD_SCENARIOS
    assert len({row.logical_key for row in rows}) == _STANDARD_SCENARIOS
    runnable = sum("unsupported_reason" not in row.definition for row in rows)
    assert runnable == _RUNNABLE_SCENARIOS
    assert len(rows) - runnable == _UNSUPPORTED_SCENARIOS
    assert all("resolution" not in row.definition for row in rows)
    assert _OUT_OF_SCOPE_ECOSYSTEM_SCENARIOS.isdisjoint(row.logical_key for row in rows)


def _scenario_input_key(definition: dict[str, object]) -> str:
    """Return the scenario input without its admission-only field."""
    scenario_input = dict(definition)
    scenario_input.pop("unsupported_reason", None)
    return json.dumps(scenario_input, sort_keys=True)


def test_runnable_scenarios_do_not_duplicate_unsupported_inputs() -> None:
    rows = scenarios.load_standard_corpus(scenarios.standard_scenario_files())
    unsupported_inputs = {
        _scenario_input_key(row.definition)
        for row in rows
        if "unsupported_reason" in row.definition
    }

    duplicates = [
        row.logical_key
        for row in rows
        if "unsupported_reason" not in row.definition
        and _scenario_input_key(row.definition) in unsupported_inputs
    ]

    assert duplicates == []


def test_standard_execution_census() -> None:
    rows = scenarios.load_standard_corpus(scenarios.standard_scenario_files())
    execution_keys = scenarios.standard_execution_keys(
        rows, scenarios.STANDARD_STRATEGIES
    )

    assert len(execution_keys) == _TOTAL_EXECUTION_IDENTITIES


@pytest.mark.parametrize(
    ("host_kwargs", "expected"),
    [
        (
            {
                "system": "Linux",
                "sys_platform": "linux",
                "machine": "x86_64",
                "os_name": "posix",
                "platform_tag": "manylinux_2_17_x86_64",
            },
            {"linux", "windows", "neutral", "simulated-windows"},
        ),
        (
            {
                "system": "Windows",
                "sys_platform": "win32",
                "machine": "AMD64",
                "os_name": "nt",
                "platform_tag": "win_amd64",
            },
            {"linux", "windows", "windows-amd64", "neutral", "simulated-windows"},
        ),
        (
            {
                "system": "Windows",
                "sys_platform": "win32",
                "machine": "ARM64",
                "os_name": "nt",
                "platform_tag": "win_arm64",
            },
            {"linux", "windows", "neutral", "simulated-windows"},
        ),
        (
            {
                "system": "Darwin",
                "sys_platform": "darwin",
                "machine": "arm64",
                "os_name": "posix",
                "platform_tag": "macosx_14_0_arm64",
            },
            {"linux", "windows", "mac-arm", "neutral", "simulated-windows"},
        ),
        (
            {
                "system": "Darwin",
                "sys_platform": "darwin",
                "machine": "x86_64",
                "os_name": "posix",
                "platform_tag": "macosx_14_0_x86_64",
            },
            {"linux", "windows", "neutral", "simulated-windows"},
        ),
        (
            {
                "system": "Darwin",
                "sys_platform": "darwin",
                "machine": "arm64",
                "os_name": "posix",
                "platform_tag": "macosx_14_0_arm64",
                "implementation": "pypy",
            },
            {"linux", "windows", "neutral", "simulated-windows"},
        ),
    ],
)
def test_standard_plan_applies_explicit_host_requirements(
    host_kwargs: _HostPlatform,
    expected: set[str],
) -> None:
    rows = [
        scenarios.StandardScenario(
            "test",
            "linux",
            {
                "python_version": "3.11",
                "platform_system": "Linux",
            },
        ),
        scenarios.StandardScenario(
            "test",
            "windows",
            {
                "python_version": "3.11",
                "platform_system": "Windows",
            },
        ),
        scenarios.StandardScenario(
            "test",
            "windows-amd64",
            {
                "python_version": "3.11",
                "marker_environment": {
                    "implementation_name": "cpython",
                    "os_name": "nt",
                    "platform_machine": "AMD64",
                    "platform_python_implementation": "CPython",
                    "platform_system": "Windows",
                    "sys_platform": "win32",
                },
                "requires_matching_host": True,
            },
        ),
        scenarios.StandardScenario(
            "test",
            "mac-arm",
            {
                "python_version": "3.11",
                "marker_environment": {
                    "implementation_name": "cpython",
                    "os_name": "posix",
                    "platform_machine": "arm64",
                    "platform_python_implementation": "CPython",
                    "platform_system": "Darwin",
                    "sys_platform": "darwin",
                },
                "requires_matching_host": True,
            },
        ),
        scenarios.StandardScenario(
            "test",
            "simulated-windows",
            {
                "python_version": "3.11",
                "marker_environment": {"platform_system": "Windows"},
            },
        ),
        scenarios.StandardScenario("test", "neutral", {"python_version": "3.11"}),
    ]

    plan = scenarios.standard_run_plan(
        rows,
        (scenarios.ResolutionStrategy.HIGHEST,),
        _host(**host_kwargs),
    )

    assert {execution.scenario.name for execution in plan.executions} == expected
    assert all(
        plan.targets_by_logical_key[execution.scenario.logical_key].tags_faithful
        for execution in plan.executions
        if execution.scenario.definition.get("requires_matching_host")
    )
    simulated_target = plan.targets_by_logical_key["test:simulated-windows"]
    assert simulated_target.tags_faithful is (host_kwargs["system"] == "Windows")
    assert len(plan.inapplicable_logical_keys) == len(rows) - len(expected)


def test_manifest_matching_host_census_is_explicit() -> None:
    rows = [
        scenarios.StandardScenario(
            "test",
            "shorthand",
            {"python_version": "3.11", "platform_system": "Windows"},
        ),
        scenarios.StandardScenario(
            "test",
            "nested",
            {
                "python_version": "3.11",
                "marker_environment": {"platform_system": "Windows"},
            },
        ),
        scenarios.StandardScenario(
            "test",
            "explicit-false",
            {
                "python_version": "3.11",
                "platform_system": "Windows",
                "requires_matching_host": False,
            },
        ),
        scenarios.StandardScenario(
            "test",
            "explicit-true",
            {
                "python_version": "3.11",
                "platform_system": "Windows",
                "requires_matching_host": True,
            },
        ),
    ]
    host = _linux_host()
    strategies = (scenarios.ResolutionStrategy.HIGHEST,)
    plan = scenarios.standard_run_plan(rows, strategies, host)
    manifest = scenarios.standard_manifest_contract(
        commit="run",
        mode="default",
        all_rows=rows,
        corpus_files=["test"],
        selected_files=["test"],
        corpus_hash="a" * 64,
        plan=plan,
        settings=scenarios.standard_benchmark_settings(host),
    )

    assert manifest["requires_matching_host_logical_keys"] == ["test:explicit-true"]
    assert manifest["inapplicable_logical_keys"] == ["test:explicit-true"]


@pytest.mark.parametrize(
    ("implementation", "runs"),
    [("cpython", False), ("pypy", True)],
)
def test_matching_host_requirement_accepts_an_interpreter_only_selector(
    implementation: str,
    runs: bool,
) -> None:
    row = scenarios.StandardScenario(
        "test",
        "pypy",
        {
            "python_version": "3.11",
            "marker_environment": {"implementation_name": "pypy"},
            "requires_matching_host": True,
        },
    )
    host = _host(
        system="Linux",
        sys_platform="linux",
        machine="x86_64",
        os_name="posix",
        platform_tag="manylinux_2_17_x86_64",
        implementation=implementation,
    )

    plan = scenarios.standard_run_plan(
        [row],
        (scenarios.ResolutionStrategy.HIGHEST,),
        host,
    )

    if runs:
        assert len(plan.executions) == 1
        assert plan.inapplicable_logical_keys == []
        assert plan.targets_by_logical_key[row.logical_key].tags_faithful
    else:
        assert plan.executions == []
        assert plan.targets_by_logical_key == {}
        assert plan.inapplicable_logical_keys == [row.logical_key]


@pytest.mark.parametrize(
    ("definition", "message"),
    [
        ({"platform_system": "Linuz"}, "no supported platform"),
        (
            {
                "marker_environment": {
                    "platform_system": "Darwin",
                    "sys_platform": "win32",
                }
            },
            "no supported platform",
        ),
        (
            {
                "marker_environment": {
                    "implementation_name": "cpython",
                    "platform_python_implementation": "PyPy",
                }
            },
            "no supported interpreter",
        ),
        (
            {
                "platform_system": "Linux",
                "marker_environment": {"platform_system": "Windows"},
            },
            "platform_system conflicts",
        ),
    ],
)
def test_invalid_target_marker_declarations_are_rejected(
    definition: dict[str, object],
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        parse_target_marker_environment("invalid", definition)


@pytest.mark.parametrize(
    "definition",
    [
        {"platform_system": 1},
        {"marker_environment": {"platform_system": 1}},
    ],
)
def test_target_marker_declarations_require_string_values(
    definition: dict[str, object],
) -> None:
    with pytest.raises(TypeError, match=r"must be .*string"):
        parse_target_marker_environment("invalid", definition)


@pytest.mark.parametrize(
    ("marker_environment", "unknown"),
    [
        ({"platform_codename": "Windows"}, ["platform_codename"]),
        (
            {"zulu_marker": "z", "platform_system": "Linux", "alpha_marker": "a"},
            ["alpha_marker", "zulu_marker"],
        ),
    ],
    ids=("single", "multiple-sorted"),
)
def test_target_marker_declarations_reject_unknown_variables(
    marker_environment: dict[str, str],
    unknown: list[str],
) -> None:
    with pytest.raises(
        ValueError,
        match=re.escape(f"invalid: unknown marker_environment variables: {unknown!r}"),
    ):
        parse_target_marker_environment(
            "invalid",
            {"marker_environment": marker_environment},
        )


def test_target_marker_shape_precedes_unknown_variables() -> None:
    definition = {"marker_environment": {"platform_codename": 1}}

    with pytest.raises(
        TypeError,
        match="invalid: marker_environment must be a table of strings",
    ):
        parse_target_marker_environment("invalid", definition)


@pytest.mark.parametrize(
    "platform_system",
    ["Linux", 1],
    ids=("conflict", "invalid-type"),
)
def test_unknown_marker_variables_precede_platform_shorthand_validation(
    platform_system: object,
) -> None:
    definition = {
        "platform_system": platform_system,
        "marker_environment": {
            "platform_system": "Windows",
            "platform_codename": "Windows",
        },
    }

    with pytest.raises(
        ValueError,
        match=re.escape(
            "invalid: unknown marker_environment variables: ['platform_codename']"
        ),
    ):
        parse_target_marker_environment("invalid", definition)


@pytest.mark.parametrize(
    "target_markers",
    [
        {"platform_system": "Darwin", "sys_platform": "win32"},
        {
            "implementation_name": "cpython",
            "platform_python_implementation": "PyPy",
        },
    ],
    ids=("platform", "interpreter"),
)
def test_unknown_marker_variables_precede_supported_target_validation(
    target_markers: dict[str, str],
) -> None:
    definition = {
        "marker_environment": {
            "platform_codename": "stable",
            **target_markers,
        }
    }

    with pytest.raises(
        ValueError,
        match=re.escape(
            "invalid: unknown marker_environment variables: ['platform_codename']"
        ),
    ):
        parse_target_marker_environment("invalid", definition)


def test_target_marker_declarations_accept_every_pep508_variable() -> None:
    # Nonalphabetical order makes an accidental sort visible.
    declared = {
        "platform_system": "Linux",
        "python_version": "3.12.5",
        "implementation_name": "cpython",
        "sys_platform": "linux",
        "platform_release": "test-release",
        "os_name": "posix",
        "python_full_version": "3.12.5",
        "platform_machine": "x86_64",
        "implementation_version": "3.12.5",
        "platform_version": "test-version",
        "platform_python_implementation": "CPython",
    }

    parsed = parse_target_marker_environment(
        "valid",
        {"marker_environment": declared},
    )

    assert parsed == declared
    assert list(parsed) == list(declared)


def test_foreign_platform_uses_its_own_os_markers() -> None:
    markers = parse_target_marker_environment("windows", {"platform_system": "Windows"})
    requirements = parse_requirements(
        ['windows-only; sys_platform == "win32"', 'posix-only; os_name == "posix"'],
        marker_environment=markers,
    )

    assert set(requirements) == {"windows-only"}
    assert "platform_machine" not in markers


def test_interpreter_name_sets_its_display_marker() -> None:
    markers = parse_target_marker_environment(
        "pypy", {"marker_environment": {"implementation_name": "pypy"}}
    )

    assert markers["platform_python_implementation"] == "PyPy"


def test_target_marker_declarations_accept_partial_known_overlays() -> None:
    declared = {"platform_release": "test-release"}

    assert (
        parse_target_marker_environment(
            "valid",
            {"marker_environment": declared},
        )
        == declared
    )


@pytest.mark.parametrize(
    ("definition", "expected"),
    [
        ({}, False),
        ({"platform_system": "Linux"}, False),
        ({"marker_environment": {"platform_system": "Linux"}}, False),
        (
            {
                "marker_environment": {"platform_system": "Linux"},
                "requires_matching_host": True,
            },
            True,
        ),
        (
            {
                "marker_environment": {"platform_system": "Linux"},
                "requires_matching_host": False,
            },
            False,
        ),
        (
            {
                "platform_system": "Linux",
                "requires_matching_host": False,
            },
            False,
        ),
    ],
)
def test_matching_host_requirement_is_explicit(
    definition: dict[str, object],
    expected: bool,
) -> None:
    markers = parse_target_marker_environment("example", definition)

    assert (
        scenarios.parse_requires_matching_host("example", definition, markers)
        is expected
    )


@pytest.mark.parametrize("value", [1, "true", [], {}])
def test_matching_host_requirement_must_be_boolean(value: object) -> None:
    definition = {
        "marker_environment": {"platform_system": "Linux"},
        "requires_matching_host": value,
    }
    markers = parse_target_marker_environment("invalid", definition)

    with pytest.raises(TypeError, match="requires_matching_host must be a boolean"):
        scenarios.parse_requires_matching_host("invalid", definition, markers)


def test_matching_host_requirement_needs_target_identity() -> None:
    definition = {"requires_matching_host": True}

    with pytest.raises(ValueError, match="needs a platform or interpreter marker"):
        scenarios.parse_requires_matching_host("invalid", definition, {})


def test_standard_plan_reuses_one_admitted_target_across_strategies() -> None:
    row = scenarios.StandardScenario(
        "test",
        "neutral",
        {"python_version": "3.11", "requirements": []},
    )
    plan = scenarios.standard_run_plan(
        [row],
        scenarios.STANDARD_STRATEGIES,
        BenchmarkHost.current(120),
    )

    assert len(plan.targets_by_logical_key) == 1
    target = plan.targets_by_logical_key[row.logical_key]
    assert all(
        plan.targets_by_logical_key[execution.scenario.logical_key] is target
        for execution in plan.executions
    )


def test_host_identity_distinguishes_wheel_tag_sets() -> None:
    environment = {
        "implementation_name": "cpython",
        "implementation_version": "3.12.0",
        "os_name": "posix",
        "platform_machine": "x86_64",
        "platform_python_implementation": "CPython",
        "platform_release": "test-release",
        "platform_system": "Linux",
        "platform_version": "test-version",
        "python_full_version": "3.12.0",
        "python_version": "3.12",
        "sys_platform": "linux",
    }
    tags = (
        Tag("cp312", "cp312", "manylinux_2_28_x86_64"),
        Tag("cp312", "abi3", "manylinux_2_17_x86_64"),
    )

    def identity_for(ordered_tags: tuple[Tag, ...]) -> dict[str, object]:
        target = ResolveTarget.for_host(
            env_source=lambda: environment,
            tags_source=lambda: iter(ordered_tags),
        )
        return BenchmarkHost(target, "test-runtime", 120).identity()

    identity = identity_for(tags)
    reversed_identity = identity_for(tuple(reversed(tags)))
    wheel_tags_hash = identity["wheel_tags_hash"]

    assert identity == {
        "python": "test-runtime",
        "marker_environment": dict(sorted(environment.items())),
        "wheel_tags_count": 2,
        "wheel_tags_hash": wheel_tags_hash,
    }
    assert isinstance(wheel_tags_hash, str)
    assert len(wheel_tags_hash) == 64
    assert wheel_tags_hash != reversed_identity["wheel_tags_hash"]


def test_process_scenario_uses_the_planned_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = _linux_host()
    row = scenarios.StandardScenario(
        "quick",
        "markers",
        {
            "python_version": "3.11",
            "requirements": [
                "selected; platform_machine == 'x86_64'",
                "excluded; platform_machine == 'arm64'",
            ],
        },
    )
    plan = scenarios.standard_run_plan(
        [row],
        (scenarios.ResolutionStrategy.HIGHEST,),
        host,
    )
    execution = plan.executions[0]
    target = plan.targets_by_logical_key[row.logical_key]
    settings = scenarios.standard_benchmark_settings(host)
    prepared = scenarios.prepare_standard_execution(
        execution,
        target,
        commit="run",
        source=_CLEAN_SOURCE.copy(),
        corpus_hash="f" * 64,
        settings_digest=json_sha256(settings),
    )
    calls: list[PreparedRun] = []

    def resolve(**inputs: Unpack[PreparedRun]) -> StandardRun:
        calls.append(inputs)
        stats: dict[str, int | float] = dict.fromkeys(_expected_distinct_stats(0), 0)
        stats["packages_resolved"] = 1
        stats["wall_time_seconds"] = 0.01
        return {
            "result": {"success": True, "error": None, "pins": {"selected": "1.0"}},
            "stats": stats,
        }

    monkeypatch.setattr(scenarios, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(scenarios, "resolve_scenario", resolve)
    scenarios.process_scenario(
        execution,
        "run",
        force=False,
        prepared=prepared,
        host=host,
    )

    (seen,) = calls
    assert set(seen["requirements"]) == {"selected"}
    assert seen["target"] is target
    assert seen["host"] is host

    payload = json.loads((tmp_path / "run" / "quick" / "markers.json").read_text())
    assert payload["result"]["pins"] == {"selected": "1.0"}

    # A valid result is reusable before the resolver needs parsed declarations.
    prepare = Mock(wraps=scenarios.prepare_run)
    monkeypatch.setattr(scenarios, "prepare_run", prepare)
    scenarios.process_scenario(
        execution, "run", force=False, prepared=prepared, host=host
    )

    prepare.assert_not_called()


def test_benchmark_config_combines_routing_and_build_policy() -> None:
    indexes = [
        IndexConfig("pypi", "https://pypi.org/simple/"),
        IndexConfig("private", "https://example.test/simple"),
    ]
    cutoff = parse_datetime("2025-01-02 03:04:05")
    vcs = VcsConfig(
        policy=scenarios.VcsPolicy.ALLOW,
        allowed_schemes=frozenset({"git+https"}),
        allowed_repos=("https://example.test/project",),
        require_pin=False,
    )

    config = build_benchmark_config(
        uploaded_prior_to=cutoff,
        indexes=indexes,
        index_routes={"Demo_Pkg": "private"},
        build_policy_overrides={
            "demo-pkg": scenarios.BuildPolicy.BUILD_REMOTE,
            "build-only": scenarios.BuildPolicy.BUILD_REMOTE,
        },
        resolution=scenarios.ResolutionStrategy.LOWEST_DIRECT,
        trust_unverified_sdist_deps=True,
        vcs=vcs,
    )

    assert config.constraints == ()
    assert config.uploaded_prior_to is cutoff
    assert config.dist_policy is scenarios.DistPolicy.WHEEL_OR_SDIST
    assert config.build_policy is scenarios.BuildPolicy.NEVER
    assert config.trust_unverified_sdist_deps is True
    assert config.indexes == tuple(indexes)
    assert config.vcs is vcs
    assert config.resolution is scenarios.ResolutionStrategy.LOWEST_DIRECT

    overrides = {override.name: override for override in config.package_overrides}
    assert set(overrides) == {"build-only", "demo-pkg"}
    assert overrides["demo-pkg"].index == "private"
    assert overrides["demo-pkg"].build_policy is scenarios.BuildPolicy.BUILD_REMOTE
    assert overrides["build-only"].index is None
    assert overrides["build-only"].build_policy is scenarios.BuildPolicy.BUILD_REMOTE
    assert index_routes(config) == {"demo-pkg": "private"}


def test_benchmark_config_requires_an_explicit_sdist_trust_policy() -> None:
    with pytest.raises(TypeError, match="trust_unverified_sdist_deps"):
        signature(build_benchmark_config).bind(indexes=config.DEFAULT_INDEXES)


def test_scenario_sdist_trust_default_matches_the_product_default() -> None:
    assert (
        config.DEFAULT_SCENARIO_TRUST_UNVERIFIED_SDIST_DEPS
        is config.ResolveInputs().trust_unverified_sdist_deps
    )


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ({}, False),
        ({"trust_unverified_sdist_deps": True}, True),
        ({"trust_unverified_sdist_deps": False}, False),
    ],
    ids=("implicit", "trusted", "strict"),
)
def test_parse_trust_unverified_sdist_deps_accepts_exact_booleans(
    scenario: dict[str, object],
    expected: bool,
) -> None:
    original = dict(scenario)

    assert config.parse_trust_unverified_sdist_deps("example", scenario) is expected
    assert scenario == original


@pytest.mark.parametrize(
    ("invalid", "type_name"),
    [
        (0, "int"),
        (1, "int"),
        (0.0, "float"),
        ("false", "str"),
        ([False], "list"),
        ({"value": False}, "dict"),
        (None, "NoneType"),
    ],
    ids=("zero", "one", "float", "string", "list", "table", "none"),
)
def test_parse_trust_unverified_sdist_deps_rejects_other_types(
    invalid: object,
    type_name: str,
) -> None:
    message = f"example: trust_unverified_sdist_deps must be a boolean, got {type_name}"

    with pytest.raises(TypeError, match=message):
        config.parse_trust_unverified_sdist_deps(
            "example",
            {"trust_unverified_sdist_deps": invalid},
        )


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ({}, True),
        ({"vcs_require_pin": True}, True),
        ({"vcs_require_pin": False}, False),
    ],
    ids=("implicit", "required", "optional"),
)
def test_parse_vcs_require_pin_accepts_exact_booleans(
    scenario: dict[str, object],
    expected: bool,
) -> None:
    original = dict(scenario)

    assert config.parse_vcs_require_pin("example", scenario) is expected
    assert scenario == original


@pytest.mark.parametrize(
    ("invalid", "type_name"),
    [
        (0, "int"),
        (1, "int"),
        (0.0, "float"),
        ("false", "str"),
        ([False], "list"),
        ({"value": False}, "dict"),
        (None, "NoneType"),
    ],
    ids=("zero", "one", "float", "string", "list", "table", "none"),
)
def test_parse_vcs_require_pin_rejects_other_types(
    invalid: object,
    type_name: str,
) -> None:
    message = f"example: vcs_require_pin must be a boolean, got {type_name}"

    with pytest.raises(TypeError, match=message):
        config.parse_vcs_require_pin(
            "example",
            {"vcs_require_pin": invalid},
        )


def test_parse_vcs_policy_normalizes_type_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Enum implementations differ in how they recover from a failed comparison.
    problem = TypeError("policy values cannot be compared")
    monkeypatch.setattr(VcsPolicy, "_missing_", Mock(side_effect=problem))
    message = (
        "example: vcs_policy must be one of"
        " ['allow', 'block', 'declared'], got 'invalid'"
    )

    with pytest.raises(ValueError, match=re.escape(message)) as exc_info:
        config.parse_vcs_policy("example", {"vcs_policy": "invalid"})

    assert exc_info.value.__cause__ is problem


@pytest.mark.parametrize(
    ("scenario", "expected_schemes", "expected_repos"),
    [
        ({}, frozenset(), ()),
        (
            {"vcs_allowed_schemes": [], "vcs_allowed_repos": []},
            frozenset(),
            (),
        ),
        (
            {
                "vcs_allowed_schemes": [
                    "git+https",
                    "git+https",
                    " git+ssh ",
                    "",
                ],
                "vcs_allowed_repos": [
                    "not a URL",
                    "not a URL",
                    " https://example.test/repo ",
                    "",
                ],
            },
            frozenset({"git+https", " git+ssh ", ""}),
            (
                "not a URL",
                "not a URL",
                " https://example.test/repo ",
                "",
            ),
        ),
    ],
    ids=("missing", "empty", "declared"),
)
def test_parse_vcs_allowlists_preserves_declared_values(
    scenario: dict[str, object],
    expected_schemes: frozenset[str],
    expected_repos: tuple[str, ...],
) -> None:
    original = deepcopy(scenario)

    schemes = config.parse_vcs_allowed_schemes("example", scenario)
    repos = config.parse_vcs_allowed_repos("example", scenario)

    assert schemes == expected_schemes
    assert repos == expected_repos
    assert scenario == original


@pytest.mark.parametrize(
    ("parser_name", "field", "invalid", "message"),
    [
        (
            "parse_vcs_allowed_schemes",
            "vcs_allowed_schemes",
            {"git+https": False},
            "example: vcs_allowed_schemes must be a list, got dict",
        ),
        (
            "parse_vcs_allowed_repos",
            "vcs_allowed_repos",
            {"https://example.test/repo": False},
            "example: vcs_allowed_repos must be a list, got dict",
        ),
        (
            "parse_vcs_allowed_schemes",
            "vcs_allowed_schemes",
            ("git+https",),
            "example: vcs_allowed_schemes must be a list, got tuple",
        ),
        (
            "parse_vcs_allowed_repos",
            "vcs_allowed_repos",
            ("https://example.test/repo",),
            "example: vcs_allowed_repos must be a list, got tuple",
        ),
        (
            "parse_vcs_allowed_schemes",
            "vcs_allowed_schemes",
            ["git+https", False],
            "example: vcs_allowed_schemes[1] must be a string, got bool",
        ),
        (
            "parse_vcs_allowed_repos",
            "vcs_allowed_repos",
            ["https://example.test/repo", 1],
            "example: vcs_allowed_repos[1] must be a string, got int",
        ),
    ],
    ids=(
        "scheme-table",
        "repo-table",
        "scheme-tuple",
        "repo-tuple",
        "scheme-member",
        "repo-member",
    ),
)
def test_parse_vcs_allowlists_rejects_non_lists_and_non_strings(
    parser_name: str,
    field: str,
    invalid: object,
    message: str,
) -> None:
    parser = getattr(config, parser_name)

    with pytest.raises(TypeError, match=re.escape(message)):
        parser("example", {field: invalid})


def test_parse_scenario_requirement_strings_returns_fresh_unchanged_lists() -> None:
    requirements = ["Z_pkg", " demo >= 1 "]
    constraints = ["demo!=2", "Other===local"]
    scenario: dict[str, object] = {
        "requirements": requirements,
        "constraints": constraints,
    }

    parsed = config.parse_scenario_requirement_strings("quick:example", scenario)

    assert parsed.requirements == requirements
    assert parsed.constraints == constraints
    assert parsed.requirements is not requirements
    assert parsed.constraints is not constraints

    parsed.requirements.append("new-root")
    parsed.constraints.clear()
    assert scenario == {
        "requirements": ["Z_pkg", " demo >= 1 "],
        "constraints": ["demo!=2", "Other===local"],
    }


def test_parse_scenario_requirement_strings_accepts_empty_lists() -> None:
    scenario: dict[str, object] = {"requirements": [], "constraints": []}

    parsed = config.parse_scenario_requirement_strings("quick:empty", scenario)

    assert parsed.requirements == []
    assert parsed.constraints == []
    assert parsed.requirements is not scenario["requirements"]
    assert parsed.constraints is not scenario["constraints"]


def test_parse_scenario_requirement_strings_requires_requirements() -> None:
    with pytest.raises(
        ValueError,
        match="quick:missing: missing required field 'requirements'",
    ):
        config.parse_scenario_requirement_strings("quick:missing", {})


@pytest.mark.parametrize("field", ["requirements", "constraints"])
def test_parse_scenario_requirement_strings_rejects_scalar_fields(field: str) -> None:
    scenario: dict[str, object] = {"requirements": []}
    scenario[field] = "demo"

    with pytest.raises(
        TypeError,
        match=rf"quick:scalar: {field} must be a list, got str",
    ):
        config.parse_scenario_requirement_strings("quick:scalar", scenario)


@pytest.mark.parametrize("field", ["requirements", "constraints"])
def test_parse_scenario_requirement_strings_rejects_mixed_fields(field: str) -> None:
    scenario: dict[str, object] = {"requirements": []}
    scenario[field] = ["demo", 1]

    with pytest.raises(
        TypeError,
        match=rf"quick:mixed: {field}\[1\] must be a non-empty string, got int",
    ):
        config.parse_scenario_requirement_strings("quick:mixed", scenario)


@pytest.mark.parametrize("field", ["requirements", "constraints"])
def test_parse_scenario_requirement_strings_rejects_empty_items(field: str) -> None:
    scenario: dict[str, object] = {"requirements": []}
    scenario[field] = ["demo", ""]

    with pytest.raises(
        ValueError,
        match=rf"quick:empty-item: {field}\[1\] must be a non-empty string$",
    ):
        config.parse_scenario_requirement_strings("quick:empty-item", scenario)


def test_parse_scenario_project_metadata_returns_fresh_nested_values() -> None:
    project_extras = ["All_Features", "OpenAI"]
    optional_dependencies = {
        "all.features": ["Eval_Framework[OpenAI]"],
        "open_ai": ["OpenAI_Client>=1.62,<2"],
    }
    scenario: dict[str, object] = {
        "project_name": "Eval_Framework",
        "project_extras": project_extras,
        "optional_dependencies": optional_dependencies,
    }
    original = deepcopy(scenario)

    parsed = config.parse_scenario_project_metadata(
        "ecosystem:eval-framework", scenario
    )

    assert parsed.project_name == "Eval_Framework"
    assert parsed.project_extras == ["All_Features", "OpenAI"]
    assert list(parsed.optional_dependencies) == ["all.features", "open_ai"]
    assert parsed.optional_dependencies == optional_dependencies

    assert parsed.project_extras is not project_extras
    assert parsed.optional_dependencies is not optional_dependencies
    for extra, dependencies in optional_dependencies.items():
        assert parsed.optional_dependencies[extra] is not dependencies

    parsed.project_extras.reverse()
    parsed.optional_dependencies["all.features"].clear()
    assert scenario == original


@pytest.mark.parametrize(
    "scenario",
    [
        {"project_name": "Eval_Framework"},
        {"project_extras": ["All_Features", "OpenAI"]},
        {
            "optional_dependencies": {
                "all.features": ["Eval_Framework[OpenAI]"],
                "open_ai": ["OpenAI_Client>=1.62,<2"],
            }
        },
        {
            "project_extras": ["OpenAI", "All_Features"],
            "optional_dependencies": {
                "open_ai": ["OpenAI_Client>=1.62,<2"],
                "all.features": ["Eval_Framework[OpenAI]"],
            },
        },
    ],
    ids=("name", "extras", "optional-dependencies", "extras-and-optional"),
)
def test_parse_scenario_project_metadata_accepts_partial_forms(
    scenario: dict[str, object],
) -> None:
    parsed = config.parse_scenario_project_metadata(
        "ecosystem:eval-framework", scenario
    )

    assert parsed.project_name == scenario.get("project_name")
    assert parsed.project_extras == scenario.get("project_extras", [])
    expected = scenario.get("optional_dependencies", {})
    assert isinstance(expected, dict)
    assert list(parsed.optional_dependencies.items()) == list(expected.items())


@pytest.mark.parametrize(
    ("scenario", "error", "message"),
    [
        (
            {"project_name": False},
            TypeError,
            "quick:project: project_name must be a non-empty string, got bool",
        ),
        (
            {"project_name": ""},
            ValueError,
            "quick:project: project_name must be a non-empty string",
        ),
        (
            {"project_extras": "all"},
            TypeError,
            "quick:project: project_extras must be a list, got str",
        ),
        (
            {"project_extras": ["all", 1]},
            TypeError,
            "quick:project: project_extras[1] must be a non-empty string, got int",
        ),
        (
            {"project_extras": ["all", ""]},
            ValueError,
            "quick:project: project_extras[1] must be a non-empty string",
        ),
        (
            {"optional_dependencies": ["demo"]},
            TypeError,
            "quick:project: optional_dependencies must be a table, got list",
        ),
        (
            {"optional_dependencies": {"all": "demo"}},
            TypeError,
            "quick:project: optional_dependencies['all'] must be a list, got str",
        ),
        (
            {"optional_dependencies": {"all": ["demo", 1]}},
            TypeError,
            (
                "quick:project: optional_dependencies['all'][1] must be a "
                "non-empty string, got int"
            ),
        ),
        (
            {"optional_dependencies": {"all": ["demo", ""]}},
            ValueError,
            (
                "quick:project: optional_dependencies['all'][1] must be a "
                "non-empty string"
            ),
        ),
        (
            {"optional_dependencies": {"": ["demo"]}},
            ValueError,
            "quick:project: optional_dependencies keys must be non-empty strings",
        ),
    ],
    ids=(
        "project-name-type",
        "project-name-empty",
        "project-extras-scalar",
        "project-extras-member",
        "project-extras-empty",
        "optional-dependencies-array",
        "optional-dependency-scalar",
        "optional-dependency-member",
        "optional-dependency-empty",
        "optional-dependency-empty-key",
    ),
)
def test_parse_scenario_project_metadata_rejects_malformed_values(
    scenario: dict[str, object],
    error: type[Exception],
    message: str,
) -> None:
    with pytest.raises(error, match=re.escape(message)):
        config.parse_scenario_project_metadata("quick:project", scenario)


def test_parse_scenario_indexes_defaults_to_pypi() -> None:
    assert config.parse_scenario_indexes("quick:indexes", {}) == list(
        config.DEFAULT_INDEXES
    )


def test_parse_scenario_indexes_preserves_declaration_details() -> None:
    scenario: dict[str, object] = {
        "indexes": [
            {
                "name": "Private_Index",
                "url": "not a URL",
                "serialization": "json",
            },
            {
                "name": "",
                "url": "",
                "serialization": "html",
            },
            {
                "name": "third",
                "url": "https://example.test/simple",
                "serialization": "negotiate",
            },
        ]
    }
    original = deepcopy(scenario)

    indexes = config.parse_scenario_indexes("quick:indexes", scenario)

    assert indexes == [
        config.IndexConfig(
            "Private_Index",
            "not a URL",
            SimpleSerialization.JSON,
        ),
        config.IndexConfig("", "", SimpleSerialization.HTML),
        config.IndexConfig(
            "third",
            "https://example.test/simple",
            SimpleSerialization.NEGOTIATE,
        ),
    ]
    assert scenario == original


def test_benchmark_index_settings_omits_only_default_serialization() -> None:
    settings = config.benchmark_index_settings(
        [
            config.IndexConfig("default", "https://one.example/simple"),
            config.IndexConfig(
                "pinned",
                "https://two.example/simple",
                SimpleSerialization.HTML,
            ),
            config.IndexConfig(
                "json",
                "https://three.example/simple",
                SimpleSerialization.JSON,
            ),
        ]
    )

    assert settings == [
        {"name": "default", "url": "https://one.example/simple"},
        {
            "name": "pinned",
            "url": "https://two.example/simple",
            "serialization": "html",
        },
        {
            "name": "json",
            "url": "https://three.example/simple",
            "serialization": "json",
        },
    ]


@pytest.mark.parametrize("url", ["https://example.test/simple", "file:///index"])
def test_parse_scenario_indexes_defaults_to_negotiated_serialization(
    url: str,
) -> None:
    indexes = config.parse_scenario_indexes(
        "quick:indexes",
        {"indexes": [{"name": "default", "url": url}]},
    )

    assert indexes == [
        config.IndexConfig(
            "default",
            url,
            SimpleSerialization.NEGOTIATE,
        )
    ]


@pytest.mark.parametrize(
    "url", ["file:/index", "file://localhost/index", "file:///index"]
)
@pytest.mark.parametrize("serialization", ["negotiate", "json", "html", 1, "xml"])
def test_parse_scenario_indexes_rejects_serialization_for_file_urls(
    url: str,
    serialization: object,
) -> None:
    message = (
        "quick:indexes: indexes[0].serialization must be omitted "
        "for file:// index 'local'"
    )
    scenario: dict[str, object] = {
        "indexes": [
            {
                "name": "local",
                "url": url,
                "serialization": serialization,
            }
        ]
    }

    with pytest.raises(ValueError, match=re.escape(message)):
        config.parse_scenario_indexes("quick:indexes", scenario)


@pytest.mark.parametrize(
    ("indexes", "error", "message"),
    [
        (
            "private",
            TypeError,
            "quick:indexes: indexes must be an array of tables, got str",
        ),
        (
            None,
            TypeError,
            "quick:indexes: indexes must be an array of tables, got NoneType",
        ),
        (
            [],
            ValueError,
            "quick:indexes: indexes must contain at least one entry when present",
        ),
        (
            ["private"],
            TypeError,
            "quick:indexes: indexes[0] must be a table, got str",
        ),
        (
            [{"name": "private"}],
            ValueError,
            "quick:indexes: indexes[0] missing required key 'url'",
        ),
        (
            [{"url": "https://example.test/simple"}],
            ValueError,
            "quick:indexes: indexes[0] missing required key 'name'",
        ),
        (
            [{"name": False, "url": "https://example.test/simple"}],
            TypeError,
            "quick:indexes: indexes[0] name and url must be strings",
        ),
        (
            [{"name": "private", "url": 123}],
            TypeError,
            "quick:indexes: indexes[0] name and url must be strings",
        ),
        (
            [{"typo": True}],
            ValueError,
            (
                "quick:indexes: unknown indexes[0] keys: ['typo']; "
                "expected ['name', 'serialization', 'url']"
            ),
        ),
        (
            [
                {
                    "name": "private",
                    "url": "https://example.test/simple",
                    "serialization": 1,
                }
            ],
            TypeError,
            "quick:indexes: indexes[0].serialization must be a string, got int",
        ),
        (
            [
                {
                    "name": "private",
                    "url": "https://example.test/simple",
                    "serialization": "xml",
                }
            ],
            ValueError,
            (
                "quick:indexes: indexes[0].serialization must be one of "
                "['html', 'json', 'negotiate'], got 'xml'"
            ),
        ),
        (
            [
                {"name": "private", "url": "https://one.example/simple"},
                {"name": "private", "url": "https://two.example/simple"},
                {
                    "name": "later",
                    "url": "https://three.example/simple",
                    "serialization": "xml",
                },
            ],
            ValueError,
            (
                "quick:indexes: indexes[2].serialization must be one of "
                "['html', 'json', 'negotiate'], got 'xml'"
            ),
        ),
        (
            [
                {"name": "private", "url": "https://one.example/simple"},
                {"name": "private", "url": "https://two.example/simple"},
            ],
            ValueError,
            "quick:indexes: duplicate index name: 'private'",
        ),
    ],
    ids=(
        "array",
        "null",
        "empty",
        "entry",
        "missing-url",
        "missing-name",
        "name-type",
        "url-type",
        "unknown-key",
        "serialization-type",
        "serialization-value",
        "parse-before-duplicates",
        "duplicate",
    ),
)
def test_parse_scenario_indexes_rejects_malformed_values(
    indexes: object,
    error: type[Exception],
    message: str,
) -> None:
    with pytest.raises(error, match=re.escape(message)):
        config.parse_scenario_indexes("quick:indexes", {"indexes": indexes})


@pytest.mark.parametrize(
    "scenario", [{}, {"index_routes": []}], ids=("missing", "empty")
)
def test_parse_scenario_index_routes_returns_a_fresh_empty_mapping(
    scenario: dict[str, object],
) -> None:
    first = config.parse_scenario_index_routes(
        "quick:routes",
        scenario,
        list(config.DEFAULT_INDEXES),
    )
    second = config.parse_scenario_index_routes(
        "quick:routes",
        scenario,
        list(config.DEFAULT_INDEXES),
    )

    assert first == second == {}
    assert first is not second


def test_parse_scenario_index_routes_preserves_raw_names_and_order() -> None:
    indexes = [
        IndexConfig("private", "https://one.example/simple"),
        IndexConfig("Private", "https://two.example/simple"),
    ]
    scenario: dict[str, object] = {
        "index_routes": [
            {"name": "Demo_Pkg", "index": "Private"},
            {"name": "Second.Package", "index": "private"},
        ]
    }
    original = deepcopy(scenario)

    routes = config.parse_scenario_index_routes("quick:routes", scenario, indexes)

    assert list(routes.items()) == [
        ("Demo_Pkg", "Private"),
        ("Second.Package", "private"),
    ]
    assert scenario == original


@pytest.mark.parametrize(
    ("routes", "error", "message"),
    [
        (
            "private",
            TypeError,
            "quick:routes: index_routes must be an array of tables, got str",
        ),
        (
            None,
            TypeError,
            "quick:routes: index_routes must be an array of tables, got NoneType",
        ),
        (
            ["private"],
            TypeError,
            "quick:routes: index_routes[0] must be a table, got str",
        ),
        (
            [{}],
            ValueError,
            "quick:routes: index_routes[0] missing required key 'name'",
        ),
        (
            [{"zulu": True, "alpha": False}],
            ValueError,
            (
                "quick:routes: unknown index_routes[0] keys: ['alpha', 'zulu']; "
                "expected ['index', 'name']"
            ),
        ),
        (
            [{"name": "demo", "extra": True}],
            ValueError,
            (
                "quick:routes: unknown index_routes[0] keys: ['extra']; "
                "expected ['index', 'name']"
            ),
        ),
        (
            [{"name": "demo", "index": "pypi", "extra": True}],
            ValueError,
            (
                "quick:routes: unknown index_routes[0] keys: ['extra']; "
                "expected ['index', 'name']"
            ),
        ),
        (
            [{"index": "private"}],
            ValueError,
            "quick:routes: index_routes[0] missing required key 'name'",
        ),
        (
            [{"name": "demo"}],
            ValueError,
            "quick:routes: index_routes[0] missing required key 'index'",
        ),
        (
            [{"name": False, "index": "pypi"}],
            TypeError,
            "quick:routes: index_routes[0].name must be a string, got bool",
        ),
        (
            [{"name": "demo", "index": 123}],
            TypeError,
            "quick:routes: index_routes[0].index must be a string, got int",
        ),
    ],
    ids=(
        "array",
        "null",
        "entry",
        "missing-name-and-index",
        "unknown-before-missing",
        "unknown-before-missing-index",
        "unknown-with-required-keys",
        "missing-name",
        "missing-index",
        "name-type",
        "index-type",
    ),
)
def test_parse_scenario_index_routes_rejects_malformed_values(
    routes: object,
    error: type[Exception],
    message: str,
) -> None:
    with pytest.raises(error, match=re.escape(message)):
        config.parse_scenario_index_routes(
            "quick:routes",
            {"index_routes": routes},
            list(config.DEFAULT_INDEXES),
        )


def test_parse_scenario_index_routes_does_not_coerce_index_references() -> None:
    scenario: dict[str, object] = {"index_routes": [{"name": "demo", "index": 123}]}
    indexes = [IndexConfig("123", "https://example.test/simple")]
    message = "quick:routes: index_routes[0].index must be a string, got int"

    with pytest.raises(TypeError, match=re.escape(message)):
        config.parse_scenario_index_routes("quick:routes", scenario, indexes)


@pytest.mark.parametrize(
    "name",
    [
        "",
        " ",
        "demo>=1",
        "demo[extra]",
        "demo; python_version < '3.12'",
        "demo @ https://example.test/demo.whl",
    ],
    ids=("empty", "whitespace", "specifier", "extra", "marker", "url"),
)
def test_parse_scenario_index_routes_rejects_non_package_names(name: str) -> None:
    message = (
        "quick:routes: index_routes[0].name must be a valid distribution name, "
        f"got {name!r}"
    )

    with pytest.raises(ValueError, match=re.escape(message)):
        config.parse_scenario_index_routes(
            "quick:routes",
            {"index_routes": [{"name": name, "index": "pypi"}]},
            list(config.DEFAULT_INDEXES),
        )


@pytest.mark.parametrize(
    ("routes", "message"),
    [
        (
            [
                {"name": "demo", "index": "pypi"},
                {"name": "demo", "index": "pypi"},
            ],
            "quick:routes: duplicate index route for 'demo'",
        ),
        (
            [
                {"name": "Demo_Pkg", "index": "pypi"},
                {"name": "demo-pkg", "index": "pypi"},
            ],
            "quick:routes: duplicate index route for 'demo-pkg'",
        ),
        (
            [
                {"name": "Bravo_Pkg", "index": "pypi"},
                {"name": "Alpha.Pkg", "index": "pypi"},
                {"name": "bravo-pkg", "index": "pypi"},
                {"name": "alpha-pkg", "index": "pypi"},
            ],
            "quick:routes: duplicate index route for 'bravo-pkg'",
        ),
        (
            [{"name": "demo", "index": "missing"}],
            (
                "quick:routes: index route for 'demo' names undeclared index "
                "'missing'; declared indexes are ['Private', 'pypi']"
            ),
        ),
        (
            [{"name": "demo", "index": "private"}],
            (
                "quick:routes: index route for 'demo' names undeclared index "
                "'private'; declared indexes are ['Private', 'pypi']"
            ),
        ),
        (
            [
                {"name": "demo", "index": "missing"},
                {"name": "demo", "index": "other-missing"},
            ],
            "quick:routes: duplicate index route for 'demo'",
        ),
    ],
    ids=(
        "exact-duplicate",
        "canonical-duplicate",
        "first-canonical-duplicate",
        "undeclared-index",
        "case-sensitive-index",
        "duplicate-before-index-reference",
    ),
)
def test_parse_scenario_index_routes_rejects_invalid_relationships(
    routes: list[dict[str, object]],
    message: str,
) -> None:
    indexes = [
        IndexConfig("pypi", "https://pypi.org/simple/"),
        IndexConfig("Private", "https://example.test/simple"),
    ]

    with pytest.raises(ValueError, match=re.escape(message)):
        config.parse_scenario_index_routes(
            "quick:routes",
            {"index_routes": routes},
            indexes,
        )


@pytest.mark.parametrize(
    "earlier_routes",
    [
        [
            {"name": "demo", "index": "pypi"},
            {"name": "demo", "index": "pypi"},
        ],
        [{"name": "demo", "index": "missing"}],
    ],
    ids=("duplicate", "undeclared-index"),
)
def test_parse_scenario_index_routes_parses_every_entry_before_relationships(
    earlier_routes: list[dict[str, object]],
) -> None:
    routes = [*earlier_routes, {"name": "later", "index": 123}]
    message = (
        f"quick:routes: index_routes[{len(routes) - 1}].index must be a string, got int"
    )

    with pytest.raises(TypeError, match=re.escape(message)):
        config.parse_scenario_index_routes(
            "quick:routes",
            {"index_routes": routes},
            list(config.DEFAULT_INDEXES),
        )


@pytest.mark.parametrize(
    "scenario", [{}, {"build_packages": []}], ids=("missing", "empty")
)
def test_parse_scenario_build_packages_returns_a_fresh_empty_mapping(
    scenario: dict[str, object],
) -> None:
    first = config.parse_scenario_build_packages("quick:build", scenario)
    second = config.parse_scenario_build_packages("quick:build", scenario)

    assert first == second == {}
    assert first is not second


def test_parse_scenario_build_packages_preserves_raw_names_and_order() -> None:
    scenario: dict[str, object] = {
        "build_packages": ["Zulu_Pkg", "alpha.pkg", "Demo-Pkg"]
    }
    original = deepcopy(scenario)

    overrides = config.parse_scenario_build_packages("quick:build", scenario)

    assert list(overrides) == ["Zulu_Pkg", "alpha.pkg", "Demo-Pkg"]
    assert set(overrides.values()) == {config.BuildPolicy.BUILD_REMOTE}
    assert scenario == original


@pytest.mark.parametrize(
    ("build_packages", "error", "message"),
    [
        (
            "demo",
            TypeError,
            "quick:build: build_packages must be a list of package names, got str",
        ),
        (
            None,
            TypeError,
            "quick:build: build_packages must be a list of package names, got NoneType",
        ),
        (
            [123],
            TypeError,
            "quick:build: build_packages[0] must be a string, got int",
        ),
    ],
    ids=("string", "null", "entry"),
)
def test_parse_scenario_build_packages_rejects_malformed_values(
    build_packages: object,
    error: type[Exception],
    message: str,
) -> None:
    with pytest.raises(error, match=re.escape(message)):
        config.parse_scenario_build_packages(
            "quick:build",
            {"build_packages": build_packages},
        )


def test_parse_scenario_build_packages_rejects_a_list_subclass() -> None:
    class PackageList(list[str]):
        pass

    with pytest.raises(
        TypeError,
        match=(
            "quick:build: build_packages must be a list of package names, "
            "got PackageList"
        ),
    ):
        config.parse_scenario_build_packages(
            "quick:build",
            {"build_packages": PackageList(["demo"])},
        )


@pytest.mark.parametrize(
    "name",
    [
        "",
        " ",
        "demo>=1",
        "demo[extra]",
        "demo; python_version < '3.12'",
        "demo @ https://example.test/demo.whl",
    ],
    ids=("empty", "whitespace", "specifier", "extra", "marker", "url"),
)
def test_parse_scenario_build_packages_rejects_non_package_names(name: str) -> None:
    message = (
        "quick:build: build_packages[0] must be a valid distribution name, "
        f"got {name!r}"
    )

    with pytest.raises(ValueError, match=re.escape(message)):
        config.parse_scenario_build_packages(
            "quick:build",
            {"build_packages": [name]},
        )


@pytest.mark.parametrize(
    ("build_packages", "message"),
    [
        (["demo", "demo"], "quick:build: duplicate build package 'demo'"),
        (
            ["Demo_Pkg", "demo-pkg"],
            "quick:build: duplicate build package 'demo-pkg'",
        ),
        (
            ["Bravo_Pkg", "Alpha.Pkg", "bravo-pkg", "alpha-pkg"],
            "quick:build: duplicate build package 'bravo-pkg'",
        ),
    ],
    ids=("exact", "canonical", "first-canonical"),
)
def test_parse_scenario_build_packages_rejects_duplicates(
    build_packages: list[str],
    message: str,
) -> None:
    with pytest.raises(ValueError, match=re.escape(message)):
        config.parse_scenario_build_packages(
            "quick:build",
            {"build_packages": build_packages},
        )


def test_parse_scenario_build_packages_validates_every_name_before_duplicates() -> None:
    scenario: dict[str, object] = {
        "build_packages": ["Demo_Pkg", "demo-pkg", "later>=1"]
    }
    message = (
        "quick:build: build_packages[2] must be a valid distribution name, "
        "got 'later>=1'"
    )

    with pytest.raises(ValueError, match=re.escape(message)):
        config.parse_scenario_build_packages("quick:build", scenario)


@pytest.mark.parametrize(
    ("routes", "message"),
    [
        (
            [
                ("Demo_Pkg", "private"),
                ("demo-pkg", "private"),
            ],
            "duplicate index route for 'demo-pkg'",
        ),
        (
            [("demo", "missing")],
            "index route for 'demo' names undeclared index 'missing'",
        ),
    ],
)
def test_benchmark_config_rejects_invalid_index_routes(
    routes: list[tuple[str, str]],
    message: str,
) -> None:
    with pytest.raises(ValueError, match=re.escape(message)):
        build_benchmark_config(
            indexes=[
                IndexConfig("pypi", "https://pypi.org/simple/"),
                IndexConfig("private", "https://example.test/simple"),
            ],
            index_routes=dict(routes),
            trust_unverified_sdist_deps=False,
        )


def test_build_benchmark_provider_forwards_project_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = _linux_host()
    admission = host.target_for("3.11", {}, requires_matching_host=False)
    assert admission.target is not None
    target = admission.target
    requirements = parse_requirements(["demo[feature]", "other"])
    constraints = parse_requirements(["demo<2"])
    inputs = build_benchmark_resolver_inputs(
        requirements,
        constraints,
    )
    settings = config.build_benchmark_config(
        uploaded_prior_to=parse_datetime("2025-01-02 03:04:05"),
        indexes=[IndexConfig("private", "https://example.test/simple")],
        index_routes={"demo": "private"},
        build_policy_overrides={"demo": scenarios.BuildPolicy.BUILD_REMOTE},
        resolution=config.ResolutionStrategy.LOWEST_DIRECT,
        trust_unverified_sdist_deps=True,
        vcs=config.VcsConfig(
            policy=scenarios.VcsPolicy.ALLOW,
            allowed_schemes=frozenset({"git+https"}),
            allowed_repos=("https://example.test/project",),
            require_pin=False,
        ),
    )
    coordinator = make_coordinator()
    construct = Mock(wraps=Provider)
    monkeypatch.setattr(config, "Provider", construct)

    provider = config.build_benchmark_provider(
        coordinator, config=settings, target=target, inputs=inputs
    )

    assert provider.coordinator is coordinator
    assert provider.target is target
    assert provider.root_requirements is requirements
    assert provider.root_extras == {("demo", "feature")}
    assert provider.constraints is inputs.constraints
    assert set(provider.constraints) == {"demo", "demo[feature]"}
    assert provider.uploaded_prior_to is settings.uploaded_prior_to
    assert provider.dist_policy is settings.dist_policy
    assert provider.build_policy is scenarios.BuildPolicy.NEVER
    assert provider.trust_unverified_sdist_deps is True
    assert provider.vcs_config is settings.vcs

    # Provider indexes the per-package rules and normalizes the source lists.
    forwarded = construct.call_args.kwargs
    assert forwarded["package_overrides"] is settings.package_overrides
    assert forwarded["index_overrides"] is settings.index_overrides
    assert forwarded["local_sources"] is None
    assert forwarded["vcs_sources"] is None
    assert forwarded["archive_sources"] is None
    assert forwarded["resolution_strategy"] is settings.resolution
    assert forwarded["direct_packages"] == frozenset({"demo", "other"})


def test_benchmark_resolver_inputs_copy_constraints_to_extra_proxies() -> None:
    requirements = parse_requirements(["demo[feature]"])
    constraints = parse_requirements(["demo<2"])

    inputs = build_benchmark_resolver_inputs(
        requirements,
        constraints,
    )

    assert inputs.requirements is requirements
    assert inputs.root_extras == {("demo", "feature")}
    assert inputs.constraints is not constraints
    assert set(constraints) == {"demo"}
    assert inputs.constraints is not None
    assert set(inputs.constraints) == {"demo", "demo[feature]"}
    assert inputs.constraints["demo[feature]"] is inputs.constraints["demo"]
    assert inputs.declarations == (
        *requirements.declarations,
        *constraints.declarations,
    )

    with pytest.raises(TypeError):
        # Exercise an actual write to the read-only view.
        inputs.constraints["demo"] = constraints["demo"]  # pyright: ignore[reportIndexIssue]


def test_resolve_scenario_coordinates_config_target_and_constraints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = _linux_host()
    admission = host.target_for("3.11", {}, requires_matching_host=False)
    assert admission.target is not None
    target = admission.target
    requirements = parse_requirements(["demo[feature]"])
    constraints = parse_requirements(["demo<2"])
    config = build_benchmark_config(
        indexes=[IndexConfig("private", "https://example.test/simple")],
        index_routes={"demo": "private"},
        trust_unverified_sdist_deps=False,
    )
    coordinator = make_coordinator()
    provider = Provider(coordinator)
    provider.stats = _distinct_provider_stats()
    transport = Mock()
    fetch = Mock(return_value=nullcontext(coordinator))
    build = Mock(return_value=provider)
    resolver = Mock(stats=_distinct_resolver_stats())
    resolver.resolve.return_value = {
        "z_pkg": Version("2.0.0"),
        "Demo_Pkg": Version("1.0.0"),
        "demo_pkg[feature]": Version("1.0.0"),
    }
    construct = Mock(return_value=resolver)
    monkeypatch.setattr(solve, "HttpxAsyncTransport", transport)
    monkeypatch.setattr(solve, "FetchCoordinator", fetch)
    monkeypatch.setattr(solve, "build_benchmark_provider", build)
    monkeypatch.setattr(solve, "Resolver", construct)

    with patch.object(BenchmarkHost, "wall_timeout", autospec=True) as timeout:
        result = scenarios.resolve_scenario(
            requirements, constraints, config=config, target=target, host=host
        )

    expected_result = {
        "success": True,
        "error": None,
        "pins": {"demo-pkg": "1.0.0", "z-pkg": "2.0.0"},
    }

    assert json.loads(json.dumps(result))["result"] == expected_result
    assert result["result"] == expected_result

    stats = dict(result["stats"])
    assert isinstance(stats.pop("wall_time_seconds"), float)
    assert stats == _expected_distinct_stats(2)

    fetch.assert_called_once_with(
        transport.return_value,
        indexes=list(config.indexes),
        cache_dir=scenarios.BENCHMARKS_DIR / "cache",
        index_routes=index_routes(config),
    )
    build.assert_called_once_with(
        coordinator,
        config=config,
        target=target,
        inputs=build_benchmark_resolver_inputs(requirements, constraints),
    )
    construct.assert_called_once_with(
        provider,
        format_range=provider.format_range,
        range_type=VersionRange,
        root_version="0",
    )
    timeout.assert_called_once_with(host)
    timeout.return_value.__enter__.assert_called_once_with()
    resolver.resolve.assert_called_once()
    assert resolver.resolve.call_args.args[0] is requirements
    shared = build.call_args.kwargs["inputs"].constraints
    assert resolver.resolve.call_args.kwargs["constraints"] is shared
    assert set(shared) == {"demo", "demo[feature]"}


def test_resolve_scenario_records_no_pins_after_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The synthetic Linux target also runs on hosts without SIGALRM.
    host = replace(_linux_host(), wall_timeout_seconds=None)
    admission = host.target_for("3.11", {}, requires_matching_host=False)
    assert admission.target is not None

    provider = Provider(make_coordinator())
    provider.stats = _distinct_provider_stats()
    resolver = Mock(stats=_distinct_resolver_stats())
    resolver.resolve.side_effect = RuntimeError("fixture failure")
    monkeypatch.setattr(
        solve, "FetchCoordinator", Mock(return_value=nullcontext(provider.coordinator))
    )
    monkeypatch.setattr(solve, "HttpxAsyncTransport", object)
    monkeypatch.setattr(solve, "build_benchmark_provider", Mock(return_value=provider))
    monkeypatch.setattr(solve, "Resolver", Mock(return_value=resolver))

    result = scenarios.resolve_scenario(
        parse_requirements(["demo"]),
        config=build_benchmark_config(
            indexes=[],
            trust_unverified_sdist_deps=False,
        ),
        target=admission.target,
        host=host,
    )

    resolver.resolve.assert_called_once()
    assert result["result"] == {
        "success": False,
        "error": "RuntimeError: fixture failure",
        "pins": {},
    }

    stats = dict(result["stats"])
    assert isinstance(stats.pop("wall_time_seconds"), float)
    assert stats == _expected_distinct_stats(0)


@pytest.mark.parametrize(
    ("constraint", "expected_pins", "error_fragments"),
    [
        pytest.param(
            "aaa==1.0", {"aaa": "1.0", "bbb": "1.0"}, (), id="older-constrained-release"
        ),
        pytest.param(
            "aaa==2.0",
            {"aaa": "2.0", "bbb": "1.0"},
            (),
            id="constrained-version-provides-extra",
        ),
        pytest.param(
            "aaa==3.0",
            {},
            ("MissingExtraError", "aaa==3.0 does not provide extra 'x'"),
            id="constrained-version-dropped-extra",
        ),
        pytest.param(
            "aaa<0.5",
            {},
            ("ResolutionError", "the user constrained aaa[x]", "0.5"),
            id="constraint-empties-extra-proxy",
        ),
    ],
)
def test_standard_runner_applies_root_extra_constraints(
    constraint: str,
    expected_pins: dict[str, str],
    error_fragments: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _resolve_dropped_extra(monkeypatch, constraint)

    outcome = result["result"]
    assert outcome["success"] is (not error_fragments)
    assert outcome["pins"] == expected_pins
    assert result["stats"]["packages_resolved"] == len(expected_pins)

    error = outcome["error"]
    if error_fragments:
        assert isinstance(error, str)
        for fragment in error_fragments:
            assert fragment in error
    else:
        assert error is None


def test_resolve_scenario_reports_the_counters_a_real_resolve_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pin the counters raised by a resolve to their call counts."""
    result = _resolve_dropped_extra(monkeypatch, "aaa==2.0")

    assert scenarios._standard_result_data_valid({**result, "input": {}}, {})

    stats = dict(result["stats"])
    assert isinstance(stats.pop("wall_time_seconds"), float)
    assert stats == {
        "yanked_proxy_rounds": 0,
        "rounds": 4,
        "decisions": 4,
        "conflicts": 0,
        "derivations": 4,
        "backjumps": 0,
        "restarts": 0,
        "incompatibilities_learned": 0,
        "listings_fetched": 2,
        "metadata_fetched": 2,
        "sdist_pkg_info_fetched": 0,
        "distributions_seen": 4,
        "wheels_seen": 4,
        "sdists_seen": 0,
        "excluded_by_python": 0,
        "excluded_by_time": 0,
        "excluded_by_dist_policy": 0,
        "excluded_by_build_policy": 0,
        "sdist_pyproject_fallbacks": 0,
        "get_dependencies_calls": 9,
        "choose_version_calls": 3,
        "prioritize_calls": 4,
        "look_ahead_rejections": 0,
        "packages_resolved": 2,
    }


def test_marker_build_scenarios_are_explicitly_unsupported() -> None:
    rows = scenarios.load_standard_corpus(scenarios.standard_scenario_files())
    marker_build_rows = {
        row.logical_key: row
        for row in rows
        if parse_target_marker_environment(row.name, row.definition)
        and config.parse_scenario_build_packages(row.name, row.definition)
    }

    assert set(marker_build_rows) == _MARKER_BUILD_SCENARIOS
    assert sum("build_packages" in row.definition for row in rows) == 7
    assert all(
        row.definition.get("unsupported_reason") for row in marker_build_rows.values()
    )


def test_unverified_sdist_metadata_scenarios_are_explicitly_unsupported() -> None:
    rows = scenarios.load_standard_corpus(scenarios.standard_scenario_files())
    definitions = {row.logical_key: row.definition for row in rows}
    affected = {
        key
        for key, definition in definitions.items()
        if definition.get("unsupported_reason") == _UNVERIFIED_SDIST_METADATA_REASON
    }

    assert affected == _UNVERIFIED_SDIST_METADATA_SCENARIOS
    assert all(
        "trust_unverified_sdist_deps" not in definitions[key] for key in affected
    )


def test_matching_host_scenario_census_has_complete_marker_environments() -> None:
    rows = _matching_host_rows()

    assert {
        key: row.definition["marker_environment"] for key, row in rows.items()
    } == _MATCHING_HOST_MARKERS


def test_matching_host_scenarios_retain_their_reviewed_inputs() -> None:
    rows = _matching_host_rows()

    tensorflow = rows["uv:uv-tensorflow-macos"].definition
    assert tensorflow["python_version"] == "3.10.17"
    assert tensorflow["datetime"] == "2025-05-21 09:12:43"
    assert tensorflow["requirements"] == ["protobuf", "retina-face"]

    pywin32 = rows["uv:pywin32-windows-amd64-real-index"].definition
    assert pywin32["requirements"] == ["pywin32; sys_platform == 'win32'"]
    assert all("unsupported_reason" not in row.definition for row in rows.values())


@pytest.mark.parametrize(
    ("logical_key", "host_kwargs"),
    [
        (
            "uv:uv-issue-18527-flashinfer-jit-cache",
            {
                "system": "Linux",
                "sys_platform": "linux",
                "machine": "x86_64",
                "os_name": "posix",
                "platform_tag": "manylinux_2_28_x86_64",
            },
        ),
        (
            "uv:uv-tensorflow-macos",
            {
                "system": "Darwin",
                "sys_platform": "darwin",
                "machine": "arm64",
                "os_name": "posix",
                "platform_tag": "macosx_14_0_arm64",
            },
        ),
        (
            "uv:pywin32-windows-amd64-real-index",
            {
                "system": "Windows",
                "sys_platform": "win32",
                "machine": "AMD64",
                "os_name": "nt",
                "platform_tag": "win_amd64",
            },
        ),
    ],
)
def test_matching_host_scenarios_run_on_matching_hosts(
    logical_key: str,
    host_kwargs: _HostPlatform,
) -> None:
    row = _matching_host_rows()[logical_key]
    host = _host(**host_kwargs)

    plan = scenarios.standard_run_plan(
        [row],
        (scenarios.ResolutionStrategy.HIGHEST,),
        host,
    )

    assert len(plan.executions) == 1
    assert plan.inapplicable_logical_keys == []
    assert plan.targets_by_logical_key[logical_key].tags_faithful


def test_standard_corpus_rejects_supported_marker_build_policy(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quick.toml"
    path.write_text(
        """
[example]
python_version = "3.11"
platform_system = "Linux"
build_packages = ["demo"]
requirements = ["demo"]
requires_matching_host = "yes"
""".lstrip(),
        encoding="utf-8",
    )

    with pytest.raises(
        ValueError,
        match=(
            "example: build_packages cannot be combined "
            "with a marker environment overlay"
        ),
    ):
        scenarios.load_standard_corpus([path])


def test_standard_corpus_validates_host_requirement_on_unsupported_rows(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quick.toml"
    path.write_text(
        """
[unsupported]
python_version = "3.11"
requirements = []
unsupported_reason = "not runnable"
requires_matching_host = "yes"
""".lstrip(),
        encoding="utf-8",
    )

    with pytest.raises(TypeError, match="requires_matching_host must be a boolean"):
        scenarios.load_standard_corpus([path])


@pytest.mark.parametrize("value", ["false", '""', '"   "'])
def test_invalid_reason_cannot_skip_a_benchmark(tmp_path: Path, value: str) -> None:
    path = tmp_path / "quick.toml"
    path.write_text(
        '[example]\npython_version = "3.12"\nrequirements = []\n'
        f"unsupported_reason = {value}\n",
        encoding="utf-8",
    )
    definition = require_table(load_path(path)["example"], "example")
    message = "quick:example: unsupported_reason must be a non-empty string"

    with pytest.raises(ValueError, match=message):
        scenarios.load_standard_corpus([path])
    with pytest.raises(ValueError, match=message):
        canary.median_run(definition, 1, scenario_name="quick:example")


@pytest.mark.parametrize(
    "unsupported_reason",
    [None, "not runnable"],
    ids=("supported", "unsupported"),
)
def test_standard_corpus_rejects_unknown_settings_before_other_fields(
    tmp_path: Path,
    unsupported_reason: str | None,
) -> None:
    path = tmp_path / "quick.toml"
    unsupported_declaration = (
        f'unsupported_reason = "{unsupported_reason}"'
        if unsupported_reason is not None
        else ""
    )
    path.write_text(
        f"""
[example]
python_version = "3.11"
requirements = []
{unsupported_declaration}
trust_unverified_sdist_deps = "false"
trust_unverified_sdist_dependencies = false
""".lstrip(),
        encoding="utf-8",
    )

    with pytest.raises(
        ValueError,
        match=re.escape(
            "quick:example: unknown scenario settings: "
            "['trust_unverified_sdist_dependencies']"
        ),
    ):
        scenarios.load_standard_corpus([path])


@pytest.mark.parametrize(
    "unsupported_reason",
    [None, "not runnable"],
    ids=("supported", "unsupported"),
)
def test_standard_corpus_rejects_unknown_marker_variables(
    tmp_path: Path,
    unsupported_reason: str | None,
) -> None:
    path = tmp_path / "quick.toml"
    unsupported_declaration = (
        f'unsupported_reason = "{unsupported_reason}"'
        if unsupported_reason is not None
        else ""
    )
    path.write_text(
        f"""
[example]
python_version = "3.11"
requirements = []
{unsupported_declaration}
marker_environment = {{ platform_codename = "Windows" }}
""".lstrip(),
        encoding="utf-8",
    )

    with pytest.raises(
        ValueError,
        match=re.escape(
            "example: unknown marker_environment variables: ['platform_codename']"
        ),
    ):
        scenarios.load_standard_corpus([path])


def test_standard_corpus_rejects_a_strategy_clone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "quick.toml").write_text("[example]\n", encoding="utf-8")
    (tmp_path / "quick-lowest.toml").write_text("[example]\n", encoding="utf-8")
    monkeypatch.setattr(scenarios, "SCENARIOS_DIR", tmp_path)

    with pytest.raises(ValueError, match="legacy strategy-clone"):
        scenarios.standard_scenario_files()


def test_standard_corpus_rejects_a_symlinked_scenario_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source.toml"
    source.write_text("[example]\n", encoding="utf-8")
    scenario_dir = tmp_path / "scenarios"
    scenario_dir.mkdir()
    (scenario_dir / "quick.toml").symlink_to(source)
    monkeypatch.setattr(scenarios, "SCENARIOS_DIR", scenario_dir)

    with pytest.raises(ValueError, match="real top-level portable paths"):
        scenarios.standard_scenario_files()


def test_standard_corpus_rejects_a_directory_named_like_a_scenario(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "ordinary.toml").mkdir()
    monkeypatch.setattr(scenarios, "SCENARIOS_DIR", tmp_path)

    with pytest.raises(ValueError, match="real top-level portable paths"):
        scenarios.standard_scenario_files()


@pytest.mark.parametrize(
    "filename",
    ["foo.json.toml", "_Provenance.json.toml", "_standard_manifest.json.toml"],
)
def test_standard_corpus_rejects_a_stem_that_cannot_store_result_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
) -> None:
    (tmp_path / filename).write_text("[example]\n", encoding="utf-8")
    monkeypatch.setattr(scenarios, "SCENARIOS_DIR", tmp_path)

    with pytest.raises(ValueError, match="real top-level portable paths"):
        scenarios.standard_scenario_files()


def test_standard_corpus_rejects_case_insensitive_path_collisions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = tuple(
        _FilesystemEntry(name, tmp_path, "file")
        for name in ("quick.toml", "Quick.toml")
    )
    monkeypatch.setattr(
        scenarios,
        "SCENARIOS_DIR",
        _ScenarioDirectoryListing(tmp_path, entries),
    )

    with pytest.raises(ValueError, match="case-insensitive filesystems"):
        scenarios.standard_scenario_files()


@pytest.mark.parametrize(
    ("toml_stem", "scenario_name"),
    [
        ("../escape", "case"),
        ("quick", "../escape"),
        ("universal", "case"),
    ],
)
def test_standard_result_path_rejects_unsafe_or_reserved_components(
    tmp_path: Path,
    toml_stem: str,
    scenario_name: str,
) -> None:
    execution = scenarios.StandardExecution(
        scenarios.StandardScenario(toml_stem, scenario_name, {}),
        scenarios.ResolutionStrategy.HIGHEST,
    )

    with pytest.raises(ValueError, match="unsafe standard result key"):
        scenarios._standard_result_path(tmp_path / "run", execution)


def test_result_paths_reject_symlinked_namespaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = tmp_path / "results"
    outside = tmp_path / "outside"
    results.mkdir()
    outside.mkdir()
    (results / "run").symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(scenarios, "RESULTS_DIR", results)

    with pytest.raises(ValueError, match="direct, real directory"):
        scenarios._result_directory("run")

    protected = outside / "saved.json"
    protected.write_text("{}")
    with pytest.raises(ValueError, match="real directory"):
        scenarios.prepare_standard_result_namespace(results / "run", {}, [], force=True)

    assert protected.read_text() == "{}"

    (results / "run").unlink()
    run = results / "run"
    run.mkdir()
    (run / "quick").symlink_to(outside, target_is_directory=True)
    execution = scenarios.StandardExecution(
        scenarios.StandardScenario("quick", "example", {}),
        scenarios.ResolutionStrategy.HIGHEST,
    )

    with pytest.raises(ValueError, match="direct, real child"):
        scenarios._standard_result_path(run, execution)


@pytest.mark.parametrize("member", ["quick/example.json", "_provenance.json"])
def test_standard_namespace_rejects_a_directory_at_a_json_path(
    tmp_path: Path,
    member: str,
) -> None:
    run = tmp_path / "run"
    (run / member).mkdir(parents=True)

    with pytest.raises(ValueError, match="JSON result path must be a regular file"):
        scenarios.prepare_standard_result_namespace(run, {}, [], force=True)


def test_standard_namespace_rejects_a_file_at_a_reserved_directory(
    tmp_path: Path,
) -> None:
    run = tmp_path / "run"
    run.mkdir()
    (run / "universal").write_text("not a directory\n", encoding="utf-8")

    with pytest.raises(ValueError, match="reserved result namespace"):
        scenarios.prepare_standard_result_namespace(run, {}, [], force=True)


@pytest.mark.parametrize(
    ("member", "directory"),
    [
        ("Universal", True),
        ("_Provenance.json", False),
        ("_Standard_Manifest.json", False),
    ],
)
def test_standard_namespace_rejects_nonportable_reserved_name_casing(
    tmp_path: Path,
    member: str,
    directory: bool,
) -> None:
    run = tmp_path / "run"
    run.mkdir()
    path = run / member
    if directory:
        path.mkdir()
    else:
        path.write_text("{}\n", encoding="utf-8")

    with pytest.raises(ValueError, match="non-portable casing"):
        scenarios.prepare_standard_result_namespace(run, {}, [], force=True)


@pytest.mark.parametrize(
    ("name", "kind", "message"),
    [
        pytest.param(
            "universal.",
            "directory",
            "non-portable casing",
            id="reserved-alias",
        ),
        pytest.param(
            "NUL",
            "file",
            "non-portable member",
            id="reserved-device",
        ),
    ],
)
@pytest.mark.parametrize("force", [False, True])
def test_standard_namespace_rejects_nonportable_members_before_deletion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    force: bool,
    name: str,
    kind: Literal["directory", "file"],
    message: str,
) -> None:
    run = tmp_path / "run"
    protected = run / "universal" / "fixture.json"
    protected.parent.mkdir(parents=True)
    protected.write_text('{"protected": true}\n', encoding="utf-8")
    standard = run / "quick" / "example.json"
    standard.parent.mkdir(parents=True)
    standard.write_text("{}\n", encoding="utf-8")
    _add_scanned_member(
        monkeypatch,
        run,
        name=name,
        kind=kind,
    )

    with pytest.raises(ValueError, match=message):
        scenarios.prepare_standard_result_namespace(run, {}, [], force=force)

    assert protected.read_text() == '{"protected": true}\n'
    assert standard.read_text() == "{}\n"


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize(
    ("blocking_name", "blocking_kind", "message"),
    [
        ("quick", "file", "parent must be a directory"),
        ("Quick", "directory", "non-portable casing"),
    ],
)
def test_expected_result_parent_preflight_preserves_existing_evidence(
    tmp_path: Path,
    force: bool,
    blocking_name: str,
    blocking_kind: str,
    message: str,
) -> None:
    run = tmp_path / "run"
    evidence = run / "other" / "kept.json"
    evidence.parent.mkdir(parents=True)
    evidence.write_text('{"kept": true}\n', encoding="utf-8")
    blocker = run / blocking_name
    if blocking_kind == "directory":
        blocker.mkdir()
    else:
        blocker.write_text("blocking file\n", encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        scenarios.prepare_standard_result_namespace(
            run,
            {},
            ["quick/example.json"],
            force=force,
        )

    assert evidence.read_text() == '{"kept": true}\n'
    if blocking_kind == "directory":
        assert blocker.is_dir()
    else:
        assert blocker.read_text() == "blocking file\n"


def test_expected_result_parents_reject_casefold_collisions_before_deletion(
    tmp_path: Path,
) -> None:
    run = tmp_path / "run"
    evidence = run / "other" / "kept.json"
    evidence.parent.mkdir(parents=True)
    evidence.write_text("{}\n", encoding="utf-8")

    with pytest.raises(ValueError, match="collide on case-insensitive filesystems"):
        scenarios.prepare_standard_result_namespace(
            run,
            {},
            ["quick/one.json", "Quick/two.json"],
            force=True,
        )

    assert evidence.read_text() == "{}\n"


@pytest.mark.parametrize(
    "result_key",
    [
        "Universal/example.json",
        "UNIVERSAL-SELECTED/example.json",
        "_provenance.json/example.json",
        "_Provenance.json/example.json",
        "_standard_manifest.json/example.json",
        "_STANDARD_MANIFEST.JSON/example.json",
        "quick/_standard_manifest.json",
        "quick/_STANDARD_MANIFEST.JSON",
        "quick/result.txt",
        "quick/result.JSON",
        "quick//result.json",
    ],
)
def test_unsafe_expected_result_keys_fail_before_force_deletes_evidence(
    tmp_path: Path,
    result_key: str,
) -> None:
    run = tmp_path / "run"
    evidence = run / "other" / "kept.json"
    evidence.parent.mkdir(parents=True)
    evidence.write_text("{}\n", encoding="utf-8")

    with pytest.raises(ValueError, match="unsafe expected standard result key"):
        scenarios.prepare_standard_result_namespace(
            run,
            {},
            [result_key],
            force=True,
        )

    assert evidence.read_text() == "{}\n"


def test_expected_result_leaf_casefold_collision_fails_before_force_deletion(
    tmp_path: Path,
) -> None:
    run = tmp_path / "run"
    evidence = run / "other" / "kept.json"
    evidence.parent.mkdir(parents=True)
    evidence.write_text("{}\n", encoding="utf-8")

    with pytest.raises(ValueError, match="result keys collide"):
        scenarios.prepare_standard_result_namespace(
            run,
            {},
            ["quick/Foo.json", "quick/foo.json"],
            force=True,
        )

    assert evidence.read_text() == "{}\n"


def test_canonical_scenario_cannot_override_execution_strategy(tmp_path: Path) -> None:
    path = tmp_path / "quick.toml"
    path.write_text('[example]\nresolution = "lowest"\n', encoding="utf-8")

    with pytest.raises(ValueError, match=r"declares resolution policy.*example"):
        scenarios.load_standard_corpus([path])


def test_canonical_scenario_name_must_be_a_portable_filename(tmp_path: Path) -> None:
    path = tmp_path / "quick.toml"
    path.write_text(
        '["../escape"]\npython_version = "3.11"\nrequirements = []\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="non-portable scenario name"):
        scenarios.load_standard_corpus([path])


@pytest.mark.parametrize("name", ["_standard_manifest", "_Provenance"])
def test_canonical_scenario_name_cannot_collide_with_result_metadata(
    tmp_path: Path,
    name: str,
) -> None:
    path = tmp_path / "quick.toml"
    path.write_text(f"[{name}]\nrequirements = []\n", encoding="utf-8")

    with pytest.raises(ValueError, match="non-portable scenario name"):
        scenarios.load_standard_corpus([path])


def test_canonical_scenario_names_cannot_collide_case_insensitively(
    tmp_path: Path,
) -> None:
    path = tmp_path / "quick.toml"
    path.write_text(
        '[Example]\npython_version = "3.11"\nrequirements = []\n'
        '[example]\npython_version = "3.11"\nrequirements = []\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="case-insensitive scenario-name"):
        scenarios.load_standard_corpus([path])


def test_matrix_uses_historical_result_paths_and_partitions_unsupported() -> None:
    supported = scenarios.StandardScenario(
        "quick", "example", {"python_version": "3.11", "requirements": []}
    )
    unsupported = scenarios.StandardScenario(
        "quick", "unsupported", {"unsupported_reason": "reviewed"}
    )

    assert [
        execution.result_key
        for execution in scenarios.standard_run_plan(
            [supported, unsupported],
            scenarios.STANDARD_STRATEGIES,
            BenchmarkHost.current(120),
        ).executions
    ] == [
        "quick/example.json",
        "quick-lowest/example.json",
        "quick-lowest-direct/example.json",
    ]
    assert scenarios.standard_execution_keys(
        [supported, unsupported], scenarios.STANDARD_STRATEGIES
    ) == [
        "quick-lowest-direct/example.json",
        "quick-lowest-direct/unsupported.json",
        "quick-lowest/example.json",
        "quick-lowest/unsupported.json",
        "quick/example.json",
        "quick/unsupported.json",
    ]


@pytest.mark.parametrize(
    ("field_path", "forged_value"),
    [
        (("benchmark_schema",), float(scenarios.STANDARD_MANIFEST_SCHEMA)),
        (("trust_unverified_sdist_deps",), 1),
        (("source", "dirty"), 0),
    ],
)
def test_result_validation_rejects_json_type_coercions(
    field_path: tuple[str, ...],
    forged_value: float,
) -> None:
    payload = _example_result()
    expected_input = deepcopy(payload["input"])
    assert scenarios._standard_result_data_valid(payload, expected_input)

    target = expected_input
    for key in field_path[:-1]:
        nested = target[key]
        assert isinstance(nested, dict)
        target = nested
    target[field_path[-1]] = forged_value

    # A plain Python dictionary comparison would accept the changed JSON types.
    assert expected_input == payload["input"]
    assert not scenarios._standard_result_data_valid(payload, expected_input)


def test_result_validation_accepts_a_failure_without_pins() -> None:
    payload = _example_result()
    expected_input = deepcopy(payload["input"])
    payload["result"] = {
        "success": False,
        "error": "ResolutionError: no solution",
        "pins": {},
    }
    payload["stats"]["packages_resolved"] = 0

    assert scenarios._standard_result_data_valid(payload, expected_input)


def test_result_cache_identity_includes_the_host_settings_hash() -> None:
    row = scenarios.StandardScenario(
        "quick",
        "example",
        {"python_version": "3.11", "requirements": ["demo"]},
    )
    host = BenchmarkHost.current(scenarios.SCENARIO_WALL_TIMEOUT_SECONDS)
    plan = scenarios.standard_run_plan(
        [row],
        (scenarios.ResolutionStrategy.HIGHEST,),
        host,
    )
    execution = plan.executions[0]
    target = plan.targets_by_logical_key[row.logical_key]
    first = scenarios.prepare_standard_execution(
        execution,
        target,
        commit="run",
        source=_CLEAN_SOURCE.copy(),
        corpus_hash="f" * 64,
        settings_digest="first-host",
    )
    second = scenarios.prepare_standard_execution(
        execution,
        target,
        commit="run",
        source=_CLEAN_SOURCE.copy(),
        corpus_hash="f" * 64,
        settings_digest="second-host",
    )
    payload = _result_payload(first.expected_input)

    assert scenarios._standard_result_data_valid(payload, first.expected_input)
    assert not scenarios._standard_result_data_valid(payload, second.expected_input)


@pytest.mark.parametrize(
    ("matrix", "expected_strategies", "expected_completed"),
    [
        (False, ["highest"], ["quick/example.json"]),
        (
            True,
            ["highest", "lowest", "lowest-direct"],
            [
                "quick-lowest-direct/example.json",
                "quick-lowest/example.json",
                "quick/example.json",
            ],
        ),
    ],
)
def test_main_writes_exact_complete_default_and_matrix_manifests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    matrix: bool,
    expected_strategies: list[str],
    expected_completed: list[str],
) -> None:
    seen, manifest_path = _run_fake(tmp_path, monkeypatch, matrix=matrix)
    manifest = json.loads(manifest_path.read_text())

    assert [execution.strategy.value for execution in seen] == expected_strategies

    assert set(manifest) == _MANIFEST_FIELDS
    assert manifest["benchmark_schema"] == scenarios.STANDARD_MANIFEST_SCHEMA
    assert manifest["source_start"] == _CLEAN_SOURCE
    assert manifest["source_end"] == _CLEAN_SOURCE

    assert manifest["mode"] == ("strategy-matrix" if matrix else "default")
    assert manifest["strategies"] == expected_strategies
    assert manifest["settings"]["max_iterations"] == scenarios.DEFAULT_MAX_ITERATIONS
    assert manifest["settings"]["host"]["wheel_tags_count"] > 0
    assert len(manifest["settings"]["host"]["wheel_tags_hash"]) == 64

    assert manifest["corpus_files"] == ["other", "quick"]
    assert manifest["selected_files"] == ["quick"]
    assert manifest["available_logical_keys"] == [
        "other:other",
        "quick:example",
        "quick:foreign-host",
        "quick:unsupported",
    ]
    assert manifest["selected_logical_keys"] == [
        "quick:example",
        "quick:foreign-host",
        "quick:unsupported",
    ]

    assert manifest["completed_logical_keys"] == ["quick:example"]
    assert manifest["unsupported_logical_keys"] == ["quick:unsupported"]
    assert manifest["requires_matching_host_logical_keys"] == ["quick:foreign-host"]
    assert manifest["inapplicable_logical_keys"] == ["quick:foreign-host"]

    assert manifest["completed_execution_keys"] == expected_completed
    assert manifest["file_execution_keys"] == expected_completed
    inapplicable_execution_keys = [
        key
        for key in manifest["selected_execution_keys"]
        if key.endswith("/foreign-host.json")
    ]
    assert (
        sorted(
            manifest["completed_execution_keys"]
            + manifest["unsupported_execution_keys"]
            + inapplicable_execution_keys
        )
        == manifest["selected_execution_keys"]
    )

    assert manifest["complete"] is True


def test_main_reports_host_inapplicable_scenarios(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _run_fake(tmp_path, monkeypatch, matrix=False)

    output = capsys.readouterr().out
    assert (
        "Host-inapplicable: 1 scenario; marker environment requires wheel tags "
        "from a different host."
    ) in output
    assert "  quick:foreign-host" in output


def test_host_inapplicable_report_is_bounded(
    capsys: pytest.CaptureFixture[str],
) -> None:
    logical_keys = [
        f"cases:case-{index}"
        for index in range(scenarios._INAPPLICABLE_KEY_PREVIEW + 2)
    ]

    scenarios._report_host_inapplicable(logical_keys)

    assert capsys.readouterr().out.splitlines() == [
        (
            "Host-inapplicable: 10 scenarios; marker environment requires wheel "
            "tags from a different host."
        ),
        "  " + ", ".join(logical_keys[:8]),
        "  ... 2 more; exact keys are in _standard_manifest.json.",
    ]


def test_standard_runner_output_is_accepted_by_the_comparator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, manifest_path = _run_fake(
        tmp_path,
        monkeypatch,
        matrix=True,
    )

    run = compare.load_run(manifest_path.parent)

    assert run.manifest == json.loads(manifest_path.read_text())
    digest = json_sha256(run.manifest["settings"])
    assert all(
        result["input"]["settings_hash"] == digest for result in run.results.values()
    )


def test_reusing_a_label_rejects_default_after_strategy_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _run_fake(tmp_path, monkeypatch, matrix=True)

    with pytest.raises(SystemExit) as exc_info:
        _run_fake(tmp_path, monkeypatch, matrix=False)

    assert exc_info.value.code == 2


def test_reusing_a_label_rejects_a_schema_three_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, manifest_path = _run_fake(tmp_path, monkeypatch, matrix=False)
    manifest = json.loads(manifest_path.read_text())
    manifest["benchmark_schema"] = 3
    manifest_path.write_text(json.dumps(manifest) + "\n", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        _run_fake(tmp_path, monkeypatch, matrix=False)

    assert exc_info.value.code == 2


def test_force_replaces_only_the_standard_result_namespace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _run_fake(tmp_path, monkeypatch, matrix=True)
    run_dir = tmp_path / "results" / "run"
    universal = run_dir / "universal"
    universal.mkdir()
    (universal / "fixture.json").write_text("{}\n", encoding="utf-8")
    provenance = run_dir / "_provenance.json"
    provenance.write_text("{}\n", encoding="utf-8")

    _, manifest_path = _run_fake(
        tmp_path,
        monkeypatch,
        matrix=False,
        force=True,
    )

    assert manifest_path.is_file()
    assert (run_dir / "quick" / "example.json").is_file()
    assert not (run_dir / "quick-lowest").exists()
    assert not (run_dir / "quick-lowest-direct").exists()

    assert (universal / "fixture.json").read_text() == "{}\n"
    assert provenance.read_text() == "{}\n"


def test_reusing_a_label_rejects_full_to_subset_and_force_prunes_stale_results(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _run_fake(tmp_path, monkeypatch, matrix=False, select_quick=False)

    with pytest.raises(SystemExit) as exc_info:
        _run_fake(tmp_path, monkeypatch, matrix=False)
    assert exc_info.value.code == 2

    _run_fake(tmp_path, monkeypatch, matrix=False, force=True)
    run_dir = tmp_path / "results" / "run"
    assert not (run_dir / "other").exists()
    assert (run_dir / "quick" / "example.json").is_file()


def test_reusing_a_label_rejects_changed_corpus_and_force_refreshes_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _run_fake(tmp_path, monkeypatch, matrix=False)

    with pytest.raises(SystemExit) as exc_info:
        _run_fake(tmp_path, monkeypatch, matrix=False, requirement="demo-two")
    assert exc_info.value.code == 2

    _run_fake(
        tmp_path,
        monkeypatch,
        matrix=False,
        requirement="demo-two",
        force=True,
    )
    payload = json.loads(
        (tmp_path / "results" / "run" / "quick" / "example.json").read_text()
    )
    assert payload["input"]["requirements"] == ["demo-two"]


def test_force_removes_results_for_a_scenario_deleted_from_the_corpus(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _run_fake(tmp_path, monkeypatch, matrix=False, select_quick=False)

    with pytest.raises(SystemExit) as exc_info:
        _run_fake(
            tmp_path,
            monkeypatch,
            matrix=False,
            select_quick=False,
            include_other=False,
        )
    assert exc_info.value.code == 2

    _run_fake(
        tmp_path,
        monkeypatch,
        matrix=False,
        select_quick=False,
        include_other=False,
        force=True,
    )
    run_dir = tmp_path / "results" / "run"
    assert not (run_dir / "other").exists()
    assert (run_dir / "quick" / "example.json").is_file()


def test_stale_result_file_requires_force_and_is_then_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _run_fake(tmp_path, monkeypatch, matrix=False)
    stale = tmp_path / "results" / "run" / "stale.json"
    stale.write_text("{}\n", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        _run_fake(tmp_path, monkeypatch, matrix=False)
    assert exc_info.value.code == 2

    _run_fake(tmp_path, monkeypatch, matrix=False, force=True)
    assert not stale.exists()


@pytest.mark.parametrize(
    "result_kind", ["missing", "malformed", "changed-input", "extra", "nested-special"]
)
def test_manifest_stays_incomplete_for_invalid_result_sets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    result_kind: str,
) -> None:
    with pytest.raises(SystemExit, match="1"):
        _run_fake(
            tmp_path,
            monkeypatch,
            matrix=False,
            result_kind=result_kind,
        )

    manifest = json.loads(
        (tmp_path / "results" / "run" / "_standard_manifest.json").read_text()
    )
    assert manifest["complete"] is False
    if result_kind in {"missing", "malformed", "changed-input"}:
        assert manifest["completed_execution_keys"] == []
    if result_kind == "extra":
        assert "extra.json" in manifest["file_execution_keys"]
    if result_kind == "nested-special":
        assert "nested/_standard_manifest.json" in manifest["file_execution_keys"]


@pytest.mark.parametrize(
    "end_source",
    [
        {"commit": "a" * 40, "dirty": True, "diff_hash": "b" * 64},
        {"commit": "c" * 40, "dirty": False, "diff_hash": None},
    ],
)
def test_manifest_stays_incomplete_when_source_changes_during_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    end_source: SourceState,
) -> None:
    with pytest.raises(SystemExit, match="1"):
        _run_fake(
            tmp_path,
            monkeypatch,
            matrix=False,
            end_source=end_source,
        )

    manifest = json.loads(
        (tmp_path / "results" / "run" / "_standard_manifest.json").read_text()
    )
    assert manifest["completed_execution_keys"] == ["quick/example.json"]
    assert manifest["source_start"] == _CLEAN_SOURCE
    assert manifest["source_end"] == end_source
    assert manifest["complete"] is False


@pytest.mark.parametrize("explicit", [False, True])
def test_main_rejects_a_traversing_result_label_before_any_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    explicit: bool,
) -> None:
    results = tmp_path / "results"
    monkeypatch.setattr(scenarios, "RESULTS_DIR", results)
    monkeypatch.setattr(scenarios, "get_git_commit", Mock(return_value="../escape"))
    argv = ["--commit", "../escape"] if explicit else []

    with pytest.raises(SystemExit) as exc_info:
        scenarios.main(argv)

    assert exc_info.value.code == 2
    assert not results.exists()
    assert not (tmp_path / "escape").exists()


def test_default_label_without_a_checkout_names_the_option(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def unavailable(**_kwargs: bool) -> str:
        raise FileNotFoundError

    monkeypatch.setattr(scenarios, "get_git_commit", unavailable)

    with pytest.raises(SystemExit) as info:
        scenarios.main([])

    assert info.value.code == 2
    assert "Use --commit to name this run." in capsys.readouterr().err


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["--toml", "quick-lowest"], "was retired.*--toml quick --strategy-matrix"),
        (["--toml", "absent"], "unknown TOML stem.*absent"),
        (["--toml", "quick", "--toml", "quick"], "duplicate TOML stem.*quick"),
    ],
)
def test_selector_errors_are_actionable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    message: str,
) -> None:
    scenarios_dir = tmp_path / "scenarios"
    _write_corpus(scenarios_dir)
    monkeypatch.setattr(scenarios, "SCENARIOS_DIR", scenarios_dir)
    monkeypatch.setattr(scenarios, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(scenarios, "get_git_source_state", lambda: _CLEAN_SOURCE)

    with pytest.raises(SystemExit) as exc_info:
        scenarios.main(["--commit", "run", *arguments])

    assert exc_info.value.code == 2
    assert re.search(message, capsys.readouterr().err)
    assert not (tmp_path / "results").exists()


@pytest.mark.parametrize(
    ("invalid_settings", "message"),
    [
        pytest.param(
            {
                "trust_unverified_sdist_deps": "false",
                "trust_unverified_sdist_dependencies": False,
            },
            "unknown scenario settings: ['trust_unverified_sdist_dependencies']",
            id="unknown-setting",
        ),
        pytest.param(
            {"trust_unverified_sdist_deps": "false"},
            "trust_unverified_sdist_deps must be a boolean, got str",
            id="sdist-trust",
        ),
        pytest.param(
            {"requirements": "demo"},
            "requirements must be a list, got str",
            id="requirements",
        ),
        pytest.param(
            {
                "project_name": "demo-project",
                "project_extras": ["all"],
                "optional_dependencies": {"all": "demo"},
            },
            "optional_dependencies['all'] must be a list, got str",
            id="project-metadata",
        ),
        pytest.param(
            {
                "vcs_require_pin": "false",
                "project_name": "demo-project",
                "project_extras": ["all"],
                "optional_dependencies": {"all": "demo"},
            },
            "vcs_require_pin must be a boolean, got str",
            id="vcs-before-project-metadata",
        ),
        pytest.param(
            {"vcs_require_pin": "false"},
            "vcs_require_pin must be a boolean, got str",
            id="vcs-require-pin",
        ),
        pytest.param(
            {"vcs_policy": "permit"},
            "vcs_policy must be one of ['allow', 'block', 'declared'], got 'permit'",
            id="vcs-policy",
        ),
        pytest.param(
            {"vcs_policy": {"allow": False}},
            "vcs_policy must be one of ['allow', 'block', 'declared'], got {'allow': False}",
            id="vcs-policy-table",
        ),
        pytest.param(
            {"vcs_allowed_schemes": {"git+https": False}},
            "vcs_allowed_schemes must be a list, got dict",
            id="vcs-scheme-table",
        ),
        pytest.param(
            {"indexes": "private"},
            "indexes must be an array of tables, got str",
            id="indexes",
        ),
        pytest.param(
            {"index_routes": "private"},
            "index_routes must be an array of tables, got str",
            id="index-routes",
        ),
        pytest.param(
            {"build_packages": "demo"},
            "build_packages must be a list of package names, got str",
            id="build-packages",
        ),
        pytest.param(
            {
                "indexes": "private",
                "project_name": "demo-project",
                "project_extras": ["all"],
                "optional_dependencies": {"all": "demo"},
            },
            "optional_dependencies['all'] must be a list, got str",
            id="project-before-indexes",
        ),
        pytest.param(
            {"vcs_allowed_repos": {"https://example.test/repo": False}},
            "vcs_allowed_repos must be a list, got dict",
            id="vcs-repo-table",
        ),
    ],
)
def test_unselected_unsupported_definition_fails_before_host_capture_and_result_creation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    invalid_settings: dict[str, object],
    message: str,
) -> None:
    scenarios_dir = tmp_path / "scenarios"
    _write_corpus(scenarios_dir)
    unselected = {
        "python_version": "3.11",
        "requirements": [],
        "unsupported_reason": "not runnable",
        **invalid_settings,
    }
    (scenarios_dir / "other.toml").write_text(
        toml_writer.dumps({"other": unselected}), encoding="utf-8"
    )
    results_dir = tmp_path / "results"
    monkeypatch.setattr(scenarios, "SCENARIOS_DIR", scenarios_dir)
    monkeypatch.setattr(scenarios, "RESULTS_DIR", results_dir)
    monkeypatch.setattr(scenarios, "get_git_source_state", lambda: _CLEAN_SOURCE)

    monkeypatch.setattr(
        BenchmarkHost,
        "current",
        Mock(side_effect=AssertionError("unexpected host capture")),
    )
    monkeypatch.setattr(
        scenarios,
        "prepare_standard_result_namespace",
        Mock(side_effect=AssertionError("unexpected result directory")),
    )

    with pytest.raises(SystemExit) as exc_info:
        scenarios.main(["--commit", "run", "--toml", "quick"])

    assert exc_info.value.code == 2
    assert f"other:other: {message}" in capsys.readouterr().err
    assert not results_dir.exists()


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({}, "python_version must be a non-empty string"),
        ({"python_version": 310}, "python_version must be a non-empty string"),
        ({"python_version": "3.x"}, "invalid python_version"),
        (
            {"python_version": "3.10", "datetime": False},
            "datetime must be a non-empty string",
        ),
        (
            {"python_version": "3.10", "datetime": 0},
            "datetime must be a non-empty string",
        ),
        ({"python_version": "3.10", "datetime": "2025-13-40"}, "invalid datetime"),
    ],
)
def test_invalid_target_settings_identify_the_scenario(
    fields: dict[str, object], message: str
) -> None:
    _assert_all_runners_reject_scenario(
        {"requirements": [], **fields}, ValueError, f"example: {message}"
    )


def test_runners_require_a_scenario_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "quick.toml"
    path.write_text("example = 42", encoding="utf-8")
    monkeypatch.setattr(scenarios, "SCENARIOS_DIR", tmp_path)
    monkeypatch.setattr(canary, "SCENARIOS_DIR", tmp_path)

    message = "quick:example must be a table"
    with pytest.raises(ValueError, match=message):
        scenarios.load_standard_corpus([path])
    with pytest.raises(ValueError, match=message):
        canary.find_scenario("quick:example")
    with pytest.raises(ValueError, match=message):
        profile_scenario.find_scenario("quick:example")


def test_profile_runner_accepts_an_explicit_strategy() -> None:
    scenario: dict[str, object] = {"python_version": "3.11", "requirements": []}

    default = profile_scenario.build_inputs("example", scenario)
    lowest = profile_scenario.build_inputs(
        "example", scenario, scenarios.ResolutionStrategy.LOWEST
    )

    assert default["config"].resolution is scenarios.ResolutionStrategy.HIGHEST
    assert lowest["config"].resolution is scenarios.ResolutionStrategy.LOWEST


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        (
            "trust_unverified_sdist_dependencies",
            False,
            (
                "example: unknown scenario settings: "
                "['trust_unverified_sdist_dependencies']"
            ),
        ),
        (
            "vcs_require_pin",
            "false",
            "example: vcs_require_pin must be a boolean, got str",
        ),
        (
            "vcs_policy",
            "permit",
            (
                "example: vcs_policy must be one of"
                " ['allow', 'block', 'declared'], got 'permit'"
            ),
        ),
        (
            "vcs_allowed_schemes",
            {"git+https": False},
            "example: vcs_allowed_schemes must be a list, got dict",
        ),
        (
            "vcs_allowed_repos",
            {"https://example.test/repo": False},
            "example: vcs_allowed_repos must be a list, got dict",
        ),
        (
            "indexes",
            "private",
            "example: indexes must be an array of tables, got str",
        ),
        (
            "index_routes",
            "private",
            "example: index_routes must be an array of tables, got str",
        ),
        (
            "build_packages",
            "demo",
            "example: build_packages must be a list of package names, got str",
        ),
    ],
    ids=(
        "unknown-setting",
        "pin",
        "policy",
        "scheme-table",
        "repo-table",
        "indexes",
        "index-routes",
        "build-packages",
    ),
)
def test_profile_main_validates_schema_before_host_capture(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    field: str,
    value: object,
    message: str,
) -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        field: value,
    }
    monkeypatch.setattr(
        profile_scenario, "find_scenario", Mock(return_value=("example", scenario))
    )

    monkeypatch.setattr(
        BenchmarkHost,
        "current",
        Mock(side_effect=AssertionError("unexpected host capture")),
    )

    with pytest.raises(SystemExit) as exc:
        profile_scenario.main(["example"])

    assert exc.value.code == 2
    assert message in capsys.readouterr().err


def test_profile_rejects_an_unsupported_scenario_with_its_reason() -> None:
    scenario: dict[str, object] = {
        "unsupported_reason": "requires a Windows-only distribution"
    }
    with pytest.raises(
        SystemExit, match=r"example:.*requires a Windows-only distribution"
    ):
        profile_scenario.build_inputs("example", scenario)


@pytest.mark.parametrize(
    ("system", "selected"), [("linux", "linux-dep"), ("win32", "windows-dep")]
)
def test_benchmark_roots_follow_markers_on_project_extras(
    system: str, selected: str
) -> None:
    quoted_extra = 'quoted-dep; os_name != "extra"'
    scenario: dict[str, object] = {
        "python_version": "3.12",
        "requirements": ["base"],
        "marker_environment": {"sys_platform": system},
        "project_name": "example",
        "project_extras": ["all"],
        "optional_dependencies": {
            "all": [
                quoted_extra,
                'example[linux]; sys_platform == "linux"',
                'example[windows]; sys_platform == "win32"',
            ],
            "linux": ['linux-dep; extra == "linux"', 'excluded; extra == "windows"'],
            "windows": [
                'windows-dep; extra == "windows"',
                'excluded; extra != "windows"',
            ],
        },
    }
    prepared, canary_run, profile_inputs = _prepare_runner_parity(scenario=scenario)
    assert quoted_extra in prepared.requirement_strings
    roots = parse_requirements(
        prepared.requirement_strings,
        marker_environment=dict(prepared.target.marker_env),
    )
    for requirements in (
        roots,
        canary_run["requirements"],
        profile_inputs["requirements"],
    ):
        assert set(requirements) == {"base", "quoted-dep", selected}


def test_standard_canary_and_profile_build_the_same_project_config() -> None:
    scenario = _runner_parity_scenario()
    original = deepcopy(scenario)
    standard_execution, canary_execution, profile_inputs = _prepare_runner_parity(
        scenario=scenario,
    )

    assert (
        standard_execution.config
        == canary_execution["config"]
        == profile_inputs["config"]
    )
    assert standard_execution.config.uploaded_prior_to == datetime(
        2025, 6, 1, microsecond=100_000, tzinfo=timezone.utc
    )
    assert standard_execution.expected_input["datetime"] == scenario["datetime"]
    assert standard_execution.config.trust_unverified_sdist_deps is False
    assert standard_execution.config.constraints == ()
    assert standard_execution.constraint_strings == ["demo<2"]

    assert "trust_unverified_sdist_deps" not in standard_execution.expected_input
    assert standard_execution.expected_input["vcs_policy"] == "allow"
    assert standard_execution.expected_input["vcs_allowed_schemes"] == ["git+https"]
    assert standard_execution.expected_input["vcs_allowed_repos"] == [
        "https://example.test/project"
    ]
    assert standard_execution.expected_input["project_name"] == "Demo_Project"
    assert standard_execution.expected_input["project_extras"] == [
        "All_Features",
        "Direct_Use",
    ]
    assert standard_execution.expected_input["indexes"] == [
        {
            "name": "private",
            "url": "https://example.test/simple",
            "serialization": "html",
        }
    ]
    assert standard_execution.expected_input["index_routes"] == [
        {"name": "Demo_Pkg", "index": "private"},
        {"name": "Other.Package", "index": "private"},
    ]
    assert standard_execution.expected_input["build_packages"] == [
        "Zulu_Pkg",
        "alpha.pkg",
        "Demo-Pkg",
    ]
    assert (
        standard_execution.config.indexes[0].serialization is SimpleSerialization.HTML
    )
    assert index_routes(standard_execution.config) == {
        "demo-pkg": "private",
        "other-package": "private",
    }
    assert [
        (override.name, override.build_policy)
        for override in standard_execution.config.package_overrides
    ] == [
        ("demo-pkg", scenarios.BuildPolicy.BUILD_REMOTE),
        ("other-package", None),
        ("zulu-pkg", scenarios.BuildPolicy.BUILD_REMOTE),
        ("alpha-pkg", scenarios.BuildPolicy.BUILD_REMOTE),
    ]

    identity = canary.canary_v2_identity(
        canary.CanaryCase("quick:example", canary.ResolutionStrategy.LOWEST_DIRECT),
        scenario,
        canary.ResolutionStrategy.LOWEST_DIRECT,
    )
    assert identity.definition["index_routes"] == [
        {"name": "Demo_Pkg", "index": "private"},
        {"name": "Other.Package", "index": "private"},
    ]
    assert identity.definition["build_packages"] == [
        "Zulu_Pkg",
        "alpha.pkg",
        "Demo-Pkg",
    ]

    assert standard_execution.expected_input["requirements"] == [
        "demo[feature]>=1",
        "Project_Leaf>=2",
        "Second.Leaf",
        "Another_Leaf==1",
    ]
    assert set(canary_execution["requirements"]) == {
        "another-leaf",
        "demo",
        "demo[feature]",
        "project-leaf",
        "second-leaf",
    }
    assert set(profile_inputs["requirements"]) == {
        "another-leaf",
        "demo",
        "demo[feature]",
        "project-leaf",
        "second-leaf",
    }

    assert scenario == original


@pytest.mark.parametrize(
    ("vcs_settings", "message"),
    [
        (
            {},
            "example: optional_dependencies['all'] must be a list, got str",
        ),
        (
            {"vcs_require_pin": "false"},
            "example: vcs_require_pin must be a boolean, got str",
        ),
    ],
    ids=("project-metadata", "vcs-precedence"),
)
def test_all_runners_validate_project_metadata_in_schema_order(
    vcs_settings: dict[str, object],
    message: str,
) -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        "project_name": "demo-project",
        "project_extras": ["all"],
        "optional_dependencies": {"all": "demo"},
        "indexes": "private",
        **vcs_settings,
    }

    _assert_all_runners_reject_scenario(scenario, TypeError, message)


def test_all_runners_validate_indexes_before_index_routes() -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        "indexes": [{"name": False, "url": 123}],
        "index_routes": "private",
    }

    _assert_all_runners_reject_scenario(
        scenario,
        TypeError,
        "example: indexes[0] name and url must be strings",
    )


def test_all_runners_reject_invalid_index_route_names() -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        "indexes": [{"name": "private", "url": "https://example.test/simple"}],
        "index_routes": [{"name": "demo>=1", "index": "private"}],
    }
    message = (
        "example: index_routes[0].name must be a valid distribution name, got 'demo>=1'"
    )

    _assert_all_runners_reject_scenario(scenario, ValueError, message)


def test_all_runners_validate_index_routes_before_build_packages() -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        "index_routes": [{"name": "demo", "index": 123}],
        "build_packages": "demo",
    }

    _assert_all_runners_reject_scenario(
        scenario,
        TypeError,
        "example: index_routes[0].index must be a string, got int",
    )


def test_all_runners_reject_invalid_build_package_names() -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        "build_packages": ["demo>=1"],
    }
    message = (
        "example: build_packages[0] must be a valid distribution name, got 'demo>=1'"
    )

    _assert_all_runners_reject_scenario(scenario, ValueError, message)


def test_all_runners_reject_non_list_build_packages() -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        "build_packages": "demo",
    }

    _assert_all_runners_reject_scenario(
        scenario,
        TypeError,
        "example: build_packages must be a list of package names, got str",
    )


def test_all_runners_validate_marker_shape_before_build_packages() -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        "marker_environment": "Linux",
        "build_packages": "demo",
    }

    _assert_all_runners_reject_scenario(
        scenario,
        TypeError,
        "example: marker_environment must be a table of strings",
    )


def test_unknown_marker_variables_fail_before_runner_host_admission() -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        "marker_environment": {"platform_codename": "Windows"},
    }
    message = "example: unknown marker_environment variables: ['platform_codename']"

    with patch.object(
        BenchmarkHost,
        "target_for",
        side_effect=AssertionError("unexpected host admission"),
    ):
        _assert_all_runners_reject_scenario(scenario, ValueError, message)


def test_unknown_scenario_settings_fail_at_every_direct_runner_boundary() -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        "trust_unverified_sdist_deps": "false",
        "trust_unverified_sdist_dependencies": False,
    }
    message = (
        "example: unknown scenario settings: ['trust_unverified_sdist_dependencies']"
    )
    execution = scenarios.StandardExecution(
        scenarios.StandardScenario("quick", "example", scenario),
        scenarios.ResolutionStrategy.HIGHEST,
    )
    target = _linux_host().target

    with pytest.raises(ValueError, match=re.escape(message)):
        scenarios.prepare_standard_execution(
            execution,
            target,
            commit="run",
            source=_CLEAN_SOURCE.copy(),
            corpus_hash="f" * 64,
            settings_digest="settings",
        )

    _reject_before_admission(scenario, ValueError, message)


def test_all_runners_validate_build_schema_before_compatibility() -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        "platform_system": "Linux",
        "build_packages": ["Demo_Pkg", "demo-pkg"],
    }

    _assert_all_runners_reject_scenario(
        scenario,
        ValueError,
        "example: duplicate build package 'demo-pkg'",
    )


def test_build_compatibility_precedes_resolution_and_host_validation() -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        "platform_system": "Linux",
        "build_packages": ["demo"],
        "resolution": "middle",
        "requires_matching_host": "yes",
    }
    message = (
        "example: build_packages cannot be combined with a marker environment overlay"
    )

    _reject_before_admission(scenario, ValueError, message)


@pytest.mark.parametrize(
    ("routes", "message"),
    [
        (
            [
                {"name": "Demo_Pkg", "index": "pypi"},
                {"name": "demo-pkg", "index": "pypi"},
            ],
            "example: duplicate index route for 'demo-pkg'",
        ),
        (
            [{"name": "demo", "index": "missing"}],
            (
                "example: index route for 'demo' names undeclared index 'missing'; "
                "declared indexes are ['pypi']"
            ),
        ),
    ],
    ids=("duplicate", "undeclared-index"),
)
def test_canary_and_profile_validate_index_route_relationships_before_host_admission(
    routes: list[dict[str, str]],
    message: str,
) -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        "index_routes": routes,
    }

    _reject_before_admission(scenario, ValueError, message)


def test_canary_and_profile_validate_project_metadata_before_host_admission() -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        "project_name": "demo-project",
        "project_extras": ["all"],
        "optional_dependencies": {"all": "demo"},
    }

    _reject_before_admission(
        scenario,
        TypeError,
        "example: optional_dependencies['all'] must be a list, got str",
    )


@pytest.mark.parametrize(
    ("vcs_setting", "expected"),
    [
        ({}, True),
        ({"vcs_require_pin": True}, True),
        ({"vcs_require_pin": False}, False),
    ],
    ids=("implicit", "required", "optional"),
)
def test_standard_canary_and_profile_use_valid_vcs_pin_settings(
    vcs_setting: dict[str, object],
    expected: bool,
) -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        **vcs_setting,
    }
    original = dict(scenario)

    standard_execution, canary_execution, profile_inputs = _prepare_runner_parity(
        scenario=scenario,
    )

    assert standard_execution.config.vcs.require_pin is expected
    assert canary_execution["config"].vcs.require_pin is expected
    assert profile_inputs["config"].vcs.require_pin is expected
    assert scenario == original


@pytest.mark.parametrize(
    ("vcs_setting", "expected"),
    [
        ({}, "block"),
        ({"vcs_policy": "block"}, "block"),
        ({"vcs_policy": "allow"}, "allow"),
    ],
    ids=("implicit", "block", "allow"),
)
def test_vcs_policy_matches_across_parser_and_runners(
    vcs_setting: dict[str, object],
    expected: str,
) -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        **vcs_setting,
    }
    original = dict(scenario)
    expected_policy = scenarios.VcsPolicy(expected)

    parsed_config = config.parse_scenario_vcs_config("example", scenario)
    standard_execution, canary_execution, profile_inputs = _prepare_runner_parity(
        scenario=scenario,
    )

    assert parsed_config.policy is expected_policy
    assert standard_execution.config.vcs.policy is expected_policy
    assert canary_execution["config"].vcs.policy is expected_policy
    assert profile_inputs["config"].vcs.policy is expected_policy

    assert scenario == original


def test_sdist_trust_validation_precedes_requirement_and_vcs_validation() -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": "demo",
        "trust_unverified_sdist_deps": "false",
        "vcs_require_pin": "false",
        "vcs_policy": "permit",
        "vcs_allowed_schemes": {"git+https": False},
        "vcs_allowed_repos": {"https://example.test/repo": False},
    }
    message = "example: trust_unverified_sdist_deps must be a boolean"

    _assert_all_runners_reject_scenario(scenario, TypeError, message)


def test_standard_canary_and_profile_reject_non_boolean_vcs_require_pin() -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        "vcs_require_pin": "false",
        "vcs_policy": "permit",
        "vcs_allowed_schemes": {"git+https": False},
        "vcs_allowed_repos": {"https://example.test/repo": False},
    }
    message = "example: vcs_require_pin must be a boolean, got str"

    _assert_all_runners_reject_scenario(scenario, TypeError, message)


@pytest.mark.parametrize(
    ("vcs_settings", "message"),
    [
        (
            {
                "vcs_policy": "permit",
                "vcs_allowed_schemes": {"git+https": False},
                "vcs_allowed_repos": {"https://example.test/repo": False},
            },
            (
                "example: vcs_policy must be one of"
                " ['allow', 'block', 'declared'], got 'permit'"
            ),
        ),
        (
            {
                "vcs_allowed_schemes": {"git+https": False},
                "vcs_allowed_repos": {"https://example.test/repo": False},
            },
            "example: vcs_allowed_schemes must be a list, got dict",
        ),
        (
            {"vcs_allowed_repos": {"https://example.test/repo": False}},
            "example: vcs_allowed_repos must be a list, got dict",
        ),
    ],
    ids=("policy", "schemes", "repos"),
)
def test_standard_canary_and_profile_validate_vcs_settings_in_order(
    vcs_settings: dict[str, object],
    message: str,
) -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        **vcs_settings,
    }

    _assert_all_runners_reject_scenario(scenario, (TypeError, ValueError), message)


@pytest.mark.parametrize("field", ["requirements", "constraints"])
def test_requirement_lists_are_checked_before_vcs_pins_on_all_runners(
    field: str,
) -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        "vcs_require_pin": "false",
        "vcs_policy": "permit",
        "vcs_allowed_schemes": {"git+https": False},
        "vcs_allowed_repos": {"https://example.test/repo": False},
    }
    scenario[field] = "demo"

    _assert_all_runners_reject_scenario(
        scenario, TypeError, f"example: {field} must be a list, got str"
    )


def test_sdist_trust_validation_precedes_host_admission() -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        "platform_system": "Windows",
        "requires_matching_host": True,
        "trust_unverified_sdist_deps": "false",
    }
    message = "example: trust_unverified_sdist_deps must be a boolean"

    _reject_before_admission(scenario, TypeError, message)


def test_standard_canary_and_profile_prepare_the_same_resolver_inputs() -> None:
    standard_execution, canary_execution, profile_inputs = _prepare_runner_parity()

    marker_environment = dict(standard_execution.target.marker_env)
    standard_requirements = parse_requirements(
        standard_execution.requirement_strings,
        vcs_config=standard_execution.config.vcs,
        marker_environment=marker_environment,
    )
    standard_constraints = parse_requirements(
        standard_execution.constraint_strings,
        vcs_config=standard_execution.config.vcs,
        marker_environment=marker_environment,
    )
    standard_resolver_inputs = build_benchmark_resolver_inputs(
        standard_requirements,
        standard_constraints,
    )
    canary_resolver_inputs = build_benchmark_resolver_inputs(
        canary_execution["requirements"],
        canary_execution["constraints"],
    )
    profile_resolver_inputs = build_benchmark_resolver_inputs(
        profile_inputs["requirements"],
        profile_inputs["constraints"],
    )

    assert standard_resolver_inputs == canary_resolver_inputs == profile_resolver_inputs
    assert standard_resolver_inputs.root_extras == {("demo", "feature")}
    assert set(standard_resolver_inputs.constraints or {}) == {
        "demo",
        "demo[feature]",
    }


def test_profile_runner_uses_scenario_sdist_trust_policy() -> None:
    base = {"python_version": "3.11", "requirements": []}

    implicit = profile_scenario.build_inputs("implicit", base)
    trusted = profile_scenario.build_inputs(
        "trusted", {**base, "trust_unverified_sdist_deps": True}
    )
    strict = profile_scenario.build_inputs(
        "strict", {**base, "trust_unverified_sdist_deps": False}
    )

    assert implicit["config"].trust_unverified_sdist_deps is False
    assert trusted["config"].trust_unverified_sdist_deps is True
    assert strict["config"].trust_unverified_sdist_deps is False


def test_profile_runner_uses_the_admitted_target_for_roots_and_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = _linux_host()
    admission = host.target_for("3.11", {}, requires_matching_host=False)
    assert admission.target is not None
    admit = Mock(return_value=admission)
    monkeypatch.setattr(BenchmarkHost, "target_for", admit)

    inputs = profile_scenario.build_inputs(
        "example",
        {
            "python_version": "3.11",
            "requirements": [
                "selected; python_version == '3.11'",
                "excluded; python_version != '3.11'",
            ],
        },
        host=host,
    )

    admit.assert_called_once_with("3.11", {}, requires_matching_host=False)
    assert set(inputs["requirements"]) == {"selected"}
    assert inputs["target"] is admission.target
    assert inputs["host"] is host


def test_profile_runner_rejects_supported_marker_build_policy() -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": ["demo"],
        "platform_system": "Linux",
        "build_packages": ["demo"],
    }

    with pytest.raises(
        ValueError,
        match=(
            "example: build_packages cannot be combined "
            "with a marker environment overlay"
        ),
    ):
        profile_scenario.build_inputs("example", scenario)


def test_profile_runner_rejects_an_inapplicable_host_before_resolution() -> None:
    scenario: dict[str, object] = {
        "python_version": "3.11",
        "requirements": [],
        "marker_environment": {"platform_system": "Windows"},
        "requires_matching_host": True,
    }
    host = _linux_host()

    with pytest.raises(SystemExit, match="benchmark is inapplicable"):
        profile_scenario.build_inputs("example", scenario, host=host)


def test_profile_runner_allows_target_only_foreign_overlay() -> None:
    host = _linux_host()
    inputs = profile_scenario.build_inputs(
        "example",
        {
            "python_version": "3.11",
            "requirements": [],
            "marker_environment": {"platform_system": "Windows"},
        },
        host=host,
    )

    target = inputs["target"]
    assert target.marker_env["platform_system"] == "Windows"
    assert target.tags_faithful is False
