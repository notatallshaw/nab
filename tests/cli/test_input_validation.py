"""Input errors reported by both lock and download."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING

import pytest

from nab_provider.testing import make_metadata

from .._http_server import serving
from .._local_artifacts import make_wheel_archive, publish_artifacts
from .support import make_pylock_with_groups, make_pyproject, run_cli

if TYPE_CHECKING:
    from pathlib import Path


_UNIVERSAL_SETTINGS = (
    '[tool.nab]\nmode = "universal"\n'
    '[tool.nab.matrix]\npython = "==3.11"\nplatforms = ["linux_x86_64"]\n'
)


class _DeniedIndex(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_error(HTTPStatus.FORBIDDEN)


class _BrokenSimpleIndex(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/vnd.pypi.simple.v1+json")
        self.end_headers()
        self.wfile.write(b"{")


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


@pytest.mark.parametrize("command", ["lock", "download"])
@pytest.mark.parametrize("universal", [False, True], ids=["specific", "universal"])
def test_undeclared_vcs_repository_exits(
    command: str,
    universal: bool,
    hermetic_roots: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    body = (
        '[project]\nname = "demo"\nversion = "1"\n'
        'dependencies = ["foo @ git+https://example.invalid/foo.git@'
        '0123456789abcdef0123456789abcdef01234567"]\n'
    )
    if universal:
        body += _UNIVERSAL_SETTINGS
    pyproject = make_pyproject(hermetic_roots, body)
    output = hermetic_roots / ("pylock.toml" if command == "lock" else "vendor")

    run_cli(
        command,
        str(pyproject),
        "--output",
        str(output),
        "--offline",
        "--no-cache",
        status=1,
    )

    error = capsys.readouterr().err
    assert f"cannot {command}" in error
    assert 'vcs.policy is "declared"' in error
    assert "foo.git" in error
    assert not output.exists()


@pytest.mark.parametrize(
    ("handler", "diagnostic"),
    [
        pytest.param(_DeniedIndex, "403", id="http-error"),
        pytest.param(_BrokenSimpleIndex, "malformed Simple-API", id="malformed-json"),
    ],
)
@pytest.mark.parametrize(
    ("command", "universal"),
    [
        pytest.param("lock", False, id="lock"),
        pytest.param("lock", True, id="universal-lock"),
        pytest.param("download", False, id="download"),
    ],
)
def test_command_reports_the_index_response_error(
    command: str,
    universal: bool,
    handler: type[BaseHTTPRequestHandler],
    diagnostic: str,
    hermetic_roots: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = hermetic_roots / ("pylock.toml" if command == "lock" else "vendor")
    with serving(ThreadingHTTPServer(("127.0.0.1", 0), handler)) as port:
        body = (
            '[project]\nname = "demo"\nversion = "1"\ndependencies = ["foo"]\n'
            + (_UNIVERSAL_SETTINGS if universal else "")
            + '[[tool.nab.indexes]]\nname = "fixture"\n'
            + f'url = "http://127.0.0.1:{port}/simple/"\n'
        )
        project = make_pyproject(hermetic_roots, body)
        run_cli(command, str(project), "--output", str(output), "--no-cache", status=1)

    result = capsys.readouterr()
    assert f"cannot {command}" in result.err
    assert diagnostic in result.err
    assert "Traceback" not in result.err
    assert not result.out
    assert not output.exists()


@pytest.mark.parametrize(
    ("requirements", "selection", "diagnostic", "name"),
    [
        pytest.param(
            '["foo =>1"]',
            (),
            "invalid requirement in [project].dependencies",
            "foo =>1",
            id="invalid-requirement",
        ),
        pytest.param(
            "[]",
            ("--groups", "ghost"),
            "Dependency group 'ghost' not found",
            "ghost",
            id="unknown-group",
        ),
    ],
)
def test_universal_lock_refuses_bad_declarations(
    requirements: str,
    selection: tuple[str, ...],
    diagnostic: str,
    name: str,
    hermetic_roots: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project = make_pyproject(
        hermetic_roots,
        '[project]\nname = "demo"\nversion = "1"\n'
        f"dependencies = {requirements}\n[dependency-groups]\ndev = []\n"
        + _UNIVERSAL_SETTINGS,
    )
    output = hermetic_roots / "pylock.toml"

    run_cli(
        "lock", str(project), "--offline", "--output", str(output), *selection, status=1
    )

    error = capsys.readouterr().err
    assert diagnostic in error
    assert name in error
    assert "Traceback" not in error
    assert not output.exists()


@pytest.mark.parametrize(
    ("declaration", "diagnostic"),
    [
        pytest.param(
            'dependencies = ["idna"]\n[tool.nab]\nconstraints = ["idna[foo]<3"]\n',
            "constraints[0] cannot have extras",
            id="constraint-with-extra",
        ),
        pytest.param(
            'dependencies = ["foo @ git+https://example.invalid/foo.git@'
            '0123456789abcdef0123456789abcdef01234567"]\n'
            '[tool.nab.vcs]\npolicy = "allow"\n'
            'allowed-schemes = ["git+https"]\n'
            'allowed-repos = ["https://example.invalid/foo.git"]\n',
            "move the Git URL for foo to vcs-sources",
            id="direct-vcs-url",
        ),
        pytest.param(
            "[project.optional-dependencies]\ncpu = []\n"
            '[tool.nab]\nmode = "universal"\n'
            'conflicts = [[{ extra = "cpu" }, { extra = "gpuu" }]]\n'
            '[tool.nab.matrix]\npython = "==3.11"\nplatforms = ["linux_x86_64"]\n',
            "conflicts names extra 'gpuu'",
            id="undeclared-conflict-member",
        ),
    ],
)
def test_lock_refuses_unusable_project_settings(
    declaration: str,
    diagnostic: str,
    hermetic_roots: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project = make_pyproject(
        hermetic_roots,
        '[project]\nname = "demo"\nversion = "1"\n' + declaration,
    )
    output = hermetic_roots / "pylock.toml"

    run_cli("lock", str(project), "--offline", "--output", str(output), status=1)

    result = capsys.readouterr()
    assert diagnostic in result.err
    assert "Traceback" not in result.err
    assert not result.out
    assert not output.exists()


@pytest.fixture
def wheel_only_index(hermetic_roots: Path) -> Path:
    index = hermetic_roots / "simple"
    wheel = make_wheel_archive(
        "foo", "1.0", make_metadata("foo", "1.0"), "py3-none-any"
    )
    publish_artifacts(index, "foo", {"foo-1.0-py3-none-any.whl": wheel})
    return index


@pytest.mark.parametrize(
    ("command", "universal"),
    [
        pytest.param("lock", False, id="lock"),
        pytest.param("lock", True, id="universal-lock"),
        pytest.param("download", False, id="download"),
    ],
)
def test_command_refuses_an_extra_the_wheel_does_not_provide(
    command: str,
    universal: bool,
    hermetic_roots: Path,
    wheel_only_index: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    body = (
        '[project]\nname = "demo"\nversion = "1"\ndependencies = ["foo[nonexistent]"]\n'
        + (_UNIVERSAL_SETTINGS if universal else "")
        + f'[[tool.nab.indexes]]\nname = "fixture"\nurl = "{wheel_only_index.as_uri()}"\n'
    )
    project = make_pyproject(hermetic_roots, body)
    output = hermetic_roots / ("pylock.toml" if command == "lock" else "vendor")

    run_cli(
        command,
        str(project),
        "--offline",
        "--no-cache",
        "--output",
        str(output),
        status=1,
    )

    result = capsys.readouterr()
    assert f"cannot {command}" in result.err
    assert "foo==1.0 does not provide extra 'nonexistent'" in result.err
    assert "Traceback" not in result.err
    assert not result.out
    assert not output.exists()


def test_source_only_lock_refuses_wheel_only_release(
    hermetic_roots: Path,
    wheel_only_index: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project = make_pyproject(
        hermetic_roots,
        '[project]\nname = "demo"\nversion = "1"\ndependencies = ["foo"]\n'
        '[tool.nab]\ndist-policy = "sdist-only"\nmetadata-policy = "prefer-wheel"\n'
        f'[[tool.nab.indexes]]\nname = "fixture"\nurl = "{wheel_only_index.as_uri()}"\n',
    )
    output = hermetic_roots / "pylock.toml"

    run_cli(
        "-v",
        "lock",
        str(project),
        "--offline",
        "--no-cache",
        "--output",
        str(output),
        status=1,
    )

    result = capsys.readouterr()
    assert "no versions of foo are available" in result.err
    assert 'dist-policy = "sdist-only"' in result.err
    assert "with no admissible sdist" in result.err
    assert "Traceback" not in result.err
    assert not result.out
    assert not output.exists()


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
