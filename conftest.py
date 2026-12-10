"""Register the workspace's development, CI and deep Hypothesis profiles."""

from __future__ import annotations

import os
import sys
import sysconfig

import pytest
from hypothesis import HealthCheck, settings

from nab_test_support.property_budgets import DEEP_EXAMPLES

pytest_plugins = ("nab_test_support.tests.conftest",)

settings.register_profile("dev", settings.get_profile("default"), max_examples=20)
settings.register_profile("ci", settings.get_profile("ci"), max_examples=200)
settings.register_profile(
    "deep",
    settings.get_profile("default"),
    max_examples=DEEP_EXAMPLES,
    deadline=None,
    print_blob=True,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "dev"))


def pytest_sessionfinish() -> None:
    """Reject free-threaded test runs that silently enabled the GIL."""
    if (
        sys.version_info >= (3, 13)
        and sysconfig.get_config_var("Py_GIL_DISABLED")
        and sys._is_gil_enabled()  # noqa: SLF001 - documented runtime GIL query
    ):
        pytest.exit("Free-threaded tests finished with the GIL enabled", returncode=1)
