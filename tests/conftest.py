"""CLI-suite fixtures.

Scoped to the umbrella ``nab`` package's tests so the other workspaces'
suites (which need not have ``nab`` installed) do not import it.
"""

from __future__ import annotations

import gc
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from nab import _run
from nab.config.discovery import SourceRoots
from nab.config.registry import OPTIONS
from nab.env import OUTPUT_OWNED
from nab.output import reset_run

from .lock_registry import Registry

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _reset_nab_output(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Isolate CLI output settings and reset the per-run printer.

    Printers hold captured streams that close when their test finishes.
    """
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    for name in OUTPUT_OWNED:
        monkeypatch.delenv(name, raising=False)
    yield
    reset_run()


@pytest.fixture
def restored_gc_state() -> Iterator[None]:
    """Restore ``gc.isenabled()`` after the test.

    A test that lets the CLI switch the collector off leaks that state into
    the rest of the session when the CLI's own restore is what broke.
    Tests replace gc.freeze separately because freezing the import graph
    also moves objects belonging to the rest of the suite.
    """
    enabled = gc.isenabled()
    try:
        yield
    finally:
        if enabled:
            gc.enable()
        else:
            gc.disable()


@pytest.fixture
def hermetic_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point config discovery at a tmp system/user/project tree.

    Returns the project dir. The system and user files point at tmp paths a
    test can write, so nothing reads the real ``~/.config``.
    """
    project_dir = tmp_path / "proj"
    project_dir.mkdir()

    def fake_roots(_: Path) -> SourceRoots:
        return SourceRoots(
            system_toml=tmp_path / "sys" / "nab.toml",
            user_toml=tmp_path / "usr" / "nab.toml",
            project_dir=project_dir,
        )

    monkeypatch.setattr(_run, "config_search_roots", fake_roots)
    for spec in OPTIONS:
        if spec.env_var is not None:
            monkeypatch.delenv(spec.env_var, raising=False)

    monkeypatch.delenv("NAB_RESOLUTION", raising=False)

    return project_dir


@pytest.fixture
def registry(hermetic_roots: Path, monkeypatch: pytest.MonkeyPatch) -> Registry:
    """Serve the project's wheel listings and metadata from memory."""
    value = Registry(hermetic_roots)
    monkeypatch.setattr("nab_project.resolve.FetchCoordinator", value.coordinator)
    return value
