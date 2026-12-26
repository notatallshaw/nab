"""Run resolution scenarios against nab-project and record statistics.

Calls nab-project's Python API directly (no subprocess). Each scenario
uses Provider + Resolver and the production yank-admission search when needed.
Solver counters and provider I/O metrics are saved as JSON.

Usage:
    python -m benchmarks.project.scenarios [--commit LABEL] [--force]
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import TypeGuard

    from nab_project.inputs import ResolveInputs
    from nab_provider.targets.model import ResolveTarget

    from ._shared.config import BenchmarkRequirements
    from ._shared.scenario import ScenarioSettings
    from ._shared.standard_result import (
        StandardContract,
        StandardDirectory,
        StandardProgress,
        StandardResult,
        StandardRun,
    )

from packaging.utils import canonicalize_name

from nab_project.toml_io import load_path, require_table
from nab_provider.provider import (
    BuildPolicy,
    DistPolicy,
    ResolutionStrategy,
)
from nab_provider.sources.vcs_admission import VcsPolicy
from nab_resolver.resolver import DEFAULT_MAX_ITERATIONS

from ._shared.config import (
    DEFAULT_INDEXES,
    DEFAULT_SCENARIO_TRUST_UNVERIFIED_SDIST_DEPS,
    benchmark_index_settings,
    parse_unsupported_reason,
)
from ._shared.host import (
    HOST_TAG_MISMATCH_REASON,
    BenchmarkHost,
    parse_requires_matching_host,
    parse_target_marker_environment,
)
from ._shared.json import json_sha256, read_benchmark_json
from ._shared.paths import (
    LEGACY_STRATEGY_SUFFIXES,
    duplicates,
    legacy_strategy,
    result_directory_label,
)
from ._shared.scenario import parse_settings, prepare_run, scenario_python
from ._shared.solve import solve
from ._shared.source import (
    SourceState,
    get_git_commit,
    get_git_source_state,
    same_clean_source,
)
from ._shared.standard_result import (
    MANIFEST_FIELDS,
    execution_directory,
    is_exact_partition,
    standard_directory,
    valid_outcome,
    valid_result_stem,
    valid_scenario_name,
    valid_statistics,
)
from ._shared.standard_result import MANIFEST_FILENAME as STANDARD_MANIFEST_FILENAME
from ._shared.standard_result import MANIFEST_SCHEMA as STANDARD_MANIFEST_SCHEMA

BENCHMARKS_DIR = Path(__file__).parent
SCENARIOS_DIR = BENCHMARKS_DIR / "scenarios"
RESULTS_DIR = BENCHMARKS_DIR / "results"
_INAPPLICABLE_KEY_PREVIEW = 8
STANDARD_STRATEGIES = (
    ResolutionStrategy.HIGHEST,
    ResolutionStrategy.LOWEST,
    ResolutionStrategy.LOWEST_DIRECT,
)


def _result_directory(label: str) -> Path:
    """Return a direct, non-symlinked child of the results directory."""
    if RESULTS_DIR.is_symlink() or (RESULTS_DIR.exists() and not RESULTS_DIR.is_dir()):
        msg = f"RESULTS_DIR must be a real directory: {RESULTS_DIR}"
        raise ValueError(msg)
    results_dir = RESULTS_DIR.resolve()
    candidate = RESULTS_DIR / label
    if (
        candidate.is_symlink()
        or (candidate.exists() and not candidate.is_dir())
        or candidate.resolve().parent != results_dir
    ):
        msg = f"results directory for {label!r} must be a direct, real directory"
        raise ValueError(msg)
    return candidate


def _expected_parent(key: str) -> str:
    """Return the directory of a canonical two-component result key."""
    stem, _, filename = key.partition("/")
    if (
        valid_result_stem(stem)
        and filename.endswith(".json")
        and valid_scenario_name(filename.removesuffix(".json"))
    ):
        return stem

    msg = f"unsafe expected standard result key: {key!r}"
    raise ValueError(msg)


def _expected_parents(expected_result_keys: list[str]) -> dict[str, str]:
    """Check the planned paths against one another before inspecting the disk."""
    expected_parents: dict[str, str] = {}
    expected_keys: dict[str, str] = {}
    for key in expected_result_keys:
        parent = _expected_parent(key)
        folded_key = key.casefold()
        if folded_key in expected_keys:
            msg = (
                "expected standard result keys collide on case-insensitive "
                f"filesystems: {expected_keys[folded_key]!r}, {key!r}"
            )
            raise ValueError(msg)

        expected_keys[folded_key] = key

        folded = parent.casefold()
        previous = expected_parents.setdefault(folded, parent)
        if previous != parent:
            msg = (
                "expected standard result directories collide on "
                f"case-insensitive filesystems: {previous!r}, {parent!r}"
            )
            raise ValueError(msg)

    return expected_parents


def _preflight_standard_result_parents(
    tree: StandardDirectory, expected_result_keys: list[str]
) -> None:
    """Match each planned directory against the actual top-level names."""
    top_level: dict[str, list[str]] = {}
    for path in [*tree.files, *tree.directories]:
        if path.parent == tree.root:
            top_level.setdefault(path.name.casefold(), []).append(path.name)

    directory_paths = set(tree.directories)
    for folded, expected in _expected_parents(expected_result_keys).items():
        aliases = sorted(top_level.get(folded, []))
        if len(aliases) > 1:
            msg = (
                "result namespace contains case-insensitive path collisions: "
                + ", ".join(aliases)
            )
            raise ValueError(msg)
        if not aliases:
            continue
        actual = aliases[0]
        if actual != expected:
            msg = (
                f"expected standard result directory {expected!r} has "
                f"non-portable casing: {actual!r}"
            )
            raise ValueError(msg)

        path = tree.root / actual
        if path not in directory_paths:
            msg = f"expected standard result parent must be a directory: {path}"
            raise ValueError(msg)


def _is_json_object(value: object) -> TypeGuard[dict[str, object]]:
    return type(value) is dict and all(type(key) is str for key in value)


def _strict_json_equal(
    left: object,
    right: object,
) -> bool:
    """Compare JSON values without Python's bool/int or int/float coercions."""
    if _is_json_object(left) and _is_json_object(right):
        return left.keys() == right.keys() and all(
            _strict_json_equal(value, right[key]) for key, value in left.items()
        )
    if type(left) is list and type(right) is list:
        return len(left) == len(right) and all(
            _strict_json_equal(left_item, right_item)
            for left_item, right_item in zip(left, right, strict=True)
        )
    if type(left) is float and type(right) is float:
        return math.isfinite(left) and math.isfinite(right) and left == right
    if left is None or type(left) in {str, int, bool}:
        return type(left) is type(right) and left == right
    return False


def standard_scenario_files() -> list[Path]:
    """Return canonical single-environment scenarios and reject strategy clones."""
    all_files = sorted(SCENARIOS_DIR.glob("*.toml"))
    standard_files = [
        path for path in all_files if not path.stem.casefold().startswith("universal")
    ]
    invalid = [
        path.name
        for path in standard_files
        if path.is_symlink()
        or not path.is_file()
        or path.resolve().parent != SCENARIOS_DIR.resolve()
        or not valid_result_stem(path.stem)
    ]
    if invalid:
        msg = "scenario files must be real top-level portable paths: " + ", ".join(
            invalid
        )
        raise ValueError(msg)
    clones = [
        path.name
        for path in standard_files
        if path.stem.casefold().endswith(LEGACY_STRATEGY_SUFFIXES)
    ]
    if clones:
        msg = "legacy strategy-clone scenario files are not supported: " + ", ".join(
            clones
        )
        raise ValueError(msg)

    collisions = duplicates(path.stem.casefold() for path in standard_files)
    if collisions:
        msg = (
            "scenario file stems collide on case-insensitive filesystems: "
            + ", ".join(collisions)
        )
        raise ValueError(msg)

    return standard_files


class StandardScenario(NamedTuple):
    """One canonical single-environment scenario definition."""

    toml_stem: str
    name: str
    definition: dict[str, object]

    @property
    def logical_key(self) -> str:
        """Return the stable corpus key independent of execution strategy."""
        return f"{self.toml_stem}:{self.name}"


class StandardExecution(NamedTuple):
    """One scenario and resolution strategy selected for execution."""

    scenario: StandardScenario
    strategy: ResolutionStrategy

    @property
    def result_stem(self) -> str:
        """Return the strategy-specific result-directory stem."""
        return execution_directory(self.scenario.toml_stem, self.strategy.value)

    @property
    def result_key(self) -> str:
        """Return the result path relative to a labeled run directory."""
        return f"{self.result_stem}/{self.scenario.name}.json"


class StandardRunPlan(NamedTuple):
    """The admitted executions and host-inapplicable scenarios for one run."""

    rows: list[StandardScenario]
    strategies: tuple[ResolutionStrategy, ...]
    executions: list[StandardExecution]
    targets_by_logical_key: dict[str, ResolveTarget]
    unsupported: list[StandardScenario]
    inapplicable: list[StandardScenario]

    @property
    def inapplicable_logical_keys(self) -> list[str]:
        """Return the keys of scenarios that require another host."""
        return sorted(row.logical_key for row in self.inapplicable)


def _standard_result_path(
    output_dir: Path,
    execution: StandardExecution,
) -> Path:
    """Return one safe regular result path inside *output_dir*."""
    if not valid_result_stem(execution.result_stem) or not valid_scenario_name(
        execution.scenario.name
    ):
        msg = f"unsafe standard result key: {execution.result_key!r}"
        raise ValueError(msg)
    if output_dir.is_symlink() or (output_dir.exists() and not output_dir.is_dir()):
        msg = f"result namespace must be a real directory: {output_dir}"
        raise ValueError(msg)
    resolved_output_dir = output_dir.resolve()
    result_dir = output_dir / execution.result_stem
    if (
        result_dir.is_symlink()
        or (result_dir.exists() and not result_dir.is_dir())
        or result_dir.resolve().parent != resolved_output_dir
    ):
        msg = f"result directory must be a direct, real child: {result_dir}"
        raise ValueError(msg)
    output_path = result_dir / f"{execution.scenario.name}.json"
    if (
        output_path.is_symlink()
        or (output_path.exists() and not output_path.is_file())
        or output_path.resolve().parent != result_dir.resolve()
    ):
        msg = (
            "result path must be a regular file inside its scenario directory: "
            f"{output_path}"
        )
        raise ValueError(msg)
    return output_path


class PreparedStandardExecution(NamedTuple):
    """Validated inputs shared by cache validation and actual resolution."""

    requirement_strings: list[str]
    constraint_strings: list[str]
    config: ResolveInputs
    target: ResolveTarget
    expected_input: dict[str, object]


def load_standard_corpus(files: list[Path]) -> list[StandardScenario]:
    """Load canonical scenarios from *files* in stable declaration order."""
    stem_collisions = duplicates(path.stem.casefold() for path in files)
    if stem_collisions:
        msg = (
            "scenario file stems collide on case-insensitive filesystems: "
            + ", ".join(stem_collisions)
        )
        raise ValueError(msg)
    rows: list[StandardScenario] = []
    for path in files:
        generated_stems = (
            execution_directory(path.stem, strategy.value)
            for strategy in STANDARD_STRATEGIES
        )
        if any(not valid_result_stem(stem) for stem in generated_stems):
            msg = f"scenario file stem must be a portable ASCII filename: {path.stem!r}"
            raise ValueError(msg)

        scenarios = {
            name: require_table(value, f"{path.stem}:{name}")
            for name, value in load_path(path).items()
        }
        invalid_names = sorted(
            name for name in scenarios if not valid_scenario_name(name)
        )
        if invalid_names:
            msg = f"{path.name} has non-portable scenario name(s): " + ", ".join(
                repr(name) for name in invalid_names
            )
            raise ValueError(msg)

        name_collisions = duplicates(name.casefold() for name in scenarios)
        if name_collisions:
            msg = (
                f"{path.name} has case-insensitive scenario-name collisions: "
                + ", ".join(name_collisions)
            )
            raise ValueError(msg)

        declared = sorted(
            name for name, definition in scenarios.items() if "resolution" in definition
        )
        if declared:
            msg = (
                f"{path.name} declares resolution policy for canonical scenario(s): "
                + ", ".join(declared)
            )
            raise ValueError(msg)
        rows.extend(
            StandardScenario(path.stem, name, definition)
            for name, definition in scenarios.items()
        )

    # Preflight the whole corpus before selecting files or creating results.
    for row in rows:
        settings = parse_settings(row.logical_key, row.definition)
        parse_requires_matching_host(row.name, row.definition, settings.markers)
        if "unsupported_reason" not in row.definition:
            scenario_python(row.logical_key, row.definition)

    return rows


def standard_corpus_hash(rows: list[StandardScenario]) -> str:
    """Hash every parsed canonical definition and its stable logical key."""
    return json_sha256({row.logical_key: row.definition for row in rows})


def standard_run_plan(
    rows: list[StandardScenario],
    strategies: tuple[ResolutionStrategy, ...],
    host: BenchmarkHost,
) -> StandardRunPlan:
    """Plan each scenario once, then expand admitted targets by strategy."""
    targets: dict[str, ResolveTarget] = {}
    unsupported: list[StandardScenario] = []
    inapplicable: list[StandardScenario] = []
    for row in rows:
        if parse_unsupported_reason(row.logical_key, row.definition) is not None:
            unsupported.append(row)
            continue

        marker_environment = parse_target_marker_environment(row.name, row.definition)
        requires_matching_host = parse_requires_matching_host(
            row.name,
            row.definition,
            marker_environment,
        )
        admission = host.target_for(
            scenario_python(row.name, row.definition),
            marker_environment,
            requires_matching_host=requires_matching_host,
        )
        if admission.target is None:
            inapplicable.append(row)
            continue
        targets[row.logical_key] = admission.target

    executions = [
        StandardExecution(row, strategy)
        for strategy in strategies
        for row in rows
        if row.logical_key in targets
    ]
    return StandardRunPlan(
        rows, strategies, executions, targets, unsupported, inapplicable
    )


def _report_host_inapplicable(logical_keys: list[str]) -> None:
    """Print a bounded summary of scenarios this host cannot run faithfully."""
    if not logical_keys:
        return
    count = len(logical_keys)
    noun = "scenario" if count == 1 else "scenarios"
    print(f"Host-inapplicable: {count} {noun}; {HOST_TAG_MISMATCH_REASON}.")
    print("  " + ", ".join(logical_keys[:_INAPPLICABLE_KEY_PREVIEW]))
    remaining = count - _INAPPLICABLE_KEY_PREVIEW
    if remaining > 0:
        print(
            f"  ... {remaining} more; exact keys are in {STANDARD_MANIFEST_FILENAME}."
        )


def standard_execution_keys(
    rows: list[StandardScenario],
    strategies: tuple[ResolutionStrategy, ...],
) -> list[str]:
    """Return every logical execution key, including declared unsupported rows."""
    return sorted(
        StandardExecution(row, strategy).result_key
        for strategy in strategies
        for row in rows
    )


def _requires_matching_host_logical_keys(rows: list[StandardScenario]) -> list[str]:
    """Return scenarios whose target must match the physical host."""
    required: list[str] = []
    for row in rows:
        marker_environment = parse_target_marker_environment(row.name, row.definition)
        if parse_requires_matching_host(
            row.name,
            row.definition,
            marker_environment,
        ):
            required.append(row.logical_key)
    return sorted(required)


SCENARIO_WALL_TIMEOUT_SECONDS = 120


def standard_benchmark_settings(host: BenchmarkHost) -> dict[str, object]:
    """Return the global settings shared by every standard result."""
    return {
        "dist_policy": DistPolicy.WHEEL_OR_SDIST.value,
        "build_policy": BuildPolicy.NEVER.value,
        "trust_unverified_sdist_deps_default": (
            DEFAULT_SCENARIO_TRUST_UNVERIFIED_SDIST_DEPS
        ),
        "max_iterations": DEFAULT_MAX_ITERATIONS,
        "wall_timeout_seconds": host.wall_timeout_seconds,
        "host": host.identity(),
    }


def _standard_result_data_valid(
    data: object,
    expected_input: dict[str, object],
) -> bool:
    if not isinstance(data, dict) or set(data) != {"input", "result", "stats"}:
        return False
    if not _strict_json_equal(data.get("input"), expected_input):
        return False
    outcome = data["result"]
    return valid_outcome(outcome) and valid_statistics(
        data["stats"], len(outcome["pins"])
    )


def _completed_standard_executions(
    output_dir: Path,
    executions: list[StandardExecution],
    prepared_executions: Mapping[str, PreparedStandardExecution],
) -> list[str]:
    completed: list[str] = []
    for execution in executions:
        path = output_dir / execution.result_key
        try:
            data = read_benchmark_json(path)
        except (OSError, ValueError):
            continue
        prepared = prepared_executions[execution.result_key]
        if _standard_result_data_valid(data, prepared.expected_input):
            completed.append(execution.result_key)
    return sorted(completed)


def standard_manifest_contract(
    *,
    commit: str,
    mode: str,
    all_rows: list[StandardScenario],
    corpus_files: list[str],
    selected_files: list[str],
    corpus_hash: str,
    plan: StandardRunPlan,
    settings: dict[str, object],
) -> StandardContract:
    """Return the immutable identity of one standard benchmark run."""
    return {
        "benchmark_schema": STANDARD_MANIFEST_SCHEMA,
        "commit": commit,
        "mode": mode,
        "strategies": [strategy.value for strategy in plan.strategies],
        "settings": settings,
        "corpus_hash": corpus_hash,
        "corpus_files": sorted(corpus_files),
        "selected_files": sorted(selected_files),
        "available_logical_keys": sorted(row.logical_key for row in all_rows),
        "selected_logical_keys": sorted(row.logical_key for row in plan.rows),
        "unsupported_logical_keys": sorted(row.logical_key for row in plan.unsupported),
        "requires_matching_host_logical_keys": (
            _requires_matching_host_logical_keys(plan.rows)
        ),
        "inapplicable_logical_keys": plan.inapplicable_logical_keys,
        "available_execution_keys": standard_execution_keys(all_rows, plan.strategies),
        "selected_execution_keys": standard_execution_keys(plan.rows, plan.strategies),
        "unsupported_execution_keys": standard_execution_keys(
            plan.unsupported, plan.strategies
        ),
    }


def _standard_manifest_matches_contract(
    data: object,
    contract: Mapping[str, object],
) -> bool:
    """Return whether an existing manifest owns this exact run namespace."""
    return (
        isinstance(data, dict)
        and frozenset(data) == MANIFEST_FIELDS
        and all(
            key in data and _strict_json_equal(data[key], value)
            for key, value in contract.items()
        )
    )


def _clear_standard_result_namespace(
    paths: list[Path],
    directories: list[Path],
) -> None:
    """Remove standard JSON results and now-empty standard directories."""
    for path in paths:
        path.unlink()
    for directory in sorted(
        directories,
        key=lambda path: len(path.parts),
        reverse=True,
    ):
        if any(directory.iterdir()):
            continue
        directory.rmdir()


def prepare_standard_result_namespace(
    output_dir: Path,
    contract: Mapping[str, object],
    expected_result_keys: list[str],
    *,
    force: bool,
) -> None:
    """Validate or safely clear the standard result namespace for one run."""
    tree = standard_directory(output_dir)
    _preflight_standard_result_parents(tree, expected_result_keys)

    paths = tree.json_files
    if force:
        _clear_standard_result_namespace(paths, tree.directories)
        return
    if not paths:
        return

    manifest_path = output_dir / STANDARD_MANIFEST_FILENAME
    if manifest_path not in paths:
        msg = (
            f"existing standard results in {output_dir} have no owning manifest; "
            "use --force or a new --commit label"
        )
        raise ValueError(msg)
    try:
        manifest = read_benchmark_json(manifest_path)
    except (OSError, ValueError) as exc:
        msg = (
            f"existing standard manifest is unreadable: {manifest_path}; "
            "use --force or a new --commit label"
        )
        raise ValueError(msg) from exc
    if not _standard_manifest_matches_contract(manifest, contract):
        msg = (
            f"existing standard manifest does not match this run: {manifest_path}; "
            "use --force or a new --commit label"
        )
        raise ValueError(msg)

    unexpected = sorted(set(tree.execution_keys).difference(expected_result_keys))
    if unexpected:
        msg = (
            f"existing standard result namespace contains stale files: "
            f"{', '.join(unexpected)}; use --force or a new --commit label"
        )
        raise ValueError(msg)


def write_standard_manifest(
    path: Path,
    *,
    contract: StandardContract,
    source_start: SourceState,
    plan: StandardRunPlan,
    prepared_executions: Mapping[str, PreparedStandardExecution],
    source_end: SourceState | None = None,
) -> bool:
    """Record progress and require every admitted execution for a complete run."""
    completed = _completed_standard_executions(
        path.parent, plan.executions, prepared_executions
    )
    finished = set(completed)

    # A scenario finishes only once every requested strategy has a valid result.
    logical = sorted(
        row.logical_key
        for row in plan.rows
        if row.logical_key in plan.targets_by_logical_key
        and all(
            StandardExecution(row, strategy).result_key in finished
            for strategy in plan.strategies
        )
    )
    files = standard_directory(path.parent).execution_keys
    complete = (
        same_clean_source(source_start, source_end)
        and files == completed == sorted(item.result_key for item in plan.executions)
        and is_exact_partition(
            contract["selected_logical_keys"],
            logical,
            contract["unsupported_logical_keys"],
            contract["inapplicable_logical_keys"],
        )
        and is_exact_partition(
            contract["selected_execution_keys"],
            completed,
            contract["unsupported_execution_keys"],
            standard_execution_keys(plan.inapplicable, plan.strategies),
        )
    )

    progress: StandardProgress = {
        "source_start": source_start,
        "source_end": source_end,
        "completed_logical_keys": logical,
        "completed_execution_keys": completed,
        "file_execution_keys": files,
        "complete": complete,
    }
    manifest = {**contract, **progress}
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return complete


def resolve_scenario(
    requirements: BenchmarkRequirements,
    constraints: BenchmarkRequirements | None = None,
    *,
    config: ResolveInputs,
    target: ResolveTarget,
    host: BenchmarkHost,
) -> StandardRun:
    """Resolve requirements and collect statistics for one run."""
    observed = solve(requirements, constraints, config, target, host)
    ordered: list[tuple[str, str]] = sorted(
        (canonicalize_name(name), str(version)) for name, version in observed.packages()
    )
    pins = dict(ordered)
    search = observed.search
    provider = observed.provider

    return {
        "result": {
            "success": observed.error is None,
            "error": observed.error,
            "pins": pins,
        },
        "stats": {
            "yanked_proxy_rounds": observed.yanked_proxy_rounds,
            "rounds": search.rounds,
            "decisions": search.decisions,
            "conflicts": search.conflicts,
            "derivations": search.derivations,
            "backjumps": search.backjumps,
            "restarts": search.restarts,
            "incompatibilities_learned": search.incompatibilities_learned,
            "listings_fetched": provider.listings_fetched,
            "metadata_fetched": provider.metadata_fetched,
            "sdist_pkg_info_fetched": provider.sdist_pkg_info_fetched,
            "distributions_seen": provider.distributions_seen,
            "wheels_seen": provider.wheels_seen,
            "sdists_seen": provider.sdists_seen,
            "excluded_by_python": provider.excluded_by_python,
            "excluded_by_time": provider.excluded_by_time,
            "excluded_by_dist_policy": provider.excluded_by_dist_policy,
            "excluded_by_build_policy": provider.excluded_by_build_policy,
            "sdist_pyproject_fallbacks": provider.sdist_pyproject_fallbacks,
            "get_dependencies_calls": provider.get_dependencies_calls,
            "choose_version_calls": provider.choose_version_calls,
            "prioritize_calls": provider.prioritize_calls,
            "look_ahead_rejections": provider.look_ahead_rejections,
            "packages_resolved": len(pins),
            "wall_time_seconds": observed.wall_time_seconds,
        },
    }


def _expected_input(
    commit: str,
    settings: ScenarioSettings,
    requirements: list[str],
    row: StandardScenario,
) -> dict[str, object]:
    """Keep the declared names and timestamps in the result."""
    expected: dict[str, object] = {
        "commit": commit,
        "python_version": scenario_python(row.name, row.definition),
        "requirements": requirements,
    }
    if settings.roots.constraints:
        expected["constraints"] = settings.roots.constraints
    if settings.cutoff:
        expected["datetime"] = settings.cutoff
    if settings.project.project_name:
        expected["project_name"] = settings.project.project_name
        expected["project_extras"] = settings.project.project_extras

    vcs = settings.vcs
    if vcs.policy is not VcsPolicy.BLOCK:
        expected["vcs_policy"] = vcs.policy.value
        expected["vcs_allowed_schemes"] = sorted(vcs.allowed_schemes)
        expected["vcs_allowed_repos"] = list(vcs.allowed_repos)
        expected["vcs_require_pin"] = vcs.require_pin

    if settings.markers:
        expected["marker_environment"] = dict(sorted(settings.markers.items()))
    if tuple(settings.indexes) != DEFAULT_INDEXES:
        expected["indexes"] = benchmark_index_settings(settings.indexes)
    if settings.routes:
        expected["index_routes"] = [
            {"name": name, "index": index} for name, index in settings.routes.items()
        ]
    if settings.builds:
        expected["build_packages"] = list(settings.builds)
    return expected


def prepare_standard_execution(
    execution: StandardExecution,
    target: ResolveTarget,
    *,
    commit: str,
    source: SourceState,
    corpus_hash: str,
    settings_digest: str,
) -> PreparedStandardExecution:
    """Prepare and identify one execution without performing network work."""
    settings = parse_settings(execution.scenario.name, execution.scenario.definition)
    requirements = settings.requirements_for(target)
    expected_input = _expected_input(commit, settings, requirements, execution.scenario)
    if execution.strategy is not ResolutionStrategy.HIGHEST:
        expected_input["resolution"] = execution.strategy.value
    if settings.trust_unverified_sdist_deps:
        expected_input["trust_unverified_sdist_deps"] = True

    expected_input.update(
        benchmark_schema=STANDARD_MANIFEST_SCHEMA,
        source=source,
        corpus_hash=corpus_hash,
        logical_key=execution.scenario.logical_key,
        execution_key=execution.result_key,
        settings_hash=settings_digest,
    )
    return PreparedStandardExecution(
        requirement_strings=requirements,
        constraint_strings=settings.roots.constraints,
        config=settings.config(execution.strategy),
        target=target,
        expected_input=expected_input,
    )


def process_scenario(
    execution: StandardExecution,
    commit: str,
    *,
    force: bool,
    prepared: PreparedStandardExecution,
    host: BenchmarkHost,
) -> None:
    """Resolve one scenario and save results."""
    scenario_name = execution.scenario.name

    run_dir = _result_directory(commit)
    output_path = _standard_result_path(run_dir, execution)
    output_dir = output_path.parent

    if output_path.exists() and not force:
        try:
            existing = read_benchmark_json(output_path)
        except (OSError, ValueError):
            existing = None
        if _standard_result_data_valid(existing, prepared.expected_input):
            return

    print(f"  {scenario_name} ", end="", flush=True)

    inputs = prepare_run(
        prepared.requirement_strings,
        prepared.constraint_strings,
        prepared.config,
        prepared.target,
        host,
    )
    run = resolve_scenario(**inputs)
    data: StandardResult = {
        "result": run["result"],
        "stats": run["stats"],
        "input": prepared.expected_input,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    stats = data["stats"]
    if data["result"]["success"]:
        print(
            f"ok ({stats['packages_resolved']} pkgs, "
            f"{stats['decisions']} decisions, "
            f"{stats['conflicts']} conflicts, "
            f"{stats['wall_time_seconds']}s)"
        )
    else:
        print(f"FAILED: {data['result']['error']}")


class _Arguments(argparse.Namespace):
    commit: str | None
    force: bool
    strategy_matrix: bool
    toml: list[str] | None


def _select_files(
    parser: argparse.ArgumentParser,
    requested: list[str] | None,
) -> tuple[list[Path], list[str]]:
    """Validate file selection before parsing or writing results."""
    if not SCENARIOS_DIR.is_dir():
        print(f"Error: {SCENARIOS_DIR} does not exist")
        raise SystemExit(1)

    try:
        all_files = standard_scenario_files()
    except ValueError as exc:
        print(f"Error: {exc}")
        raise SystemExit(1) from exc

    if not all_files:
        print(f"No scenario files found in {SCENARIOS_DIR}")
        raise SystemExit(1)

    stems = [path.stem for path in all_files]
    if not requested:
        return all_files, stems

    repeated = duplicates(requested)
    if repeated:
        parser.error("duplicate TOML stem(s): " + ", ".join(repeated))

    for stem in requested:
        if retired := legacy_strategy(stem):
            canonical, _ = retired
            parser.error(
                f"strategy-clone stem {stem!r} was retired; use --toml "
                f"{canonical} --strategy-matrix"
            )

    missing = sorted(set(requested).difference(stems))
    if missing:
        parser.error("unknown TOML stem(s): " + ", ".join(missing))

    return all_files, requested


def _run_label(parser: argparse.ArgumentParser, label: str | None) -> str:
    try:
        commit = label or result_directory_label(get_git_commit(short=True))
    except (FileNotFoundError, subprocess.CalledProcessError):
        parser.error(
            "cannot read the benchmark checkout's revision. "
            "Use --commit to name this run."
        )
    except argparse.ArgumentTypeError as exc:
        parser.error(str(exc))

    return commit


def main(argv: list[str] | None = None) -> None:
    """Run the requested scenarios and record the results for this checkout."""
    parser = argparse.ArgumentParser(description="Run nab resolution scenarios")
    parser.add_argument(
        "--commit",
        type=result_directory_label,
        default=None,
        help="Label for this run (default: git short hash of HEAD)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Clear and replace existing standard results for this label",
    )
    parser.add_argument(
        "--strategy-matrix",
        action="store_true",
        help="Run every selected scenario under highest, lowest, and lowest-direct",
    )
    parser.add_argument(
        "--toml",
        action="append",
        help="Restrict the canonical corpus to a TOML stem; may be repeated",
    )
    args = parser.parse_args(argv, namespace=_Arguments())

    commit = _run_label(parser, args.commit)
    source_start = get_git_source_state()

    all_files, selected_files = _select_files(parser, args.toml)
    try:
        all_rows = load_standard_corpus(all_files)
    except (OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))

    selected_stems = set(selected_files)
    selected_rows = [row for row in all_rows if row.toml_stem in selected_stems]
    strategies = (
        STANDARD_STRATEGIES if args.strategy_matrix else (ResolutionStrategy.HIGHEST,)
    )
    mode = "strategy-matrix" if args.strategy_matrix else "default"
    corpus_hash = standard_corpus_hash(all_rows)
    host = BenchmarkHost.current(SCENARIO_WALL_TIMEOUT_SECONDS)
    plan = standard_run_plan(selected_rows, strategies, host)
    settings = standard_benchmark_settings(host)
    settings_digest = json_sha256(settings)
    prepared_executions = {
        execution.result_key: prepare_standard_execution(
            execution,
            plan.targets_by_logical_key[execution.scenario.logical_key],
            commit=commit,
            source=source_start,
            corpus_hash=corpus_hash,
            settings_digest=settings_digest,
        )
        for execution in plan.executions
    }
    contract = standard_manifest_contract(
        commit=commit,
        mode=mode,
        all_rows=all_rows,
        corpus_files=[path.stem for path in all_files],
        selected_files=selected_files,
        corpus_hash=corpus_hash,
        plan=plan,
        settings=settings,
    )

    try:
        output_dir = _result_directory(commit)
        prepare_standard_result_namespace(
            output_dir,
            contract,
            sorted(execution.result_key for execution in plan.executions),
            force=args.force,
        )
        output_dir.mkdir(parents=True, exist_ok=True)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    manifest_path = output_dir / STANDARD_MANIFEST_FILENAME
    write_manifest = partial(
        write_standard_manifest,
        manifest_path,
        contract=contract,
        source_start=source_start,
        plan=plan,
        prepared_executions=prepared_executions,
    )

    # A run cannot be complete until the final checkout state is available.
    write_manifest()

    print(f"Running scenarios for commit: {commit} ({mode})")
    _report_host_inapplicable(plan.inapplicable_logical_keys)
    previous_stem: str | None = None
    for execution in plan.executions:
        if execution.result_stem != previous_stem:
            print(f"\n--- {execution.result_stem} ---")
            previous_stem = execution.result_stem
        process_scenario(
            execution,
            commit,
            force=args.force,
            prepared=prepared_executions[execution.result_key],
            host=host,
        )

    if not write_manifest(source_end=get_git_source_state()):
        print(f"Error: standard benchmark manifest is incomplete: {manifest_path}")
        raise SystemExit(1)

    print(f"\nResults saved to {output_dir}/")


if __name__ == "__main__":
    main()
