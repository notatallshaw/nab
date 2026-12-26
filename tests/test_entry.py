"""Tests for the process entry both the ``nab`` command and ``python -m nab`` use."""

from __future__ import annotations

import gc
import importlib
import os
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path

import pytest
import tomli

from nab import _entry
from nab._entry import console_entry
from nab._version import __version__

from ._subprocess import run_python, run_with_disconnected_pipe

REPO_ROOT = Path(__file__).resolve().parents[1]
CONSOLE_CHECK = Path(__file__).with_name("console_shutdown_check.py")


def test_cli_import_pauses_the_collector_and_restores_it_on_failure(
    tmp_path: Path,
) -> None:
    package = tmp_path / "nab"
    package.mkdir()
    (package / "__init__.py").touch()
    for filename in ("__main__.py", "_entry.py"):
        (package / filename).write_bytes(files("nab").joinpath(filename).read_bytes())
    fixture = Path(__file__).with_name("entry_import_failure.py")
    (package / "cli.py").write_bytes(fixture.read_bytes())
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}

    # Site initialization could load the workspace's editable Nab installation.
    result = run_python(
        "-S",
        Path(__file__).with_name("lazy_import_checks.py"),
        "cli-import-failure",
        cwd=tmp_path,
        env=env,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr

    started = run_python("-S", "-m", "nab", cwd=tmp_path, env=env, timeout=30)

    assert started.returncode == 1
    assert "The fixture CLI cannot be imported" in started.stderr


@pytest.mark.parametrize(
    ("arguments", "output", "resumes"),
    [
        pytest.param(("--version",), f"nab {__version__}", "+", id="eager"),
        pytest.param(("cache", "dir", "--cache-dir", "."), ".", "++", id="dispatch"),
    ],
)
def test_console_flushes_output_and_exits_without_atexit(
    tmp_path: Path, arguments: tuple[str, ...], output: str, resumes: str
) -> None:
    finished = run_python(CONSOLE_CHECK, *arguments, cwd=tmp_path, timeout=30)

    assert finished.returncode == 0
    assert finished.stdout.strip() == output
    assert finished.stderr == resumes
    assert not (tmp_path / "atexit.txt").exists()


def test_console_leaves_unexpected_exceptions_to_python(tmp_path: Path) -> None:
    (tmp_path / "fail-on-resume").touch()

    finished = run_python(
        CONSOLE_CHECK, "cache", "dir", "--cache-dir", ".", cwd=tmp_path, timeout=30
    )

    assert finished.returncode == 1
    assert finished.stderr.startswith("++")
    assert "ValueError: resume could not restore the caller" in finished.stderr
    assert (tmp_path / "atexit.txt").is_file()


def test_console_flushes_stderr_after_stdout_fails(tmp_path: Path) -> None:
    env = {key: value for key, value in os.environ.items() if key != "PYTHONUNBUFFERED"}

    finished = run_with_disconnected_pipe(
        CONSOLE_CHECK, "--version", cwd=tmp_path, env=env, block_stdout=True
    )

    assert finished.returncode == 120
    assert finished.stderr == b"+"


def test_console_skips_flushing_an_already_closed_stream(tmp_path: Path) -> None:
    (tmp_path / "close-stdout").touch()

    finished = run_python(CONSOLE_CHECK, "--version", cwd=tmp_path, timeout=30)

    assert finished.returncode == 120
    assert finished.stdout == ""
    assert finished.stderr == "+"


def test_lock_keeps_the_file_when_its_summary_cannot_be_written(tmp_path: Path) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text("[project]\ndependencies = []\n", encoding="utf-8")
    output = tmp_path / "pylock.toml"

    finished = run_with_disconnected_pipe(
        "-m",
        "nab",
        "lock",
        project,
        "--output",
        output,
        "--offline",
        "--no-cache",
        cwd=tmp_path,
        block_stderr=True,
    )

    assert finished.returncode == 120
    assert tomli.loads(output.read_text(encoding="utf-8"))["lock-version"] == "1.0"


@pytest.mark.usefixtures("restored_gc_state")
def test_the_cli_runs_with_the_collector_off_until_it_resumes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The collector stays off until the CLI calls back.

    Everything the CLI imports before that call is inside the freeze.
    """
    events: list[tuple[str, bool]] = []
    monkeypatch.setattr(gc, "freeze", lambda: events.append(("freeze", gc.isenabled())))

    def run_cli(resume: Callable[[], None]) -> None:
        assert _entry.process_owns_collector
        events.append(("cli", gc.isenabled()))
        resume()
        events.append(("resumed", gc.isenabled()))

    monkeypatch.setattr("nab.cli.console_entry", run_cli)

    console_entry()

    assert events == [("cli", False), ("freeze", False), ("resumed", True)]
    assert not _entry.process_owns_collector


@pytest.mark.usefixtures("restored_gc_state")
@pytest.mark.parametrize("resumes", [0, 1, 2])
def test_the_collector_resumes_and_freezes_only_once(
    monkeypatch: pytest.MonkeyPatch,
    resumes: int,
) -> None:
    """The CLI and the entry point can both request a resume."""
    freezes: list[int] = []

    def run_cli(resume: Callable[[], None]) -> None:
        for _ in range(resumes):
            resume()

    monkeypatch.setattr(gc, "freeze", lambda: freezes.append(1))
    monkeypatch.setattr("nab.cli.console_entry", run_cli)

    console_entry()

    assert freezes == [1]
    assert gc.isenabled()
    assert not _entry.process_owns_collector


@pytest.mark.usefixtures("restored_gc_state")
def test_without_gc_freeze_still_reenables_the_collector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The collector comes back on an interpreter without ``gc.freeze``."""
    enabled_after: list[bool] = []
    monkeypatch.delattr(gc, "freeze")

    def run_cli(resume: Callable[[], None]) -> None:
        resume()
        enabled_after.append(gc.isenabled())

    monkeypatch.setattr("nab.cli.console_entry", run_cli)

    console_entry()

    assert enabled_after == [True]


def test_console_script_runs_the_collector_off_entry() -> None:
    """``[project.scripts]`` points the ``nab`` command at this module.

    Nothing else reads that declaration, so a target left on ``nab.cli`` would
    pass every other test in this file.
    """
    pyproject = tomli.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    module_name, _, attribute = pyproject["project"]["scripts"]["nab"].partition(":")

    assert getattr(importlib.import_module(module_name), attribute) is console_entry
