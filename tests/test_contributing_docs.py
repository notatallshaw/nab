"""Check the contributor guides' commands against this check-out.

A contributor pastes these into a shell, so a documented pytest flag has to be
one the installed pytest accepts. A tool the page runs out of the development
environment has to be one that environment carries.
"""

from __future__ import annotations

import itertools
import shlex
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import pytest
import tomli
from dependency_groups import DependencyGroupResolver
from packaging.utils import canonicalize_name

from nab_project.toml_io import load_path
from nab_test_support.lockfiles import string, strings, table

from ._markdown import commands
from ._subprocess import run_python, unmeasured_subprocess_env
from .tooling import hatch_environments

if TYPE_CHECKING:
    from nab_test_support.lockfiles import Table

REPO_ROOT = Path(__file__).resolve().parents[1]

CONTRIBUTOR_PAGES = (
    REPO_ROOT / "docs" / "contributing.md",
    REPO_ROOT / "docs" / "contributor-guidelines.md",
)
PYPROJECT = REPO_ROOT / "pyproject.toml"

_VENV = ".venv"
_VENV_BIN = f"{_VENV}/bin/"

# Hatch expands its `{root}` field to the project directory before it runs a command.
_ROOT_PREFIX = "{root}/"


def _invocation(command: str) -> tuple[str, tuple[str, ...]] | None:
    """Split a command into the tool it runs and that tool's arguments."""
    try:
        tokens = shlex.split(command, comments=True)
    except ValueError:
        return None

    if tokens[1:2] == ["-m"] and PurePosixPath(tokens[0]).name.startswith("python"):
        tokens = tokens[2:]
    if not tokens:
        return None

    return PurePosixPath(tokens[0]).name, tuple(tokens[1:])


def _documented_commands() -> Iterator[str]:
    """Read shell examples from both parts of the contributor guide."""
    for page in CONTRIBUTOR_PAGES:
        yield from commands(page.read_text(encoding="utf-8"))


def _documented_pytest_arguments() -> set[tuple[str, ...]]:
    """Argument lists the guides pass to pytest."""
    found = set()
    for command in _documented_commands():
        invocation = _invocation(command)
        if invocation is None:
            continue
        tool, args = invocation
        if tool == "pytest":
            found.add(args)
        elif tool == "coverage" and args[:3] == ("run", "-m", "pytest"):
            found.add(args[3:])
    return found


def _project_names(directory: Path) -> set[str]:
    """The distribution name and console scripts one project directory ships."""
    project = table(load_path(directory / "pyproject.toml"), "project")
    scripts = table(project, "scripts") if "scripts" in project else {}
    return {canonicalize_name(string(project, "name")), *scripts}


def _default_env() -> Table:
    """The environment the contributor guide uses for local development."""
    envs = hatch_environments()
    assert "default" in envs, "hatch.toml declares no default environment"
    return envs["default"]


def _default_workspace_members() -> list[str]:
    """The member directories the default environment installs editable."""
    members = strings(table(_default_env(), "workspace"), "members")
    assert members, "hatch.toml's default environment names no workspace members"
    return members


def _default_dependency_groups() -> list[str]:
    """The dependency-groups the default environment syncs."""
    groups = strings(_default_env(), "dependency-groups")
    assert groups, "hatch.toml's default environment names no dependency-groups"
    return groups


def _installed_names() -> set[str]:
    """The distributions and scripts hatch's default environment names.

    Transitive dependencies are left out: the page runs a tool the environment
    asks for, not one pulled in behind another.
    """
    groups = tomli.loads(PYPROJECT.read_text(encoding="utf-8"))["dependency-groups"]

    # The umbrella installs from the repo root, its members from subdirectories.
    installed = _project_names(REPO_ROOT)
    for member in _default_workspace_members():
        installed |= _project_names(REPO_ROOT / member)

    resolver = DependencyGroupResolver(groups)
    for group in _default_dependency_groups():
        installed.update(canonicalize_name(req.name) for req in resolver.resolve(group))
    return installed


def _pre_install_editables() -> set[str]:
    """The paths an environment installs editable ahead of hatch's own install."""
    return {
        value
        for command in strings(_default_env(), "pre-install-commands")
        for flag, value in itertools.pairwise(shlex.split(command))
        if flag == "-e"
    }


def _venv_tools() -> set[str]:
    """The tools the guides run out of the development environment."""
    tools = set()
    for command in _documented_commands():
        if not command.startswith(_VENV_BIN):
            continue
        invocation = _invocation(command)
        if invocation is not None:
            tools.add(invocation[0])
    return tools


def _documented_hatch_scripts() -> set[tuple[str, str]]:
    """The `hatch run <env>:<script>` targets the guides use."""
    targets = set()
    for command in _documented_commands():
        invocation = _invocation(command)
        if invocation is None:
            continue
        tool, args = invocation
        if tool != "hatch" or args[:1] != ("run",) or len(args) < 2:
            continue
        env, _, script = args[1].partition(":")
        if script:
            targets.add((env, script))
    return targets


def test_documented_pytest_arguments_are_accepted() -> None:
    """Each documented pytest command must parse and name paths that exist."""
    documented = _documented_pytest_arguments()
    assert documented, "contributing.md documents no pytest command"

    # The probe sees only the flags the page prints, and writes no coverage data.
    env = unmeasured_subprocess_env()
    env.pop("PYTEST_ADDOPTS", None)

    for args in sorted(documented):
        result = run_python(
            "-m",
            "pytest",
            *args,
            "--collect-only",
            "-q",
            # Parse the arguments and resolve their paths, collect no test.
            "--ignore-glob=*",
            cwd=REPO_ROOT,
            env=env,
        )

        assert result.returncode != pytest.ExitCode.USAGE_ERROR, (
            f"contributing.md documents `pytest {shlex.join(args)}`, which the "
            f"installed pytest will not run:\n{result.stdout}{result.stderr}"
        )


def test_development_environment_lives_where_the_page_runs_it() -> None:
    """The page runs tools by path, so hatch's default environment has to be `.venv`."""
    assert _default_env().get("path") == _VENV, (
        f"contributing.md runs tools out of {_VENV_BIN}, which is not where "
        f"hatch.toml puts the default environment"
    )


def test_only_the_default_environment_is_the_check_out_venv() -> None:
    """Hatch environments inherit `path`, so every one but the default opts out."""
    sharing = sorted(
        name
        for name, env in hatch_environments().items()
        if name != "default" and not env.get("detached") and env.get("template") != name
    )

    assert not sharing, (
        f"hatch environments {sharing} inherit the default environment's path, "
        f"so they would share {_VENV} with it"
    )


def test_the_docs_environment_carries_no_project() -> None:
    """CI and Read the Docs select the docs group without installing workspace members.

    Hatch installs `workspace.members` editable even under `skip-install`, so an
    environment that names members carries more than that lock does.
    """
    envs = hatch_environments()
    assert "docs" in envs, "hatch.toml declares no docs environment"

    docs = envs["docs"]
    assert docs.get("skip-install") is True, (
        "the docs environment installs the project, which the docs lock does not"
    )
    assert "workspace" not in docs, (
        "the docs environment names workspace members, which hatch installs "
        "editable even under skip-install"
    )


def test_workspace_members_go_in_before_the_umbrella() -> None:
    """The default environment installs its members ahead of hatch's own install.

    The umbrella pins them to the unreleased version under development, so
    hatch's install resolves only once they are already there.
    """
    editables = _pre_install_editables()
    installed = {path.removeprefix(_ROOT_PREFIX) for path in editables}

    assert installed == set(_default_workspace_members())


def test_pre_install_paths_are_anchored_at_the_project_root() -> None:
    """Hatch runs a pre-install command wherever it was invoked, not at the root."""
    relative = sorted(
        path for path in _pre_install_editables() if not path.startswith(_ROOT_PREFIX)
    )

    assert not relative, (
        f"hatch.toml installs {relative} relative to the invocation directory, "
        f"so `hatch shell` fails from any subdirectory of the check-out"
    )


def test_documented_venv_tools_are_installed() -> None:
    """The development environment must carry every tool the page runs from it."""
    installed = _installed_names()
    assert installed, "hatch's default environment carries nothing"

    tools = _venv_tools()
    assert tools, f"contributing.md runs nothing out of {_VENV_BIN}"

    missing = sorted(tools - installed)
    assert not missing, (
        f"contributing.md runs {missing} out of {_VENV_BIN}, which hatch's "
        f"default environment does not carry"
    )


def test_documented_hatch_scripts_exist() -> None:
    """Each `hatch run <env>:<script>` the page prints names a script hatch.toml has."""
    envs = hatch_environments()
    documented = _documented_hatch_scripts()
    assert documented, "contributing.md documents no hatch script"

    available = {
        (name, script)
        for name, env in envs.items()
        if "scripts" in env
        for script in table(env, "scripts")
    }
    missing = sorted(f"{env}:{script}" for env, script in documented - available)

    assert not missing, f"contributing.md runs undeclared hatch scripts: {missing}"
