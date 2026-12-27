"""Helpers for Python subprocess tests."""

from __future__ import annotations

import os
import subprocess
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path


def run_python(
    *args: str | Path,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a checkout script or module with the interpreter running these tests."""
    return subprocess.run(  # noqa: S603 - fixed interpreter and test-controlled arguments
        [sys.executable, *args],
        cwd=cwd,
        env=env,
        timeout=timeout,
        check=False,
        capture_output=True,
        text=True,
    )


def unmeasured_subprocess_env() -> dict[str, str]:
    """Remove coverage startup settings from a child process environment."""
    return {
        name: value
        for name, value in os.environ.items()
        if name not in {"COVERAGE_PROCESS_CONFIG", "COVERAGE_PROCESS_START"}
    }
