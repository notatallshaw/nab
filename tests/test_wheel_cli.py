"""The wheel CLI builds in an isolated environment without a project dependency solve."""

from __future__ import annotations

import hashlib
import json
import zipfile
from typing import TYPE_CHECKING

import pytest

from nab.cli import run

from ._local_artifacts import make_wheel_archive, publish_artifacts

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    "project_index", [False, True], ids=["standalone", "consumer-index"]
)
def test_build_wheel_with_native_build_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, project_index: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    project_options = ["--offline"]
    build_tools = []
    if project_index:
        index = tmp_path / "index"
        package = make_wheel_archive(
            "buildtool",
            "2",
            "Metadata-Version: 2.2\nName: buildtool\nVersion: 2",
            "py3-none-any",
        )
        publish_artifacts(index, "buildtool", {"buildtool-2-py3-none-any.whl": package})
        project = tmp_path / "consumer" / "pyproject.toml"
        project.parent.mkdir()
        project.write_text(
            '[project]\nname="consumer"\nversion="1"\ndependencies=["unused-runtime-only"]\n'
            f'[[tool.nab.indexes]]\nname="local"\nurl={json.dumps(index.as_uri())}\n',
            encoding="utf-8",
        )
        project_options = ["--project", str(project)]
        build_tools = ["buildtool"]

    filename = "demo-1-py3-none-any.whl"
    packaged = make_wheel_archive(
        "demo", "1", "Metadata-Version: 2.2\nName: demo\nVersion: 1", "py3-none-any"
    )
    archive = tmp_path / "demo-1.zip"
    with zipfile.ZipFile(archive, "w") as source:
        source.writestr(
            "demo/pyproject.toml",
            '[build-system]\nrequires=[]\nbuild-backend="backend"\nbackend-path=["."]\n',
        )
        source.writestr(
            "demo/backend.py",
            "from importlib.metadata import version\n"
            "from pathlib import Path\n"
            "from shutil import copyfile\n\n"
            "def get_requires_for_build_wheel(config_settings=None):\n"
            f"    return {build_tools!r}\n\n"
            "def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):\n"
            f"    for tool in {build_tools!r}:\n"
            "        assert version(tool) == '2'\n"
            f"    name = {filename!r}\n"
            "    copyfile(name, Path(wheel_directory) / name)\n"
            "    return name\n",
        )
        source.writestr(f"demo/{filename}", packaged)

    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert run(("wheel", str(archive), *project_options, "--digest", digest)) == 0
    assert (tmp_path / "wheels" / filename).read_bytes() == packaged

    assert run(("wheel", str(archive), *project_options, "--digest", "0" * 64)) == 1
    assert (tmp_path / "wheels" / filename).read_bytes() == packaged


@pytest.mark.parametrize(
    ("config", "diagnostic"),
    [
        ('build-policy = "sometimes"', "build-policy"),
        ('mode = "universal"', "matrix"),
    ],
)
def test_wheel_rejects_invalid_consumer_config(
    tmp_path: Path, config: str, diagnostic: str, capsys: pytest.CaptureFixture[str]
) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text(f"[tool.nab]\n{config}\n", encoding="utf-8")

    assert run(("wheel", "demo-1.zip", "--project", str(project))) == 1
    assert diagnostic in capsys.readouterr().err
