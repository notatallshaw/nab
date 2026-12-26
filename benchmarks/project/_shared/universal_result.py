"""Shared contract for persisted universal benchmark results."""

from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict, TypeGuard

from .datetime import is_valid_datetime
from .json import valid_wall_time
from .paths import is_portable_path_component
from .source import valid_source

if TYPE_CHECKING:
    from .source import SourceState

RESULT_SCHEMA_VERSION = 6
MANIFEST_FILENAME = "_manifest.json"

_MAX_STORAGE_COMPONENT_LENGTH = 255

_RESOLUTION_STRATEGIES = frozenset({"highest", "lowest", "lowest-direct"})
_DIST_POLICIES = frozenset(
    {"prefer-wheel", "sdist-install", "sdist-only", "wheel-only", "wheel-or-sdist"}
)
_BUILD_POLICIES = frozenset({"build-local", "build-remote", "never"})


class _OptionalInputs(TypedDict, total=False):
    assume_universal_deps: dict[str, str]
    constraints: list[str]
    datetime: str
    dependency_metadata: dict[str, list[str]]
    expect_conflict: bool


class ScenarioInput(_OptionalInputs):
    """The scenario, checkout and resolver settings that identify a cached result."""

    benchmark_schema: int
    scenario: str
    commit: str
    source: SourceState
    python: str
    python_versions: list[str]
    platforms: list[str]
    python_order: str
    requirements: list[str]
    align_across_tuples: bool
    resolution_strategy: str
    dist_policy: str
    build_policy: str
    trust_unverified_sdist_deps: bool
    skip_on_fail: bool
    reason: str


class ScenarioOutcome(TypedDict):
    """Record both resolution and whether the lock reproduced the solution."""

    success: bool
    resolution_success: bool | None
    expected_failure: bool
    timed_out: bool
    skip_on_fail: bool
    lock_consistent: bool | None
    lock_inconsistencies: list[str]
    error: str | None


class ResultStatistics(TypedDict):
    """Run totals, including targets split into several Python patch versions."""

    wall_time_seconds: float
    tuples_total: int
    tuples_recorded: int
    tuples_ok: int
    tuples_fail: int
    merged_packages: int
    diverging_packages: int
    decisions_total: int
    rounds_total: int
    conflicts_total: int
    backjumps_total: int
    metadata_fetched_total: int
    distributions_seen_total: int


class _TargetCounters(TypedDict):
    decisions: int
    rounds: int
    conflicts: int
    backjumps: int
    metadata_fetched: int
    distributions_seen: int
    package_count: int


class _FailureDetails(TypedDict, total=False):
    proved_conflict: bool


class TargetRecord(_TargetCounters, _FailureDetails):
    """One observed resolution, including the selected versions on success."""

    label: str
    python_version: str
    platform_id: str
    success: bool
    error: str | None
    wall_time_seconds: float
    pins: dict[str, str]


class MergedPin(TypedDict):
    """The version a package contributes to one target."""

    version: str
    target: str


class UniversalResult(TypedDict):
    """One complete record in the universal result directory."""

    input: ScenarioInput
    reason: str
    result: ScenarioOutcome
    merged_pins: dict[str, list[MergedPin]]
    stats: ResultStatistics
    per_tuple: list[TargetRecord]


_INPUT_FIELDS = ScenarioInput.__required_keys__ | ScenarioInput.__optional_keys__
_TARGET_FIELDS = TargetRecord.__required_keys__ | TargetRecord.__optional_keys__


def result_statistics(
    records: list[TargetRecord],
    merged: dict[str, list[MergedPin]],
    *,
    targets: int,
    wall_time: float,
) -> ResultStatistics:
    """Reproduce the recorded totals from the per-target data."""
    successes = sum(item["success"] for item in records)
    return {
        "wall_time_seconds": wall_time,
        "tuples_total": targets,
        "tuples_recorded": len(records),
        "tuples_ok": successes,
        "tuples_fail": len(records) - successes,
        "merged_packages": len(merged),
        "diverging_packages": sum(
            len({pin["version"] for pin in pins}) > 1 for pins in merged.values()
        ),
        "decisions_total": sum(item["decisions"] for item in records),
        "rounds_total": sum(item["rounds"] for item in records),
        "conflicts_total": sum(item["conflicts"] for item in records),
        "backjumps_total": sum(item["backjumps"] for item in records),
        "metadata_fetched_total": sum(item["metadata_fetched"] for item in records),
        "distributions_seen_total": sum(item["distributions_seen"] for item in records),
    }


def is_portable_scenario_name(value: object) -> TypeGuard[str]:
    """Return whether a scenario name can identify one universal result file."""
    if not isinstance(value, str):
        return False
    result_filename = f"{value}.json"
    return (
        is_portable_path_component(value)
        and is_portable_path_component(
            result_filename,
            max_length=_MAX_STORAGE_COMPONENT_LENGTH,
        )
        and result_filename.casefold() != MANIFEST_FILENAME.casefold()
    )


def _is_optional_bool(value: object) -> bool:
    return value is None or type(value) is bool


def is_string_list(
    value: object, *, unique: bool = False, allow_empty: bool = False
) -> TypeGuard[list[str]]:
    """Recognize the nonempty strings in requirements, platforms and versions."""
    return (
        isinstance(value, list)
        and (allow_empty or bool(value))
        and all(isinstance(item, str) and bool(item) for item in value)
        and (not unique or len(set(value)) == len(value))
    )


def is_package_specifier_table(value: object) -> TypeGuard[dict[str, str]]:
    """Recognize a TOML package-to-specifier table and its JSON representation."""
    return isinstance(value, dict) and all(
        isinstance(name, str) and bool(name) and isinstance(specifier, str)
        for name, specifier in value.items()
    )


def is_dependency_table(value: object) -> TypeGuard[dict[str, list[str]]]:
    """Read a release-to-dependencies table, including releases with no dependencies."""
    return isinstance(value, dict) and all(
        isinstance(release, str)
        and bool(release)
        and isinstance(dependencies, list)
        and all(isinstance(item, str) and bool(item) for item in dependencies)
        for release, dependencies in value.items()
    )


def _valid_input(value: object, reason: object) -> TypeGuard[ScenarioInput]:
    if not isinstance(value, dict) or not (
        ScenarioInput.__required_keys__ <= value.keys() <= _INPUT_FIELDS
    ):
        return False

    return (
        type(value["benchmark_schema"]) is int
        and value["benchmark_schema"] == RESULT_SCHEMA_VERSION
        and is_portable_scenario_name(value["scenario"])
        and isinstance(value["commit"], str)
        and bool(value["commit"])
        and valid_source(value["source"])
        and isinstance(value["python"], str)
        and bool(value["python"])
        and is_string_list(value["platforms"], unique=True)
        and is_string_list(value["python_versions"], unique=True)
        and isinstance(value["python_order"], str)
        and value["python_order"] in {"asc", "desc"}
        and is_string_list(value["requirements"])
        and type(value["align_across_tuples"]) is bool
        and isinstance(value["resolution_strategy"], str)
        and value["resolution_strategy"] in _RESOLUTION_STRATEGIES
        and isinstance(value["dist_policy"], str)
        and value["dist_policy"] in _DIST_POLICIES
        and isinstance(value["build_policy"], str)
        and value["build_policy"] in _BUILD_POLICIES
        and type(value["trust_unverified_sdist_deps"]) is bool
        and type(value["skip_on_fail"]) is bool
        and type(value.get("expect_conflict", False)) is bool
        and isinstance(value["reason"], str)
        and reason == value["reason"]
        and (
            "assume_universal_deps" not in value
            or is_package_specifier_table(value["assume_universal_deps"])
        )
        and (
            "dependency_metadata" not in value
            or is_dependency_table(value["dependency_metadata"])
        )
        and ("constraints" not in value or is_string_list(value["constraints"]))
        and ("datetime" not in value or is_valid_datetime(value["datetime"]))
    )


def _valid_result(
    value: object, input_data: ScenarioInput
) -> TypeGuard[ScenarioOutcome]:
    if not isinstance(value, dict) or value.keys() != ScenarioOutcome.__required_keys__:
        return False

    inconsistencies = value["lock_inconsistencies"]
    error = value["error"]
    return (
        type(value["success"]) is bool
        and _is_optional_bool(value["resolution_success"])
        and type(value["expected_failure"]) is bool
        and type(value["skip_on_fail"]) is bool
        and value["skip_on_fail"] is input_data["skip_on_fail"]
        and type(value["timed_out"]) is bool
        and _is_optional_bool(value["lock_consistent"])
        and (error is None or (isinstance(error, str) and bool(error)))
        and is_string_list(inconsistencies, allow_empty=True)
    )


def _valid_stats(
    value: object,
    settings: ScenarioInput,
    records: list[TargetRecord],
    merged: dict[str, list[MergedPin]],
) -> TypeGuard[ResultStatistics]:
    if not isinstance(value, dict) or not valid_wall_time(
        value.get("wall_time_seconds")
    ):
        return False

    # Equality accepts both floats and booleans in place of integer counters.
    if any(
        type(count) is not int
        for key, count in value.items()
        if key != "wall_time_seconds"
    ):
        return False

    return value == result_statistics(
        records,
        merged,
        targets=len(settings["python_versions"]) * len(settings["platforms"]),
        wall_time=value["wall_time_seconds"],
    )


def _valid_tuple(value: object) -> TypeGuard[TargetRecord]:
    if not isinstance(value, dict) or not (
        TargetRecord.__required_keys__ <= value.keys() <= _TARGET_FIELDS
    ):
        return False

    if not all(
        isinstance(value[field], str) and bool(value[field])
        for field in ("label", "platform_id", "python_version")
    ):
        return False
    if "proved_conflict" in value and (
        value["success"] is not False or type(value["proved_conflict"]) is not bool
    ):
        return False

    pins = value["pins"]
    error = value["error"]
    return (
        type(value["success"]) is bool
        and all(
            type(value[field]) is int and value[field] >= 0
            for field in _TargetCounters.__required_keys__
        )
        and (
            (value["success"] is True and error is None)
            or (value["success"] is False and isinstance(error, str) and bool(error))
        )
        and valid_wall_time(value["wall_time_seconds"])
        and isinstance(pins, dict)
        and all(
            isinstance(name, str)
            and bool(name)
            and isinstance(version, str)
            and bool(version)
            for name, version in pins.items()
        )
        and len(pins) == value["package_count"]
        and (value["success"] is True or not pins)
    )


def _valid_per_tuple(
    value: object, settings: ScenarioInput
) -> TypeGuard[list[TargetRecord]]:
    if not isinstance(value, list):
        return False

    labels: set[str] = set()
    cells: set[tuple[str, str]] = set()
    versions = set(settings["python_versions"])
    platforms = set(settings["platforms"])
    for item in value:
        if not _valid_tuple(item) or item["label"] in labels:
            return False

        version = item["python_version"]
        platform = item["platform_id"]
        if version not in versions or platform not in platforms:
            return False

        labels.add(item["label"])
        cells.add((version, platform))

    # Several Python patch slices can cover the same requested minor and platform.
    return not value or len(cells) == len(versions) * len(platforms)


def _valid_merged_pins(
    value: object, records: list[TargetRecord]
) -> TypeGuard[dict[str, list[MergedPin]]]:
    if not isinstance(value, dict):
        return False

    expected: dict[str, dict[str, str]] = {}
    for item in records:
        for name, version in item["pins"].items():
            expected.setdefault(name, {})[item["label"]] = version

    if len(value) != len(expected):
        return False

    for name, pins in value.items():
        targets = expected.get(name)
        if targets is None or not isinstance(pins, list) or len(pins) != len(targets):
            return False

        # Each target contributes exactly one version per package. Consuming the
        # entry also rejects a duplicate that hides a missing target.
        for pin in pins:
            if (
                not isinstance(pin, dict)
                or pin.keys() != MergedPin.__required_keys__
                or not isinstance(pin["target"], str)
                or not isinstance(pin["version"], str)
                or targets.pop(pin["target"], None) != pin["version"]
            ):
                return False

    return True


def expected_conflict(per_tuple: list[TargetRecord], settings: ScenarioInput) -> bool:
    """Check which targets must prove a conflict for this scenario."""
    if settings.get("expect_conflict"):
        return bool(per_tuple) and all(
            target.get("proved_conflict") is True for target in per_tuple
        )
    if not settings["skip_on_fail"]:
        return False

    failures = [target for target in per_tuple if not target["success"]]
    return bool(failures) and all(
        target.get("proved_conflict") is True for target in failures
    )


def _valid_outcome(
    result: ScenarioOutcome,
    settings: ScenarioInput,
    stats: ResultStatistics,
    records: list[TargetRecord],
) -> bool:
    resolution_success = result["resolution_success"]
    if resolution_success is None:
        return (
            not result["success"]
            and not result["expected_failure"]
            and result["lock_consistent"] is None
            and not result["lock_inconsistencies"]
            and result["error"] is not None
            and not records
        )

    if (
        not records
        or result["timed_out"]
        or result["success"]
        is not (resolution_success and result["lock_consistent"] is True)
        or result["expected_failure"] is not expected_conflict(records, settings)
    ):
        return False

    if not resolution_success:
        return (
            stats["tuples_fail"] > 0
            and result["lock_consistent"] is None
            and not result["lock_inconsistencies"]
            and result["error"] is None
        )

    if stats["tuples_fail"] or result["expected_failure"]:
        return False
    if result["lock_consistent"] is None:
        return result["error"] is not None and not result["lock_inconsistencies"]

    consistent = not result["lock_inconsistencies"]
    return result["error"] is None and result["lock_consistent"] is consistent


def result_is_well_formed(data: object) -> TypeGuard[UniversalResult]:
    """Whether a persisted result could have been emitted by the runner."""
    if not isinstance(data, dict) or data.keys() != UniversalResult.__required_keys__:
        return False

    settings = data["input"]
    result = data["result"]
    stats = data["stats"]
    records = data["per_tuple"]
    merged = data["merged_pins"]
    return (
        _valid_input(settings, data["reason"])
        and _valid_result(result, settings)
        and _valid_per_tuple(records, settings)
        and _valid_merged_pins(merged, records)
        and _valid_stats(stats, settings, records, merged)
        and _valid_outcome(result, settings, stats, records)
    )


def meets_expectations(data: UniversalResult) -> bool:
    """Decide whether a validated result meets the scenario's expectations."""
    result = data["result"]
    return result["expected_failure"] or (
        result["success"] and not data["input"].get("expect_conflict", False)
    )


def result_is_accepted(data: object) -> bool:
    """Check both the report and its verdict for a newly written result."""
    return result_is_well_formed(data) and meets_expectations(data)
