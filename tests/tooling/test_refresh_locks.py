"""Lock refresh refuses incompatible inputs and runs in its active environment."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from tasks import refresh_locks

from nab_project.toml_writer import dumps

if TYPE_CHECKING:
    from collections.abc import Sequence


def _workspace(root: Path) -> None:
    declaration = (
        '[build-system]\nrequires=["backend"]\nbuild-backend="backend.build"\n'
    )
    groups = (
        '[dependency-groups]\ntests=["pytest"]\nlint=["ruff"]\n'
        'reader-pdm=["pdm"]\nreader-poetry=["poetry"]\nreader-uv=["uv"]\n'
        '[tool.nab.plans.pdm]\ngroups=["reader-pdm"]\n'
        '[tool.nab.plans.poetry]\ngroups=["reader-poetry"]\n'
        '[tool.nab.plans.uv]\ngroups=["reader-uv"]\n'
    )
    (root / "pyproject.toml").write_text(declaration + groups)

    child = root / "nab-child"
    child.mkdir()
    (child / "pyproject.toml").write_text(declaration)


def _lock(
    root: Path,
    name: str,
    *pins: tuple[str, str | None],
    **settings: object,
) -> None:
    packages = []
    for version, marker in pins:
        wheel = {
            "url": f"https://example.com/backend-{version}-py3-none-any.whl",
            "hashes": {"sha256": "a" * 64},
        }
        package = {"name": "backend", "version": version, "wheels": [wheel]}
        if marker is not None:
            package["marker"] = marker
        packages.append(package)

    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        dumps(
            {
                "lock-version": "1.0",
                "created-by": "test",
                **settings,
                "packages": packages,
            }
        ),
        encoding="utf-8",
    )


def test_build_mismatch_stops_before_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(tmp_path)
    (tmp_path / "nab-child/pyproject.toml").write_text(
        '[build-system]\nrequires=["other"]\nbuild-backend="other.build"\n'
    )

    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)

    status = refresh_locks.main(["--locked"], tmp_path)

    assert status == 1
    run.assert_not_called()
    assert not (tmp_path / "pylock.dev.toml").exists()


@pytest.mark.parametrize("exit_code", [0, 1])
def test_generation_uses_the_active_python_and_preserves_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int
) -> None:
    _workspace(tmp_path)
    _lock(tmp_path, "pylock.dev.toml", ("1", None))
    _lock(tmp_path, ".github/requirements/pylock.build.toml", ("1", None))
    calls: list[tuple[str, ...]] = []

    def invoke(
        command: Sequence[str], *, cwd: Path, check: bool
    ) -> subprocess.CompletedProcess[str]:
        calls.append(tuple(command))
        assert cwd == tmp_path
        assert check is False
        return subprocess.CompletedProcess(command, exit_code)

    monkeypatch.setattr(subprocess, "run", invoke)

    result = refresh_locks.main(["--locked"], tmp_path)

    assert result == exit_code
    assert len(calls) == (3 if exit_code == 0 else 1)
    assert calls[0][:4] == (sys.executable, "-m", "nab", "lock")
    assert calls[0][4:8] == ("--groups", "tests", "lint", "--no-emit-workspace")
    assert calls[0][-1] == "--locked"
    if exit_code == 0:
        assert "--build-requirements" in calls[1]
        assert calls[2][4:] == ("--all-plans", "--locked")


def test_shared_version_mismatch_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(tmp_path)
    _lock(tmp_path, "pylock.dev.toml", ("2", None))
    _lock(tmp_path, ".github/requirements/pylock.build.toml", ("1", None))
    monkeypatch.setattr(
        subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 0))
    )

    assert refresh_locks.main(["--locked"], tmp_path) == 1


def test_shared_versions_cannot_swap_at_a_python_boundary(tmp_path: Path) -> None:
    earlier = 'python_full_version < "3.12.4"'
    later = 'python_full_version >= "3.12.4"'
    _lock(tmp_path, "pylock.dev.toml", ("1", earlier), ("2", later))
    _lock(
        tmp_path, ".github/requirements/pylock.build.toml", ("2", earlier), ("1", later)
    )

    with pytest.raises(ValueError, match="backend"):
        refresh_locks.check_shared_pins(tmp_path)


def test_separate_package_markers_allow_different_pins(tmp_path: Path) -> None:
    _lock(tmp_path, "pylock.dev.toml", ("1", 'python_full_version < "3.12.4"'))
    _lock(
        tmp_path,
        ".github/requirements/pylock.build.toml",
        ("2", 'python_full_version >= "3.12.4"'),
    )

    refresh_locks.check_shared_pins(tmp_path)


@pytest.mark.parametrize(
    ("limited", "other"),
    [
        (".github/requirements/pylock.build.toml", "pylock.dev.toml"),
        ("pylock.dev.toml", ".github/requirements/pylock.build.toml"),
    ],
)
@pytest.mark.parametrize(
    "limits",
    [{"requires-python": ">=3.12"}, {"environments": ['python_version >= "3.12"']}],
)
def test_differences_outside_the_lock_targets_are_ignored(
    tmp_path: Path,
    limited: str,
    other: str,
    limits: dict[str, object],
) -> None:
    _lock(tmp_path, other, ("1", 'python_version < "3.12"'))
    _lock(tmp_path, limited, ("2", None), **limits)

    refresh_locks.check_shared_pins(tmp_path)
