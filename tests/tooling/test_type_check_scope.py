"""Check what each type checker sees when run through Nox."""

from __future__ import annotations

import noxfile
import tomli
from tasks.ci.workspaces import MEMBERS

from . import REPO_ROOT

TOOLS = tomli.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]
TREES = {*(f"{member}/src" for member in MEMBERS), "src"}


def test_checker_settings_cover_every_shipped_tree() -> None:
    assert set(TOOLS["pyright"]["include"]) >= TREES | {
        "tasks",
        "tests",
        "nab-candidates/tests",
        "nab-index/tests",
        "nab-markersets/tests",
        "nab-resolver/tests",
    }
    assert set(TOOLS["pyrefly"]["project-includes"]) >= TREES | {"tasks"}
    assert set(TOOLS["mypy"]["mypy_path"]) >= TREES


def test_nox_checks_shipped_modules_and_standalone_scripts() -> None:
    commands = noxfile.TYPE_CHECKERS
    scripts = {
        "benchmarks/project/compare.py",
        "benchmarks/project/universal_scenarios.py",
        "benchmarks/project/universal_summary.py",
        "tests/cli_bijection.py",
    }
    for checker in ("mypy", "pyrefly", "zuban"):
        assert TREES | {"tasks"} | scripts <= set(commands[checker])

    # Directory discovery in ty skips shipped _build packages.
    files = {
        str(path.relative_to(REPO_ROOT))
        for tree in TREES | {"tasks"}
        for path in (REPO_ROOT / tree).rglob("*")
        if path.suffix in {".py", ".pyi"}
    }
    assert files | scripts <= set(commands["ty"])
