"""Check what each type checker sees when run through Nox."""

from __future__ import annotations

import noxfile
import tomli
from tasks.ci.workspaces import MEMBERS

from . import REPO_ROOT

TOOLS = tomli.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]
TREES = {*(f"{member}/src" for member in MEMBERS), "src"}
CHECKED_TREES = TREES | {"tasks", "benchmarks", "nab-project/tests/data/backends"}


def test_checker_settings_cover_every_workspace() -> None:
    assert set(TOOLS["pyright"]["include"]) >= {
        *MEMBERS,
        "benchmarks",
        "conftest.py",
        "docs/conf.py",
        "noxfile.py",
        "src",
        "tasks",
        "tests",
    }
    assert set(TOOLS["pyrefly"]["project-includes"]) >= CHECKED_TREES
    assert set(TOOLS["mypy"]["mypy_path"]) >= TREES


def test_nox_checks_shipped_modules_and_standalone_scripts() -> None:
    commands = noxfile.TYPE_CHECKERS
    scripts = set(noxfile.TYPED_SCRIPTS)
    assert {"tests/cli_bijection.py", "docs/conf.py"} <= scripts

    for checker in ("mypy", "pyrefly", "zuban"):
        assert CHECKED_TREES | scripts <= set(commands[checker])

    # Directory discovery in ty skips shipped _build packages.
    files = {
        str(path.relative_to(REPO_ROOT))
        for tree in CHECKED_TREES
        for path in (REPO_ROOT / tree).rglob("*")
        if path.suffix in {".py", ".pyi"}
    }
    assert files | scripts <= set(commands["ty"])


def test_standalone_scripts_exclude_directories_and_test_configuration() -> None:
    # Nox passes paths directly. A glob stays literal and a directory pulls in tests.
    for script in noxfile.TYPED_SCRIPTS:
        path = REPO_ROOT / script
        assert path.is_file()
        assert path.name not in {"conftest.py", "noxfile.py"}
