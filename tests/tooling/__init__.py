"""Tests for development, release and CI tools that require a full checkout."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tasks.build_dists import REPO_ROOT

from nab_project.toml_io import load_path
from nab_test_support.lockfiles import table

if TYPE_CHECKING:
    from nab_test_support.lockfiles import Table

__all__ = ["REPO_ROOT", "hatch_environments"]


def hatch_environments() -> dict[str, Table]:
    """Read each Hatch environment as a table before checking its settings."""
    environments = table(load_path(REPO_ROOT / "hatch.toml"), "envs")
    return {name: table(environments, name) for name in environments}
