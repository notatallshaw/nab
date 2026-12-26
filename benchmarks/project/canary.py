"""Quick canary benchmark for fast iteration.

Runs a curated subset of scenarios (canaries + hard cases) N times each
and reports median decisions, distributions seen (search breadth), and
wall time. The set is small enough to finish in a few minutes so it can
be re-run after each algorithm change.

Usage:
    python -m benchmarks.project.canary [--commit LABEL] [--runs N]
        [--scenario STEM:NAME[@STRATEGY]] [--scenarios-list FILE]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, TypedDict

if TYPE_CHECKING:
    from collections.abc import Mapping

    from packaging.ranges import VersionRange

    from nab_project.inputs import ResolveInputs
    from nab_provider.targets.model import ResolveTarget

    from ._shared.config import BenchmarkRequirements
    from ._shared.scenario import PreparedRun
    from ._shared.source import SourceState


from nab_project.fetch.indexes import index_routes
from nab_project.toml_io import load_path, require_table
from nab_provider.provider import BuildPolicy, ResolutionStrategy
from nab_resolver.resolver import DEFAULT_MAX_ITERATIONS

from ._shared.config import (
    benchmark_index_settings,
    direct_packages_from_requirements,
    parse_scenario_build_packages,
    parse_scenario_index_routes,
    parse_scenario_indexes,
    parse_scenario_project_metadata,
    parse_scenario_requirement_strings,
    parse_trust_unverified_sdist_deps,
    parse_unsupported_reason,
    parse_vcs_allowed_repos,
    parse_vcs_allowed_schemes,
    parse_vcs_policy,
    parse_vcs_require_pin,
    validate_scenario_build_policy,
    validate_scenario_settings,
)
from ._shared.host import (
    BenchmarkHost,
    parse_requires_matching_host,
    parse_target_marker_environment,
)
from ._shared.json import json_sha256
from ._shared.paths import (
    LEGACY_STRATEGY_SUFFIXES,
    duplicates,
    is_portable_path_component,
    legacy_strategy,
    scenario_file,
    split_selector,
)
from ._shared.scenario import (
    prepare_for_host,
    scenario_cutoff,
    scenario_python,
    scenario_resolution,
)
from ._shared.solve import solve
from ._shared.source import get_git_source_state

BENCHMARKS_DIR = Path(__file__).parent
SCENARIOS_DIR = BENCHMARKS_DIR / "scenarios"
RESULTS_DIR = BENCHMARKS_DIR / "canary_results"
CANARY_MANIFEST = BENCHMARKS_DIR / "canary.toml"
CANARY_MANIFEST_SCHEMA = 1


class CanaryCase(NamedTuple):
    """One canonical scenario plus an optional execution-policy override."""

    scenario: str
    resolution: ResolutionStrategy | None

    @property
    def label(self) -> str:
        """Return the scenario name used as its key in the result file."""
        return self.scenario.split(":", 1)[-1]


class CanaryV2Identity(NamedTuple):
    """The selector and definition stored under canary contract v2."""

    scenario: str
    definition: dict[str, object]


WALL_TIMEOUT_S = 60
# Preserve contract v2 for comparisons with existing canary results.
CANARY_CONTRACT_VERSION = 2


class _Target(TypedDict):
    label: str
    platform_id: str
    host_faithful: bool
    tags_faithful: bool
    marker_environment: dict[str, str]
    wheel_tags_count: int
    wheel_tags_hash: str


class CanarySettings(TypedDict):
    """The effective settings recorded in the canary execution hash."""

    resolution: str
    dist_policy: str
    build_policy: str
    trust_unverified_sdist_deps: bool
    max_iterations: int
    wall_timeout_seconds: int | None
    runtime: dict[str, str]
    direct_packages: list[str]
    target: _Target
    indexes: list[dict[str, str]]
    index_routes: list[dict[str, str]]
    build_policy_overrides: dict[str, str]


class CanaryRun(TypedDict):
    """One complete observation recorded alongside the other repeats."""

    settings: CanarySettings
    success: bool
    error: str | None
    yanked_proxy_rounds: int
    decisions: int
    conflicts: int
    backjumps: int
    restarts: int
    incompatibilities_learned: int
    metadata_fetched: int
    distributions_seen: int
    look_ahead_rejections: int
    packages: int
    wall_time_seconds: float


class CanaryRecord(TypedDict):
    """Inputs, provenance and repeated observations saved for a selected case."""

    contract_version: int
    scenario: str
    source: SourceState
    input_hash: str
    execution_hash: str
    input: dict[str, object]
    effective_settings: CanarySettings | None
    runs: list[CanaryRun]
    summary: dict[str, str | float]


def scenario_input_hash(scenario_name: str, scenario: dict[str, object]) -> str:
    """Hash the selected source and its complete executable TOML definition."""
    return json_sha256({"scenario": scenario_name, "definition": scenario})


def scenario_execution_hash(
    input_hash: str,
    effective_settings: CanarySettings | None,
) -> str:
    """Hash the source input together with the effective host-dependent policy."""
    return json_sha256(
        {"input_hash": input_hash, "effective_settings": effective_settings}
    )


def _target_manifest(target: ResolveTarget) -> _Target:
    """Return the contract-v2 identity of an effective canary target."""
    tags = [str(tag) for tag in target.tags.ordered]
    return {
        "label": target.label,
        "platform_id": target.platform_id,
        "host_faithful": target.host_faithful,
        "tags_faithful": target.tags_faithful,
        "marker_environment": dict(sorted(target.marker_env.items())),
        "wheel_tags_count": len(tags),
        "wheel_tags_hash": hashlib.sha256("\n".join(tags).encode()).hexdigest(),
    }


def _runtime_manifest(host: BenchmarkHost) -> dict[str, str]:
    """Return the contract-v2 runtime fields from the captured host."""
    marker_environment = host.target.marker_env
    return {
        "python": host.python_runtime,
        "implementation": marker_environment["implementation_name"],
        "system": marker_environment["platform_system"],
        "release": marker_environment["platform_release"],
        "machine": marker_environment["platform_machine"],
    }


def effective_settings(
    requirements: Mapping[str, VersionRange],
    config: ResolveInputs,
    target: ResolveTarget,
    host: BenchmarkHost,
) -> CanarySettings:
    """Describe the host and resolution policy that produced one result."""
    return {
        "resolution": config.resolution.value,
        "dist_policy": config.dist_policy.value,
        "build_policy": config.build_policy.value,
        "trust_unverified_sdist_deps": config.trust_unverified_sdist_deps,
        "max_iterations": DEFAULT_MAX_ITERATIONS,
        "wall_timeout_seconds": host.wall_timeout_seconds,
        "runtime": _runtime_manifest(host),
        "direct_packages": sorted(direct_packages_from_requirements(requirements)),
        "target": _target_manifest(target),
        "indexes": benchmark_index_settings(config.indexes),
        "index_routes": [
            {"name": name, "index": index}
            for name, index in index_routes(config).items()
        ],
        "build_policy_overrides": {
            override.name: override.build_policy.value
            for override in config.package_overrides
            if override.build_policy is not None
        },
    }


def run_one(
    requirements: BenchmarkRequirements,
    constraints: BenchmarkRequirements | None,
    *,
    config: ResolveInputs,
    target: ResolveTarget,
    host: BenchmarkHost,
) -> CanaryRun:
    """Record one solve with the settings used for comparison."""
    observed = solve(requirements, constraints, config, target, host)
    search = observed.search
    provider = observed.provider

    return {
        "settings": effective_settings(requirements, config, target, host),
        "success": observed.error is None,
        "error": observed.error,
        "yanked_proxy_rounds": observed.yanked_proxy_rounds,
        "decisions": search.decisions,
        "conflicts": search.conflicts,
        "backjumps": search.backjumps,
        "restarts": search.restarts,
        "incompatibilities_learned": search.incompatibilities_learned,
        "metadata_fetched": provider.metadata_fetched,
        "distributions_seen": provider.distributions_seen,
        "look_ahead_rejections": provider.look_ahead_rejections,
        "packages": sum(1 for _ in observed.packages()),
        "wall_time_seconds": observed.wall_time_seconds,
    }


class _SelectionError(ValueError):
    """Raised when benchmark inputs select an unsafe or missing path."""


def load_canary_manifest(path: Path | None = None) -> list[CanaryCase]:
    """Load the strict, ordered default-canary execution manifest."""
    manifest_path = path or CANARY_MANIFEST
    try:
        data = load_path(manifest_path)
    except (OSError, ValueError) as exc:
        msg = f"cannot read canary manifest {manifest_path}: {exc}"
        raise _SelectionError(msg) from exc

    if set(data) != {"schema", "case"}:
        msg = "canary manifest must contain exactly 'schema' and 'case'"
        raise _SelectionError(msg)
    if type(data["schema"]) is not int or data["schema"] != CANARY_MANIFEST_SCHEMA:
        msg = (
            "canary manifest schema must be "
            f"{CANARY_MANIFEST_SCHEMA}, got {data['schema']!r}"
        )
        raise _SelectionError(msg)
    raw_cases = data["case"]
    if not isinstance(raw_cases, list) or not raw_cases:
        msg = "canary manifest 'case' must be a nonempty array of tables"
        raise _SelectionError(msg)

    cases: list[CanaryCase] = []
    for index, raw_case in enumerate(raw_cases):
        if not isinstance(raw_case, dict) or set(raw_case) != {
            "scenario",
            "resolution",
        }:
            msg = (
                f"canary manifest case {index} must contain exactly"
                " 'scenario' and 'resolution'"
            )
            raise _SelectionError(msg)
        scenario = raw_case["scenario"]
        resolution_raw = raw_case["resolution"]
        if not isinstance(scenario, str) or not scenario:
            msg = f"canary manifest case {index} has an invalid scenario"
            raise _SelectionError(msg)
        try:
            resolution = ResolutionStrategy(resolution_raw)
        except (TypeError, ValueError) as exc:
            valid = sorted(strategy.value for strategy in ResolutionStrategy)
            msg = (
                f"canary manifest case {index} resolution must be one of"
                f" {valid!r}, got {resolution_raw!r}"
            )
            raise _SelectionError(msg) from exc
        cases.append(CanaryCase(scenario, resolution))

    repeated = duplicates(case.scenario for case in cases)
    if repeated:
        msg = "canary manifest contains duplicate scenarios: " + ", ".join(repeated)
        raise _SelectionError(msg)
    return cases


def parse_canary_case(spec: str) -> CanaryCase:
    """Parse ``stem:name`` with an optional explicit ``@strategy`` suffix."""
    scenario, separator, resolution_raw = spec.rpartition("@")
    if not separator:
        return CanaryCase(spec, None)
    if not scenario or not resolution_raw:
        msg = f"invalid canary scenario selection {spec!r}"
        raise _SelectionError(msg)
    try:
        resolution = ResolutionStrategy(resolution_raw)
    except ValueError as exc:
        valid = sorted(strategy.value for strategy in ResolutionStrategy)
        msg = f"canary resolution must be one of {valid!r}, got {resolution_raw!r}"
        raise _SelectionError(msg) from exc
    return CanaryCase(scenario, resolution)


def _result_directory_label(value: str) -> str:
    """Validate a user-provided results-directory label."""
    if not is_portable_path_component(value):
        msg = f"commit label must use a portable ASCII filename, got {value!r}"
        raise argparse.ArgumentTypeError(msg)
    return value


def _result_directory(label: str) -> Path:
    """Return a direct, non-symlinked child of the configured results directory."""
    results_dir = RESULTS_DIR.resolve()
    candidate = RESULTS_DIR / label
    if candidate.is_symlink() or candidate.resolve().parent != results_dir:
        msg = f"results directory for {label!r} must be a direct child of RESULTS_DIR"
        raise _SelectionError(msg)
    return candidate


def _validate_selected_execution_fields(
    scenarios: list[tuple[CanaryCase, dict[str, object]]],
) -> None:
    """Validate marker, build, resolution, and host fields by phase."""
    marker_environments = [
        parse_target_marker_environment(case.scenario, scenario)
        for case, scenario in scenarios
    ]
    build_policy_overrides: list[dict[str, BuildPolicy]] = [
        parse_scenario_build_packages(case.scenario, scenario)
        for case, scenario in scenarios
    ]

    for (case, scenario), marker_environment, overrides in zip(
        scenarios,
        marker_environments,
        build_policy_overrides,
        strict=True,
    ):
        if parse_unsupported_reason(case.scenario, scenario) is None:
            validate_scenario_build_policy(
                case.scenario,
                marker_environment,
                overrides,
            )

    for (case, scenario), marker_environment in zip(
        scenarios,
        marker_environments,
        strict=True,
    ):
        scenario_resolution(
            scenario,
            scenario_name=case.scenario,
            override=case.resolution,
        )
        parse_requires_matching_host(case.scenario, scenario, marker_environment)

    for case, scenario in scenarios:
        if "unsupported_reason" not in scenario:
            scenario_python(case.scenario, scenario)
            scenario_cutoff(case.scenario, scenario)


def select_scenarios(cases: list[CanaryCase]) -> list[CanaryCase]:
    """Validate and return the requested case selectors."""
    _load_selection(cases)
    return cases


def _load_selection(
    cases: list[CanaryCase],
) -> list[tuple[CanaryCase, dict[str, object]]]:
    """Read and validate the definitions that will be executed."""
    if not cases:
        msg = "at least one scenario must be selected"
        raise _SelectionError(msg)

    missing: list[str] = []
    found_scenarios: list[tuple[CanaryCase, dict[str, object]]] = []
    for case in cases:
        scenario = find_scenario(case.scenario)
        if scenario is None:
            missing.append(case.scenario)
            continue
        found_scenarios.append((case, scenario))

    if missing:
        label = "scenario" if len(missing) == 1 else "scenarios"
        msg = f"{label} not found: {', '.join(repr(spec) for spec in missing)}"
        raise _SelectionError(msg)

    duplicate_labels = duplicates(case.label for case in cases)
    if duplicate_labels:
        msg = (
            "scenario names must be unique across selected files; duplicate(s): "
            + ", ".join(duplicate_labels)
        )
        raise _SelectionError(msg)

    # Check one field across the selection before moving to the next.
    field_validators = (
        validate_scenario_settings,
        parse_trust_unverified_sdist_deps,
        parse_scenario_requirement_strings,
        parse_vcs_require_pin,
        parse_vcs_policy,
        parse_vcs_allowed_schemes,
        parse_vcs_allowed_repos,
        parse_scenario_project_metadata,
    )
    for validate_field in field_validators:
        for case, scenario in found_scenarios:
            validate_field(case.scenario, scenario)

    parsed_indexes = [
        parse_scenario_indexes(case.scenario, scenario)
        for case, scenario in found_scenarios
    ]
    for (case, scenario), indexes in zip(
        found_scenarios,
        parsed_indexes,
        strict=True,
    ):
        parse_scenario_index_routes(case.scenario, scenario, indexes)
    _validate_selected_execution_fields(found_scenarios)
    return found_scenarios


def _checked_directory(parser: argparse.ArgumentParser, label: str) -> Path:
    try:
        directory = _result_directory(label)
    except (OSError, _SelectionError) as exc:
        parser.error(str(exc))

    return directory


def find_scenario(spec: str) -> dict[str, object] | None:
    """Find the first matching name, or read the selected file for stem:name."""
    selection = split_selector(spec)
    if selection is None:
        return _find_by_name(spec)

    stem, name = selection
    if retired := legacy_strategy(stem):
        canonical, resolution = retired
        replacement = f"{canonical}:{name}@{resolution}"
        msg = f"retired strategy-clone selector {spec!r}; use {replacement!r}"
        raise _SelectionError(msg)

    path = scenario_file(SCENARIOS_DIR, stem)
    if not path.is_file():
        return None

    data = load_path(path)
    return require_table(data[name], spec) if name in data else None


def _find_by_name(spec: str) -> dict[str, object] | None:
    matches: list[tuple[str, dict[str, object]]] = []
    entries = sorted(SCENARIOS_DIR.glob("*.toml"))
    clones = [
        entry.name for entry in entries if entry.stem.endswith(LEGACY_STRATEGY_SUFFIXES)
    ]
    if clones:
        msg = "legacy strategy-clone scenario files are not supported: " + ", ".join(
            clones
        )
        raise _SelectionError(msg)

    for entry in entries:
        if entry.stem.startswith("universal"):
            continue

        toml_file = scenario_file(SCENARIOS_DIR, entry.stem)
        data = load_path(toml_file)
        if spec in data:
            definition = require_table(data[spec], f"{toml_file.stem}:{spec}")
            matches.append((toml_file.stem, definition))

    if not matches:
        return None
    if len(matches) > 1:
        stems = ", ".join(stem for stem, _ in matches)
        print(
            f"  [ambiguous] {spec!r} is in {len(matches)} files ({stems}); "
            f"using {matches[0][0]}. Pin one with '{matches[0][0]}:{spec}'.",
            flush=True,
        )
    return matches[0][1]


def canary_v2_identity(
    case: CanaryCase,
    scenario: dict[str, object],
    resolution: ResolutionStrategy,
) -> CanaryV2Identity:
    """Build the contract-v2 identity for a canonical scenario."""
    if case.resolution is None:
        return CanaryV2Identity(case.scenario, scenario)

    definition = dict(scenario)
    definition.pop("resolution", None)
    if resolution is ResolutionStrategy.HIGHEST:
        return CanaryV2Identity(case.scenario, definition)

    # Preserve the clone TOMLs' field order in the serialized v2 input.
    definition = {"resolution": resolution.value, **definition}
    if ":" not in case.scenario:
        return CanaryV2Identity(case.scenario, definition)
    stem, name = case.scenario.split(":", 1)
    return CanaryV2Identity(f"{stem}-{resolution.value}:{name}", definition)


def _prepare_canary_execution(
    scenario: Mapping[str, object],
    *,
    scenario_name: str,
    resolution_override: ResolutionStrategy | None,
    host: BenchmarkHost | None,
) -> PreparedRun | str:
    """Prepare a canary on the same host for every repeat."""
    return prepare_for_host(
        scenario_name, scenario, resolution_override, host, WALL_TIMEOUT_S
    )


def _summarize_runs(runs: list[CanaryRun]) -> dict[str, str | float]:
    decisions = [run["decisions"] for run in runs]
    wall = [run["wall_time_seconds"] for run in runs]
    successes = sum(run["success"] for run in runs)

    return {
        "success_runs": f"{successes}/{len(runs)}",
        "median_decisions": int(statistics.median(decisions)),
        "median_distributions_seen": int(
            statistics.median(run["distributions_seen"] for run in runs)
        ),
        "median_metadata_fetched": int(
            statistics.median(run["metadata_fetched"] for run in runs)
        ),
        "median_packages": int(statistics.median(run["packages"] for run in runs)),
        "median_conflicts": int(statistics.median(run["conflicts"] for run in runs)),
        "median_backjumps": int(statistics.median(run["backjumps"] for run in runs)),
        "median_wall": round(statistics.median(wall), 2),
        "min_decisions": min(decisions),
        "max_decisions": max(decisions),
        "min_wall": round(min(wall), 2),
        "max_wall": round(max(wall), 2),
    }


def median_run(
    scenario: Mapping[str, object],
    runs: int,
    *,
    scenario_name: str = "canary",
    resolution_override: ResolutionStrategy | None = None,
    host: BenchmarkHost | None = None,
) -> tuple[list[CanaryRun], dict[str, str | float]]:
    """Prepare the target once and report every run, including failures."""
    reason = parse_unsupported_reason(scenario_name, scenario)
    if reason is not None:
        return [], {"skipped": reason}

    preparation = _prepare_canary_execution(
        scenario,
        scenario_name=scenario_name,
        resolution_override=resolution_override,
        host=host,
    )
    if isinstance(preparation, str):
        return [], {"skipped": preparation}

    runs_data = [run_one(**preparation) for _ in range(runs)]
    return runs_data, _summarize_runs(runs_data)


class _Arguments(argparse.Namespace):
    commit: str | None
    runs: int
    scenarios_list: Path | None
    scenario: list[str] | None


def _selected_cases(
    parser: argparse.ArgumentParser, args: _Arguments
) -> list[tuple[CanaryCase, dict[str, object]]]:
    specs = args.scenario
    if args.scenarios_list is not None:
        try:
            lines = args.scenarios_list.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            parser.error(
                f"cannot read scenario list {args.scenarios_list} ({exc.strerror})"
            )
        except UnicodeDecodeError:
            parser.error(f"scenario list {args.scenarios_list} contains invalid UTF-8")
        specs = [line.strip() for line in lines if line.strip()]

    try:
        cases = (
            load_canary_manifest()
            if specs is None
            else [parse_canary_case(spec) for spec in specs]
        )
        selected = _load_selection(cases)
    except (OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))

    return selected


def main(argv: list[str] | None = None) -> None:
    """Run the selected cases and save their report for one checkout."""
    parser = argparse.ArgumentParser(description="Run canary benchmark")
    parser.add_argument("--commit", type=_result_directory_label, default=None)
    parser.add_argument("--runs", type=int, default=3)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--scenario",
        action="append",
        help="Run only STEM:NAME, optionally with an explicit @STRATEGY",
    )
    selection.add_argument(
        "--scenarios-list", type=Path, help="File with one scenario per line"
    )
    args = parser.parse_args(argv, namespace=_Arguments())
    if args.runs < 1:
        parser.error("--runs must be at least 1")

    source = get_git_source_state()
    commit = args.commit or source["commit"] or "no-git"

    cases_to_run = _selected_cases(parser, args)
    host = BenchmarkHost.current(WALL_TIMEOUT_S)

    out_dir = _checked_directory(parser, commit)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        parser.error(
            f"cannot create canary results directory {out_dir} ({exc.strerror})"
        )

    print(f"\n=== Canary benchmark, commit={commit}, runs={args.runs} ===")
    print(
        f"{'scenario':<45} "
        f"{'success':>9} "
        f"{'med_dec':>8} "
        f"{'med_dist':>10} "
        f"{'med_wall':>10} "
        f"{'min_dec':>8} "
        f"{'max_dec':>8}"
    )
    print("-" * 110)

    summary_all: dict[str, CanaryRecord] = {}
    for case, scenario in cases_to_run:
        label = case.label
        resolution = scenario_resolution(
            scenario,
            scenario_name=label,
            override=case.resolution,
        )
        runs_data, summary = median_run(
            scenario,
            args.runs,
            scenario_name=label,
            resolution_override=resolution,
            host=host,
        )
        identity = canary_v2_identity(case, scenario, resolution)
        input_hash = scenario_input_hash(identity.scenario, identity.definition)
        settings = runs_data[0]["settings"] if runs_data else None
        summary_all[label] = {
            "contract_version": CANARY_CONTRACT_VERSION,
            "scenario": identity.scenario,
            "source": source,
            "input_hash": input_hash,
            "execution_hash": scenario_execution_hash(input_hash, settings),
            "input": identity.definition,
            "effective_settings": settings,
            "runs": runs_data,
            "summary": summary,
        }

        if "skipped" in summary:
            print(f"{label:<45} SKIPPED: {summary['skipped']}")
            continue

        print(
            f"{label:<45} "
            f"{summary['success_runs']:>9} "
            f"{summary['median_decisions']:>8} "
            f"{summary['median_distributions_seen']:>10} "
            f"{summary['median_wall']:>10} "
            f"{summary['min_decisions']:>8} "
            f"{summary['max_decisions']:>8}"
        )

    if get_git_source_state() != source:
        print(
            "The benchmark checkout changed. Rerun the canary from one revision.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    # The directory may have changed while the scenarios ran.
    out_file = _checked_directory(parser, commit) / f"canary_{int(time.time())}.json"
    with out_file.open("x", encoding="utf-8") as f:
        f.write(json.dumps(summary_all, indent=2) + "\n")
    print(f"\nResults: {out_file}")


if __name__ == "__main__":
    main()
