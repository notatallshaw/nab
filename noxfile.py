"""Development and CI sessions for the nab workspace.

Coverage is split across two files: ``fail_under`` and the
``[tool.coverage.paths]`` remaps live in ``pyproject.toml``, while the
per-package ``--include`` globs are built here. Each session selects its
pinned dependency group from ``pylock.dev.toml``.

The Python version comes from whoever launches nox, so CI drives the matrix
through ``actions/setup-python`` and stays off the per-OS versioned-binary
lookup. Run a single cell locally::

    nox -s tests -- project
    nox -s "types(checker='mypy')"
    nox -s benchmarks
    nox -s dists
"""

from __future__ import annotations

from pathlib import Path
from typing import NamedTuple

import nox
from nox.command import CommandFailed

# Stdlib venv keeps the backend explicit; nab never resolves through uv.
nox.options.default_venv_backend = "venv"

DEV_LOCK = "pylock.dev.toml"
BUILD_LOCK = ".github/requirements/pylock.build.toml"

# workspace -> (editable packages, pytest paths, coverage-gated packages).
# The umbrella builds from the repo root, so it installs as ".".
#
# Order matters: each entry extends the packages of the one above it, so the
# tests session can run them all in one environment.
#
# Check nab-index and nab-provider with the project workspace:
# nab-project is nab-index's only consumer, and full coverage of nab_provider
# needs nab-project's tests. The provider entry checks nab_markersets
# installs only what nab-provider needs, proving a host can take the provider
# without nab-index or nab-project.
WORKSPACES = {
    "resolver": (
        ["nab-resolver"],
        ["nab-resolver/tests"],
        ["nab_resolver"],
    ),
    "candidates": (
        ["nab-resolver", "nab-candidates"],
        ["nab-candidates/tests"],
        ["nab_candidates"],
    ),
    "provider": (
        ["nab-resolver", "nab-candidates", "nab-markersets", "nab-provider"],
        ["nab-markersets/tests", "nab-provider/tests"],
        ["nab_markersets"],
    ),
    "project": (
        [
            "nab-resolver",
            "nab-candidates",
            "nab-markersets",
            "nab-provider",
            "nab-index",
            "nab-project",
        ],
        ["nab-provider/tests", "nab-project/tests", "nab-index/tests"],
        ["nab_provider", "nab_project", "nab_index"],
    ),
    "umbrella": (
        [
            "nab-resolver",
            "nab-candidates",
            "nab-markersets",
            "nab-provider",
            "nab-index",
            "nab-project",
            ".",
        ],
        ["tests"],
        ["nab"],
    ),
}

# Every shipped tree.
TYPED_TREES = [
    "nab-resolver/src",
    "nab-markersets/src",
    "nab-candidates/src",
    "nab-provider/src",
    "nab-project/src",
    "nab-index/src",
    "src",
]

# Check the CLI bijection, CI scripts, and standalone test programs.
TYPED_TEST_FILES = [
    "tests/_dispatch_fixture.py",
    "tests/cli_bijection.py",
    "tests/console_shutdown_check.py",
    "tests/dispatch_order_check.py",
    "tests/entry_import_failure.py",
    "tests/_hidden_backend.py",
    "tests/lazy_import_checks.py",
    "tests/native_install_checks.py",
    "tasks/ci/check_test_results.py",
    "tasks/ci/select_tests.py",
    "tasks/engine_markersets_fixtures/deferred.py",
    "tasks/engine_markersets_fixtures/eager.py",
    "nab-candidates/tests/test_solver_only.py",
    "nab-index/tests/cache/atomic_fd_checks.py",
    "nab-index/tests/http_backend_install_checks.py",
    "nab-project/tests/data/backends/cache_backend.py",
    "nab-project/tests/data/backends/inspect_installation.py",
    "nab-project/tests/data/backends/legacy_backend.py",
    "nab-project/tests/data/backends/metadata_backend.py",
    "nab-project/tests/data/backends/project_backend.py",
    "nab-project/tests/data/backends/sdist_backend.py",
    "nab-project/tests/data/backends/wheel_backend.py",
    "nab-project/tests/data/backends/wheels.py",
    "nab-project/tests/retrieval/test_project_fetch_port.py",
    "nab-provider/tests/test_provider_imports.py",
    "nab-provider/tests/selection/test_version_candidate_integration.py",
    "nab-provider/tests/diagnostics/priority_conflict_case.py",
    "nab-resolver/tests/ranges/range_hash_seed_checks.py",
]
CHECKED = [*TYPED_TREES, *TYPED_TEST_FILES]

# ty's directory discovery omits _build even when ignore files are disabled.
TYPED_FILES = sorted(
    str(path)
    for tree in TYPED_TREES
    for path in Path(tree).rglob("*")
    if path.suffix in {".py", ".pyi"}
)

# checker -> command; pyright reads its targets from [tool.pyright] in
# pyproject.toml, the rest take them on the command line.
TYPE_CHECKERS = {
    "mypy": ["mypy", *CHECKED],
    "pyright": ["pyright"],
    "ty": [
        "ty",
        "check",
        "--no-respect-ignore-files",
        *TYPED_FILES,
        *TYPED_TEST_FILES,
    ],
    "pyrefly": ["pyrefly", "check", *CHECKED],
    "zuban": ["zuban", "check", *CHECKED],
}


def _install_lock(session: nox.Session, group: str) -> None:
    """Install one pinned development group and the editable build backend."""
    # Pylock dependency-group selection requires pip 26.3.
    session.install("pip>=26.3")
    session.install("--group", f"{DEV_LOCK}:{group}")
    session.install("-r", BUILD_LOCK)


def _install_editable(session: nox.Session, packages: list[str]) -> None:
    """Install the given workspace packages editable."""
    if not packages:
        return

    # --no-deps keeps the run pinned to the locked closure.
    editable_args = [arg for package in packages for arg in ("-e", package)]
    session.install("--no-deps", "--no-build-isolation", *editable_args)


def _install(session: nox.Session, group: str, editables: list[str]) -> None:
    """Install a pinned lock, then the given workspace packages editable."""
    _install_lock(session, group)
    _install_editable(session, editables)


class _Step(NamedTuple):
    """One workspace's turn in the shared environment.

    ``adds`` is what this workspace installs on top of what the steps before it
    already put there. An unselected step still installs, so a later workspace
    gets the whole chain.
    """

    workspace: str
    adds: list[str]
    paths: list[str]
    gated: list[str]
    selected: bool


def _test_steps(session: nox.Session, selected: set[str]) -> list[_Step]:
    """Order ``WORKSPACES`` into install steps, ending at the last one selected.

    Fails the session, before anything is installed, if an entry does not
    extend the one above it: one environment has to serve them all.
    """
    steps: list[_Step] = []
    installed: list[str] = []
    for workspace, (editables, paths, gated) in WORKSPACES.items():
        if editables[: len(installed)] != installed:
            session.error(
                f"workspace {workspace!r} installs {editables}, "
                f"which does not extend {installed}"
            )

        adds = editables[len(installed) :]
        steps.append(_Step(workspace, adds, paths, gated, workspace in selected))
        installed = list(editables)

    last = max(index for index, step in enumerate(steps) if step.selected)
    return steps[: last + 1]


def _run_workspace(session: nox.Session, step: _Step, paths: list[str]) -> bool:
    """Run ``paths`` and its coverage checks.

    Return ``True`` only when both pass.

    ``paths`` is the workspace's suites less any an earlier workspace already
    ran; the coverage they recorded is still in the session's data file.
    Returns instead of raising so the caller can go on to the workspaces after
    this one. Within a workspace the first failure stops the rest.
    """
    try:
        # pytest-cov measures the xdist workers, which a bare `coverage run`
        # cannot see, and combines their data files at the end. Its own
        # threshold is off because it scores all source packages,
        # and a workspace
        # only imports the ones it owns.
        if paths:
            session.run(
                "python",
                "-m",
                "pytest",
                "-n",
                "auto",
                "--dist",
                "worksteal",
                "--cov",
                "--cov-append",
                "--cov-report=",
                "--cov-fail-under=0",
                *paths,
            )

        for package in step.gated:
            session.run("coverage", "report", f"--include=*/{package}/*")
    except CommandFailed:
        return False

    return True


@nox.session(reuse_venv=False)
def tests(session: nox.Session) -> None:
    """Run each workspace's tests and check its packages at 100 percent.

    Positional arguments select workspaces (``nox -s tests -- project``);
    without them every workspace runs.

    One environment serves them all: each workspace extends the one before it,
    so installing what it adds right before its own suites leaves it importing
    exactly the packages it declares. A reused environment would already hold
    what the last run installed, so this session never reuses one.

    One coverage data file serves them all too. A suite runs once, in the first
    selected workspace that lists it. Later workspaces check what every
    suite before it recorded.

    A failing workspace does not stop the others, so one run reports them all.
    """
    selected = set(session.posargs) or set(WORKSPACES)
    unknown = selected - set(WORKSPACES)
    if unknown:
        session.error(f"no such workspace: {', '.join(sorted(unknown))}")

    steps = _test_steps(session, selected)
    _install_lock(session, "tests")
    session.run("coverage", "erase")

    ran: set[str] = set()
    failed: list[str] = []
    for step in steps:
        _install_editable(session, step.adds)
        if not step.selected:
            continue

        paths = [path for path in step.paths if path not in ran]
        ran.update(paths)
        if not _run_workspace(session, step, paths):
            failed.append(step.workspace)

    if failed:
        session.error(f"failing workspaces: {', '.join(failed)}")


@nox.session
def standalone(session: nox.Session) -> None:
    """Run nab-markersets' suite with no other nab distributions installed."""
    _install_lock(session, "tests")

    # Let pip resolve the marker algebra's declared dependencies.
    session.install("--no-build-isolation", "-e", "nab-markersets")

    session.run("python", "-m", "pytest", "-n", "auto", "nab-markersets/tests")


@nox.session
def benchmarks(session: nox.Session) -> None:
    """Run the benchmark-harness tests the workspace sessions deselect."""
    # These exercise the checkout-only benchmark commands.
    _install(
        session,
        "tests",
        [
            "nab-resolver",
            "nab-candidates",
            "nab-markersets",
            "nab-provider",
            "nab-index",
            "nab-project",
        ],
    )
    session.run(
        "python",
        "-m",
        "pytest",
        "-m",
        "benchmark",
        "nab-resolver/tests",
        "nab-project/tests",
    )


@nox.session
@nox.parametrize("checker", list(TYPE_CHECKERS))
def types(session: nox.Session, checker: str) -> None:
    """Run one checker over its own scope: :data:`CHECKED`, or pyright's include."""
    # The umbrella entry installs every distribution, so every import resolves.
    editables, _, _ = WORKSPACES["umbrella"]
    _install(session, checker, editables)
    session.run(*TYPE_CHECKERS[checker])


@nox.session
def locks(session: nox.Session) -> None:
    """Check or refresh both locks with the current checkout."""
    editables, _, _ = WORKSPACES["umbrella"]
    _install(session, "editable-build", editables)
    session.run("python", "tasks/refresh_locks.py", *session.posargs)


@nox.session
def dists(session: nox.Session) -> None:
    """Build every distribution and prove each sdist and wheel installs."""
    _install_lock(session, "dists")
    session.run("python", "-m", "tasks.check_dists")
