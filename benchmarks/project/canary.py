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
from collections import Counter
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nab_project.inputs import ResolveInputs
    from nab_provider.targets.model import ResolveTarget

    from ._shared.scenario import PreparedRun

from packaging.ranges import VersionRange

from nab_index.http.httpx import HttpxAsyncTransport
from nab_project.fetch.coordinator import FetchCoordinator
from nab_project.fetch.indexes import index_routes
from nab_project.toml_io import load_path, require_table
from nab_provider.errors import MissingExtraError, YankAdmissionRequiredError
from nab_provider.provider import (
    BuildPolicy,
    ResolutionStrategy,
    split_extra,
)
from nab_resolver.errors import ResolutionError
from nab_resolver.resolver import DEFAULT_MAX_ITERATIONS, Resolver

from ._shared.config import (
    YankStats,
    benchmark_index_settings,
    build_benchmark_provider,
    build_benchmark_resolver_inputs,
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
    retry_yanked_resolution,
    validate_scenario_build_policy,
    validate_scenario_settings,
)
from ._shared.host import (
    BenchmarkHost,
    BenchmarkTimeout,
    parse_requires_matching_host,
    parse_target_marker_environment,
)
from ._shared.paths import is_portable_path_component
from ._shared.scenario import (
    prepare_for_host,
    scenario_cutoff,
    scenario_python,
    scenario_resolution,
)
from ._shared.source import get_git_source_state

BENCHMARKS_DIR = Path(__file__).parent
SCENARIOS_DIR = BENCHMARKS_DIR / "scenarios"
RESULTS_DIR = BENCHMARKS_DIR / "canary_results"
CACHE_DIR = BENCHMARKS_DIR / "cache"
CANARY_MANIFEST = BENCHMARKS_DIR / "canary.toml"
CANARY_MANIFEST_SCHEMA = 1
_LEGACY_STRATEGY_SUFFIXES = ("-lowest", "-lowest-direct")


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


def scenario_input_hash(scenario_name: str, scenario: dict[str, object]) -> str:
    """Hash the selected source and its complete executable TOML definition."""
    encoded = json.dumps(
        {"scenario": scenario_name, "definition": scenario},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def scenario_execution_hash(
    input_hash: str,
    effective_settings: dict | None,
) -> str:
    """Hash the source input together with the effective host-dependent policy."""
    encoded = json.dumps(
        {"input_hash": input_hash, "effective_settings": effective_settings},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _target_manifest(target: ResolveTarget) -> dict[str, object]:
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


def run_one(
    requirements: dict[str, VersionRange],
    constraints: dict[str, VersionRange] | None,
    *,
    config: ResolveInputs,
    target: ResolveTarget,
    host: BenchmarkHost,
) -> dict:
    direct_packages = direct_packages_from_requirements(requirements)
    inputs = build_benchmark_resolver_inputs(requirements, constraints)
    with FetchCoordinator(
        HttpxAsyncTransport(),
        indexes=list(config.indexes),
        cache_dir=CACHE_DIR,
        index_routes=index_routes(config),
    ) as coordinator:
        provider = build_benchmark_provider(
            coordinator,
            config=config,
            target=target,
            inputs=inputs,
        )
        resolver = Resolver(
            provider,
            range_type=VersionRange,
            root_version="0",
            format_range=provider.format_range,
        )

        yanked_stats = YankStats()
        start = time.monotonic()
        try:
            with host.wall_timeout():
                try:
                    raw = resolver.resolve(
                        inputs.requirements,
                        constraints=inputs.constraints,
                    )
                except (
                    ResolutionError,
                    MissingExtraError,
                    YankAdmissionRequiredError,
                ) as exc:
                    raw, provider = retry_yanked_resolution(
                        provider,
                        resolver,
                        partial(
                            build_benchmark_provider,
                            coordinator,
                            config=config,
                            target=target,
                            inputs=inputs,
                        ),
                        inputs,
                        exc,
                        yanked_stats,
                    )
            elapsed = time.monotonic() - start
            result = {k: v for k, v in raw.items() if split_extra(k)[1] is None}
            success = True
            error = None
            packages = len(result)
        except (BenchmarkTimeout, Exception) as exc:
            elapsed = time.monotonic() - start
            success = False
            error = f"{type(exc).__name__}: {exc}"
            packages = 0

        rs = resolver.stats
        ps = provider.stats
        return {
            "settings": {
                "resolution": config.resolution.value,
                "dist_policy": config.dist_policy.value,
                "build_policy": config.build_policy.value,
                "trust_unverified_sdist_deps": config.trust_unverified_sdist_deps,
                "max_iterations": DEFAULT_MAX_ITERATIONS,
                "wall_timeout_seconds": host.wall_timeout_seconds,
                "runtime": _runtime_manifest(host),
                "direct_packages": sorted(direct_packages),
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
            },
            "success": success,
            "error": error,
            "yanked_proxy_rounds": yanked_stats.rounds,
            "decisions": rs.decisions,
            "conflicts": rs.conflicts,
            "backjumps": rs.backjumps,
            "restarts": rs.restarts,
            "incompatibilities_learned": rs.incompatibilities_learned,
            "metadata_fetched": ps.metadata_fetched,
            "distributions_seen": ps.distributions_seen,
            "look_ahead_rejections": ps.look_ahead_rejections,
            "packages": packages,
            "wall_time_seconds": round(elapsed, 3),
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
    seen_scenarios: set[str] = set()
    duplicate_scenarios: set[str] = set()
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
        if scenario in seen_scenarios:
            duplicate_scenarios.add(scenario)
        seen_scenarios.add(scenario)
    if duplicate_scenarios:
        msg = "canary manifest contains duplicate scenarios: " + ", ".join(
            sorted(duplicate_scenarios)
        )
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


def _retired_selector_replacement(spec: str) -> str | None:
    """Translate a deleted clone selector to its current form."""
    if ":" not in spec:
        return None
    stem, name = spec.split(":", 1)
    for suffix, resolution in (
        ("-lowest-direct", ResolutionStrategy.LOWEST_DIRECT),
        ("-lowest", ResolutionStrategy.LOWEST),
    ):
        if stem.endswith(suffix):
            canonical_stem = stem.removesuffix(suffix)
            return f"{canonical_stem}:{name}@{resolution.value}"
    return None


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


def _scenario_file(toml_stem: str) -> Path:
    """Return a top-level TOML path contained by the scenarios directory."""
    if not is_portable_path_component(toml_stem):
        msg = (
            f"scenario file stem must use a portable ASCII filename, got {toml_stem!r}"
        )
        raise _SelectionError(msg)
    scenarios_dir = SCENARIOS_DIR.resolve()
    toml_path = (scenarios_dir / f"{toml_stem}.toml").resolve()
    if not toml_path.is_relative_to(scenarios_dir):
        msg = f"scenario file {toml_stem!r} resolves outside SCENARIOS_DIR"
        raise _SelectionError(msg)
    return toml_path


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

    counts = Counter(case.label for case in cases)
    duplicate_labels = sorted(label for label, count in counts.items() if count > 1)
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


def _parse_scenario_selection(
    parser: argparse.ArgumentParser,
    specs: list[str],
) -> list[tuple[CanaryCase, dict[str, object]]]:
    try:
        return _load_selection([parse_canary_case(spec) for spec in specs])
    except (TypeError, ValueError) as exc:
        parser.error(str(exc))


def _parse_default_selection(
    parser: argparse.ArgumentParser,
) -> list[tuple[CanaryCase, dict[str, object]]]:
    try:
        return _load_selection(load_canary_manifest())
    except (TypeError, ValueError) as exc:
        parser.error(str(exc))


def _check_result_directory(
    parser: argparse.ArgumentParser,
    label: str,
) -> None:
    try:
        _result_directory(label)
    except _SelectionError as exc:
        parser.error(str(exc))


def _summary_path(parser: argparse.ArgumentParser, label: str) -> Path:
    try:
        out_dir = _result_directory(label)
    except _SelectionError as exc:
        parser.error(str(exc))
    return out_dir / f"canary_{int(time.time())}.json"


def find_scenario(spec: str) -> dict[str, object] | None:
    """Locate a canonical scenario by name or qualified ``stem:name``."""
    replacement = _retired_selector_replacement(spec)
    if replacement is not None:
        msg = f"retired strategy-clone selector {spec!r}; use {replacement!r}"
        raise _SelectionError(msg)
    if ":" in spec:
        if (
            len(spec) >= 3
            and spec[0].isalpha()
            and spec[1] == ":"
            and spec[2] in {"/", "\\"}
        ):
            msg = f"scenario file stem must use a portable ASCII filename, got {spec!r}"
            raise _SelectionError(msg)
        toml_stem, name = spec.split(":", 1)
        toml_path = _scenario_file(toml_stem)
        if not toml_path.is_file():
            return None

        data = load_path(toml_path)
        return require_table(data[name], spec) if name in data else None

    matches: list[tuple[str, dict[str, object]]] = []
    entries = sorted(SCENARIOS_DIR.glob("*.toml"))
    clones = [
        entry.name
        for entry in entries
        if entry.stem.endswith(_LEGACY_STRATEGY_SUFFIXES)
    ]
    if clones:
        msg = "legacy strategy-clone scenario files are not supported: " + ", ".join(
            clones
        )
        raise _SelectionError(msg)
    for entry in entries:
        if entry.stem.startswith("universal"):
            continue
        toml_file = _scenario_file(entry.stem)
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


def _median_metric(runs_data: list[dict], key: str) -> float:
    values = [run[key] for run in runs_data if isinstance(run.get(key), (int, float))]
    return statistics.median(values) if values else 0


def _summarize_runs(runs_data: list[dict]) -> dict[str, object]:
    successes = sum(1 for run in runs_data if run["success"])
    return {
        "success_runs": f"{successes}/{len(runs_data)}",
        "median_decisions": int(_median_metric(runs_data, "decisions")),
        "median_distributions_seen": int(
            _median_metric(runs_data, "distributions_seen")
        ),
        "median_metadata_fetched": int(_median_metric(runs_data, "metadata_fetched")),
        "median_packages": int(_median_metric(runs_data, "packages")),
        "median_conflicts": int(_median_metric(runs_data, "conflicts")),
        "median_backjumps": int(_median_metric(runs_data, "backjumps")),
        "median_wall": round(_median_metric(runs_data, "wall_time_seconds"), 2),
        "min_decisions": min(run["decisions"] for run in runs_data),
        "max_decisions": max(run["decisions"] for run in runs_data),
        "min_wall": round(min(run["wall_time_seconds"] for run in runs_data), 2),
        "max_wall": round(max(run["wall_time_seconds"] for run in runs_data), 2),
    }


def median_run(
    scenario: Mapping[str, object],
    runs: int,
    *,
    scenario_name: str = "canary",
    resolution_override: ResolutionStrategy | None = None,
    host: BenchmarkHost | None = None,
) -> tuple[list[dict], dict]:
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


def main(argv: list[str] | None = None) -> None:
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
    cases_to_run: list[tuple[CanaryCase, dict[str, object]]]
    if args.scenarios_list is not None:
        try:
            lines = args.scenarios_list.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            parser.error(
                f"cannot read scenario list {args.scenarios_list} ({exc.strerror})"
            )
        except UnicodeDecodeError:
            parser.error(f"scenario list {args.scenarios_list} contains invalid UTF-8")
        cases_to_run = _parse_scenario_selection(
            parser, [line.strip() for line in lines if line.strip()]
        )
    elif args.scenario:
        cases_to_run = _parse_scenario_selection(parser, args.scenario)
    else:
        cases_to_run = _parse_default_selection(parser)

    host = BenchmarkHost.current(WALL_TIMEOUT_S)

    out_dir = RESULTS_DIR / commit
    out_dir.mkdir(parents=True, exist_ok=True)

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
    _check_result_directory(parser, commit)

    summary_all: dict[str, dict] = {}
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
        effective_settings = runs_data[0]["settings"] if runs_data else None
        summary_all[label] = {
            "contract_version": CANARY_CONTRACT_VERSION,
            "scenario": identity.scenario,
            "source": source,
            "input_hash": input_hash,
            "execution_hash": scenario_execution_hash(
                input_hash,
                effective_settings,
            ),
            "input": identity.definition,
            "effective_settings": effective_settings,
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

    out_file = _summary_path(parser, commit)
    with out_file.open("x", encoding="utf-8") as f:
        f.write(json.dumps(summary_all, indent=2) + "\n")
    print(f"\nResults: {out_file}")


if __name__ == "__main__":
    main()
