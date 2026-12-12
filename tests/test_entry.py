"""Tests for the process entry both the ``nab`` command and ``python -m nab`` use."""

from __future__ import annotations

import gc
import importlib
import os
import subprocess
import sys
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path

import pytest
import tomli

from nab import _entry
from nab._entry import console_entry
from nab._version import __version__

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
    subprocess.run(  # noqa: S603 - run a checked test case against the fixture package
        [
            sys.executable,
            "-S",
            str(Path(__file__).with_name("lazy_import_checks.py")),
            "cli-import-failure",
        ],
        cwd=tmp_path,
        env=env,
        check=True,
        timeout=30,
    )

    started = subprocess.run(
        [sys.executable, "-S", "-m", "nab"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        check=False,
        timeout=30,
    )

    assert started.returncode == 1
    assert b"The fixture CLI cannot be imported" in started.stderr


@pytest.mark.parametrize(
    ("arguments", "output", "resumes"),
    [
        pytest.param(("--version",), f"nab {__version__}", b"+", id="eager"),
        pytest.param(("cache", "dir", "--cache-dir", "."), ".", b"++", id="dispatch"),
    ],
)
def test_console_flushes_output_and_exits_without_atexit(
    tmp_path: Path, arguments: tuple[str, ...], output: str, resumes: bytes
) -> None:
    finished = subprocess.run(  # noqa: S603 - run the checked console case
        [sys.executable, CONSOLE_CHECK, *arguments],
        cwd=tmp_path,
        capture_output=True,
        check=False,
        timeout=30,
    )

    assert finished.returncode == 0
    assert finished.stdout.decode().strip() == output
    assert finished.stderr == resumes
    assert not (tmp_path / "atexit.txt").exists()


def test_console_leaves_unexpected_exceptions_to_python(tmp_path: Path) -> None:
    (tmp_path / "fail-on-resume").touch()

    finished = subprocess.run(  # noqa: S603 - run the checked console case
        [
            sys.executable,
            CONSOLE_CHECK,
            "cache",
            "dir",
            "--cache-dir",
            ".",
        ],
        cwd=tmp_path,
        capture_output=True,
        check=False,
        timeout=30,
    )

    assert finished.returncode == 1
    assert finished.stderr.startswith(b"++")
    assert b"ValueError: resume could not restore the caller" in finished.stderr
    assert (tmp_path / "atexit.txt").is_file()


def test_console_flushes_stderr_after_stdout_fails(tmp_path: Path) -> None:
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    with os.fdopen(write_fd, "wb") as disconnected:
        finished = subprocess.run(  # noqa: S603 - run the checked console case
            [
                sys.executable,
                CONSOLE_CHECK,
                "--version",
            ],
            cwd=tmp_path,
            env={
                key: value
                for key, value in os.environ.items()
                if key != "PYTHONUNBUFFERED"
            },
            stdout=disconnected,
            stderr=subprocess.PIPE,
            check=False,
            timeout=30,
        )

    assert finished.returncode == 120
    assert finished.stderr == b"+"


def test_console_skips_flushing_an_already_closed_stream(tmp_path: Path) -> None:
    (tmp_path / "close-stdout").touch()
    finished = subprocess.run(  # noqa: S603 - run the checked console case
        [sys.executable, CONSOLE_CHECK, "--version"],
        cwd=tmp_path,
        capture_output=True,
        check=False,
        timeout=30,
    )

    assert finished.returncode == 120
    assert finished.stdout == b""
    assert finished.stderr == b"+"


def test_lock_keeps_the_file_when_its_summary_cannot_be_written(tmp_path: Path) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text("[project]\ndependencies = []\n", encoding="utf-8")
    output = tmp_path / "pylock.toml"
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    with os.fdopen(write_fd, "wb") as disconnected:
        finished = subprocess.run(  # noqa: S603 - lock a real offline project
            [
                sys.executable,
                "-m",
                "nab",
                "lock",
                str(project),
                "--output",
                str(output),
                "--offline",
                "--no-cache",
            ],
            cwd=tmp_path,
            stdout=subprocess.PIPE,
            stderr=disconnected,
            check=False,
            timeout=30,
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


@pytest.mark.usefixtures("restored_gc_state", "stubbed_gc_freeze")
def test_a_cli_that_never_resumes_still_leaves_the_collector_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The module that switches the collector off is the one that guarantees it back."""
    monkeypatch.setattr("nab.cli.console_entry", lambda _resume: None)

    console_entry()

    assert gc.isenabled()


@pytest.mark.usefixtures("restored_gc_state")
def test_a_second_resume_does_not_freeze_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One freeze between the CLI's call and this module's own.

    A freeze on the second would take the command's own graph into the
    permanent generation.
    """
    freezes: list[int] = []
    monkeypatch.setattr(gc, "freeze", lambda: freezes.append(1))
    monkeypatch.setattr("nab.cli.console_entry", lambda resume: resume())

    console_entry()

    assert freezes == [1]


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
