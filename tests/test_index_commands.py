"""Exercise CLI cache and download policy against a real package index."""

from __future__ import annotations

from hashlib import sha256
from typing import TYPE_CHECKING, NamedTuple

import pytest
from packaging.pylock import Pylock

from nab.cli import run
from nab_project import toml_io
from nab_provider.testing import make_metadata

from ._http_server import serve_directory
from ._local_artifacts import make_wheel_archive

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


class _IndexProject(NamedTuple):
    project: Path
    wheel: Path
    listing: Path


@pytest.fixture
def index_project(hermetic_roots: Path, tmp_path: Path) -> Iterator[_IndexProject]:
    """Create a project whose only dependency is served from loopback."""
    root = tmp_path / "server"
    package = root / "simple" / "demo"
    package.mkdir(parents=True)
    metadata = make_metadata("demo", "1.0")
    payload = make_wheel_archive("demo", "1.0", metadata, "py3-none-any")
    wheel = package / "demo-1.0-py3-none-any.whl"
    wheel.write_bytes(payload)
    wheel.with_suffix(".whl.metadata").write_text(metadata, encoding="utf-8")
    listing = package / "index.html"
    listing.write_text(
        f'<a data-core-metadata="true" href="{wheel.name}#sha256='
        f'{sha256(payload).hexdigest()}">{wheel.name}</a>',
        encoding="utf-8",
    )

    with serve_directory(root) as url:
        project = hermetic_roots / "pyproject.toml"
        project.write_text(
            '[project]\nname = "example"\nversion = "1"\ndependencies = ["demo"]\n'
            '[[tool.nab.indexes]]\nname = "fixture"\nserialization = "html"\n'
            f'url = "{url}/simple/"\n',
            encoding="utf-8",
        )
        yield _IndexProject(project, wheel, listing)


@pytest.mark.parametrize("command", ["lock", "download"])
@pytest.mark.parametrize(
    ("argv", "offline_env", "expected"),
    [
        (("--offline",), "0", 1),
        (("--offline", "True"), "0", 1),
        (("--offline", "False"), "1", 0),
        (("--no-offline",), "1", 0),
        (("--offline", "None"), "1", 1),
        ((), "0", 0),
        ((), "1", 1),
        pytest.param((), None, 1, id="project-file"),
    ],
)
def test_offline_flag_and_environment_control_index_access(
    index_project: _IndexProject,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    argv: tuple[str, ...],
    offline_env: str | None,
    expected: int,
) -> None:
    if offline_env is None:
        index_project.project.with_name("nab.toml").write_text(
            "offline = true\n", encoding="utf-8"
        )
    else:
        monkeypatch.setenv("NAB_OFFLINE", offline_env)
    output = tmp_path / ("pylock.toml" if command == "lock" else "wheels")

    assert (
        run(
            (
                command,
                str(index_project.project),
                "--no-cache",
                "--output",
                str(output),
                *argv,
            )
        )
        == expected
    )

    if expected:
        assert "offline mode" in capsys.readouterr().err
        assert not output.exists()
    elif command == "download":
        assert (
            output / index_project.wheel.name
        ).read_bytes() == index_project.wheel.read_bytes()
    else:
        lock = Pylock.from_dict(toml_io.load_path(output))
        lock.validate()
        (package,) = lock.packages
        assert package.name == "demo"
        assert str(package.version) == "1.0"


@pytest.mark.parametrize("command", ["lock", "download"])
@pytest.mark.parametrize(
    "cache_setting", ["default", "environment", "flag", "disabled"]
)
def test_cache_settings_control_offline_replay(
    index_project: _IndexProject,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    cache_setting: str,
) -> None:
    defaults = tmp_path / "xdg"
    configured = tmp_path / "configured"
    monkeypatch.setenv("XDG_CACHE_HOME", str(defaults))
    output = tmp_path / ("pylock.toml" if command == "lock" else "wheels")
    args = (command, str(index_project.project), "--output", str(output))
    if cache_setting == "environment":
        monkeypatch.setenv("NAB_CACHE_DIR", str(configured))
        settings = ()
    elif cache_setting == "flag":
        monkeypatch.setenv("NAB_CACHE_DIR", str(tmp_path / "ignored"))
        settings = ("--cache-dir", str(configured))
    elif cache_setting == "disabled":
        settings = ("--cache-dir", str(configured), "--no-cache")
    else:
        settings = ()

    assert run((*args, *settings)) == 0
    index_project.listing.unlink()
    if cache_setting == "disabled":
        assert not configured.exists()
        assert run((*args, "--offline", "--cache-dir", str(configured))) == 1
        assert (
            "offline mode skipped an index with no cached listing"
            in capsys.readouterr().err
        )
    else:
        cache = defaults / "nab" if cache_setting == "default" else configured
        assert run((*args, "--offline", "--cache-dir", str(cache))) == 0
    if cache_setting != "default":
        assert not defaults.exists()


def test_download_reuses_verified_files_but_refuses_uncached_artifacts_offline(
    index_project: _IndexProject, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "wheels"
    saved = output / index_project.wheel.name
    args = (
        "download",
        str(index_project.project),
        "--cache-dir",
        str(tmp_path / "cache"),
        "--output",
        str(output),
    )

    assert run(args) == 0
    assert saved.read_bytes() == index_project.wheel.read_bytes()
    assert "Downloaded 1 files, 0 already present" in capsys.readouterr().err

    index_project.wheel.unlink()
    assert run((*args, "--offline")) == 0
    assert "Downloaded 0 files, 1 already present" in capsys.readouterr().err

    saved.unlink()
    assert run((*args, "--offline")) == 1
    assert "artefact fetch unavailable in offline mode" in capsys.readouterr().err
    assert not saved.exists()


def test_download_reports_a_hash_mismatch_without_writing_the_wheel(
    index_project: _IndexProject, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    index_project.wheel.write_bytes(b"changed wheel")
    output = tmp_path / "wheels"

    assert (
        run(
            (
                "download",
                str(index_project.project),
                "--no-cache",
                "--output",
                str(output),
            )
        )
        == 1
    )

    assert f"sha256 mismatch for {index_project.wheel.name}" in capsys.readouterr().err
    assert not (output / index_project.wheel.name).exists()


def test_download_reports_a_wheel_without_an_index_hash(
    index_project: _IndexProject, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    name = index_project.wheel.name
    index_project.listing.write_text(
        f'<a data-core-metadata="true" href="{name}">{name}</a>', encoding="utf-8"
    )
    output = tmp_path / "wheels"

    assert (
        run(
            (
                "download",
                str(index_project.project),
                "--no-cache",
                "--output",
                str(output),
            )
        )
        == 1
    )

    error = capsys.readouterr().err
    assert f"download failed: {name} has no acceptable hash" in error
    assert not output.exists()
