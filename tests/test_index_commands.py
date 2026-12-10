"""Exercise CLI cache and download policy against a real package index."""

from __future__ import annotations

from functools import partial
from hashlib import sha256
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, NamedTuple

import pytest

from nab.cli import run
from nab_provider.testing import make_metadata

from ._http_server import serving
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

    handler = partial(SimpleHTTPRequestHandler, directory=str(root))
    with serving(ThreadingHTTPServer(("127.0.0.1", 0), handler)) as port:
        project = hermetic_roots / "pyproject.toml"
        project.write_text(
            '[project]\nname = "example"\nversion = "1"\ndependencies = ["demo"]\n'
            '[[tool.nab.indexes]]\nname = "fixture"\nserialization = "html"\n'
            f'url = "http://127.0.0.1:{port}/simple/"\n',
            encoding="utf-8",
        )
        yield _IndexProject(project, wheel, listing)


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
