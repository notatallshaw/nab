"""Exercise the benchmark commands through their documented module paths."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.benchmark

_CHECKOUT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(
    "module",
    [
        "benchmarks.project.canary",
        "benchmarks.project.compare",
        "benchmarks.project.deterministic_smoke",
        "benchmarks.project.profile_scenario",
        "benchmarks.project.scenarios",
        "benchmarks.project.universal_scenarios",
        "benchmarks.project.universal_summary",
        "benchmarks.resolver.range_scenarios",
    ],
)
def test_benchmark_command_runs_from_checkout(module: str) -> None:
    result = subprocess.run(  # noqa: S603 - run a known benchmark module
        [sys.executable, "-m", module, "--help"],
        cwd=_CHECKOUT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout
