"""CLI-suite fixtures.

Scoped to the umbrella ``nab`` package's tests so the other workspaces'
suites (which need not have ``nab`` installed) do not import it.
"""

from __future__ import annotations

import gc
import os
import stat
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from nab import _run
from nab.config.discovery import SourceRoots
from nab.config.registry import OPTIONS
from nab.env import OUTPUT_OWNED
from nab.output import reset_run

from .lock_registry import Registry

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from contextlib import AbstractContextManager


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
    the rest of the session when the CLI's own restore is what broke. The
    permanent generation is not part of this; see :func:`stubbed_gc_freeze`.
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
def stubbed_gc_freeze(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace ``gc.freeze`` with a no-op for a test that runs the real entry.

    :func:`nab._entry.console_entry` freezes the import graph, and there is no
    partial unfreeze to undo it, so a real call would leave everything the
    session holds in the permanent generation.
    """
    monkeypatch.setattr(gc, "freeze", lambda: None)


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


@contextmanager
def _as_fifo(target: Path) -> Generator[None, None, None]:
    real_os_stat, real_path_stat = os.stat, Path.stat
    piped = os.fspath(target)
    fifo = os.stat_result((stat.S_IFIFO | 0o644, *([0] * 9)))

    def fifo_os_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) == piped:
            return fifo
        return real_os_stat(path, *args, **kwargs)

    def fifo_path_stat(self: Path, *args: Any, **kwargs: Any) -> Any:
        if os.fspath(self) == piped:
            return fifo
        return real_path_stat(self, *args, **kwargs)

    with (
        patch.object(os, "stat", fifo_os_stat),
        patch.object(Path, "stat", fifo_path_stat),
    ):
        yield


@pytest.fixture
def as_fifo() -> Callable[[Path], AbstractContextManager[None]]:
    """Simulate a named pipe at a path.

    Inside ``as_fifo(p)`` a stat of ``p`` reports a FIFO, which is what bash
    process substitution and a piped ``/dev/stdin`` hand a command that takes a
    project path. ``os.mkfifo`` is POSIX-only, so the state is simulated rather
    than created.

    Both stat routes are patched. On Python 3.10 ``Path.stat`` calls an
    ``os.stat`` bound into pathlib at import time, so patching ``os.stat``
    alone leaves every ``pathlib`` presence check reading the real file.
    """
    return _as_fifo
