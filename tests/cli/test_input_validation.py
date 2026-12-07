"""Input errors reported by both lock and download."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .support import make_pylock_with_groups, make_pyproject, run_cli

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize("command", ["lock", "download"])
def test_missing_project_table_exits(
    command: str, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = make_pyproject(hermetic_roots, "[build-system]\nrequires = []\n")

    run_cli(command, str(pyproject), "--offline", "--no-cache", status=1)

    assert "has no [project] table" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["lock", "download"])
def test_local_source_naming_another_project_exits(
    command: str, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    member = hermetic_roots / "bar"
    member.mkdir()
    make_pyproject(member, '[project]\nname = "bar"\nversion = "1.0"\n')
    pyproject = make_pyproject(
        hermetic_roots,
        '[project]\nname = "root"\nversion = "0"\n'
        'dependencies = ["foo"]\n'
        "[[tool.nab.local-sources]]\n"
        'name = "foo"\n'
        'path = "bar"\n',
    )
    output = "-" if command == "lock" else str(hermetic_roots / "vendor")

    run_cli(
        command, str(pyproject), "--output", output, "--offline", "--no-cache", status=1
    )

    expected = (
        f"error: cannot {command}: local source 'foo' declares package 'foo' but the"
        f" project at {member.resolve()} is named 'bar'; a source declared for one name"
        " must not provide a different project"
    )
    assert capsys.readouterr().err.splitlines() == [expected]


@pytest.mark.parametrize(
    ("command", "selection"),
    [
        pytest.param("lock", (), id="lock"),
        pytest.param("download", (), id="download"),
        pytest.param("download", ("--all-groups",), id="download-all-groups"),
        pytest.param("download", ("--all-extras",), id="download-all-extras"),
        pytest.param("download", ("--groups", "dev"), id="download-groups"),
        pytest.param("download", ("--extras", "e"), id="download-extras"),
    ],
)
@pytest.mark.parametrize(
    ("input_kind", "diagnostic"),
    [
        ("directory", "is a directory"),
        ("pylock", "is a PEP 751 lockfile"),
    ],
)
def test_invalid_project_input_exits(
    command: str,
    selection: tuple[str, ...],
    input_kind: str,
    diagnostic: str,
    hermetic_roots: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Selection flags validate the input path before loading configuration."""
    project = (
        hermetic_roots
        if input_kind == "directory"
        else make_pylock_with_groups(hermetic_roots)
    )

    run_cli(command, str(project), *selection, status=1)

    err = capsys.readouterr().err
    assert diagnostic in err
    assert "Traceback" not in err
