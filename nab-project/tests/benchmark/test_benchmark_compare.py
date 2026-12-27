"""Contracts for fail-closed standard benchmark comparisons."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from benchmarks.project import compare, scenarios
from benchmarks.project._shared.json import json_sha256

if TYPE_CHECKING:
    from benchmarks.project._shared.source import SourceState
    from benchmarks.project._shared.standard_result import StandardResult

pytestmark = pytest.mark.benchmark

_DELETE = object()
_STRATEGIES = ("highest", "lowest", "lowest-direct")
_COMPLETED_LOGICAL = ("cases:done",)
_UNSUPPORTED_LOGICAL = ("cases:nope",)
_INAPPLICABLE_LOGICAL = ("cases:host",)
_DIGIT_LIMIT_VERSION = "1." + "0" * 5_000
_REQUIRES_MATCHING_HOST_LOGICAL = ("cases:host",)
_AVAILABLE_LOGICAL = _COMPLETED_LOGICAL + _UNSUPPORTED_LOGICAL + _INAPPLICABLE_LOGICAL


def _execution_keys(logical_keys: tuple[str, ...]) -> list[str]:
    keys: list[str] = []
    for logical_key in logical_keys:
        stem, name = logical_key.split(":")
        for strategy in _STRATEGIES:
            directory = stem if strategy == "highest" else f"{stem}-{strategy}"
            keys.append(f"{directory}/{name}.json")
    return sorted(keys)


def _settings() -> dict[str, object]:
    return {
        "dist_policy": "wheel-or-sdist",
        "build_policy": "never",
        "trust_unverified_sdist_deps_default": False,
        "max_iterations": 200_000,
        "wall_timeout_seconds": 120,
        "host": {
            "python": "3.12.1 (benchmark fixture)",
            "marker_environment": {
                "implementation_name": "cpython",
                "implementation_version": "3.12.1",
                "os_name": "posix",
                "platform_machine": "x86_64",
                "platform_python_implementation": "CPython",
                "platform_release": "fixture-release",
                "platform_system": "Linux",
                "platform_version": "fixture-version",
                "python_full_version": "3.12.1",
                "python_version": "3.12",
                "sys_platform": "linux",
            },
            "wheel_tags_count": 2,
            "wheel_tags_hash": "d" * 64,
        },
    }


def _manifest(
    label: str,
    source: SourceState,
    settings: dict[str, object],
) -> dict[str, object]:
    available_logical = tuple(sorted(_AVAILABLE_LOGICAL))
    completed_execution = _execution_keys(_COMPLETED_LOGICAL)
    return {
        "benchmark_schema": compare.MANIFEST_SCHEMA,
        "commit": label,
        "source_start": source,
        "source_end": source,
        "mode": "strategy-matrix",
        "strategies": list(_STRATEGIES),
        "settings": settings,
        "corpus_hash": "c" * 64,
        "corpus_files": ["cases"],
        "selected_files": ["cases"],
        "available_logical_keys": list(available_logical),
        "selected_logical_keys": list(available_logical),
        "completed_logical_keys": list(_COMPLETED_LOGICAL),
        "unsupported_logical_keys": list(_UNSUPPORTED_LOGICAL),
        "requires_matching_host_logical_keys": list(_REQUIRES_MATCHING_HOST_LOGICAL),
        "inapplicable_logical_keys": list(_INAPPLICABLE_LOGICAL),
        "available_execution_keys": _execution_keys(available_logical),
        "selected_execution_keys": _execution_keys(available_logical),
        "completed_execution_keys": completed_execution,
        "unsupported_execution_keys": _execution_keys(_UNSUPPORTED_LOGICAL),
        "file_execution_keys": completed_execution,
        "complete": True,
    }


def _execution_strategy(execution_key: str) -> str:
    result_directory = execution_key.partition("/")[0]
    for strategy in reversed(_STRATEGIES):
        if result_directory.endswith(f"-{strategy}"):
            return strategy
    return "highest"


def _result_payload(
    manifest: dict[str, object],
    execution_key: str,
    rounds: int,
) -> StandardResult:
    input_data = {
        "benchmark_schema": compare.MANIFEST_SCHEMA,
        "commit": manifest["commit"],
        "source": manifest["source_start"],
        "corpus_hash": manifest["corpus_hash"],
        "logical_key": "cases:done",
        "execution_key": execution_key,
        "settings_hash": json_sha256(manifest["settings"]),
        "python_version": "3.12",
        "requirements": ["demo>=1"],
        "constraints": ["support<3"],
    }
    strategy = _execution_strategy(execution_key)
    if strategy != "highest":
        input_data["resolution"] = strategy

    stats: dict[str, int | float] = dict.fromkeys(compare.STAT_LABELS, 0)
    stats["rounds"] = rounds
    stats["packages_resolved"] = 1
    stats["wall_time_seconds"] = 0.01
    return {
        "input": input_data,
        "result": {"success": True, "error": None, "pins": {"demo": "1.0"}},
        "stats": stats,
    }


def _write_run(
    root: Path,
    label: str,
    *,
    source_commit: str,
    rounds: int = 1,
    settings: dict[str, object] | None = None,
) -> Path:
    """Write one complete strategy-matrix run with all terminal states."""
    source: SourceState = {"commit": source_commit, "dirty": False, "diff_hash": None}
    manifest = _manifest(label, source, _settings() if settings is None else settings)
    run_dir = root / label
    run_dir.mkdir()
    (run_dir / compare.MANIFEST_FILENAME).write_text(json.dumps(manifest))

    for execution_key in _execution_keys(_COMPLETED_LOGICAL):
        path = run_dir / execution_key
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(_result_payload(manifest, execution_key, rounds)))
    return run_dir


def _change_fields(
    document: dict[str, object], section: str | None, changes: dict[str, object]
) -> None:
    """Change or drop existing fields in a valid fixture."""
    table = document if section is None else document[section]
    assert isinstance(table, dict)
    for name, value in changes.items():
        assert name in table
        if value is _DELETE:
            del table[name]
        else:
            table[name] = value


def _rewrite_json(path: Path, section: str | None = None, **changes: object) -> None:
    data = json.loads(path.read_bytes())
    _change_fields(data, section, changes)
    path.write_text(json.dumps(data), encoding="utf-8")


def _remove_completed_result(run_dir: Path) -> None:
    (run_dir / "cases" / "done.json").unlink()


def _add_extra_result(run_dir: Path) -> None:
    (run_dir / "cases" / "extra.json").write_text("{}")


def test_comparison_uses_the_manifest_and_keeps_scenario_inputs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first_dir = _write_run(tmp_path, "first", source_commit="a" * 40)
    second_dir = _write_run(tmp_path, "second", source_commit="b" * 40, rounds=2)
    (first_dir / "_provenance.json").write_text("{}")
    (first_dir / "universal").mkdir()
    (first_dir / "universal" / "result.json").write_text("{}")

    first = compare.load_run(first_dir)
    second = compare.load_run(second_dir)
    compare.require_comparable(first, second)
    compare.compare_scenario(
        first.results["cases/done.json"],
        second.results["cases/done.json"],
        "cases/done.json",
    )

    assert first.results["cases/done.json"]["input"]["requirements"] == ["demo>=1"]
    assert "Rounds: 1 -> 2 (+100.0%)" in capsys.readouterr().out


def test_proxy_rounds_are_compared_only_when_recorded_in_both_runs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first_dir = _write_run(tmp_path, "first", source_commit="a" * 40)
    second_dir = _write_run(tmp_path, "second", source_commit="b" * 40)
    key = "cases/done.json"
    _rewrite_json(second_dir / key, "stats", yanked_proxy_rounds=1)

    second = compare.load_run(second_dir)
    first = compare.load_run(first_dir)
    compare.compare_scenario(first.results[key], second.results[key], key)

    assert "Yanked proxy rounds: 0 -> 1" in capsys.readouterr().out

    _rewrite_json(first_dir / key, "stats", yanked_proxy_rounds=_DELETE)
    legacy = compare.load_run(first_dir)
    compare.compare_scenario(legacy.results[key], second.results[key], key)

    assert capsys.readouterr().out == ""


def test_comparison_reports_changed_pins(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first = compare.load_run(_write_run(tmp_path, "first", source_commit="a" * 40))
    second_dir = _write_run(tmp_path, "second", source_commit="b" * 40)
    _rewrite_json(
        second_dir / "cases" / "done.json",
        "result",
        pins={"demo": "2.0"},
    )
    second = compare.load_run(second_dir)

    compare.require_comparable(first, second)
    compare.compare_scenario(
        first.results["cases/done.json"],
        second.results["cases/done.json"],
        "cases/done.json",
    )

    assert "Pin changed: demo 1.0 -> 2.0" in capsys.readouterr().out


def test_pin_changes_reports_each_changed_package() -> None:
    assert compare._pin_changes(
        {"changed": "1.0", "removed": "2.0", "same": "3.0"},
        {"added": "4.0", "changed": "1.1", "same": "3.0"},
    ) == [
        "Pin added: added==4.0",
        "Pin changed: changed 1.0 -> 1.1",
        "Pin removed: removed==2.0",
    ]


@pytest.mark.parametrize(
    ("section", "changes"),
    [
        pytest.param(None, {"complete": False}, id="incomplete"),
        pytest.param("source_start", {"dirty": True}, id="dirty-source"),
        pytest.param(None, {"commit": "other"}, id="wrong-label"),
        pytest.param(None, {"mode": "default"}, id="wrong-mode"),
        pytest.param(
            None, {"selected_files": []}, id="executions-without-selected-file"
        ),
        pytest.param(
            None,
            {"completed_logical_keys": ["cases:done", "cases:host"]},
            id="overlapping-partition",
        ),
        pytest.param(
            None,
            {"requires_matching_host_logical_keys": []},
            id="inapplicable-without-host-requirement",
        ),
        pytest.param(
            None,
            {"requires_matching_host_logical_keys": ["cases:host", "cases:other"]},
            id="unselected-host-requirement",
        ),
    ],
)
def test_load_run_rejects_an_invalid_manifest(
    tmp_path: Path,
    section: str | None,
    changes: dict[str, object],
) -> None:
    run_dir = _write_run(tmp_path, "run", source_commit="a" * 40)
    _rewrite_json(run_dir / compare.MANIFEST_FILENAME, section, **changes)

    with pytest.raises(compare.ComparisonError):
        compare.load_run(run_dir)


@pytest.mark.parametrize(
    "include_manifest", [True, False], ids=["all-files", "results-only"]
)
def test_load_run_requires_an_integer_schema_version(
    tmp_path: Path, *, include_manifest: bool
) -> None:
    run_dir = _write_run(tmp_path, "run", source_commit="a" * 40)
    version = float(compare.MANIFEST_SCHEMA)
    for key in _execution_keys(_COMPLETED_LOGICAL):
        _rewrite_json(run_dir / key, "input", benchmark_schema=version)

    # When every file agrees, only the manifest's type check can reject it.
    if include_manifest:
        _rewrite_json(run_dir / compare.MANIFEST_FILENAME, benchmark_schema=version)

    with pytest.raises(compare.ComparisonError):
        compare.load_run(run_dir)


@pytest.mark.parametrize("field", ["source_start", "source_end"])
def test_load_run_requires_boolean_source_flags(tmp_path: Path, field: str) -> None:
    run_dir = _write_run(tmp_path, "run", source_commit="a" * 40)
    _rewrite_json(run_dir / compare.MANIFEST_FILENAME, field, dirty=0)

    with pytest.raises(compare.ComparisonError, match="source is not clean"):
        compare.load_run(run_dir)


@pytest.mark.parametrize("omitted", ["outside:extra", "cases:extra"])
def test_selected_files_account_for_every_declared_scenario(
    tmp_path: Path, omitted: str
) -> None:
    run = _write_run(tmp_path, "run", source_commit="a" * 40)

    # Add only a declared scenario. Leave the selection and results unchanged.
    available = tuple(sorted((*_AVAILABLE_LOGICAL, omitted)))
    _rewrite_json(
        run / compare.MANIFEST_FILENAME,
        available_logical_keys=available,
        available_execution_keys=_execution_keys(available),
    )

    with pytest.raises(compare.ComparisonError, match="logical benchmark partition"):
        compare.load_run(run)


@pytest.mark.parametrize(
    "strategy",
    ["highest", "lowest-direct", None],
    ids=["default", "other", "absent"],
)
def test_recorded_strategy_must_match_the_execution(
    tmp_path: Path, strategy: str | None
) -> None:
    run = _write_run(tmp_path, "run", source_commit="a" * 40)
    _rewrite_json(
        run / "cases-lowest" / "done.json",
        "input",
        resolution=strategy if strategy is not None else _DELETE,
    )

    with pytest.raises(compare.ComparisonError, match="resolution"):
        compare.load_run(run)


def test_comparison_requires_a_complete_directory_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _write_run(tmp_path, "run", source_commit="a" * 40)
    hidden = run / "previous"
    hidden.mkdir()
    (hidden / "stale.json").write_text("{}")
    scan = os.scandir

    def scan_except_previous(
        path: str | Path,
    ) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
        if Path(path) == hidden:
            raise PermissionError(path)

        return scan(path)

    with monkeypatch.context() as restricted:
        restricted.setattr(os, "scandir", scan_except_previous)
        with pytest.raises(
            compare.ComparisonError, match="unreadable benchmark directory"
        ):
            compare.load_run(run)


def test_comparison_skips_only_the_reserved_result_directories(tmp_path: Path) -> None:
    run = _write_run(tmp_path, "run", source_commit="a" * 40)
    reserved = run / "universal"
    reserved.mkdir()
    (reserved / "separate.json").write_text("{}")

    assert sorted(compare.load_run(run).results) == _execution_keys(_COMPLETED_LOGICAL)

    # Rename in two steps on filesystems that fold case.
    renamed = reserved.rename(run / "other")
    renamed.rename(run / "Universal")
    with pytest.raises(compare.ComparisonError, match="non-portable casing"):
        compare.load_run(run)


def test_load_run_rejects_a_schema_three_manifest(tmp_path: Path) -> None:
    run_dir = _write_run(tmp_path, "run", source_commit="a" * 40)
    _rewrite_json(run_dir / compare.MANIFEST_FILENAME, benchmark_schema=3)

    with pytest.raises(compare.ComparisonError, match="benchmark schema 4"):
        compare.load_run(run_dir)


@pytest.mark.parametrize(
    ("section", "changes"),
    [
        pytest.param(None, {"host": _DELETE}, id="missing-host"),
        pytest.param(
            None,
            {"trust_unverified_sdist_deps_default": True},
            id="unverified-sdist-dependencies",
        ),
        pytest.param(None, {"wall_timeout_seconds": 0}, id="zero-timeout"),
        pytest.param("host", {"wheel_tags_count": True}, id="boolean-tag-count"),
        pytest.param("host", {"wheel_tags_hash": "not-a-hash"}, id="invalid-tag-hash"),
    ],
)
def test_load_run_rejects_invalid_settings(
    tmp_path: Path, section: str | None, changes: dict[str, object]
) -> None:
    settings = _settings()
    _change_fields(settings, section, changes)
    run_dir = _write_run(tmp_path, "run", source_commit="a" * 40, settings=settings)
    reason = "host identity" if section == "host" else "settings"

    with pytest.raises(
        compare.ComparisonError, match=f"invalid standard benchmark {reason}"
    ):
        compare.load_run(run_dir)


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(_remove_completed_result, id="missing"),
        pytest.param(_add_extra_result, id="extra"),
    ],
)
def test_load_run_rejects_result_file_set_changes(
    tmp_path: Path,
    mutate: Callable[[Path], None],
) -> None:
    run_dir = _write_run(tmp_path, "run", source_commit="a" * 40)
    mutate(run_dir)

    with pytest.raises(compare.ComparisonError):
        compare.load_run(run_dir)


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (100, 110, "+10.0%"),
        (100, 90, "-10.0%"),
        (1, 10**350 + 1, "+" + "1" + "0" * 352 + ".0%"),
        (0, 1, "+inf%"),
        (0, 0, "0.0%"),
    ],
)
def test_percent_change_is_relative_to_the_baseline(
    old: float,
    new: float,
    expected: str,
) -> None:
    assert compare.percent_change(old, new) == expected


@pytest.mark.parametrize(
    ("section", "changes"),
    [
        pytest.param(None, {"result": {}}, id="result-shape"),
        pytest.param("result", {"pins": _DELETE}, id="missing-pins"),
        pytest.param("result", {"pins": []}, id="pins-not-a-mapping"),
        pytest.param("result", {"pins": {"Demo": "1.0"}}, id="non-normalized-name"),
        pytest.param("result", {"pins": {"demo": True}}, id="version-not-a-string"),
        pytest.param(
            "result", {"pins": {"demo": "1.0-1"}}, id="non-normalized-version"
        ),
        pytest.param(
            "result", {"pins": {"demo": _DIGIT_LIMIT_VERSION}}, id="integer-digit-limit"
        ),
        pytest.param(
            "result", {"success": False, "error": "failed"}, id="failure-with-pins"
        ),
        pytest.param(
            "stats", {"yanked_proxy_rounds": True}, id="proxy-rounds-must-be-an-integer"
        ),
        pytest.param("stats", {"yanked_proxy_rounds": -1}, id="negative-proxy-rounds"),
        pytest.param("stats", {"rounds": _DELETE}, id="stats-shape"),
        pytest.param(
            "stats", {"wall_time_seconds": 10**350}, id="unrepresentable-elapsed-time"
        ),
        pytest.param(
            "stats",
            {"rounds": 1, "yanked_proxy_rounds": 2},
            id="more-proxy-rounds-than-total",
        ),
        pytest.param("stats", {"rounds": -1}, id="negative-counter"),
        pytest.param("stats", {"wall_time_seconds": "slow"}, id="wall-time-type"),
        pytest.param("stats", {"packages_resolved": 2}, id="pin-count-mismatch"),
    ],
)
def test_resume_and_compare_reject_an_invalid_result(
    tmp_path: Path, section: str | None, changes: dict[str, object]
) -> None:
    run_dir = _write_run(tmp_path, "run", source_commit="a" * 40)
    result = run_dir / "cases" / "done.json"
    expected = compare.load_run(run_dir).results["cases/done.json"]["input"]
    assert scenarios._standard_result_data_valid(
        json.loads(result.read_bytes()), expected
    )

    _rewrite_json(result, section, **changes)

    assert not scenarios._standard_result_data_valid(
        json.loads(result.read_bytes()), expected
    )
    with pytest.raises(compare.ComparisonError):
        compare.load_run(run_dir)


def test_load_run_rejects_an_overflowing_json_exponent(tmp_path: Path) -> None:
    run_dir = _write_run(tmp_path, "run", source_commit="a" * 40)
    result = run_dir / "cases" / "done.json"
    payload = json.loads(result.read_text())
    payload["input"]["example"] = "replace_with_exponent"
    result.write_text(json.dumps(payload).replace('"replace_with_exponent"', "1e999"))

    with pytest.raises(compare.ComparisonError, match="non-finite number"):
        compare.load_run(run_dir)


@pytest.mark.parametrize("field", ["source", "settings_hash", "execution_key"])
def test_load_run_rejects_result_provenance(
    tmp_path: Path,
    field: str,
) -> None:
    run_dir = _write_run(tmp_path, "run", source_commit="a" * 40)
    result_path = run_dir / "cases" / "done.json"
    _rewrite_json(result_path, "input", **{field: "wrong"})

    with pytest.raises(compare.ComparisonError, match="does not match its manifest"):
        compare.load_run(run_dir)


def test_comparison_rejects_scenario_input_differences(
    tmp_path: Path,
) -> None:
    first = compare.load_run(_write_run(tmp_path, "first", source_commit="a" * 40))
    second_dir = _write_run(tmp_path, "second", source_commit="b" * 40)
    result_path = second_dir / "cases" / "done.json"
    _rewrite_json(result_path, "input", requirements=["other"])
    second = compare.load_run(second_dir)

    with pytest.raises(compare.ComparisonError, match="inputs differ"):
        compare.require_comparable(first, second)


def test_comparison_rejects_manifest_identity_differences(tmp_path: Path) -> None:
    first = compare.load_run(_write_run(tmp_path, "first", source_commit="a" * 40))
    settings = _settings()
    settings["max_iterations"] = 100_000
    second_dir = _write_run(
        tmp_path, "second", source_commit="b" * 40, settings=settings
    )
    changed_identity = compare.load_run(second_dir)

    with pytest.raises(compare.ComparisonError, match="different identities"):
        compare.require_comparable(first, changed_identity)


def test_comparison_rejects_different_host_requirements(tmp_path: Path) -> None:
    first = compare.load_run(_write_run(tmp_path, "first", source_commit="a" * 40))
    second_dir = _write_run(tmp_path, "second", source_commit="b" * 40)
    _rewrite_json(
        second_dir / compare.MANIFEST_FILENAME,
        requires_matching_host_logical_keys=["cases:done", "cases:host"],
    )
    second = compare.load_run(second_dir)

    with pytest.raises(compare.ComparisonError, match="different identities"):
        compare.require_comparable(first, second)


def test_comparison_rejects_runs_without_completed_executions(tmp_path: Path) -> None:
    runs = []
    for label, commit in (("first", "a" * 40), ("second", "b" * 40)):
        run_dir = _write_run(tmp_path, label, source_commit=commit)
        _rewrite_json(
            run_dir / compare.MANIFEST_FILENAME,
            completed_logical_keys=[],
            requires_matching_host_logical_keys=["cases:done", "cases:host"],
            inapplicable_logical_keys=["cases:done", "cases:host"],
            completed_execution_keys=[],
            file_execution_keys=[],
        )
        for result_path in run_dir.glob("cases*/done.json"):
            result_path.unlink()
        runs.append(compare.load_run(run_dir))

    first, second = runs
    with pytest.raises(compare.ComparisonError, match="no completed executions"):
        compare.require_comparable(first, second)
