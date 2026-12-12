"""Environment helpers for CLI subprocess tests."""

import os


def unmeasured_subprocess_env() -> dict[str, str]:
    """Remove coverage startup settings from a child process environment."""
    return {
        name: value
        for name, value in os.environ.items()
        if name not in {"COVERAGE_PROCESS_CONFIG", "COVERAGE_PROCESS_START"}
    }
