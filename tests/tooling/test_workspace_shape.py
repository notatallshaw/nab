"""Check the hand-written lists that describe this workspace's shape.

``tasks/build_dists.py`` holds ``PACKAGES``, the distributions a release builds
and publishes. The lists these tests read name that same set in TOML, workflow
YAML and Python. A name missing from one escapes whatever that list controls.

``tests/tooling/test_type_check_scope.py`` checks the files each type checker sees.
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import tarfile
from collections.abc import Iterable, Iterator
from pathlib import Path

import noxfile
import pytest
from hatchling.builders.sdist import SdistBuilder
from nox.command import CommandFailed
from packaging.pylock import Pylock
from packaging.requirements import Requirement
from tasks import build_dists, release
from tasks.ci.workspaces import WORKSPACES
from tasks.source import parse_module

from nab import output
from nab_project.toml_io import load_path
from nab_test_support.lockfiles import nab_settings, strings, table, tables

from . import REPO_ROOT, hatch_environments

PYPROJECT = REPO_ROOT / "pyproject.toml"
DEPENDABOT = REPO_ROOT / ".github" / "dependabot.yml"
TEST_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "test.yml"
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"

# The released `packaging` each distribution declares, wherever it declares it.
PACKAGING_REQUIREMENTS = {
    "nab": "packaging>=26.4",
    "nab-candidates": "packaging>=26.4",
    "nab-provider": "packaging>=26.4",
    "nab-markersets": "packaging>=26.4",
    "nab-index": "packaging>=26.4",
    "nab-project": "packaging>=26.4",
}


PACKAGES = build_dists.PACKAGES

# Import name -> distribution name, for the lists that name one or the other.
MODULES: dict[str, str] = {name.replace("-", "_"): name for name in PACKAGES}

# The directory each released distribution builds from, and the reverse map.
RELEASED_DIRS = {name: build_dists.source_dir(name) for name in PACKAGES}
DISTRIBUTION_AT = {directory: name for name, directory in RELEASED_DIRS.items()}

# Workspace members are the distributions that live in a subdirectory; the
# umbrella builds from the repo root.
MEMBERS = sorted(
    name for name, directory in RELEASED_DIRS.items() if directory != REPO_ROOT
)

# `run: pip install --no-deps --no-build-isolation -e a -e b`, the property and
# crosshair jobs do outside nox.
_EDITABLE_INSTALL = re.compile(
    r"^\s*run: pip install --no-deps --no-build-isolation ((?:-e \S+ ?)+)$",
    re.MULTILINE,
)

# `packages-dir: dist/<package>`, one per publish step.
_PUBLISHED_DIR = re.compile(r"^\s*packages-dir: dist/(\S+)$", re.MULTILINE)


def _dependencies(name: str) -> list[str]:
    """Read the declared dependency strings before parsing their specifiers."""
    project = table(load_path(RELEASED_DIRS[name] / "pyproject.toml"), "project")
    return strings(project, "dependencies") if "dependencies" in project else []


def _imports(directory: Path) -> Iterator[str]:
    """Yield absolute module names referenced by Python files under a directory."""
    for path in directory.rglob("*.py"):
        for node in ast.walk(parse_module(path)):
            if isinstance(node, ast.ImportFrom) and not node.level and node.module:
                yield node.module
            elif isinstance(node, ast.Import):
                yield from (alias.name for alias in node.names)


def _packaging_requirement(name: str) -> str | None:
    """The mandatory ``packaging`` requirement, if declared."""
    for text in _dependencies(name):
        if Requirement(text).name == "packaging":
            return text
    return None


class _Session:
    """Record Nox's installation and subprocess boundaries in execution order."""

    def __init__(self, *workspaces: str, fail_suite: str = "") -> None:
        self.posargs = workspaces
        self.fail_suite = fail_suite
        self.calls: list[tuple[str, ...]] = []

    def install(self, *args: str) -> None:
        self.calls.append(("install", *args))

    def run(self, *args: str) -> None:
        self.calls.append(args)
        if self.fail_suite in args:
            raise CommandFailed

    def error(self, message: str) -> None:
        raise ValueError(message)


def test_project_alone_installs_its_prerequisites_and_runs_provider_tests() -> None:
    session = _Session("project")

    noxfile.tests(session)

    assert session.calls[:4] == [
        ("install", "pip>=26.3"),
        ("install", "--group", "pylock.dev.toml:tests"),
        ("install", "-r", ".github/requirements/pylock.build.toml"),
        ("coverage", "erase"),
    ]

    install, run, *reports = session.calls[4:]
    assert install == (
        "install",
        "--no-deps",
        "--no-build-isolation",
        *(arg for package in WORKSPACES["project"].packages for arg in ("-e", package)),
    )

    assert run[:3] == ("python", "-m", "pytest")
    assert run[-3:] == ("nab-provider/tests", "nab-project/tests", "nab-index/tests")
    assert reports == [
        ("coverage", "report", f"--include=*/{module}/*")
        for module in ("nab_provider", "nab_project", "nab_index")
    ]


def test_failed_workspace_still_runs_later_suites_once() -> None:
    session = _Session("project", "provider", fail_suite="nab-provider/tests")

    with pytest.raises(ValueError, match="failing workspaces: provider"):
        noxfile.tests(session)

    runs = [args for args in session.calls if args[:3] == ("python", "-m", "pytest")]
    assert len(runs) == 2
    assert runs[0][-2:] == ("nab-markersets/tests", "nab-provider/tests")
    assert runs[1][-2:] == ("nab-project/tests", "nab-index/tests")
    assert "nab-provider/tests" not in runs[1]
    assert session.calls[-1] == ("coverage", "report", "--include=*/nab_index/*")


def test_unknown_workspace_stops_before_installing() -> None:
    session = _Session("missing")

    with pytest.raises(ValueError, match="no such workspace: missing"):
        noxfile.tests(session)

    assert not session.calls


@pytest.mark.parametrize("checker", ["mypy", "pyright", "ty", "pyrefly", "zuban"])
def test_type_session_selects_its_own_checker_group(checker: str) -> None:
    session = _Session()

    noxfile.types(session, checker=checker)

    assert session.calls[1] == ("install", "--group", f"pylock.dev.toml:{checker}")
    assert session.calls[-1][0] == checker

    lock = Pylock.from_dict(load_path(REPO_ROOT / "pylock.dev.toml"))
    checker_names = {"mypy", "pyright", "ty", "pyrefly", "zuban"}
    selected = {
        str(package.name) for package, _ in lock.select(dependency_groups=[checker])
    }
    assert selected & checker_names == {checker}


def _distributions(editables: Iterable[str]) -> set[str]:
    """The distributions a list of editable install targets names."""
    return {DISTRIBUTION_AT[(REPO_ROOT / editable).resolve()] for editable in editables}


def _requires(name: str) -> set[str]:
    """The released distributions ``name`` declares a dependency on."""
    declared = {Requirement(text).name for text in _dependencies(name)}
    return declared & set(PACKAGES)


def _closure(names: set[str]) -> set[str]:
    """``names`` plus every released distribution they depend on, transitively."""
    reached: set[str] = set()
    pending = list(names)
    while pending:
        name = pending.pop()
        if name in reached:
            continue
        reached.add(name)
        pending.extend(_requires(name) - reached)
    return reached


def _dependabot_pip_directories() -> set[str]:
    """The directories dependabot raises Python dependency updates for."""
    blocks = re.split(
        r"^\s*- package-ecosystem: ",
        DEPENDABOT.read_text(encoding="utf-8"),
        flags=re.MULTILINE,
    )
    pip = [block for block in blocks if block.startswith("pip\n")]
    assert len(pip) == 1, "expected one pip ecosystem block in dependabot.yml"
    listed = re.search(r"directories:\n((?:\s*- \S+\n)+)", pip[0])
    assert listed is not None, "the pip ecosystem block lists no directories"
    return set(re.findall(r"- (\S+)", listed.group(1)))


def _repo_relative(name: str, subdirectory: str) -> str:
    """A distribution's subdirectory as a repo-relative posix path."""
    return (RELEASED_DIRS[name] / subdirectory).relative_to(REPO_ROOT).as_posix()


def test_packages_holds_every_distribution_in_the_tree() -> None:
    """PACKAGES names every pyproject in the tree, the umbrella's at the root.

    Dotted directories are tooling (.venv, .github) and never distributions. An
    undotted one is taken at face value, so keep scratch checkouts out of the
    repo root.
    """
    in_tree = {REPO_ROOT} | {
        path.parent
        for path in REPO_ROOT.glob("*/pyproject.toml")
        if not path.parent.name.startswith(".")
    }

    assert in_tree == set(RELEASED_DIRS.values())


def _read_member(archive: tarfile.TarFile, name: str) -> bytes:
    stream = archive.extractfile(name)
    assert stream is not None

    with stream:
        return stream.read()


@pytest.mark.parametrize("package", ["nab-index", "nab-provider", "nab-resolver"])
def test_source_rebuild_keeps_imported_test_helpers(
    tmp_path: Path, package: str
) -> None:
    root = RELEASED_DIRS[package]
    helpers = {
        module.replace(".", "/") + ".py"
        for module in _imports(root / "tests")
        if module.startswith("nab_test_support.")
    }
    helpers.add("nab_test_support/__init__.py")

    source = SdistBuilder(str(root))
    (original,) = source.build(directory=str(tmp_path))

    # Rebuild outside the workspace with only the project metadata and fixtures.
    unpacked = tmp_path / "unpacked"
    (unpacked / "nab_test_support").mkdir(parents=True)
    with tarfile.open(original) as archive:
        for path in ("pyproject.toml", "hatch.toml", "README.md", "LICENSE", *helpers):
            data = _read_member(archive, f"{source.artifact_project_id}/{path}")
            (unpacked / path).write_bytes(data)

    local = SdistBuilder(str(unpacked))
    (rebuilt,) = local.build(directory=str(tmp_path / "rebuilt"))

    support = RELEASED_DIRS["nab-project"] / "test-support"
    with tarfile.open(rebuilt) as archive:
        for path in helpers:
            data = _read_member(archive, f"{local.artifact_project_id}/{path}")
            assert data == (support / path).read_bytes()


def test_hatch_envs_install_every_released_package() -> None:
    """Each hatch env that installs the workspace declares every member of it.

    Detached and skip-install envs install nothing, so they are left out.
    """
    declared = {
        name: sorted(strings(table(env, "workspace"), "members"))
        for name, env in hatch_environments().items()
        if not env.get("detached") and not env.get("skip-install")
    }

    assert declared
    assert declared == dict.fromkeys(declared, MEMBERS)


def _suite_owners(paths: Iterable[str]) -> set[str]:
    """The distributions whose test suites a workspace's pytest paths run."""
    return {DISTRIBUTION_AT[(REPO_ROOT / path).resolve().parent] for path in paths}


def test_nox_workspaces_install_what_they_run_and_gate() -> None:
    """Each nox workspace installs what its suites and coverage checks need.

    Held one entry at a time, since a package dropped from one entry's
    editables is still installed by another.
    """
    for name, workspace in WORKSPACES.items():
        covered = {MODULES[module] for module in workspace.coverage}
        owned = covered | _suite_owners(workspace.suites)

        assert _distributions(workspace.packages) == _closure(owned), name


def test_nox_workspaces_form_an_install_chain() -> None:
    """Each workspace's editables extend the entry above it in the table.

    The tests session installs the whole table into one environment, adding
    each workspace's packages right before its suites run. A workspace imports
    only what it declares for as long as the table stays a chain.
    """
    installed: tuple[str, ...] = ()
    for name, workspace in WORKSPACES.items():
        assert workspace.packages[: len(installed)] == installed, name
        assert len(workspace.packages) > len(installed), name
        installed = workspace.packages


def test_benchmarks_session_installs_every_member() -> None:
    """The benchmarks session installs the workspace it collects from.

    pytest imports every module under the paths it is given before the
    ``benchmark`` marker deselects anything, so a member missing here fails
    collection in a job no coverage check or workspace table watches.
    """
    session = _Session()

    noxfile.benchmarks(session)

    install = session.calls[-2]
    assert install[:3] == ("install", "--no-deps", "--no-build-isolation")
    assert _distributions(install[4::2]) == set(MEMBERS)


def test_umbrella_workspace_installs_every_released_package() -> None:
    assert _distributions(WORKSPACES["umbrella"].packages) == set(PACKAGES)


def test_nox_gates_every_released_package_at_full_coverage() -> None:
    """Between them the nox workspaces report coverage on every distribution."""
    gated = {
        module for workspace in WORKSPACES.values() for module in workspace.coverage
    }

    assert gated == set(MODULES)


def _workflow_arguments(job: str, executable: str, **environment: str) -> list[str]:
    """Execute a workflow's shell block with its external command replaced by a recorder."""
    text = TEST_WORKFLOW.read_text(encoding="utf-8")
    match = re.search(rf"\n  {job}:\n(.*?)(?=\n  [\w-]+:\n|\Z)", text, re.DOTALL)
    assert match is not None
    blocks = [
        (indent, block)
        for indent, block in re.findall(
            r"(?m)^( +)run:(?: &[\w-]+)? \|\n((?:\1  .*\n)+)", match.group(1)
        )
        if any(f"${name}" in block for name in environment)
    ]
    assert len(blocks) == 1
    indent, block = blocks[0]
    script = "\n".join(line.removeprefix(indent + "  ") for line in block.splitlines())
    bash = shutil.which("bash")
    assert bash is not None
    command = executable + "() { printf '%s\\n' \"$@\"; };\n" + script
    result = subprocess.check_output(  # noqa: S603 - executes the CI shell command with its external command replaced
        [bash, "-c", command], env={**os.environ, **environment}, text=True
    )
    return result.splitlines()


@pytest.mark.parametrize(
    "selected",
    ["resolver candidates provider project umbrella", "project umbrella", "umbrella"],
)
def test_ci_passes_selected_workspaces_to_nox(selected: str) -> None:
    assert _workflow_arguments("test", "python", WORKSPACES=selected) == [
        "-m",
        "nox",
        "-s",
        "tests",
        "--",
        *selected.split(),
    ]


def test_ci_passes_selected_paths_to_properties() -> None:
    selected = "nab-provider/tests nab-project/tests nab-index/tests tests"
    assert _workflow_arguments("property-tests", "python", TEST_PATHS=selected) == [
        "-m",
        "pytest",
        "-n",
        "auto",
        "--dist",
        "worksteal",
        "-m",
        "property",
        "--ignore=nab-resolver/tests/property/test_crosshair_ranges.py",
        *selected.split(),
    ]


def test_coverage_measures_every_released_package() -> None:
    """source_pkgs decides what coverage measures at all."""
    run = table(load_path(PYPROJECT), "tool", "coverage", "run")
    measured = strings(run, "source_pkgs")

    assert set(measured) == set(MODULES)


def test_coverage_paths_remap_every_released_package() -> None:
    """Each distribution's installed copy remaps onto its source tree.

    The workspaces install editable and run under coverage's parallel mode, so a
    package with no remap reports as two half-covered trees and fails coverage.
    """
    expected = {
        module: [_repo_relative(name, f"src/{module}"), f"*/{module}"]
        for module, name in MODULES.items()
    }

    assert table(load_path(PYPROJECT), "tool", "coverage", "paths") == expected


def test_test_paths_cover_every_released_package() -> None:
    """pytest and nox collect every distribution's own suite."""
    expected = {_repo_relative(name, "tests") for name in PACKAGES}
    ini = table(load_path(PYPROJECT), "tool", "pytest", "ini_options")
    testpaths = strings(ini, "testpaths")
    collected = {path for workspace in WORKSPACES.values() for path in workspace.suites}

    assert set(testpaths) == expected
    assert collected == expected


def test_ci_installs_every_released_package_outside_nox() -> None:
    """The property and crosshair jobs install the workspace by hand, outside nox.

    A distribution missing from one of their install lines resolves from PyPI,
    so the job tests the published copy.
    """
    lines = _EDITABLE_INSTALL.findall(TEST_WORKFLOW.read_text(encoding="utf-8"))

    assert lines
    for line in lines:
        assert _distributions(re.findall(r"-e (\S+)", line)) == set(PACKAGES)


def test_dependabot_watches_every_released_package() -> None:
    """Dependabot raises Python updates per directory, not per repository."""
    watched = _dependabot_pip_directories()

    assert watched == {"/", *(f"/{name}" for name in MEMBERS)}


def test_release_workflow_publishes_every_released_package() -> None:
    """One publish step per distribution, reading the directory the build wrote.

    The umbrella cross-pins an exact version of each sibling, so a distribution
    built and not published leaves PyPI serving a ``nab`` nobody can install.
    """
    published = _PUBLISHED_DIR.findall(RELEASE_WORKFLOW.read_text(encoding="utf-8"))

    assert set(published) == set(PACKAGES)


def test_lock_config_covers_every_released_package() -> None:
    """``nab lock`` resolves every distribution from the tree and skips its cooldown.

    A member missing from the workspace table locks against the published copy
    instead of the source tree.
    """
    config = nab_settings(load_path(PYPROJECT))
    exempt = {
        name
        for rule in tables(config, "package-rules")
        if rule.get("uploaded-prior-to") is False
        for name in strings(rule, "match")
    }

    assert sorted(strings(table(config, "workspace"), "members")) == MEMBERS
    assert exempt == set(PACKAGES)


def test_packaging_is_declared_wherever_it_is_imported() -> None:
    """Every distribution that imports ``packaging`` declares it."""
    importing = {
        name
        for name, root in RELEASED_DIRS.items()
        if any(
            module.partition(".")[0] == "packaging" for module in _imports(root / "src")
        )
    }

    assert importing == set(PACKAGING_REQUIREMENTS)


def test_declared_packaging_ranges_are_the_ones_recorded_here() -> None:
    """Keep package metadata at the supported packaging floor."""
    declared = {
        name: requirement
        for name in PACKAGES
        if (requirement := _packaging_requirement(name)) is not None
    }

    assert declared == PACKAGING_REQUIREMENTS


def test_the_standalone_session_installs_the_algebra_alone() -> None:
    """The algebra's test session installs only its distribution."""
    session = _Session()

    noxfile.standalone(session)

    assert session.calls[-2] == (
        "install",
        "--no-build-isolation",
        "-e",
        "nab-markersets",
    )


def test_cli_log_handlers_reach_every_released_package() -> None:
    """nab's log handler is attached per package, by top-level import name.

    A package missing from the tuple gets no handler, so its records fall
    through to the root logger without formatting, verbosity filtering, or
    progress-line cleanup.
    """
    assert set(output._NAB_LOGGERS) == set(MODULES)


def test_version_and_classifier_checks_read_every_manifest() -> None:
    assert set(release.PYPROJECT_PATHS) == {
        directory / "pyproject.toml" for directory in RELEASED_DIRS.values()
    }


def test_standalone_candidate_wheel_depends_on_the_solver_and_packaging() -> None:
    dependencies = _dependencies("nab-candidates")

    assert {Requirement(item).name for item in dependencies} == {
        "nab-resolver",
        "packaging",
    }
