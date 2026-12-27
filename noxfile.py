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

import sys
from pathlib import Path
from typing import TYPE_CHECKING

import nox
from nox.command import CommandFailed

# The nox console script leaves the checkout off the module search path.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from tasks.ci.workspaces import ALL_PACKAGES, MEMBERS, WORKSPACES

if TYPE_CHECKING:
    from collections.abc import Sequence

# Stdlib venv keeps the backend explicit; nab never resolves through uv.
nox.options.default_venv_backend = "venv"

DEV_LOCK = "pylock.dev.toml"
BUILD_LOCK = ".github/requirements/pylock.build.toml"

ROOT = Path(__file__).resolve().parent
TYPED_TREES = [
    *(f"{member}/src" for member in MEMBERS),
    "src",
    "tasks",
    "benchmarks",
    "nab-project/tests/data/backends",
]

# These scripts also run through the checkers that do not install pytest.
TYPED_SCRIPTS = [
    "docs/conf.py",
    "nab-candidates/tests/test_solver_only.py",
    "nab-index/tests/cache/atomic_fd_checks.py",
    "nab-index/tests/http_backend_install_checks.py",
    "nab-project/test-support/nab_test_support/archives.py",
    "nab-project/test-support/nab_test_support/coordinator.py",
    "nab-project/test-support/nab_test_support/lockfiles.py",
    "nab-project/tests/packaging_provider.py",
    "nab-project/tests/retrieval/test_project_fetch_port.py",
    "nab-provider/tests/diagnostics/priority_conflict_case.py",
    "nab-provider/tests/selection/test_version_candidate_integration.py",
    "nab-provider/tests/test_provider_imports.py",
    "nab-resolver/tests/ranges/range_hash_seed_checks.py",
    "tests/_dispatch_fixture.py",
    "tests/_hidden_backend.py",
    "tests/cli_bijection.py",
    "tests/console_shutdown_check.py",
    "tests/dispatch_order_check.py",
    "tests/entry_import_failure.py",
    "tests/lazy_import_checks.py",
    "tests/native_install_checks.py",
]
CHECKED = [*TYPED_TREES, *TYPED_SCRIPTS]

# ty's directory discovery omits _build even when ignore files are disabled.
TYPED_FILES = sorted(
    str(path.relative_to(ROOT))
    for tree in TYPED_TREES
    for path in (ROOT / tree).rglob("*")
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
        *TYPED_SCRIPTS,
    ],
    "pyrefly": ["pyrefly", "check", *CHECKED],
    "zuban": ["zuban", "check", *CHECKED],
}


def _install_lock(session: nox.Session, group: str) -> None:
    """Install one pinned development group and the editable build backend."""
    # Pip 26.3 supports group selection but rejects a package locked in
    # two files in the same install, even when both pin the same wheel.
    session.install("pip>=26.3")
    session.install("--group", f"{DEV_LOCK}:{group}")
    session.install("-r", BUILD_LOCK)


def _install_editable(session: nox.Session, packages: Sequence[str]) -> None:
    """Install the given workspace packages editable."""
    # --no-deps keeps the run pinned to the locked closure.
    editable_args = [arg for package in packages for arg in ("-e", package)]
    session.install("--no-deps", "--no-build-isolation", *editable_args)


def _install(session: nox.Session, group: str, editables: Sequence[str]) -> None:
    """Install a pinned lock, then the given workspace packages editable."""
    _install_lock(session, group)
    _install_editable(session, editables)


def _run_workspace(
    session: nox.Session, paths: list[str], coverage: tuple[str, ...]
) -> bool:
    """Stop at the first failure in this workspace and let later suites run."""
    try:
        # pytest-cov combines the xdist workers' data. Check each package
        # separately because a workspace imports only part of the tree.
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

        for package in coverage:
            session.run("coverage", "report", f"--include=*/{package}/*")
    except CommandFailed:
        return False

    return True


@nox.session(reuse_venv=False)
def tests(session: nox.Session) -> None:
    """Run each workspace's tests and check its packages at 100 percent.

    Positional arguments select workspaces (``nox -s tests -- project``);
    without them every workspace runs.

    Start with a clean environment so earlier suites cannot import a package
    that only a later workspace installs. Run each suite once and accumulate
    coverage across the selected workspaces.

    A failing workspace does not stop the others, so one run reports them all.
    """
    selected = set(session.posargs) or set(WORKSPACES)
    unknown = selected - set(WORKSPACES)
    if unknown:
        session.error(f"no such workspace: {', '.join(sorted(unknown))}")

    _install_lock(session, "tests")
    session.run("coverage", "erase")

    scheduled_suites: set[str] = set()
    failed: list[str] = []
    installed_count = 0
    for name, workspace in WORKSPACES.items():
        if name not in selected:
            continue

        # Each workspace extends the previous one's package list. A partial
        # run can install everything missing in one pip call.
        _install_editable(session, workspace.packages[installed_count:])
        installed_count = len(workspace.packages)

        paths = [path for path in workspace.suites if path not in scheduled_suites]
        scheduled_suites.update(paths)
        if not _run_workspace(session, paths, workspace.coverage):
            failed.append(name)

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
    _install(session, "tests", MEMBERS)
    session.run(
        "python",
        "-m",
        "pytest",
        "-m",
        "benchmark",
        "nab-resolver/tests",
        "nab-project/tests",
    )


@nox.session()
@nox.parametrize("checker", list(TYPE_CHECKERS))
def types(session: nox.Session, checker: str) -> None:
    """Run the selected checker with its own locked dependencies."""
    _install(session, checker, ALL_PACKAGES)
    session.run(*TYPE_CHECKERS[checker])


@nox.session
def locks(session: nox.Session) -> None:
    """Check or refresh the development, build and consumer locks."""
    _install(session, "editable-build", ALL_PACKAGES)
    session.run("python", "tasks/refresh_locks.py", *session.posargs)


@nox.session
def dists(session: nox.Session) -> None:
    """Build every distribution and prove each sdist and wheel installs."""
    _install_lock(session, "dists")
    session.run("python", "-m", "tasks.check_dists")
