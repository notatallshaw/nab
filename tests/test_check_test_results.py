"""Exercise the CI summary command with GitHub job results."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "tasks/ci/check_test_results.py"


def _run_check(
    jobs: str, skips: str, *, summary: Path | None = None
) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, str(_SCRIPT), jobs, skips]
    if summary is not None:
        command.extend(("--summary", str(summary)))

    return subprocess.run(  # noqa: S603 - fixed checkout script and serialized test data
        command, check=False, capture_output=True, text=True, timeout=30
    )


@pytest.mark.parametrize(
    ("result", "allowed", "status"),
    [
        pytest.param("success", False, 0, id="success"),
        pytest.param("skipped", True, 0, id="selected-skip"),
        pytest.param("skipped", False, 1, id="unexpected-skip"),
        pytest.param("failure", True, 1, id="skip-permission-keeps-failure"),
        pytest.param("cancelled", False, 1, id="cancelled"),
        pytest.param("abandoned", True, 1, id="skip-permission-keeps-abandonment"),
    ],
)
def test_job_report(tmp_path: Path, result: str, *, allowed: bool, status: int) -> None:
    jobs = {
        "select": {"result": "success", "outputs": {}},
        "test": {"result": "success", "outputs": {}},
        "benchmarks": {"result": result, "outputs": {}},
    }
    allowed_skips = ["benchmarks"] if allowed else []
    summary = tmp_path / "summary.md"
    summary.write_text("Earlier step\n", encoding="utf-8")

    completed = _run_check(json.dumps(jobs), json.dumps(allowed_skips), summary=summary)

    assert completed.returncode == status
    assert f"benchmarks reported {result!r}" in completed.stdout
    assert ("skip allowed" in completed.stdout) == (result == "skipped" and allowed)
    assert summary.read_text(encoding="utf-8") == "Earlier step\n" + completed.stdout
    assert completed.stderr == ""


@pytest.mark.parametrize(
    ("jobs", "allowed_skips", "detail"),
    [
        pytest.param('{"test": {}}', "[]", "missing its result", id="missing-result"),
        pytest.param("{}", "[]", "nonempty object", id="empty-results"),
        pytest.param("not json", "[]", "Invalid CI job results", id="invalid-json"),
        pytest.param(
            '{"test": {"result": "success"}}',
            "[1]",
            "list of job names",
            id="invalid-selected-skips",
        ),
    ],
)
def test_invalid_inputs_fail_closed(jobs: str, allowed_skips: str, detail: str) -> None:
    completed = _run_check(jobs, allowed_skips)

    assert completed.returncode == 1
    assert detail in completed.stdout
    assert completed.stderr == ""


def test_failed_selector_has_no_skip_output() -> None:
    jobs = {"select": {"result": "failure"}, "test": {"result": "skipped"}}

    completed = _run_check(json.dumps(jobs), "")

    assert completed.returncode == 1
    assert "select reported 'failure'" in completed.stdout
    assert "test reported 'skipped'" in completed.stdout
    assert "skip allowed" not in completed.stdout
