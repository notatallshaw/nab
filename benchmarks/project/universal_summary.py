"""Summarise universal benchmark results into a single table."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import TypeGuard

from ._shared.json import read_benchmark_json
from ._shared.paths import result_directory_label
from ._shared.source import SourceState, same_clean_source
from ._shared.universal_result import (
    MANIFEST_FILENAME,
    RESULT_SCHEMA_VERSION,
    UniversalResult,
    is_portable_scenario_name,
    meets_expectations,
    result_is_well_formed,
)

RESULTS_DIR = Path(__file__).parent / "results"


def _valid_scenario_names(value: object) -> TypeGuard[list[str]]:
    if not isinstance(value, list) or not value:
        return False

    folded: set[str] = set()
    for name in value:
        if not is_portable_scenario_name(name):
            return False

        folded.add(name.casefold())
    return len(folded) == len(value)


def authoritative_result_paths(
    target_dir: Path,
) -> tuple[list[Path], str, SourceState] | None:
    """Return the complete full-run scenario set declared by its manifest."""
    manifest_path = target_dir / MANIFEST_FILENAME
    try:
        manifest = read_benchmark_json(manifest_path)
    except (OSError, ValueError):
        return None
    if (
        not isinstance(manifest, dict)
        or type(manifest.get("benchmark_schema")) is not int
        or manifest["benchmark_schema"] != RESULT_SCHEMA_VERSION
        or manifest.get("run_kind") != "full"
        or manifest.get("complete") is not True
    ):
        return None

    commit = manifest.get("commit")
    source = manifest.get("source")
    available = manifest.get("available_scenarios")
    selected = manifest.get("selected_scenarios")
    completed = manifest.get("completed_scenarios")
    if (
        not isinstance(commit, str)
        or not commit
        or commit != target_dir.parent.name
        or not same_clean_source(source, manifest.get("source_end"))
        or not _valid_scenario_names(available)
        or not _valid_scenario_names(selected)
        or not _valid_scenario_names(completed)
    ):
        return None

    # Compare membership once each list has passed the duplicate check.
    names = set(available)
    if names != set(selected) or names != set(completed):
        return None

    paths = [target_dir / f"{name}.json" for name in sorted(available)]
    return (paths, commit, source) if all(path.is_file() for path in paths) else None


def _print_report(target_dir: Path, records: list[UniversalResult]) -> int:
    print(f"Results from {target_dir.relative_to(RESULTS_DIR.parent)}\n")
    print(
        "| Scenario | Tuples | OK | Pkgs | Diverge | Lock"
        " | Decisions | Wall (s) | Reason |"
    )
    print("|---|---:|---:|---:|---:|:---:|---:|---:|---|")
    checked = 0
    inconsistent = 0
    passed = True
    for record in records:
        stats = record["stats"]
        outcome = record["result"]
        accepted = meets_expectations(record)

        if outcome["timed_out"]:
            suffix = " (TIMEOUT)"
        elif outcome["expected_failure"]:
            suffix = " (EXPECTED FAIL)"
        elif accepted:
            suffix = ""
        else:
            suffix = " (FAIL)"
        passed = passed and accepted

        lock_consistent = outcome["lock_consistent"]
        lock_cell = "-"
        if lock_consistent is not None:
            checked += 1
            inconsistent += not lock_consistent
            lock_cell = "ok" if lock_consistent else "BAD"

        print(
            f"| {record['input']['scenario']}{suffix}"
            f" | {stats['tuples_total']}"
            f" | {stats['tuples_ok']}"
            f" | {stats['merged_packages']}"
            f" | {stats['diverging_packages']}"
            f" | {lock_cell}"
            f" | {stats['decisions_total']}"
            f" | {stats['wall_time_seconds']:.2f}"
            f" | {record['reason']} |"
        )

    print(
        f"\nlock consistency: {checked - inconsistent}/{checked} successful locks "
        f"reproduce every tuple's solution"
    )
    return 0 if passed and not inconsistent else 1


def main(argv: list[str] | None = None) -> int:
    """Print a markdown table with one row per scenario."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label", nargs="?", type=result_directory_label)
    args = parser.parse_args(argv)
    if args.label is not None:
        target_dir = RESULTS_DIR / args.label / "universal"
    else:
        # Pick the most recently modified universal/ dir.
        candidates = sorted(
            RESULTS_DIR.glob("*/universal"), key=lambda p: p.stat().st_mtime
        )
        if not candidates:
            print("No universal/ result directory found.", file=sys.stderr)
            return 1
        target_dir = candidates[-1]

    authoritative = authoritative_result_paths(target_dir)
    if authoritative is None:
        print(
            f"No complete universal run in report format {RESULT_SCHEMA_VERSION} "
            f"found in {target_dir}. Run universal_scenarios.py to generate one.",
            file=sys.stderr,
        )
        return 1

    paths, manifest_commit, manifest_source = authoritative
    records: list[UniversalResult] = []
    for path in paths:
        try:
            data = read_benchmark_json(path)
        except (OSError, ValueError):
            data = None

        if not result_is_well_formed(data):
            print(f"Invalid universal result: {path}", file=sys.stderr)
            return 1

        input_data = data["input"]
        if (
            input_data["scenario"] != path.stem
            or input_data["commit"] != manifest_commit
            or input_data["source"] != manifest_source
        ):
            print(f"Universal result provenance mismatch: {path}", file=sys.stderr)
            return 1

        records.append(data)

    return _print_report(target_dir, records)


if __name__ == "__main__":
    sys.exit(main())
