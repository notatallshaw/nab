"""Check what each type checker sees when run through Nox."""

from __future__ import annotations

import noxfile
import tomli
from tasks.ci.workspaces import MEMBERS

from . import REPO_ROOT

TOOLS = tomli.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]
TREES = {*(f"{member}/src" for member in MEMBERS), "src"}
CHECKED_TREES = TREES | {"tasks", "benchmarks"}


def test_checker_settings_cover_every_shipped_tree() -> None:
    assert set(TOOLS["pyright"]["include"]) >= CHECKED_TREES | {
        "tests",
        "nab-candidates/tests",
        "nab-index/tests",
        "nab-markersets/tests",
        "nab-resolver/tests",
        "nab-project/tests/benchmark",
    }
    assert set(TOOLS["pyrefly"]["project-includes"]) >= CHECKED_TREES
    assert set(TOOLS["mypy"]["mypy_path"]) >= TREES


def test_nox_checks_shipped_modules_and_standalone_scripts() -> None:
    commands = noxfile.TYPE_CHECKERS
    scripts = {"tests/cli_bijection.py", "docs/conf.py"}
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


def test_only_pyright_receives_the_pytest_configuration_and_test_patterns() -> None:
    includes = TOOLS["pyright"]["include"]
    pyright_tests = {
        "conftest.py",
        "nab-index/conftest.py",
        "nab-project/conftest.py",
        "nab-project/tests/test_deprecated_imports.py",
    }

    included = {
        path.relative_to(REPO_ROOT).as_posix()
        for pattern in includes
        for path in REPO_ROOT.glob(pattern)
    }

    assert pyright_tests <= included
    for checker, command in noxfile.TYPE_CHECKERS.items():
        if checker != "pyright":
            assert pyright_tests.isdisjoint(command)
            assert not any("*" in argument for argument in command)
