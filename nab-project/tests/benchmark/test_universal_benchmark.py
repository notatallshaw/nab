"""Regression tests for universal benchmark result contracts."""

from __future__ import annotations

import json
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from packaging.version import Version

from benchmarks.project import universal_scenarios, universal_summary
from nab_project._resolve import engine
from nab_project.lockfile.model import IndexPin, LockInput, TargetLock, WheelArtifact
from nab_project.resolve import ResolveResult, TargetResult
from nab_provider.targets.model import ResolveTarget
from nab_provider.targets.tags import PlatformSpec
from nab_provider.testing import FakeFetchPort, make_metadata, make_sdist, make_wheel
from nab_test_support.coordinator import make_coordinator

if TYPE_CHECKING:
    from collections.abc import Mapping

    from typing_extensions import Self

    from benchmarks.project._shared.source import SourceState

pytestmark = pytest.mark.benchmark

_SOURCE_COMMIT = "a" * 40
_CLEAN_SOURCE: SourceState = {
    "commit": _SOURCE_COMMIT,
    "dirty": False,
    "diff_hash": None,
}
_DIRTY_SOURCE: SourceState = {**_CLEAN_SOURCE, "dirty": True, "diff_hash": "b" * 64}
_WINDOWS_DEVICE_NAMES = (
    "AUX",
    "CON",
    "NUL",
    "PRN",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
)
_WINDOWS_DEVICE_NAMES_WITH_EXTENSIONS = (
    "AuX.txt",
    "cOn.lock",
    "NuL.json",
    "pRn.data",
    "cOm1.json",
    "COM9.txt",
    "lPt1.lock",
    "LPT9.data",
)
_PORTABLE_WINDOWS_DEVICE_NEAR_MISSES = (
    "AUX1",
    "CONSOLE",
    "NULL",
    "PRINTER",
    "COM0",
    "COM10",
    "LPT0",
    "LPT10",
    "x.AUX",
    "prefix.COM1",
    "_AUX",
    "COM1-file",
)


class _FakeCoordinator:
    def __init__(self, *_args: object, **_kwargs: object) -> None:
        pass

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        pass


def _universal_scenario(*platforms: str) -> dict[str, object]:
    return {
        "python": ">=3.11,<3.12",
        "platforms": list(platforms),
        "requirements": ["foo"],
    }


def _successful_result() -> tuple[ResolveTarget, ResolveResult]:
    target = ResolveTarget.for_declared(
        python_version="3.11",
        spec=PlatformSpec("linux_x86_64"),
    )
    target_result = TargetResult(
        target=target,
        success=True,
        error=None,
        decisions=2,
        rounds=3,
        conflicts=0,
        backjumps=0,
        metadata_fetched=1,
        distributions_seen=4,
        wall_time=0.1,
        pins={"Foo": Version("1.0")},
    )
    result = ResolveResult(
        targets=(target,),
        target_results=[target_result],
    )
    return target, result


def _result_data(result: dict, *, schema: int = 6) -> dict:
    complete_result = {
        "success": False,
        "resolution_success": None,
        "expected_failure": False,
        "skip_on_fail": False,
        "lock_consistent": None,
        "lock_inconsistencies": [],
        "timed_out": False,
        "error": None,
        **result,
    }
    if complete_result["lock_consistent"] is False:
        complete_result["lock_inconsistencies"] = ["projection mismatch"]
    resolution_success = complete_result["resolution_success"]
    if resolution_success is True:
        per_tuple = [
            {
                "label": "cp311-linux_x86_64",
                "python_version": "3.11",
                "platform_id": "linux_x86_64",
                "success": True,
                "error": None,
                "decisions": 2,
                "rounds": 3,
                "conflicts": 0,
                "backjumps": 0,
                "metadata_fetched": 1,
                "distributions_seen": 4,
                "wall_time_seconds": 0.1,
                "package_count": 1,
                "pins": {"foo": "1.0"},
            }
        ]
        merged_pins = {"foo": [{"version": "1.0", "target": "cp311-linux_x86_64"}]}
    elif resolution_success is False:
        per_tuple = [
            {
                "label": "cp311-linux_x86_64",
                "python_version": "3.11",
                "platform_id": "linux_x86_64",
                "success": False,
                "error": "resolution failed",
                "proved_conflict": True,
                "decisions": 0,
                "rounds": 0,
                "conflicts": 0,
                "backjumps": 0,
                "metadata_fetched": 0,
                "distributions_seen": 0,
                "wall_time_seconds": 0.0,
                "package_count": 0,
                "pins": {},
            }
        ]
        merged_pins = {}
    else:
        per_tuple = []
        merged_pins = {}
    tuples_ok = sum(item["success"] is True for item in per_tuple)
    tuples_fail = len(per_tuple) - tuples_ok
    return {
        "input": {
            "benchmark_schema": schema,
            "scenario": "example",
            "commit": "run",
            "source": _CLEAN_SOURCE,
            "python": ">=3.11,<3.12",
            "python_versions": ["3.11"],
            "platforms": ["linux_x86_64"],
            "python_order": "asc",
            "requirements": ["foo"],
            "align_across_tuples": True,
            "resolution_strategy": "highest",
            "dist_policy": "wheel-or-sdist",
            "build_policy": "never",
            "trust_unverified_sdist_deps": False,
            "skip_on_fail": complete_result["skip_on_fail"],
            "reason": "",
        },
        "reason": "",
        "result": complete_result,
        "merged_pins": merged_pins,
        "stats": {
            "wall_time_seconds": 0.0,
            "tuples_total": 1,
            "tuples_recorded": len(per_tuple),
            "tuples_ok": tuples_ok,
            "tuples_fail": tuples_fail,
            "merged_packages": len(merged_pins),
            "diverging_packages": 0,
            "decisions_total": sum(item["decisions"] for item in per_tuple),
            "rounds_total": sum(item["rounds"] for item in per_tuple),
            "conflicts_total": 0,
            "backjumps_total": 0,
            "metadata_fetched_total": sum(
                item["metadata_fetched"] for item in per_tuple
            ),
            "distributions_seen_total": sum(
                item["distributions_seen"] for item in per_tuple
            ),
        },
        "per_tuple": per_tuple,
    }


def test_wall_timeout_noops_without_posix_alarm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(universal_scenarios.signal, "SIGALRM", raising=False)
    monkeypatch.delattr(universal_scenarios.signal, "alarm", raising=False)

    with universal_scenarios._scenario_wall_timeout():
        pass


def test_wall_timeout_installs_and_restores_alarm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous_handler = object()
    handlers: list[tuple[int, object]] = []
    alarms: list[int] = []

    def fake_signal(signum: int, handler: object) -> object:
        handlers.append((signum, handler))
        return previous_handler

    def fake_alarm(seconds: int) -> None:
        alarms.append(seconds)

    monkeypatch.setattr(universal_scenarios.signal, "SIGALRM", 14, raising=False)
    monkeypatch.setattr(universal_scenarios.signal, "signal", fake_signal)
    monkeypatch.setattr(universal_scenarios.signal, "alarm", fake_alarm, raising=False)

    with universal_scenarios._scenario_wall_timeout():
        assert alarms == [universal_scenarios.SCENARIO_WALL_TIMEOUT_SECONDS]

    assert alarms == [universal_scenarios.SCENARIO_WALL_TIMEOUT_SECONDS, 0]
    assert handlers == [
        (14, universal_scenarios._alarm_handler),
        (14, previous_handler),
    ]


@pytest.mark.parametrize(
    ("data", "accepted"),
    [
        (
            _result_data(
                {
                    "success": True,
                    "resolution_success": True,
                    "lock_consistent": True,
                    "timed_out": False,
                }
            ),
            True,
        ),
        (
            _result_data(
                {
                    "success": True,
                    "resolution_success": True,
                    "lock_consistent": False,
                    "timed_out": False,
                }
            ),
            False,
        ),
        (
            _result_data(
                {
                    "success": False,
                    "resolution_success": False,
                    "expected_failure": True,
                    "skip_on_fail": True,
                    "timed_out": False,
                }
            ),
            True,
        ),
        (
            _result_data(
                {
                    "success": False,
                    "resolution_success": False,
                    "expected_failure": True,
                    "skip_on_fail": True,
                    "timed_out": True,
                }
            ),
            False,
        ),
        (
            _result_data(
                {
                    "success": False,
                    "resolution_success": False,
                    "expected_failure": True,
                    "timed_out": False,
                }
            ),
            False,
        ),
        (_result_data({"success": True}, schema=1), False),
        ({}, False),
    ],
)
def test_result_is_accepted(data: dict, accepted: bool) -> None:
    assert universal_scenarios.result_is_accepted(data) is accepted
    assert universal_summary.result_is_accepted(data) is accepted


def test_result_contract_rejects_contradictory_aggregates() -> None:
    result = {
        "success": True,
        "resolution_success": True,
        "lock_consistent": True,
    }

    wrong_total = _result_data(result)
    wrong_total["stats"]["decisions_total"] += 1
    assert universal_scenarios.result_is_well_formed(wrong_total) is False

    wrong_pin = _result_data(result)
    wrong_pin["merged_pins"]["foo"][0]["version"] = "2.0"
    assert universal_scenarios.result_is_well_formed(wrong_pin) is False

    vacuous = _result_data(result)
    vacuous["per_tuple"] = []
    vacuous["merged_pins"] = {}
    for field in (
        "backjumps_total",
        "conflicts_total",
        "decisions_total",
        "distributions_seen_total",
        "diverging_packages",
        "merged_packages",
        "metadata_fetched_total",
        "rounds_total",
        "tuples_fail",
        "tuples_ok",
        "tuples_recorded",
    ):
        vacuous["stats"][field] = 0
    assert universal_scenarios.result_is_well_formed(vacuous) is False


def test_result_contract_requires_the_complete_input_shape() -> None:
    result = _result_data(
        {
            "success": True,
            "resolution_success": True,
            "lock_consistent": True,
        }
    )

    for field in tuple(result["input"]):
        missing = json.loads(json.dumps(result))
        missing["input"].pop(field)
        assert universal_scenarios.result_is_well_formed(missing) is False, field

    unexpected = json.loads(json.dumps(result))
    unexpected["input"]["unused"] = True
    assert universal_scenarios.result_is_well_formed(unexpected) is False


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source", {"commit": "a" * 40, "dirty": False}),
        ("python_order", "newest-first"),
        ("python_versions", []),
        ("python_versions", ["3.11", "3.11"]),
        ("requirements", []),
        ("platforms", ["linux_x86_64", "linux_x86_64"]),
        ("align_across_tuples", "true"),
        ("resolution_strategy", "newest"),
        ("resolution_strategy", []),
        ("dist_policy", "anything"),
        ("build_policy", "always"),
        ("trust_unverified_sdist_deps", "false"),
        ("skip_on_fail", "false"),
        ("expect_conflict", "true"),
    ],
)
def test_result_contract_validates_input_fields(field: str, value: object) -> None:
    data = _result_data(
        {
            "success": True,
            "resolution_success": True,
            "lock_consistent": True,
        }
    )
    data["input"][field] = value

    assert universal_scenarios.result_is_well_formed(data) is False


def test_result_contract_validates_optional_input_fields() -> None:
    data = _result_data(
        {
            "success": True,
            "resolution_success": True,
            "lock_consistent": True,
        }
    )
    data["input"]["constraints"] = ["foo<2"]
    for datetime_value in (
        "2025-06-01",
        "2025-06-01 00:00:00",
        "2025-06-01T00:00:00.123456789Z",
        "2025-06-01T00:00:00.1+05:30",
        "2025-06-01T00:00:00.1-05:30",
        "2025-06-01T00:00:00.1+0000",
        "2025-06-01T00:00:00.1+00",
        "2025-06-01T23:59:59.9+23:59",
    ):
        data["input"]["datetime"] = datetime_value
        assert universal_scenarios.result_is_well_formed(data) is True

    for field, value in (
        ("constraints", []),
        ("dependency_metadata", {"pkg==1": [False]}),
        ("datetime", "not-a-date"),
        ("datetime", "2025-W22-7T00:00:00Z"),
        ("datetime", "20250601T000000Z"),
        ("datetime", "2025-06-01T00:00:00,1Z"),
        ("datetime", "2025-06-01T24:00:00Z"),
        ("datetime", "2025-06-01T23:60:00Z"),
        ("datetime", "2025-06-01T23:59:60Z"),
        ("datetime", "2025-06-01T23:59:59+24"),
        ("datetime", "2025-06-01T23:59:59+12:60"),
    ):
        invalid = json.loads(json.dumps(data))
        invalid["input"][field] = value
        assert universal_scenarios.result_is_well_formed(invalid) is False


@pytest.mark.parametrize("versions", [["3.10"], ["3.11", "3.12"]])
def test_summary_rejects_results_from_a_different_python_matrix(
    versions: list[str],
) -> None:
    report = _result_data(
        {"resolution_success": False, "skip_on_fail": True, "expected_failure": True}
    )
    report["input"]["python_versions"] = versions
    assert not universal_summary.result_is_accepted(report)


def test_result_contract_allows_multiple_slices_per_declared_cell() -> None:
    data = _result_data(
        {
            "success": True,
            "resolution_success": True,
            "lock_consistent": True,
        }
    )
    second = json.loads(json.dumps(data["per_tuple"][0]))
    second["label"] = "cp311-linux_x86_64-slice-2"
    second["pins"]["foo"] = "2.0"
    data["per_tuple"].append(second)
    data["merged_pins"]["foo"].append({"version": "2.0", "target": second["label"]})
    data["stats"].update(
        {
            "tuples_recorded": 2,
            "tuples_ok": 2,
            "decisions_total": 4,
            "rounds_total": 6,
            "metadata_fetched_total": 2,
            "distributions_seen_total": 8,
            "diverging_packages": 1,
        }
    )

    assert universal_scenarios.result_is_well_formed(data) is True
    assert universal_scenarios.result_is_accepted(data) is True


@pytest.mark.parametrize(
    ("filename", "errors"),
    [
        ("foo-2.0-py3-none-any.whl", ("foo-2.0", "package version '1.0'")),
        ("foo-1.0-cp311-cp311-win_amd64.whl", ("No wheel found", "foo")),
        ("foo-1.0-py3-none-any.whl", ()),
    ],
    ids=["wrong-version", "wrong-platform", "installable"],
)
def test_lock_consistency_requires_an_installable_lock(
    filename: str, errors: tuple[str, ...]
) -> None:
    target = ResolveTarget.for_declared(
        python_version="3.11",
        spec=PlatformSpec("linux_x86_64"),
    )
    wheel = WheelArtifact(
        filename=filename,
        url=f"https://example.test/{filename}",
        hashes=(("sha256", "a" * 64),),
    )
    pin = IndexPin(
        name="foo",
        version="1.0",
        index="https://pypi.org/simple",
        wheels=(wheel,),
    )
    target_result = TargetResult(
        target=target,
        success=True,
        pins={"foo": Version("1.0")},
        lock=TargetLock(target=target, pins={"foo": pin}),
    )
    result = ResolveResult(
        targets=(target,),
        target_results=[target_result],
    )

    consistent, problems = universal_scenarios.check_lock_consistency(result)

    assert consistent is (not errors)
    if errors:
        assert len(problems) == 1
        assert all(detail in problems[0] for detail in errors)
    else:
        assert problems == []


def test_matching_version_with_another_wheel_digest_fails_consistency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = ResolveTarget.for_declared(
        python_version="3.12", spec=PlatformSpec("linux_x86_64")
    )
    wheel = WheelArtifact(
        "foo-1-py3-none-any.whl",
        "https://example.test/foo.whl",
        (("sha256", "a" * 64),),
    )
    pin = IndexPin("foo", "1", "https://example.test/simple", wheels=(wheel,))
    row = TargetResult(
        target=target,
        success=True,
        pins={"foo": Version("1")},
        lock=TargetLock(target, {"foo": pin}),
    )
    result = ResolveResult(targets=(target,), target_results=[row])
    render = universal_scenarios.render_lock

    def change_digest(value: LockInput) -> str:
        return render(value).replace("a" * 64, "b" * 64)

    monkeypatch.setattr(universal_scenarios, "render_lock", change_digest)
    consistent, problems = universal_scenarios.check_lock_consistency(result)

    assert not consistent
    assert len(problems) == 1
    assert target.label in problems[0]
    assert "foo" in problems[0]


def test_lock_inconsistency_fails_and_pins_are_retained(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target, resolve_result = _successful_result()

    monkeypatch.setattr(universal_scenarios, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(universal_scenarios, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(universal_scenarios, "Urllib3AsyncTransport", object)
    monkeypatch.setattr(universal_scenarios, "FetchCoordinator", _FakeCoordinator)
    monkeypatch.setattr(
        universal_scenarios,
        "resolve_with_coordinator",
        lambda *_args, **_kwargs: resolve_result,
    )
    monkeypatch.setattr(
        universal_scenarios,
        "check_lock_consistency",
        lambda _result: (False, ["projection mismatch"]),
    )

    accepted = universal_scenarios.process_scenario(
        "example",
        {
            "python": ">=3.11,<3.12",
            "platforms": ["linux_x86_64"],
            "requirements": ["foo"],
        },
        "commit",
        force=True,
        source=_CLEAN_SOURCE,
    )

    data = json.loads((tmp_path / "commit" / "universal" / "example.json").read_text())
    assert accepted is False

    assert (
        data["input"]["benchmark_schema"] == universal_scenarios.RESULT_SCHEMA_VERSION
    )
    assert data["input"]["scenario"] == "example"
    assert data["input"]["source"] == _CLEAN_SOURCE

    assert data["input"]["build_policy"] == "never"
    assert data["input"]["dist_policy"] == "wheel-or-sdist"
    assert data["input"]["trust_unverified_sdist_deps"] is False
    assert data["input"]["skip_on_fail"] is False
    assert data["input"]["reason"] == ""

    assert data["result"]["resolution_success"] is True
    assert data["result"]["success"] is False

    assert data["per_tuple"][0]["pins"] == {"foo": "1.0"}
    assert data["merged_pins"] == {"foo": [{"version": "1.0", "target": target.label}]}

    capsys.readouterr()
    assert (
        universal_scenarios.process_scenario(
            "example",
            {
                "python": ">=3.11,<3.12",
                "platforms": ["linux_x86_64"],
                "requirements": ["foo"],
            },
            "commit",
            force=False,
            source=_CLEAN_SOURCE,
        )
        is False
    )
    assert "example CACHED FAILURE" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("requirements", "max_iterations", "proofs", "accepted_settings"),
    [
        (["pkg==2"], None, [True, True], ("expect_conflict", "skip_on_fail")),
        (["pkg"], None, [None, None], ("skip_on_fail",)),
        (
            ["pkg", "pkg==2; sys_platform == 'linux'"],
            None,
            [True, None],
            ("skip_on_fail",),
        ),
        (["pkg"], 1, [False, False], ()),
        (
            ["pkg==2; sys_platform == 'linux'", "pkg; sys_platform == 'darwin'"],
            2,
            [True, False],
            (),
        ),
    ],
    ids=["conflicts", "locks", "conflict-and-lock", "limits", "conflict-and-limit"],
)
def test_conflict_expectations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    requirements: list[str],
    max_iterations: int | None,
    proofs: list[bool | None],
    accepted_settings: tuple[str, ...],
) -> None:
    calls = 0
    wheel = make_wheel("1", hashes=(("sha256", "a" * 64),))
    dependency = make_wheel("1", package="dep", hashes=(("sha256", "b" * 64),))

    def fetch(*_args: object, **_kwargs: object) -> nullcontext[FakeFetchPort]:
        nonlocal calls
        calls += 1
        return nullcontext(
            make_coordinator(
                listings={"pkg": [wheel], "dep": [dependency]},
                metadata_by_url={
                    wheel.url + ".metadata": make_metadata("pkg", "1", "dep"),
                    dependency.url + ".metadata": make_metadata("dep", "1"),
                },
            )
        )

    monkeypatch.setattr(universal_scenarios, "FetchCoordinator", fetch)
    monkeypatch.setattr(universal_scenarios, "Urllib3AsyncTransport", object)
    monkeypatch.setattr(universal_scenarios, "CACHE_DIR", tmp_path / "cache")
    if max_iterations is not None:
        monkeypatch.setattr(
            engine, "Resolver", partial(engine.Resolver, max_iterations=max_iterations)
        )

    scenario = {
        **_universal_scenario("linux_x86_64", "macos_arm64"),
        "requirements": requirements,
    }

    def run(setting: str) -> bool:
        return universal_scenarios.process_scenario(
            "case",
            {**scenario, setting: True},
            "run",
            force=False,
            output_dir=tmp_path,
            source=_CLEAN_SOURCE,
        )

    path = tmp_path / "case.json"
    for setting in ("expect_conflict", "skip_on_fail"):
        accepted = setting in accepted_settings
        assert run(setting) is accepted
        report = json.loads(path.read_text())
        assert [
            target.get("proved_conflict") for target in report["per_tuple"]
        ] == proofs
        assert universal_summary.result_is_accepted(report) is accepted
        assert run(setting) is accepted
    assert calls == 2

    # Older reports treated any resolver failure as an expected conflict.
    if report["result"]["resolution_success"] is False:
        for target in report["per_tuple"]:
            target.pop("proved_conflict", None)
        report["result"]["expected_failure"] = True
        path.write_text(json.dumps(report))
        assert not universal_summary.result_is_accepted(report)
        assert run("skip_on_fail") is ("skip_on_fail" in accepted_settings)
        assert calls == 3


def test_skip_on_fail_does_not_accept_post_resolution_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, resolve_result = _successful_result()
    monkeypatch.setattr(universal_scenarios, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(universal_scenarios, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(universal_scenarios, "Urllib3AsyncTransport", object)
    monkeypatch.setattr(universal_scenarios, "FetchCoordinator", _FakeCoordinator)
    monkeypatch.setattr(
        universal_scenarios,
        "resolve_with_coordinator",
        lambda *_args, **_kwargs: resolve_result,
    )

    def fail_lock_check(_result: object) -> tuple[bool, list[str]]:
        raise RuntimeError("projection crashed")

    monkeypatch.setattr(universal_scenarios, "check_lock_consistency", fail_lock_check)

    accepted = universal_scenarios.process_scenario(
        "example",
        {
            "python": ">=3.11,<3.12",
            "platforms": ["linux_x86_64"],
            "requirements": ["foo"],
            "skip_on_fail": True,
        },
        "commit",
        force=True,
        source=_CLEAN_SOURCE,
    )

    data = json.loads((tmp_path / "commit" / "universal" / "example.json").read_text())
    assert accepted is False

    assert data["result"]["resolution_success"] is True
    assert data["result"]["expected_failure"] is False
    assert data["result"]["timed_out"] is False
    assert data["result"]["error"] == "RuntimeError: projection crashed"

    assert data["stats"]["tuples_total"] == 1
    assert data["stats"]["tuples_recorded"] == 1

    assert data["per_tuple"][0]["pins"] == {"foo": "1.0"}
    assert data["merged_pins"] == {"foo": [{"version": "1.0", "target": target.label}]}


def test_cached_result_must_match_the_shape_and_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _target, resolve_result = _successful_result()
    calls = 0

    def resolve(*_args: object, **_kwargs: object) -> object:
        nonlocal calls
        calls += 1
        return resolve_result

    monkeypatch.setattr(universal_scenarios, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(universal_scenarios, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(universal_scenarios, "Urllib3AsyncTransport", object)
    monkeypatch.setattr(universal_scenarios, "FetchCoordinator", _FakeCoordinator)
    monkeypatch.setattr(universal_scenarios, "resolve_with_coordinator", resolve)
    monkeypatch.setattr(
        universal_scenarios, "check_lock_consistency", lambda _result: (True, [])
    )
    scenario = {
        "python": ">=3.11,<3.12",
        "platforms": ["linux_x86_64"],
        "requirements": ["foo"],
    }

    assert universal_scenarios.process_scenario(
        "example", scenario, "label", force=True, source=_CLEAN_SOURCE
    )
    result_path = tmp_path / "label" / "universal" / "example.json"
    malformed = json.loads(result_path.read_text())
    malformed.pop("stats")
    result_path.write_text(json.dumps(malformed))
    assert universal_scenarios.process_scenario(
        "example", scenario, "label", force=False, source=_CLEAN_SOURCE
    )
    wrong_target = json.loads(result_path.read_text())
    wrong_target["per_tuple"][0]["python_version"] = "3.10"
    result_path.write_text(json.dumps(wrong_target))
    assert universal_scenarios.process_scenario(
        "example", scenario, "label", force=False, source=_CLEAN_SOURCE
    )
    assert (
        json.loads(result_path.read_text())["per_tuple"][0]["python_version"] == "3.11"
    )

    other_source: SourceState = {"commit": "b" * 40, "dirty": False, "diff_hash": None}
    assert universal_scenarios.process_scenario(
        "example", scenario, "label", force=False, source=other_source
    )
    unknown_source: SourceState = {"commit": "c" * 40, "dirty": True, "diff_hash": None}
    assert universal_scenarios.process_scenario(
        "example", scenario, "label", force=False, source=unknown_source
    )
    assert universal_scenarios.process_scenario(
        "example", scenario, "label", force=False, source=unknown_source
    )

    assert calls == 6
    data = json.loads(result_path.read_text())
    assert data["input"]["source"] == unknown_source


def test_run_fails_if_the_resolver_returns_a_lock_for_another_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, python_311_result = _successful_result()
    monkeypatch.setattr(universal_scenarios, "FetchCoordinator", _FakeCoordinator)
    monkeypatch.setattr(universal_scenarios, "Urllib3AsyncTransport", object)
    monkeypatch.setattr(
        universal_scenarios,
        "resolve_with_coordinator",
        lambda *args, **kwargs: python_311_result,
    )
    monkeypatch.setattr(
        universal_scenarios, "check_lock_consistency", lambda result: (True, [])
    )
    scenario = {**_universal_scenario("linux_x86_64"), "python": "==3.10.*"}

    assert not universal_scenarios.process_scenario(
        "wrong-python",
        scenario,
        "run",
        force=True,
        output_dir=tmp_path,
        source=_CLEAN_SOURCE,
    )
    assert "FAILED" in capsys.readouterr().out


def test_wheel_metadata_for_one_release_changes_the_cached_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheel = make_wheel(
        "1.0", tag="cp310-cp310-win_amd64", hashes=(("sha256", "a" * 64),)
    )
    sdist = make_sdist("1.0", hashes=(("sha256", "b" * 64),))
    dependency = make_wheel("2.0", package="dep", hashes=(("sha256", "c" * 64),))

    def fetch(*_args: object, **_kwargs: object) -> nullcontext[FakeFetchPort]:
        return nullcontext(
            make_coordinator(
                listings={"pkg": [wheel, sdist], "dep": [dependency]},
                metadata_by_url={
                    wheel.url + ".metadata": make_metadata("pkg", "1.0", "dep==2"),
                    dependency.url + ".metadata": make_metadata("dep", "2.0"),
                },
                sdist_pkg_info="Metadata-Version: 2.1\nName: pkg\nVersion: 1.0\n",
            )
        )

    monkeypatch.setattr(universal_scenarios, "FetchCoordinator", fetch)
    monkeypatch.setattr(universal_scenarios, "Urllib3AsyncTransport", object)
    scenario = {**_universal_scenario("linux_x86_64"), "requirements": ["pkg"]}

    def run() -> bool:
        return universal_scenarios.process_scenario(
            "case",
            scenario,
            "run",
            force=False,
            output_dir=tmp_path,
            source=_CLEAN_SOURCE,
        )

    assert not run()
    scenario["assume_universal_deps"] = {"Pkg": "==1.0"}
    assert run()
    report = json.loads((tmp_path / "case.json").read_text())
    assert report["per_tuple"][0]["pins"] == {"pkg": "1.0", "dep": "2.0"}
    assert report["result"]["lock_consistent"]
    assert report["input"]["assume_universal_deps"] == {"pkg": "==1.0"}

    scenario["assume_universal_deps"] = {"pkg": ">=2"}
    assert not run()


@pytest.mark.parametrize(
    ("version", "other_version"), [("1.0", "1.1"), ("1.0+build", "1.0")]
)
def test_declared_dependencies_change_the_lock_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str, other_version: str
) -> None:
    sdist = make_sdist(version, hashes=(("sha256", "a" * 64),))
    wheel = make_wheel("2.0", package="dep", hashes=(("sha256", "b" * 64),))

    def fetch(*_args: object, **_kwargs: object) -> nullcontext[FakeFetchPort]:
        return nullcontext(
            make_coordinator(
                listings={"pkg": [sdist], "dep": [wheel]},
                metadata_by_url={wheel.url + ".metadata": make_metadata("dep", "2.0")},
                sdist_pkg_info=f"Metadata-Version: 1.1\nName: pkg\nVersion: {version}\n",
            )
        )

    monkeypatch.setattr(universal_scenarios, "FetchCoordinator", fetch)
    monkeypatch.setattr(universal_scenarios, "Urllib3AsyncTransport", object)
    scenario = {**_universal_scenario("linux_x86_64"), "requirements": ["pkg"]}

    def run() -> bool:
        return universal_scenarios.process_scenario(
            "case",
            scenario,
            "run",
            force=False,
            output_dir=tmp_path,
            source=_CLEAN_SOURCE,
        )

    assert not run()
    scenario["dependency_metadata"] = {f"Pkg=={version}": ["dep>=2"]}
    assert run()
    path = tmp_path / "case.json"
    report = json.loads(path.read_text())
    assert report["input"]["dependency_metadata"] == {f"pkg=={version}": ["dep>=2"]}
    assert report["per_tuple"][0]["pins"] == {"pkg": version, "dep": "2.0"}
    assert report["result"]["lock_consistent"]

    scenario["dependency_metadata"] = {f"pkg=={version}": []}
    assert run()
    assert json.loads(path.read_text())["per_tuple"][0]["pins"] == {"pkg": version}
    scenario["dependency_metadata"] = {f"pkg=={other_version}": []}
    assert not run()


@pytest.mark.parametrize(
    ("value", "error"),
    [
        (["pkg"], TypeError),
        ({"pkg==1": "dep"}, TypeError),
        ({"pkg>=1": []}, ValueError),
        ({"pkg==1.*": []}, ValueError),
        ({"pkg==1": ["dep="]}, ValueError),
        ({"My-Pkg==1.0": [], "my_pkg==1": []}, ValueError),
    ],
)
def test_invalid_dependency_metadata_fails_preflight(
    value: object, error: type[Exception]
) -> None:
    scenario = {**_universal_scenario("linux_x86_64"), "dependency_metadata": value}
    with pytest.raises(error, match=r"example: .*dependency_metadata"):
        universal_scenarios.validate_scenario("example", scenario)


@pytest.mark.parametrize(
    ("value", "error"),
    [
        (["pkg"], TypeError),
        ({"pkg": False}, TypeError),
        ({"bad name": "==1"}, ValueError),
        ({"pkg": "one"}, ValueError),
        ({"my_pkg": "==1", "my-pkg": "==2"}, ValueError),
    ],
)
def test_invalid_wheel_metadata_override_fails_preflight(
    value: object, error: type[Exception]
) -> None:
    scenario = {**_universal_scenario("linux_x86_64"), "assume_universal_deps": value}
    with pytest.raises(error, match=r"example: .*assume_universal_deps"):
        universal_scenarios.validate_scenario("example", scenario)


def test_unknown_universal_setting_is_rejected() -> None:
    with pytest.raises(
        ValueError,
        match=r"example: unknown scenario setting\(s\): parallel",
    ):
        universal_scenarios.validate_scenario("example", {"parallel": True})


@pytest.mark.parametrize(
    ("name", "valid"),
    [
        ("a", True),
        ("a" * 128, True),
        ("a" * 129, False),
        ("A.b-c_1", True),
        ("_manifest", False),
        ("_MANIFEST", False),
        ("_manifest.json", True),
        ("../escape", False),
        (r"parent\child", False),
        (".hidden", False),
        ("-flag", False),
        ("trailing.", False),
        ("café", False),
        *((name, False) for name in _WINDOWS_DEVICE_NAMES),
        *((name, False) for name in _WINDOWS_DEVICE_NAMES_WITH_EXTENSIONS),
        *((name, True) for name in _PORTABLE_WINDOWS_DEVICE_NEAR_MISSES),
    ],
)
def test_universal_scenario_names_produce_portable_result_files(
    name: str,
    valid: bool,
) -> None:

    assert universal_scenarios.is_portable_scenario_name(name) is valid


@pytest.mark.parametrize(
    ("name", "well_formed"),
    [
        ("example", True),
        ("_manifest", False),
        ("_manifest.json", True),
    ],
)
def test_universal_result_contract_uses_portable_scenario_names(
    name: str,
    well_formed: bool,
) -> None:
    data = _result_data(
        {
            "success": True,
            "resolution_success": True,
            "lock_consistent": True,
            "timed_out": False,
        }
    )
    data["input"]["scenario"] = name

    assert universal_scenarios.result_is_well_formed(data) is well_formed


def test_universal_scenario_names_cannot_collide_case_insensitively() -> None:

    with pytest.raises(
        ValueError,
        match=(
            "universal scenario names collide on case-insensitive filesystems: "
            "'Example' / 'example'"
        ),
    ):
        universal_scenarios._validate_scenario_names(["Example", "example"])


def test_duplicate_universal_platforms_are_rejected_in_declaration_order() -> None:

    with pytest.raises(
        ValueError,
        match=r"^example: platforms has duplicate entry: 'windows_amd64'$",
    ):
        universal_scenarios.validate_scenario(
            "example",
            _universal_scenario(
                "linux_x86_64",
                "windows_amd64",
                "macos_arm64",
                "windows_amd64",
                "linux_x86_64",
            ),
        )


@pytest.mark.parametrize(
    ("scenario_name", "scenario", "message"),
    [
        (
            "example",
            _universal_scenario(
                "linux_x86_64",
                "macos_arm64",
                "linux_x86_64",
            ),
            r"^example: platforms has duplicate entry: 'linux_x86_64'$",
        ),
        (
            "_manifest",
            _universal_scenario("linux_x86_64"),
            r"^invalid universal scenario name\(s\): '_manifest'$",
        ),
    ],
)
def test_process_rejects_invalid_scenarios_before_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario_name: str,
    scenario: dict[str, object],
    message: str,
) -> None:

    def unexpected_transport() -> None:
        pytest.fail("transport constructed for an invalid scenario")

    monkeypatch.setattr(
        universal_scenarios, "Urllib3AsyncTransport", unexpected_transport
    )
    output_dir = tmp_path / "results"

    with pytest.raises(ValueError, match=message):
        universal_scenarios.process_scenario(
            scenario_name,
            scenario,
            "commit",
            force=True,
            output_dir=output_dir,
            source=_CLEAN_SOURCE,
        )

    assert not output_dir.exists()


def test_universal_boolean_settings_do_not_coerce_strings() -> None:
    with pytest.raises(
        TypeError,
        match="example: align_across_tuples must be a boolean",
    ):
        universal_scenarios.validate_scenario(
            "example",
            {
                "python": ">=3.11,<3.12",
                "platforms": ["linux_x86_64"],
                "requirements": ["foo"],
                "align_across_tuples": "false",
            },
        )


def test_main_preflights_every_universal_scenario(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenarios_dir = tmp_path / "scenarios"
    scenarios_dir.mkdir()
    (scenarios_dir / "universal.toml").write_text(
        """[valid]
python = ">=3.11,<3.12"
platforms = ["linux_x86_64"]
requirements = ["foo"]

[duplicate]
python = ">=3.11,<3.12"
platforms = ["linux_x86_64", "linux_x86_64"]
requirements = ["bar"]

[valid-after]
python = ">=3.11,<3.12"
platforms = ["macos_arm64"]
requirements = ["baz"]
"""
    )
    results_dir = tmp_path / "results"
    processed: list[str] = []

    def record_process(name: str, *_args: object, **_kwargs: object) -> bool:
        processed.append(name)
        return True

    monkeypatch.setattr(universal_scenarios, "SCENARIOS_DIR", scenarios_dir)
    monkeypatch.setattr(universal_scenarios, "RESULTS_DIR", results_dir)
    monkeypatch.setattr(
        universal_scenarios, "get_git_source_state", lambda: _CLEAN_SOURCE
    )
    monkeypatch.setattr(universal_scenarios, "process_scenario", record_process)

    with pytest.raises(
        ValueError,
        match=r"^duplicate: platforms has duplicate entry: 'linux_x86_64'$",
    ):
        universal_scenarios.main(["--commit", "label"])

    assert processed == []
    assert not (results_dir / "label" / "universal").exists()


def test_main_rejects_an_unselected_manifest_scenario_name_before_any_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenarios_dir = tmp_path / "scenarios"
    scenarios_dir.mkdir()
    (scenarios_dir / "universal.toml").write_text(
        """[valid]
python = ">=3.11,<3.12"
platforms = ["linux_x86_64"]
requirements = ["foo"]

[_manifest]
python = ">=3.11,<3.12"
platforms = ["linux_x86_64"]
requirements = ["bar"]

[valid-after]
python = ">=3.11,<3.12"
platforms = ["macos_arm64"]
requirements = ["baz"]
"""
    )
    results_dir = tmp_path / "results"
    processed: list[str] = []

    def record_process(name: str, *_args: object, **_kwargs: object) -> bool:
        processed.append(name)
        return True

    monkeypatch.setattr(universal_scenarios, "SCENARIOS_DIR", scenarios_dir)
    monkeypatch.setattr(universal_scenarios, "RESULTS_DIR", results_dir)
    monkeypatch.setattr(
        universal_scenarios, "get_git_source_state", lambda: _CLEAN_SOURCE
    )
    monkeypatch.setattr(universal_scenarios, "process_scenario", record_process)

    with pytest.raises(
        ValueError,
        match=r"^invalid universal scenario name\(s\): '_manifest'$",
    ):
        universal_scenarios.main(["--commit", "label", "--scenario", "valid"])

    assert processed == []
    assert not (results_dir / "label").exists()


def test_main_exits_nonzero_for_unexpected_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(universal_scenarios, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(
        universal_scenarios, "get_git_source_state", lambda: _CLEAN_SOURCE
    )
    full_dir = tmp_path / "label" / "universal"
    full_dir.mkdir(parents=True)
    full_manifest = full_dir / "_manifest.json"
    full_manifest.write_text('{"existing": true}')

    def fake_process(
        name: str,
        _scenario: dict,
        _commit: str,
        *,
        force: bool,
        output_dir: Path,
        source: dict,
    ) -> bool:
        assert force is False
        assert source == _CLEAN_SOURCE
        (output_dir / f"{name}.json").write_text("{}")
        return False

    monkeypatch.setattr(universal_scenarios, "process_scenario", fake_process)

    with pytest.raises(SystemExit, match="1"):
        universal_scenarios.main(["--commit", "label", "--scenario", "marker-heavy"])

    manifest = json.loads(
        (tmp_path / "label" / "universal-selected" / "_manifest.json").read_text()
    )
    assert manifest["run_kind"] == "selected"
    assert manifest["complete"] is True
    assert manifest["completed_scenarios"] == ["marker-heavy"]
    assert full_manifest.read_text() == '{"existing": true}'


@pytest.mark.parametrize("edited", [False, True])
def test_main_records_the_full_scenario_set_and_ending_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    edited: bool,
) -> None:
    monkeypatch.setattr(universal_scenarios, "RESULTS_DIR", tmp_path)
    ending_source = _DIRTY_SOURCE if edited else _CLEAN_SOURCE
    revisions = iter((_CLEAN_SOURCE, ending_source))
    monkeypatch.setattr(
        universal_scenarios, "get_git_source_state", lambda: next(revisions)
    )

    def fake_process(
        name: str,
        _scenario: dict,
        commit: str,
        *,
        force: bool,
        output_dir: Path,
        source: dict,
    ) -> bool:
        assert force is False
        assert source == _CLEAN_SOURCE
        assert output_dir == tmp_path / commit / "universal"
        (output_dir / f"{name}.json").write_text("{}")
        return True

    monkeypatch.setattr(universal_scenarios, "process_scenario", fake_process)

    if edited:
        with pytest.raises(SystemExit) as caught:
            universal_scenarios.main([])
        assert caught.value.code == 1
    else:
        universal_scenarios.main([])

    manifest = json.loads(
        (tmp_path / _SOURCE_COMMIT / "universal" / "_manifest.json").read_text()
    )
    assert manifest["run_kind"] == "full"
    assert manifest["complete"] is (not edited)
    assert manifest["available_scenarios"] == manifest["selected_scenarios"]
    assert manifest["available_scenarios"] == manifest["completed_scenarios"]
    assert manifest["source"] == _CLEAN_SOURCE
    assert manifest["source_end"] == ending_source
    configured = universal_scenarios.tomllib.loads(
        (universal_scenarios.SCENARIOS_DIR / "universal.toml").read_text()
    )
    assert manifest["available_scenarios"] == sorted(configured)


def test_universal_scenarios_only_override_alignment_for_noalign_cases() -> None:
    scenarios = universal_scenarios.tomllib.loads(
        (universal_scenarios.SCENARIOS_DIR / "universal.toml").read_text()
    )

    assert {
        name
        for name, scenario in scenarios.items()
        if scenario.get("align_across_tuples") is False
    } == {
        "apache-airflow-universal-noalign",
        "legacy-36-root-noalign",
        "numpy-wide-python-diverge",
    }
    assert not any(
        scenario.get("align_across_tuples") is True for scenario in scenarios.values()
    )


def _summary_directory(
    root: Path,
    *,
    kind: str = "full",
    start: Mapping[str, object] = _CLEAN_SOURCE,
    end: Mapping[str, object] | None = _CLEAN_SOURCE,
    available: tuple[str, ...] = ("example",),
    selected: tuple[str, ...] = ("example",),
    completed: tuple[str, ...] = ("example",),
) -> Path:
    """Write the manifest a reader sees after the run has ended."""
    directory = root / "run" / "universal"
    directory.mkdir(parents=True)
    manifest = {
        "benchmark_schema": 6,
        "commit": "run",
        "source": start,
        "source_end": end,
        "run_kind": kind,
        "available_scenarios": available,
        "selected_scenarios": selected,
        "completed_scenarios": completed,
        "complete": True,
    }
    (directory / "_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return directory


@pytest.mark.parametrize(
    ("names", "valid"),
    [
        (["example"], True),
        (["_manifest"], False),
        (["_manifest.json"], True),
        (["Example", "example"], False),
    ],
)
def test_summary_requires_portable_distinct_scenario_names(
    names: list[str],
    valid: bool,
) -> None:
    assert universal_summary._valid_scenario_names(names) is valid


@pytest.mark.parametrize(
    ("result", "schema", "exit_code"),
    [
        (
            {
                "success": False,
                "resolution_success": None,
                "expected_failure": False,
                "skip_on_fail": False,
                "timed_out": True,
                "lock_consistent": None,
                "error": "scenario exceeded wall-clock budget",
            },
            6,
            1,
        ),
        (
            {
                "success": False,
                "resolution_success": False,
                "expected_failure": True,
                "skip_on_fail": True,
                "timed_out": False,
                "lock_consistent": None,
            },
            6,
            0,
        ),
        (
            {
                "success": False,
                "resolution_success": False,
                "expected_failure": True,
                "skip_on_fail": False,
                "timed_out": False,
                "lock_consistent": None,
            },
            6,
            1,
        ),
        (
            {
                "success": True,
                "resolution_success": True,
                "expected_failure": False,
                "skip_on_fail": False,
                "timed_out": False,
                "lock_consistent": True,
            },
            5,
            1,
        ),
    ],
)
def test_summary_exit_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    result: dict[str, object],
    schema: int,
    exit_code: int,
) -> None:
    result_dir = _summary_directory(tmp_path)
    data = _result_data(result, schema=schema)
    (result_dir / "example.json").write_text(json.dumps(data), encoding="utf-8")
    (result_dir / "removed.json").write_text(
        json.dumps(
            {
                "input": {"benchmark_schema": 2, "commit": "run"},
                "result": {"success": True},
                "stats": {"decisions_total": 999},
            }
        )
    )
    monkeypatch.setattr(universal_summary, "RESULTS_DIR", tmp_path)

    assert universal_summary.main(["run"]) == exit_code


@pytest.mark.parametrize("scope", ["total", "target"])
def test_unrepresentable_wall_time_invalidates_the_result(scope: str) -> None:
    report = _result_data(
        {"success": True, "resolution_success": True, "lock_consistent": True}
    )
    assert universal_summary.result_is_well_formed(report)

    row = report["stats"] if scope == "total" else report["per_tuple"][0]
    row["wall_time_seconds"] = 10**350
    assert not universal_summary.result_is_well_formed(report)


@pytest.mark.parametrize("command", ["runner", "summary"])
def test_universal_commands_reject_nested_result_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    output = tmp_path / "reports"
    if command == "runner":
        module = universal_scenarios
        monkeypatch.setattr(module, "SCENARIOS_DIR", tmp_path)
        (tmp_path / "universal.toml").write_text("")
        args = ["--commit", "topic/refresh"]
    else:
        module = universal_summary
        args = ["topic/refresh"]

    monkeypatch.setattr(module, "RESULTS_DIR", output)
    with pytest.raises(SystemExit) as error:
        module.main([*args])

    assert error.value.code == 2
    assert not output.exists()


def test_summary_exits_nonzero_without_results(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(universal_summary, "RESULTS_DIR", tmp_path)

    assert universal_summary.main(["missing"]) == 1


def test_summary_rejects_a_selected_run_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Even a selected run covering every available name cannot own a full report.
    result_dir = _summary_directory(tmp_path, kind="selected")
    data = _result_data(
        {"success": True, "resolution_success": True, "lock_consistent": True}
    )
    (result_dir / "example.json").write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(universal_summary, "RESULTS_DIR", tmp_path)

    assert universal_summary.authoritative_result_paths(result_dir) is None
    assert universal_summary.main(["run"]) == 1


@pytest.mark.parametrize(
    ("selected", "completed", "accepted"),
    [
        (("a", "b"), ("b", "a"), True),
        (("a",), ("a", "b"), False),
        (("a", "b"), ("a",), False),
        (("a", "b"), ("b", "b"), False),
    ],
)
def test_summary_matches_all_three_scenario_sets(
    tmp_path: Path,
    selected: tuple[str, ...],
    completed: tuple[str, ...],
    accepted: bool,
) -> None:
    result_dir = _summary_directory(
        tmp_path, available=("b", "a"), selected=selected, completed=completed
    )
    first = result_dir / "a.json"
    second = result_dir / "b.json"
    first.touch()
    second.touch()

    result = universal_summary.authoritative_result_paths(result_dir)

    if accepted:
        assert result == ([first, second], "run", _CLEAN_SOURCE)
    else:
        assert result is None


@pytest.mark.parametrize(
    ("start", "end", "accepted"),
    [
        (_CLEAN_SOURCE, _CLEAN_SOURCE, True),
        pytest.param(
            _CLEAN_SOURCE, {**_CLEAN_SOURCE, "dirty": 0}, False, id="numeric-flag"
        ),
        pytest.param(
            {"commit": "a" * 40, "dirty": False},
            {"commit": "a" * 40, "dirty": False},
            False,
            id="missing-diff-hash",
        ),
        pytest.param(
            {**_CLEAN_SOURCE, "extra": 1},
            {**_CLEAN_SOURCE, "extra": 1},
            False,
            id="unexpected-key",
        ),
        (_CLEAN_SOURCE, {**_CLEAN_SOURCE, "commit": "b" * 40}, False),
        (_CLEAN_SOURCE, None, False),
        (_DIRTY_SOURCE, _DIRTY_SOURCE, False),
    ],
)
def test_summary_requires_one_clean_source(
    tmp_path: Path,
    start: Mapping[str, object],
    end: Mapping[str, object] | None,
    accepted: bool,
) -> None:
    result_dir = _summary_directory(tmp_path, start=start, end=end)
    (result_dir / "example.json").touch()

    result = universal_summary.authoritative_result_paths(result_dir)

    assert (result is not None) is accepted
