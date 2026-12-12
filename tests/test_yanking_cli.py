"""Yank admission through the CLI, local HTML index and generated wheel metadata."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest
import tomli

from nab.cli import run
from nab_provider.testing import make_metadata

from ._local_artifacts import make_wheel_archive

if TYPE_CHECKING:
    from pathlib import Path


def publish_wheel(
    index: Path,
    name: str,
    dependencies: tuple[str, ...],
    *,
    yanked: bool,
    extras: tuple[str, ...] = (),
) -> None:
    """Publish one valid wheel and its file-level withdrawal flag in a local index."""
    package = index / name
    package.mkdir(parents=True)
    filename = f"{name}-1-py3-none-any.whl"
    metadata = make_metadata(
        name, "1", *dependencies, metadata_version="2.2", provides_extra=extras
    )
    payload = make_wheel_archive(name, "1", metadata, "py3-none-any")
    (package / filename).write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    flag = ' data-yanked="incorrect dependency declaration"' if yanked else ""
    (package / "index.html").write_text(
        f'<a href="{filename}#sha256={digest}"{flag}>{filename}</a>\n',
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("dependency", "requested", "status"),
    [
        ("dep==1", "dep>=1", 1),
        ("dep>=1", "dep>=1", 1),
        ("dep==1", "dep==1", 0),
        ("dep>=1", "dep==1", 0),
    ],
)
def test_cli_may_require_an_input_pin_for_a_transitive_yank(
    hermetic_roots: Path,
    capsys: pytest.CaptureFixture[str],
    dependency: str,
    requested: str,
    status: int,
) -> None:
    index = hermetic_roots / "index"
    publish_wheel(index, "app", (dependency,), yanked=False)
    publish_wheel(index, "dep", (), yanked=True)
    project = hermetic_roots / "pyproject.toml"
    project.write_text(
        f'[project]\nname="probe"\nversion="1"\ndependencies=["app", "{requested}"]\n'
        f'[[tool.nab.indexes]]\nname="local"\nurl="{index.as_uri()}"\n',
        encoding="utf-8",
    )
    assert (
        run(("lock", str(project), "--output", "-", "--offline", "--no-cache"))
        == status
    )
    captured = capsys.readouterr()
    if status == 0:
        lock = tomli.loads(captured.out)
        assert {
            package["name"]: package["version"] for package in lock["packages"]
        } == {"app": "1", "dep": "1"}
        assert "incorrect dependency declaration" in captured.err
        assert "Selected yanked" not in captured.out
    else:
        assert captured.out == ""
        assert "Selected yanked" not in captured.err


def test_sibling_extra_yank_warnings_ignore_hash_seed(tmp_path: Path) -> None:
    index = tmp_path / "index"
    publish_wheel(
        index,
        "alpha",
        ('bravo==1; extra == "x"', 'bravo==1; extra == "y"'),
        yanked=True,
        extras=("x", "y"),
    )
    publish_wheel(index, "bravo", (), yanked=True)
    publish_wheel(index, "zulu", ("alpha==1",), yanked=False)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="example"\nversion="1"\nrequires-python="==3.11.*"\n'
        'dependencies=["alpha[x]==1", "alpha[y]", "zulu"]\n'
        '[tool.nab]\ndecision-order="stable"\nbuild-policy="never"\n'
        "uploaded-prior-to=2026-01-01T00:00:00Z\n"
        '[tool.nab.environment]\npython="3.11"\nplatform="linux_x86_64"\n'
        f'[[tool.nab.indexes]]\nname="local"\nurl="{index.as_uri()}"\n',
        encoding="utf-8",
    )
    env = {
        name: value for name, value in os.environ.items() if not name.startswith("NAB_")
    }
    env["XDG_CONFIG_HOME"] = str(tmp_path / "config")
    command = [
        sys.executable,
        "-m",
        "nab",
        "lock",
        "--offline",
        "--no-cache",
        "--output",
        "-",
    ]

    locks = []
    warnings = []
    for seed in ("0", "1"):
        result = subprocess.run(  # noqa: S603 - run the installed CLI with a fixed seed
            command,
            cwd=tmp_path,
            env={**env, "PYTHONHASHSEED": seed},
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        locks.append(result.stdout)
        warnings.append(
            [
                line[line.index("Selected yanked files") :]
                for line in result.stderr.splitlines()
                if "Selected yanked files" in line
            ]
        )

    assert locks[0] == locks[1]
    assert {
        package["name"]: package["version"]
        for package in tomli.loads(locks[0])["packages"]
    } == {"alpha": "1", "bravo": "1", "zulu": "1"}
    assert warnings[0] == warnings[1]
    alpha, bravo = warnings[0]
    assert alpha == (
        "Selected yanked files for alpha==1: incorrect dependency declaration "
        "(admitted by input pin alpha[x]==1)"
    )
    assert bravo in {
        "Selected yanked files for bravo==1: incorrect dependency declaration "
        f'(admitted by alpha[{extra}]==1 requires bravo==1; extra == "{extra}")'
        for extra in ("x", "y")
    }
