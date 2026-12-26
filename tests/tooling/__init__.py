"""Tests for development, release and CI tools that require a full checkout."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tasks.build_dists import REPO_ROOT

from nab_project import toml_io
from nab_test_support.lockfiles import table

if TYPE_CHECKING:
    from nab_test_support.lockfiles import Table

__all__ = ["REPO_ROOT", "hatch_environments"]


def hatch_environments() -> dict[str, Table]:
    """Read each Hatch environment as a table before checking its settings."""
    envs = table(toml_io.load_path(REPO_ROOT / "hatch.toml"), "envs")
    return {name: toml_io.require_table(value, name) for name, value in envs.items()}
