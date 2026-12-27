"""Local file-index declarations through the real configuration and lock paths."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest
from packaging.pylock import Pylock

from nab.cli import run
from nab.config.model import read_pyproject_config
from nab_project import toml_io
from nab_provider.testing import make_metadata

from ._local_artifacts import make_wheel_archive, publish_artifacts


def _project(tmp_path: Path, url: str, dependencies: tuple[str, ...] = ()) -> Path:
    """Write an offline project with one explicitly configured index."""
    path = tmp_path / "pyproject.toml"
    path.write_text(
        f'[project]\nname="app"\nversion="1"\ndependencies={json.dumps(dependencies)}\n'
        '[tool.nab]\nbuild-policy="never"\n'
        '[tool.nab.matrix]\npython="==3.14"\nplatforms=["linux_x86_64"]\n'
        f'[[tool.nab.indexes]]\nname="local"\nurl={json.dumps(url)}\n'
    )
    return path


@pytest.mark.parametrize(
    "url",
    [
        "file://localhost/unused%00",
        pytest.param(
            "file://server/share",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="Windows supports UNC file authorities"
            ),
        ),
    ],
)
def test_invalid_file_index_is_a_cli_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], url: str
) -> None:
    """Reject invalid sources even when the project needs no packages."""
    path = _project(tmp_path, url)
    lock = tmp_path / "pylock.toml"
    assert run(("lock", str(path), "--offline", "--output", str(lock))) == 1
    assert not lock.exists()
    assert "invalid file-index URL" in capsys.readouterr().err


@pytest.mark.parametrize("suffix", ["", "?download=1", "#fragment", "?x=1#fragment"])
def test_localhost_file_index_keeps_query_and_fragment(
    tmp_path: Path, suffix: str
) -> None:
    """A localhost URL still selects the wheel from its local directory."""
    index = tmp_path / "index"
    wheel = make_wheel_archive(
        "demo", "1.0", make_metadata("demo", "1.0"), "py3-none-any"
    )
    publish_artifacts(index, "demo", {"demo-1.0-py3-none-any.whl": wheel})
    url = index.as_uri().replace("file://", "file://LocalHost", 1) + suffix
    path = _project(tmp_path, url, ("demo==1.0",))
    lock = tmp_path / "pylock.toml"
    assert run(("lock", str(path), "--offline", "--output", str(lock))) == 0
    (package,) = Pylock.from_dict(toml_io.load_path(lock)).packages
    assert package.wheels
    assert package.index == url
    assert package.wheels[0].hashes["sha256"] == hashlib.sha256(wheel).hexdigest()


def test_flat_wheelhouse_supplies_hashes_for_lock_and_download(tmp_path: Path) -> None:
    index = tmp_path / "index"
    index.mkdir()
    filename = "demo-1.0-py3-none-any.whl"
    wheel = make_wheel_archive(
        "demo", "1.0", make_metadata("demo", "1.0"), "py3-none-any"
    )
    (index / filename).write_bytes(wheel)
    path = _project(tmp_path, index.as_uri(), ("demo==1.0",))
    lock = tmp_path / "pylock.toml"
    downloads = tmp_path / "downloads"

    assert run(("lock", str(path), "--offline", "--output", str(lock))) == 0
    (package,) = Pylock.from_dict(toml_io.load_path(lock)).packages
    assert package.wheels
    assert package.wheels[0].hashes == {"sha256": hashlib.sha256(wheel).hexdigest()}
    assert run(("download", str(path), "--offline", "--output", str(downloads))) == 0
    assert (downloads / filename).read_bytes() == wheel


@pytest.mark.parametrize(
    ("selection", "packages"),
    [
        (("--extras", "docs"), ("docs",)),
        (("--groups", "dev"), ("dev",)),
        (("--all-extras",), ("docs", "pdf")),
        (("--all-groups",), ("dev", "lint")),
    ],
)
def test_download_fetches_only_the_selected_extras_and_groups(
    hermetic_roots: Path, selection: tuple[str, ...], packages: tuple[str, ...]
) -> None:
    index = hermetic_roots / "index"
    artifacts = {}
    for name in ("docs", "pdf", "dev", "lint"):
        filename = f"{name}-1.0-py3-none-any.whl"
        wheel = make_wheel_archive(
            name, "1.0", make_metadata(name, "1.0"), "py3-none-any"
        )
        publish_artifacts(index, name, {filename: wheel})
        artifacts[name] = (filename, wheel)

    path = _project(hermetic_roots, index.as_uri())
    with path.open("a", encoding="utf-8") as project:
        project.write(
            '[project.optional-dependencies]\ndocs = ["docs"]\npdf = ["pdf"]\n'
            '[dependency-groups]\ndev = ["dev"]\nlint = ["lint"]\n'
        )
    output = hermetic_roots / "wheels"

    assert (
        run(("download", str(path), "--offline", "--output", str(output), *selection))
        == 0
    )

    assert {item.name: item.read_bytes() for item in output.iterdir()} == dict(
        artifacts[name] for name in packages
    )


def test_universal_download_collects_each_targets_artifacts(
    hermetic_roots: Path,
) -> None:
    index = hermetic_roots / "index"
    artifacts = {}
    for version in ("1.0", "2.0"):
        filename = f"demo-{version}-py3-none-any.whl"
        artifacts[filename] = make_wheel_archive(
            "demo", version, make_metadata("demo", version), "py3-none-any"
        )
    publish_artifacts(index, "demo", artifacts)

    path = hermetic_roots / "pyproject.toml"
    path.write_text(
        '[project]\nname = "app"\nversion = "1"\n'
        "[project.optional-dependencies]\ndocs = ["
        """"demo==1.0; python_version < '3.12'", """
        """"demo==2.0; python_version >= '3.12'"]\n"""
        '[tool.nab.matrix]\npython = ">=3.11,<3.13"\nplatforms = ["linux_x86_64"]\n'
        f'[[tool.nab.indexes]]\nname = "fixture"\nurl = {json.dumps(index.as_uri())}\n',
        encoding="utf-8",
    )
    output = hermetic_roots / "wheels"

    assert (
        run(
            (
                "download",
                str(path),
                "--offline",
                "--extras",
                "docs",
                "--output",
                str(output),
            )
        )
        == 0
    )

    assert {item.name: item.read_bytes() for item in output.iterdir()} == artifacts


@pytest.mark.parametrize(
    ("requirement", "diagnostic"),
    [
        ("demo>=2", "no versions of demo >=2 are available"),
        ("demo[missing]", "does not provide extra 'missing'"),
    ],
)
def test_download_reports_real_resolution_failures(
    hermetic_roots: Path,
    capsys: pytest.CaptureFixture[str],
    requirement: str,
    diagnostic: str,
) -> None:
    index = hermetic_roots / "index"
    wheel = make_wheel_archive(
        "demo", "1.0", make_metadata("demo", "1.0"), "py3-none-any"
    )
    publish_artifacts(index, "demo", {"demo-1.0-py3-none-any.whl": wheel})
    path = _project(hermetic_roots, index.as_uri(), (requirement,))
    output = hermetic_roots / "wheels"

    assert run(("download", str(path), "-v", "--offline", "--output", str(output))) == 1

    error = capsys.readouterr().err
    assert diagnostic in error
    assert "Traceback" not in error
    assert not output.exists()


@pytest.mark.parametrize(
    ("command", "output_name"), [("lock", "pylock.toml"), ("download", "downloads")]
)
def test_missing_local_wheel_with_available_metadata_reports_index_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str, output_name: str
) -> None:
    index = tmp_path / "index"
    package = index / "demo"
    package.mkdir(parents=True)
    filename = "demo-1.0-py3-none-any.whl"
    (package / "index.html").write_text(
        f'<a data-core-metadata="true" href="{filename}">{filename}</a>\n',
        encoding="utf-8",
    )
    (package / f"{filename}.metadata").write_text(
        make_metadata("demo", "1.0"), encoding="utf-8"
    )
    path = _project(tmp_path, index.as_uri(), ("demo==1.0",))
    output = tmp_path / output_name

    assert run((command, str(path), "--offline", "--output", str(output))) == 1
    message = capsys.readouterr().err
    assert f"cannot {command}: cannot hash local artifact" in message
    assert filename in message
    assert not output.exists()


@pytest.mark.skipif(os.name != "nt", reason="requires Windows UNC paths")
def test_unc_file_index_is_not_rebased(tmp_path: Path) -> None:
    """Windows retains the declared UNC authority without requiring a live share."""
    url = "file://server/share"
    path = _project(tmp_path, url)
    assert read_pyproject_config(path).indexes[0].url == url
