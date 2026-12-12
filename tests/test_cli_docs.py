"""CLI behavior and executable documentation examples."""

from __future__ import annotations

import io
import logging
from collections.abc import Iterable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest
import tomli

from nab._cli import spec as cli_spec
from nab._cli.definition.options import ALL
from nab._cli.parse import parse
from nab._resolve import _transport_error
from nab.cli import run
from nab.config.model import NabProjectConfig, read_pyproject_config
from nab_project.lockfile.model import (
    ArchivePin,
    IndexPin,
    LocalPin,
    LockInput,
    PinShape,
    TargetLock,
    VcsPin,
    WheelArtifact,
)
from nab_project.lockfile.requirements import (
    write_requirements_with_hashes,
    write_requirements_without_hashes,
)
from nab_provider.index.config import SimpleSerialization
from nab_provider.sources.vcs_admission import UnsupportedVcsError, admit_vcs_url
from nab_provider.targets.model import ResolveTarget
from nab_provider.targets.tags import PlatformSpec

from ._markdown import fenced_blocks

_DOCS = Path(__file__).resolve().parents[1] / "docs"
_CONFLICTS_DOC = _DOCS / "explanation" / "conflicts.md"

_DOCS_SITE = "https://nab.readthedocs.io/"


# The shortest line each subcommand accepts, so a case that only wants to
# prove a global flag parses does not have to invent one per command.
_SUBCOMMAND_LINES = {
    "lock": (),
    "download": (),
    "config": ("list",),
    "cache": ("dir",),
}


def _page(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _write(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _project(directory: Path) -> Path:
    """Write the minimal pyproject the config command reads."""
    return _write(
        directory / "pyproject.toml",
        '[project]\nname = "x"\nversion = "0"\ndependencies = []\n',
    )


def _run_config(args: list[str], *, status: int = 0) -> str:
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert run(("config", *args)) == status
    return buf.getvalue()


def _toml_examples(page: Path, prefix: str = "") -> list[str]:
    """Read matching TOML fences in page order."""
    examples = [
        block
        for language, block in fenced_blocks(_page(page))
        if language == "toml" and block.lstrip().startswith(prefix)
    ]
    assert examples, page
    return examples


def _read_config_example(directory: Path, text: str) -> NabProjectConfig:
    path = _write(directory / "pyproject.toml", text)
    return read_pyproject_config(path, discover_workspace=False)


class TestConfigExamples:
    """Read the documented examples as project configuration."""

    def test_conflict_examples_parse(self, tmp_path: Path) -> None:
        for index, block in enumerate(_toml_examples(_CONFLICTS_DOC, "[tool.nab]")):
            config = _read_config_example(tmp_path / str(index), block)
            assert config.conflicts

    def _resolution(self, tmp_path: Path) -> tuple[str, NabProjectConfig]:
        page = _DOCS / "reference" / "resolution-settings.md"
        example = _toml_examples(page, "[tool.nab]")[0]
        # Read the example for a Python version admitted by its requires-python.
        config = _read_config_example(
            tmp_path, example + '\n[tool.nab.environment]\npython = "3.13"\n'
        )
        return example, config

    def test_top_level_doc_example_is_a_valid_specifier(self, tmp_path: Path) -> None:
        example, config = self._resolution(tmp_path)
        assert (
            config.requires_python
            == tomli.loads(example)["tool"]["nab"]["requires-python"]
        )

    def test_top_level_doc_example_carries_an_offset(self, tmp_path: Path) -> None:
        _, config = self._resolution(tmp_path)
        assert config.uploaded_prior_to is not None
        assert config.uploaded_prior_to.utcoffset() is not None

    def test_reference_example_parses(self, tmp_path: Path) -> None:
        example = _toml_examples(_DOCS / "reference" / "indexes.md")[0]
        config = _read_config_example(tmp_path, example)
        policies = {index.name: index.serialization for index in config.indexes}
        assert policies["pypi"] is SimpleSerialization.NEGOTIATE
        assert policies["internal"] is SimpleSerialization.HTML

    def test_vcs_example_admits_only_the_listed_repository_and_scheme(
        self, tmp_path: Path
    ) -> None:
        example = _toml_examples(_DOCS / "reference" / "dependency-sources.md")[0]
        config = _read_config_example(tmp_path, example)
        commit = "a" * 40
        allowed = f"git+https://github.com/me/x@{commit}"

        assert admit_vcs_url(allowed, config.vcs) == "git+https"
        with pytest.raises(UnsupportedVcsError):
            admit_vcs_url(f"git+https://github.com/me/other@{commit}", config.vcs)
        with pytest.raises(UnsupportedVcsError):
            admit_vcs_url(f"git+ssh://github.com/me/x@{commit}", config.vcs)
        with pytest.raises(UnsupportedVcsError):
            admit_vcs_url("git+https://github.com/me/x@main", config.vcs)


class TestOptionDocumentationLinks:
    """Option explanation links must target pages in the documentation build."""

    def test_no_row_names_a_page_that_is_not_there(self) -> None:
        missing = sorted({row.docs for row in ALL if not (_DOCS / row.docs).is_file()})
        assert missing == []


class TestOutputPolicy:
    """Global output flags."""

    def test_quiet_flag_parses_for_every_subcommand(self) -> None:
        """Every command accepts the global quiet flag."""
        for sub, verbs in _SUBCOMMAND_LINES.items():
            line = ("-q", sub, *verbs)
            parsed = parse(line, cli_spec.ROOT, cli_spec.COMMANDS, "nab")

            assert parsed.command == sub
            assert parsed.options["quiet"] == 1


class TestConfigExplainOutput:
    """Config explanation reports statuses and a documentation URL."""

    def test_explain_prints_every_status(
        self, hermetic_roots: Path, tmp_path: Path
    ) -> None:
        # Exercise a rejected user file, shadowed pyproject binding, and
        # winning CLI source.
        _write(
            hermetic_roots / "pyproject.toml",
            '[project]\nname = "x"\nversion = "0"\ndependencies = []\n'
            '[tool.nab]\nresolution = "lowest"\nmode = "universal"\n'
            '[tool.nab.matrix]\npython = ">=3.11,<3.14"\n'
            'platforms = ["linux_x86_64", "macos_arm64"]\n',
        )
        _write(tmp_path / "usr" / "nab.toml", 'resolution = "highest"\n')

        printed = _run_config(
            [
                "explain",
                "resolution",
                "--project-resolution",
                "highest",
                "--include-rejected",
                "--path",
                str(hermetic_roots / "pyproject.toml"),
            ]
        ) + _run_config(
            [
                "explain",
                "matrix",
                "--project-matrix-platforms",
                "macos_arm64",
                "--include-rejected",
                "--path",
                str(hermetic_roots / "pyproject.toml"),
            ]
        )

        for status in ("winner", "shadowed", "rejected", "merged"):
            assert status in printed, status

    def test_explain_prints_documentation_url(self, hermetic_roots: Path) -> None:
        _write(
            hermetic_roots / "pyproject.toml",
            '[project]\nname = "x"\nversion = "0"\ndependencies = []\n',
        )

        printed = _run_config(
            ["explain", "resolution", "--path", str(hermetic_roots / "pyproject.toml")]
        )

        docs_line = printed.splitlines()[2]

        assert docs_line.startswith(f"  see {_DOCS_SITE}")


_FLAG = "--include-rejected"


class TestIncludeRejected:
    """Rejected config sources under ``--include-rejected``.

    The flag decides whether a refused source is fatal, and ``list`` is the
    only action that shows a refusal naming no config option.
    """

    def test_list_shows_a_rejection_explain_cannot_reach(
        self,
        hermetic_roots: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _project(hermetic_roots)
        monkeypatch.setenv("NAB_OFLINE", "1")
        path = str(hermetic_roots / "pyproject.toml")

        listed = _run_config(["list", _FLAG, "--path", path])
        with caplog.at_level(logging.WARNING, logger="nab_project"):
            _run_config(["explain", "offline", "--path", path])
            warned = caplog.text
            caplog.clear()
            explained = _run_config(["explain", "offline", _FLAG, "--path", path])
            silenced = caplog.text

        assert "NAB_OFLINE" in listed
        assert "NAB_OFLINE" not in explained

        assert "NAB_OFLINE" in warned
        assert "NAB_OFLINE" not in silenced

    def test_list_labels_rejected_sources(
        self, hermetic_roots: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _project(hermetic_roots)
        monkeypatch.setenv("NAB_OFLINE", "1")
        out = _run_config(
            ["list", _FLAG, "--path", str(hermetic_roots / "pyproject.toml")]
        )

        label = "rejected:"
        assert any(line.strip() == label for line in out.splitlines())

    def test_rejected_file_exits_without_the_flag(self, hermetic_roots: Path) -> None:
        _project(hermetic_roots)
        _write(hermetic_roots / "nab.toml", 'resolutionn = "lowest"\n')
        path = str(hermetic_roots / "pyproject.toml")

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = run(("config", "list", "--path", path))

        assert status == 1
        assert out.getvalue() == ""
        assert "config error" in err.getvalue()
        assert "resolutionn" in _run_config(["list", _FLAG, "--path", path])

    def test_get_renders_no_rejection(
        self,
        hermetic_roots: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _project(hermetic_roots)
        _write(hermetic_roots / "nab.toml", 'resolutionn = "lowest"\n')
        monkeypatch.setenv("NAB_OFLINE", "1")
        path = str(hermetic_roots / "pyproject.toml")

        with caplog.at_level(logging.WARNING, logger="nab_project"):
            out = _run_config(["get", "resolution", _FLAG, "--path", path])

        assert out == "highest\n"
        # The flag silences the NAB_* warning and prints nothing in its place.
        assert "NAB_OFLINE" not in caplog.text


_ARCHIVE_URL = "https://example.com/my-archive-1.0.tar.gz"
_ARCHIVE_DIGEST = "c" * 64
_COMMIT = "d" * 40
_WHEEL_DIGEST = "a" * 64
_TARGET = ResolveTarget.for_declared(
    python_version="3.11", spec=PlatformSpec("linux_x86_64")
)


def _pins_by_shape(directory: Path) -> dict[str, PinShape]:
    """Return one pin for each supported source shape."""
    return {
        "index": IndexPin(
            name="fastapi",
            version="0.109.1",
            index="pypi",
            wheels=(
                WheelArtifact(
                    filename="fastapi-0.109.1-py3-none-any.whl",
                    url="https://example.com/fastapi-0.109.1-py3-none-any.whl",
                    hashes=(("sha256", _WHEEL_DIGEST),),
                ),
            ),
        ),
        "archive": ArchivePin(
            name="my-archive",
            version="1.0",
            url=_ARCHIVE_URL,
            hashes=(("sha256", _ARCHIVE_DIGEST),),
        ),
        "local": LocalPin(name="my-fork", version="2.0", path=str(directory)),
        "vcs": VcsPin(
            name="some-pkg",
            version="0.0.0+vcs",
            repo_url=f"git+https://github.com/me/x.git@{_COMMIT}",
            bare_repo_url="https://github.com/me/x.git",
            commit_id=_COMMIT,
        ),
    }


def _requirements_lines(pins: Iterable[PinShape], *, with_hashes: bool) -> list[str]:
    """The requirements lines ``pins`` produce in one of the two formats."""
    lock_input = LockInput(
        targets={
            _TARGET.label: TargetLock(
                target=_TARGET, pins={pin.name: pin for pin in pins}
            )
        }
    )
    write = (
        write_requirements_with_hashes
        if with_hashes
        else write_requirements_without_hashes
    )
    return write(lock_input).splitlines()


class TestRequirementsFormats:
    """Requirements formats preserve URLs and archive digests.

    Only an index pin renders as ``name==version``; a local, VCS or archive
    pin is a URL line, and an archive pin's URL carries its digest in both
    formats.
    """

    def test_only_an_index_pin_renders_name_equals_version(
        self, tmp_path: Path
    ) -> None:
        """One pin of each shape gives one pinned line and three URL lines."""
        shapes = _pins_by_shape(tmp_path)
        assert _requirements_lines(shapes.values(), with_hashes=False) == [
            "fastapi==0.109.1",
            f"my-archive @ {_ARCHIVE_URL}#sha256={_ARCHIVE_DIGEST}",
            f"my-fork @ {tmp_path.resolve().as_uri()}",
            f"some-pkg @ git+https://github.com/me/x.git@{_COMMIT}",
        ]

    def test_dropping_the_hash_lines_leaves_the_url_lines_alone(
        self, tmp_path: Path
    ) -> None:
        """Only the index pin's line differs between the two formats."""
        shapes = _pins_by_shape(tmp_path)
        hashed = _requirements_lines(shapes.values(), with_hashes=True)
        plain = _requirements_lines(shapes.values(), with_hashes=False)

        assert hashed[:2] == [
            "fastapi==0.109.1 \\",
            f"    --hash=sha256:{_WHEEL_DIGEST}",
        ]
        assert hashed[2:] == plain[1:]


class TestCliRefusals:
    """Optional dependency failures and invalid cache actions."""

    @pytest.mark.parametrize("backend", ["httpx", "httpx2"])
    @pytest.mark.parametrize("missing", ["backend", "h2"])
    def test_missing_backend_dependency_reports_install_command(
        self, backend: str, missing: str
    ) -> None:
        expected = (
            f"{backend} is not installed"
            if missing == "backend"
            else f"{backend} is installed without HTTP/2 support"
        )
        missing_module = backend if missing == "backend" else "h2"

        diagnostic = _transport_error(backend, ModuleNotFoundError(name=missing_module))

        assert diagnostic.message == expected
        assert f"install 'nab[{backend}]' in the environment that runs Nab" in (
            diagnostic.render()
        )

    def test_unknown_cache_action_exits_two(self, tmp_path: Path) -> None:
        assert run(("cache", "bogus", "--cache-dir", str(tmp_path))) == 2
