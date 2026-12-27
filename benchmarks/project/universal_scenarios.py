"""Run universal-resolution benchmark scenarios against nab_project.

Reads scenarios from ``scenarios/universal.toml`` and resolves each
via ``nab_project.resolve.resolve_with_coordinator``, sharing a single
``FetchCoordinator`` per scenario for metadata reuse across tuples.

Output mirrors ``scenarios.py`` but with a ``per_tuple`` array so the
divergence between tuples is visible.

Usage:
    python -m benchmarks.project.universal_scenarios [--commit LABEL] [--force]
        [--scenario NAME]

The runner is opt-in: it lives outside the standard scenario flow so
existing benchmarks are not affected.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


from packaging.pylock import Pylock, PylockSelectError
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

from nab_candidates.records import replace_record
from nab_index.http.urllib3 import Urllib3AsyncTransport
from nab_project.build_policy import enforce_build_policy_for_targets
from nab_project.fetch.coordinator import FetchCoordinator
from nab_project.inputs import ResolveInputs
from nab_project.lockfile.pylock import build_pylock, render_lock
from nab_project.resolve import (
    ResolveResult,
    build_lock_input,
    resolve_with_coordinator,
)
from nab_project.toml_io import require_table
from nab_provider.overrides import PackageOverride
from nab_provider.provider import ResolutionStrategy
from nab_provider.ranges import VersionRange
from nab_provider.targets.environment import marker_environment
from nab_provider.targets.matrix import Matrix
from nab_provider.targets.tags import PlatformSpec

from ._shared.datetime import parse_datetime
from ._shared.json import read_benchmark_json
from ._shared.paths import result_directory_label
from ._shared.resolution import proved_conflict
from ._shared.source import SourceState, get_git_source_state
from ._shared.universal_result import (
    MANIFEST_FILENAME,
    RESULT_SCHEMA_VERSION,
    expected_conflict,
    is_dependency_table,
    is_package_specifier_table,
    is_portable_scenario_name,
    is_string_list,
    meets_expectations,
    result_is_accepted,
    result_is_well_formed,
    result_statistics,
)

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from nab_project.lockfile.model import LockInput
    from nab_project.resolve import TargetResult
    from nab_provider.targets.model import ResolveTarget

    from ._shared.universal_result import (
        MergedPin,
        ScenarioInput,
        TargetRecord,
        UniversalResult,
    )

BENCHMARKS_DIR = Path(__file__).parent
SCENARIOS_DIR = BENCHMARKS_DIR / "scenarios"
RESULTS_DIR = BENCHMARKS_DIR / "results"
CACHE_DIR = BENCHMARKS_DIR / "cache"

# Per-scenario wall-time cap.  Universal resolves are bounded by
# matrix size * single-tuple cost, so we give them a generous budget.
SCENARIO_WALL_TIMEOUT_SECONDS = 300
UNIVERSAL_SCENARIO_KEYS = frozenset(
    {
        "align_across_tuples",
        "assume_universal_deps",
        "constraints",
        "datetime",
        "dependency_metadata",
        "expect_conflict",
        "platforms",
        "python",
        "python_order",
        "reason",
        "requirements",
        "resolution_strategy",
        "skip_on_fail",
    }
)


class _ScenarioTimeoutError(BaseException):
    """Raised when a scenario exceeds the per-run wall-clock budget.

    Subclasses BaseException so the resolver's internal ``except Exception``
    handlers cannot swallow the alarm mid-resolve.
    """


def _alarm_handler(_signum: int, _frame: object) -> None:
    msg = f"scenario exceeded {SCENARIO_WALL_TIMEOUT_SECONDS}s wall-clock budget"
    raise _ScenarioTimeoutError(msg)


@contextmanager
def _scenario_wall_timeout() -> Generator[None, None, None]:
    """Install the POSIX wall timer when the platform provides one."""
    sigalrm = getattr(signal, "SIGALRM", None)
    alarm = getattr(signal, "alarm", None)
    if sigalrm is None or alarm is None:
        yield
        return

    previous_handler = signal.signal(sigalrm, _alarm_handler)
    alarm(SCENARIO_WALL_TIMEOUT_SECONDS)
    try:
        yield
    finally:
        alarm(0)
        signal.signal(sigalrm, previous_handler)


def check_lock_consistency(result: ResolveResult) -> tuple[bool, list[str]]:
    """Check each target's resolved pins and selected artifacts in the emitted lock."""
    lock_input = build_lock_input(result)
    try:
        pylock = Pylock.from_dict(tomllib.loads(render_lock(lock_input)))
    except Exception as exc:
        return False, [f"lock emission raised {type(exc).__name__}: {exc}"[:200]]

    problems = [
        f"{tr.target.label}: {problem}"
        for tr in result.target_results
        if (problem := _target_lock_disagreement(pylock, lock_input, tr)) is not None
    ]
    return not problems, problems


def _target_lock_disagreement(
    pylock: Pylock, lock_input: LockInput, tr: TargetResult
) -> str | None:
    """Compare installed versions and files with this target's resolved lock."""
    if tr.lock is None:
        return "no target lock to compare"

    environment = marker_environment(tr.target.marker_env)
    tags = tr.target.tags.ordered
    try:
        packages = list(pylock.select(environment=environment, tags=tags))
    except PylockSelectError as exc:
        return str(exc)

    expected = {canonicalize_name(n): str(v) for n, v in tr.pins.items()}
    selected = {
        str(pkg.name): str(pkg.version) if pkg.version is not None else None
        for pkg, _ in packages
    }
    if selected != expected:
        missing = sorted(expected.keys() - selected.keys())
        extra = sorted(selected.keys() - expected.keys())
        mismatch = sorted(
            k for k in expected.keys() & selected.keys() if expected[k] != selected[k]
        )
        return f"missing={missing} extra={extra} mismatch={mismatch}"

    # A combined row can retain the right version while adding another target's wheel.
    single = replace_record(
        lock_input, targets={tr.target.label: tr.lock}, environments=[]
    )
    try:
        reference = build_pylock(single)
        reference.validate()
        expected_files = {
            str(pkg.name): artifact
            for pkg, artifact in reference.select(environment=environment, tags=tags)
        }
    except Exception as exc:
        return f"single-target lock raised {type(exc).__name__}: {exc}"

    selected_files = {str(pkg.name): artifact for pkg, artifact in packages}
    changed = sorted(
        name
        for name in selected_files.keys() | expected_files.keys()
        if selected_files.get(name) != expected_files.get(name)
    )
    if changed:
        return f"installer artifact differs for {', '.join(changed)}"
    return None


def _validate_scenario_names(names: list[str]) -> None:
    """Reject names that cannot identify distinct universal result files."""
    invalid = sorted(name for name in names if not is_portable_scenario_name(name))
    if invalid:
        rendered = ", ".join(repr(name) for name in invalid)
        msg = f"invalid universal scenario name(s): {rendered}"
        raise ValueError(msg)

    names_by_casefold: dict[str, list[str]] = {}
    for name in names:
        names_by_casefold.setdefault(name.casefold(), []).append(name)
    collisions = [group for group in names_by_casefold.values() if len(group) > 1]
    if collisions:
        rendered = ", ".join(
            " / ".join(repr(name) for name in group) for group in collisions
        )
        msg = (
            "universal scenario names collide on case-insensitive filesystems: "
            f"{rendered}"
        )
        raise ValueError(msg)


def _metadata_overrides(
    scenario_name: str, value: object
) -> tuple[PackageOverride, ...]:
    """Allow wheel dependencies to supply sdist metadata for selected releases."""
    if not is_package_specifier_table(value):
        msg = (
            f"{scenario_name}: assume_universal_deps must map package names"
            " to version specifiers"
        )
        raise TypeError(msg)

    overrides: dict[str, PackageOverride] = {}
    for package, specifier in value.items():
        try:
            name = canonicalize_name(package, validate=True)
            versions = SpecifierSet(specifier)
            requirement = Requirement(f"{name}{versions}")
            version_range = versions.to_range()
        except ValueError as exc:
            msg = (
                f"{scenario_name}: invalid assume_universal_deps entry"
                f" {package!r} = {specifier!r}"
            )
            raise ValueError(msg) from exc

        if name in overrides:
            msg = f"{scenario_name}: duplicate assume_universal_deps package {name!r}"
            raise ValueError(msg)

        overrides[name] = PackageOverride(
            requirement=requirement,
            name=name,
            version_range=version_range,
            assume_universal_deps=True,
        )
    return tuple(overrides.values())


def _dependency_overrides(
    scenario_name: str, value: object
) -> tuple[PackageOverride, ...]:
    """Use dependency declarations from a specific package release."""
    if not is_dependency_table(value):
        msg = f"{scenario_name}: dependency_metadata must map pins to requirement lists"
        raise TypeError(msg)

    overrides: dict[tuple[str, Version], PackageOverride] = {}
    for pin, dependencies in value.items():
        package, _, raw_version = pin.partition("==")
        try:
            name = canonicalize_name(package, validate=True)
            version = Version(raw_version)
            requirement = Requirement(f"{name}=={version}")
            parsed_dependencies = tuple(map(Requirement, dependencies))
        except ValueError as exc:
            msg = f"{scenario_name}: invalid dependency_metadata for {pin!r}: {exc}"
            raise ValueError(msg) from exc

        key = (name, version)
        if key in overrides:
            msg = f"{scenario_name}: duplicate dependency_metadata for {pin!r}"
            raise ValueError(msg)

        overrides[key] = PackageOverride(
            name=name,
            requirement=requirement,
            # Local builds can declare different dependencies from the public release.
            version_range=VersionRange.singleton(version),
            dependencies=parsed_dependencies,
        )
    return tuple(overrides.values())


class PreparedScenario(NamedTuple):
    """The settings used for both the cache lookup and the solve."""

    settings: ScenarioInput
    config: ResolveInputs
    targets: list[ResolveTarget]


def _strings(scenario: Mapping[str, object], name: str, key: str) -> list[str]:
    entries = scenario.get(key, [])
    if not is_string_list(entries, allow_empty=True):
        msg = f"{name}: {key} must be a list of strings"
        raise TypeError(msg)

    return entries


def _flag(
    scenario: Mapping[str, object], name: str, key: str, *, default: bool = False
) -> bool:
    value = scenario.get(key, default)
    if type(value) is not bool:
        msg = f"{name}: {key} must be a boolean"
        raise TypeError(msg)

    return value


def _text(scenario: Mapping[str, object], name: str, key: str) -> str:
    value = scenario.get(key, "")
    if not isinstance(value, str):
        msg = f"{name}: {key} must be a string"
        raise TypeError(msg)

    return value


def _validate_fields(name: str, scenario: Mapping[str, object]) -> None:
    unknown = sorted(scenario.keys() - UNIVERSAL_SCENARIO_KEYS)
    if unknown:
        msg = f"{name}: unknown scenario setting(s): {', '.join(unknown)}"
        raise ValueError(msg)

    for key in ("python", "platforms", "requirements"):
        if key not in scenario:
            msg = f"{name}: missing required setting {key!r}"
            raise ValueError(msg)


def _validate_platforms(name: str, platforms: list[str]) -> None:
    seen: set[str] = set()
    for platform in platforms:
        if platform in seen:
            msg = f"{name}: platforms has duplicate entry: {platform!r}"
            raise ValueError(msg)

        seen.add(platform)


def prepare_scenario(
    name: str, scenario: Mapping[str, object], commit: str, source: SourceState
) -> PreparedScenario:
    """Validate one scenario before the runner opens any result files."""
    _validate_scenario_names([name])
    _validate_fields(name, scenario)

    python_spec = scenario["python"]
    if not isinstance(python_spec, str) or not python_spec:
        msg = f"{name}: python must be a non-empty string"
        raise TypeError(msg)

    platforms = _strings(scenario, name, "platforms")
    requirements = _strings(scenario, name, "requirements")
    constraints = _strings(scenario, name, "constraints")
    if not platforms or not requirements:
        msg = f"{name}: platforms and requirements cannot be empty"
        raise ValueError(msg)

    _validate_platforms(name, platforms)
    align = _flag(scenario, name, "align_across_tuples", default=True)
    skip_on_fail = _flag(scenario, name, "skip_on_fail")
    expect_conflict = _flag(scenario, name, "expect_conflict")
    cutoff = _text(scenario, name, "datetime")
    reason = _text(scenario, name, "reason")
    order = scenario.get("python_order", "asc")
    if not isinstance(order, str) or order not in {"asc", "desc"}:
        msg = f"{name}: python_order must be 'asc' or 'desc'"
        raise ValueError(msg)

    strategy = scenario.get("resolution_strategy", "highest")
    try:
        resolution = ResolutionStrategy(strategy)
    except (TypeError, ValueError) as exc:
        msg = f"{name}: unknown resolution_strategy {strategy!r}"
        raise ValueError(msg) from exc

    config = ResolveInputs(
        resolution=resolution,
        constraints=tuple(constraints),
        uploaded_prior_to=parse_datetime(cutoff) if cutoff else None,
        package_overrides=(
            *_metadata_overrides(name, scenario.get("assume_universal_deps", {})),
            *_dependency_overrides(name, scenario.get("dependency_metadata", {})),
        ),
    )
    targets = Matrix(
        python=python_spec,
        platforms=tuple(PlatformSpec(p) for p in platforms),
        python_order=order,
    ).expand()
    build_policy = enforce_build_policy_for_targets(
        targets=targets,
        build_policy=config.build_policy,
        build_policy_set=False,
        package_overrides=config.package_overrides,
        index_overrides=config.index_overrides,
    )
    config = config.replace(build_policy=build_policy)

    settings: ScenarioInput = {
        "benchmark_schema": RESULT_SCHEMA_VERSION,
        "scenario": name,
        "commit": commit,
        "source": source,
        "python": python_spec,
        "python_versions": list(
            dict.fromkeys(target.python_version for target in targets)
        ),
        "platforms": platforms,
        "python_order": order,
        "requirements": requirements,
        "align_across_tuples": align,
        "resolution_strategy": config.resolution.value,
        "dist_policy": config.dist_policy.value,
        "build_policy": config.build_policy.value,
        "trust_unverified_sdist_deps": config.trust_unverified_sdist_deps,
        "skip_on_fail": skip_on_fail,
        "reason": reason,
    }
    if expect_conflict:
        settings["expect_conflict"] = True
    if scenario.get("assume_universal_deps"):
        settings["assume_universal_deps"] = {
            rule.name: str(rule.requirement.specifier)
            for rule in config.package_overrides
            if rule.assume_universal_deps
        }
    if scenario.get("dependency_metadata"):
        settings["dependency_metadata"] = {
            str(rule.requirement): [str(dep) for dep in rule.dependencies]
            for rule in config.package_overrides
            if rule.dependencies is not None
        }
    if constraints:
        settings["constraints"] = constraints
    if cutoff:
        settings["datetime"] = cutoff

    return PreparedScenario(settings, config, targets)


def write_manifest(
    path: Path,
    run: Mapping[str, object],
    completed: list[str],
    *,
    complete: bool = False,
    source_end: SourceState | None = None,
) -> None:
    """Write the completed scenarios alongside the original run parameters."""
    data = {
        **run,
        "source_end": source_end,
        "completed_scenarios": sorted(completed),
        "complete": complete,
    }
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _target_record(target_result: TargetResult) -> TargetRecord:
    """Record the target result while the error and its proof are still available."""
    error = target_result.error
    record: TargetRecord = {
        "label": target_result.target.label,
        "python_version": target_result.target.python_version,
        "platform_id": target_result.target.platform_id,
        "success": target_result.success,
        "error": str(error) if error is not None else None,
        "decisions": target_result.decisions,
        "rounds": target_result.rounds,
        "conflicts": target_result.conflicts,
        "backjumps": target_result.backjumps,
        "metadata_fetched": target_result.metadata_fetched,
        "distributions_seen": target_result.distributions_seen,
        "wall_time_seconds": round(target_result.wall_time, 3),
        "package_count": len(target_result.pins),
        "pins": {
            canonicalize_name(name): str(version)
            for name, version in sorted(target_result.pins.items())
        },
    }

    if error is not None:
        record["proved_conflict"] = proved_conflict(error)
    return record


def process_scenario(
    prepared: PreparedScenario,
    *,
    force: bool,
    output_dir: Path,
) -> bool:
    """Resolve one prepared scenario or reuse a verified result."""
    settings = prepared.settings
    scenario_name = settings["scenario"]
    output_path = output_dir / f"{scenario_name}.json"
    if not force and output_path.exists():
        cached = _cached_verdict(output_path, settings)
        if cached is not None:
            return cached

    print(f"  {scenario_name} ", end="", flush=True)
    data = _resolve_scenario(prepared)
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    return _report_outcome(data)


def _cached_verdict(output_path: Path, settings: ScenarioInput) -> bool | None:
    """Return the saved verdict or None when the solve must run again."""
    scenario_name = settings["scenario"]
    source = settings["source"]
    if source["dirty"] and source["diff_hash"] is None:
        print(f"  {scenario_name} source identity unavailable; rerunning")
        return None

    try:
        existing = read_benchmark_json(output_path)
    except (OSError, ValueError):
        print(f"  {scenario_name} unreadable cache; rerunning")
        return None

    if not isinstance(existing, dict) or existing.get("input") != settings:
        return None
    if not result_is_well_formed(existing):
        print(f"  {scenario_name} invalid cache; rerunning")
        return None

    accepted = meets_expectations(existing)
    status = "cached, accepted" if accepted else "CACHED FAILURE"
    print(f"  {scenario_name} {status}")
    return accepted


def _resolve_scenario(prepared: PreparedScenario) -> UniversalResult:
    settings, config, targets = prepared
    start = time.monotonic()
    timed_out = False
    harness_error: str | None = None
    resolution_success: bool | None = None
    per_tuple: list[TargetRecord] = []
    merged: dict[str, list[MergedPin]] = {}
    lock_consistent: bool | None = None
    lock_inconsistencies: list[str] = []

    try:
        with (
            _scenario_wall_timeout(),
            FetchCoordinator(
                Urllib3AsyncTransport(),
                indexes=list(config.indexes),
                cache_dir=CACHE_DIR,
            ) as coordinator,
        ):
            result = resolve_with_coordinator(
                coordinator,
                targets,
                [Requirement(text) for text in settings["requirements"]],
                inputs=config,
                cache_dir=CACHE_DIR,
                align_across_targets=settings["align_across_tuples"],
            )

        resolution_success = result.success
        elapsed = time.monotonic() - start
        per_tuple = [_target_record(tr) for tr in result.target_results]
        merged = {
            canonicalize_name(name): [
                {"version": version, "target": target}
                for version, target in target_pins
            ]
            for name, target_pins in sorted(result.merged_pins().items())
        }
        if resolution_success:
            lock_consistent, lock_inconsistencies = check_lock_consistency(result)
    except _ScenarioTimeoutError as exc:
        elapsed = time.monotonic() - start
        timed_out = True
        harness_error = str(exc)
    except Exception as exc:
        elapsed = time.monotonic() - start
        harness_error = f"{type(exc).__name__}: {exc}"[:200]

    scenario_success = resolution_success is True and lock_consistent is True
    expected_failure = harness_error is None and expected_conflict(per_tuple, settings)
    return {
        "input": settings,
        "reason": settings["reason"],
        "result": {
            "success": scenario_success,
            "resolution_success": resolution_success,
            "expected_failure": expected_failure,
            "timed_out": timed_out,
            "skip_on_fail": settings["skip_on_fail"],
            "lock_consistent": lock_consistent,
            "lock_inconsistencies": lock_inconsistencies,
            "error": harness_error,
        },
        "merged_pins": merged,
        "stats": result_statistics(
            per_tuple, merged, targets=len(targets), wall_time=round(elapsed, 3)
        ),
        "per_tuple": per_tuple,
    }


def _report_outcome(data: UniversalResult) -> bool:
    stats = data["stats"]
    result = data["result"]
    accepted = result_is_accepted(data)

    if result["timed_out"]:
        print(
            f"TIMEOUT after {stats['wall_time_seconds']:.1f}s "
            f"({stats['tuples_total']} tuples)"
        )
    elif result["error"]:
        print(f"FAILED ({result['error']})")
    elif data["input"].get("expect_conflict") and stats["tuples_ok"]:
        print(
            f"FAILED ({stats['tuples_ok']}/{stats['tuples_total']} targets resolved, "
            "expected a conflict on every target)"
        )
    elif result["success"] and not accepted:
        print("FAILED (benchmark target results or totals do not match the inputs)")
    elif result["success"]:
        print(
            f"ok ({stats['tuples_total']} tuples, "
            f"{stats['merged_packages']} pkgs, "
            f"{stats['diverging_packages']} diverging, "
            f"{stats['decisions_total']} decisions, "
            f"{stats['wall_time_seconds']}s)"
        )
    elif result["resolution_success"]:
        print(
            "FAILED (resolved, but the emitted lock does not reproduce every tuple; "
            f"{len(result['lock_inconsistencies'])} inconsistency report(s))"
        )
    else:
        label = "expected conflict" if accepted else "FAILED"
        errors = (record["error"] for record in data["per_tuple"] if record["error"])
        first_fail = next(errors, "no target error reported")
        print(
            f"{label} ({stats['tuples_fail']}/{stats['tuples_total']} tuples; "
            f"first error: {first_fail[:80]})"
        )

    return accepted


class _Arguments(argparse.Namespace):
    commit: str | None = None
    scenario: list[str] | None = None
    force: bool = False


def main(argv: list[str] | None = None) -> None:
    """Run the selected universal scenarios."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--commit",
        type=result_directory_label,
        default=None,
        help="Override the commit label used for the results directory",
    )
    parser.add_argument(
        "--scenario",
        action="append",
        help="Run only the named scenario; may be repeated",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-run scenarios even when cached results match",
    )
    args = parser.parse_args(argv, namespace=_Arguments())

    source = get_git_source_state()
    commit = args.commit or source["commit"] or "no-git"
    toml_path = SCENARIOS_DIR / "universal.toml"
    print(f"Running universal scenarios from {toml_path}")
    scenarios = tomllib.loads(toml_path.read_text())
    _validate_scenario_names(list(scenarios))
    if args.scenario:
        duplicates = sorted(
            {name for name in args.scenario if args.scenario.count(name) > 1}
        )
        if duplicates:
            parser.error(f"duplicate scenario(s): {', '.join(duplicates)}")
        missing = sorted(set(args.scenario) - scenarios.keys())
        if missing:
            parser.error(f"unknown scenario(s): {', '.join(missing)}")

    # A malformed later scenario must not leave a partial run behind.
    selected = args.scenario or list(scenarios)
    prepared = [
        prepare_scenario(
            name, require_table(scenarios[name], f"scenario {name!r}"), commit, source
        )
        for name in selected
    ]

    result_kind = "universal-selected" if args.scenario else "universal"
    output_dir = RESULTS_DIR / commit / result_kind
    output_dir.mkdir(parents=True, exist_ok=True)
    print(f"Results -> {output_dir}\n")
    manifest_path = output_dir / MANIFEST_FILENAME
    run = {
        "benchmark_schema": RESULT_SCHEMA_VERSION,
        "commit": commit,
        "source": source,
        "run_kind": "selected" if args.scenario else "full",
        "available_scenarios": sorted(scenarios),
        "selected_scenarios": sorted(selected),
    }
    completed_names: list[str] = []
    accepted: list[bool] = []
    write_manifest(manifest_path, run, completed_names)
    for execution in prepared:
        accepted.append(
            process_scenario(execution, force=args.force, output_dir=output_dir)
        )
        name = execution.settings["scenario"]
        if (output_dir / f"{name}.json").is_file():
            completed_names.append(name)
        write_manifest(manifest_path, run, completed_names)

    source_end = get_git_source_state()
    write_manifest(
        manifest_path,
        run,
        completed_names,
        complete=len(completed_names) == len(selected) and source_end == source,
        source_end=source_end,
    )
    if source_end != source:
        print(
            "The benchmark checkout changed. Rerun the benchmarks from one revision.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    if not all(accepted):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
