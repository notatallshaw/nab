"""Tests for the ``nab config`` subcommand.

The config command inspects the layered registry. These tests drive it through
:func:`nab.cli.run` with injected search roots. Registry conformance is tested
in ``tests/test_cli_conformance.py``.
"""

from __future__ import annotations

import io
import logging
from collections.abc import Callable, Mapping
from contextlib import (
    AbstractContextManager,
    nullcontext,
    redirect_stderr,
    redirect_stdout,
)
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
import tomli
from packaging.version import Version

import nab._commands.config as config_cmd
from nab import _run as nab_run
from nab._cli.definition.model import Kind
from nab._commands.config import config_command
from nab._commands.download import download
from nab._commands.lock import lock
from nab._run import effective_config
from nab.cli import run
from nab.config.errors import SourceConfigError
from nab.config.ladder import OPTIONS, Scope, docs_url
from nab.config.subflags import BY_PARENT
from nab_project.download import DownloadResult
from nab_project.inputs import ResolveInputs
from nab_project.lockfile.builder import read_lockfile_anchor
from nab_project.lockfile.model import (
    IndexPin,
    SdistArtifact,
    TargetLock,
    WheelArtifact,
)
from nab_project.resolve import ResolveResult, TargetResult
from nab_provider.provider import (
    BuildPolicy,
    DecisionOrder,
    DistPolicy,
    ResolutionStrategy,
)
from nab_provider.targets.model import ResolveTarget
from nab_test_support.coordinator import make_coordinator

# Every registry option carrying a CLI flag, keyed on the option's key.
_CLI_FLAGS: dict[str, str] = {
    spec.key: spec.cli_flag
    for spec in OPTIONS
    if spec.cli_flag is not None and "config" in spec.commands
}

# Per flagged option: its key, the value passed on argv, and the value
# ``config get`` then prints.
_CLI_FLAG_CASES: tuple[tuple[str, str, str], ...] = (
    ("resolution", "lowest", "lowest"),
    ("decision-order", "arrival", "arrival"),
    ("mode", "universal", "universal"),
    ("constraints", "foo<2", "foo<2"),
    ("default-groups", "dev", "dev"),
    ("base-group", "Main_Deps", "main-deps"),
    ("build-group", "Build_Reqs", "build-reqs"),
    ("requires-python", ">=3.11", ">=3.11"),
    ("uploaded-prior-to", "2024-06-01T00:00:00Z", "2024-06-01 00:00:00+00:00"),
    ("dist-policy", "sdist-only", "sdist-only"),
    ("metadata-policy", "prefer-wheel", "prefer-wheel"),
    ("assume-universal-deps", "True", "true"),
    ("assume-consistent-metadata", "True", "true"),
    ("cache-built-metadata", "True", "true"),
    ("allow-zip-sdists", "True", "true"),
    ("build-policy", "never", "never"),
    ("build-requires-depth", "3", "3"),
    ("offline", "True", "true"),
    ("cache-dir", "wheels-cache", "wheels-cache"),
    ("http-backend", "httpx", "httpx"),
    ("http-backend", "httpx2", "httpx2"),
    ("lock-policy", "reuse", "reuse"),
    ("max-concurrency", "5", "5"),
    ("format", "requirements", "requirements"),
    ("cache", "False", "false"),
    ("groups", "dev", "dev"),
    ("all-groups", "True", "true"),
    ("extras", "test", "test"),
    ("all-extras", "True", "true"),
    ("workspace-discovery", "False", "false"),
    ("build-requirements", "True", "true"),
    ("no-emit-workspace", "True", "true"),
)

# The ``--project-*`` flags ``nab download`` is driven with, and the argv value
# each carries.  ``--project-mode`` needs a project declaring a matrix, so it
# gets its own tests and is named in the completeness check instead.
_DOWNLOAD_PROJECT_ARGV: tuple[tuple[str, str], ...] = (
    ("--project-resolution", "lowest"),
    ("--project-decision-order", "arrival"),
    ("--project-constraint", "b<2"),
    ("--project-constraint", "c<3"),
    ("--project-default-group", "dev"),
    ("--project-base-group", "main-deps"),
    ("--project-build-group", "build-reqs"),
    # >=3.10, not >=3.11: the host plans the targets now, so a floor above
    # the running interpreter fails the run before the assertions.
    ("--project-requires-python", ">=3.10"),
    ("--project-uploaded-prior-to", "2024-06-01T00:00:00Z"),
    ("--project-dist-policy", "sdist-only"),
    ("--project-metadata-policy", "prefer-wheel"),
    ("--project-assume-universal-deps", "True"),
    ("--project-assume-consistent-metadata", "True"),
    ("--project-cache-built-metadata", "True"),
    ("--project-allow-zip-sdists", "True"),
    ("--project-build-policy", "never"),
    ("--project-build-requires-depth", "3"),
)

# A ``[tool.nab]`` body declaring universal mode and the matrix it needs.
_UNIVERSAL_TOOL_NAB = (
    'mode = "universal"\n'
    "[tool.nab.matrix]\n"
    'python = "==3.11"\n'
    'platforms = ["linux_x86_64"]\n'
)


def _write(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _project(tmp_path: Path, tool_nab: str = "") -> Path:
    body = '[project]\nname = "x"\nversion = "0"\ndependencies = []\n'
    if tool_nab:
        body += f"[tool.nab]\n{tool_nab}"
    return _write(tmp_path / "pyproject.toml", body)


def _stub_resolve_result() -> ResolveResult:
    pin = IndexPin(
        name="foo",
        version="1.0",
        index="pypi",
        sdist=SdistArtifact(
            filename="foo-1.0.tar.gz",
            url="https://example.com/foo-1.0.tar.gz",
            hashes=(("sha256", "b" * 64),),
        ),
        wheels=(
            WheelArtifact(
                filename="foo-1.0-py3-none-any.whl",
                url="https://example.com/foo-1.0-py3-none-any.whl",
                hashes=(("sha256", "a" * 64),),
            ),
        ),
    )
    target = ResolveTarget.for_host()
    return ResolveResult(
        targets=(target,),
        target_results=[
            TargetResult(
                target=target,
                success=True,
                pins={"foo": Version("1.0")},
                lock=TargetLock(target=target, pins={"foo": pin}),
            )
        ],
    )


def _cli(*arguments: str, status: int = 0) -> None:
    """Drive the CLI the way ``main`` does, asserting how it ended."""
    assert run(arguments) == status


def _status(rung: str) -> str:
    """The status word of one ``explain`` rung."""
    return rung.split()[-2]


def _run_config(args: list[str], *, status: int = 0) -> str:
    buf = io.StringIO()
    with redirect_stdout(buf):
        _cli("config", *args, status=status)
    return buf.getvalue()


def test_config_search_roots_uses_symlink_dir_not_target(tmp_path: Path) -> None:
    # A symlinked pyproject keeps the symlink's own directory as the
    # local-sources base, matching the resolve path (not the target's dir).
    real = tmp_path / "real"
    real.mkdir()
    (real / "pyproject.toml").write_text('[project]\nname = "x"\n')
    link_dir = tmp_path / "link"
    link_dir.mkdir()
    link = link_dir / "pyproject.toml"
    try:
        link.symlink_to(real / "pyproject.toml")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not supported on this platform")
    roots = nab_run.config_search_roots(link)
    assert roots.project_dir == link_dir.resolve()
    assert roots.pyproject == link_dir.resolve() / "pyproject.toml"


class TestConfigList:
    def test_list_shows_all_options(self, hermetic_roots: Path) -> None:
        _project(hermetic_roots, 'resolution = "lowest"\n')
        out = _run_config(["list", "--path", str(hermetic_roots / "pyproject.toml")])
        assert "resolution" in out
        assert "lowest" in out
        assert "offline" in out
        assert "cache-dir" in out

    @pytest.mark.parametrize(
        ("var", "value"),
        [("NAB_VERBOSITY", "verbose"), ("NAB_NO_PROGRESS", "1")],
    )
    def test_output_env_vars_do_not_trip_config_layer(
        self,
        hermetic_roots: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        var: str,
        value: str,
    ) -> None:
        # NAB_VERBOSITY and NAB_NO_PROGRESS belong to the output layer, so the
        # config env-layer skips them. They produce zero warnings and rejected entries.
        _project(hermetic_roots)
        monkeypatch.setenv(var, value)
        path = str(hermetic_roots / "pyproject.toml")

        with caplog.at_level(logging.WARNING, logger="nab_project"):
            out = _run_config(["list", "--path", path])
            rejected = _run_config(["list", "--include-rejected", "--path", path])

        assert "offline" in out
        assert var not in caplog.text
        assert var not in rejected

    def test_unknown_env_var_warns_and_runs(
        self,
        hermetic_roots: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # An unrecognized NAB_* var warns and is ignored; the run completes.
        _project(hermetic_roots)
        monkeypatch.setenv("NAB_OFLINE", "1")
        with caplog.at_level(logging.WARNING, logger="nab_project"):
            out = _run_config(
                ["list", "--path", str(hermetic_roots / "pyproject.toml")]
            )
        assert "offline" in out
        assert "NAB_OFLINE" in caplog.text
        assert "ignored" in caplog.text


class TestConfigGet:
    def test_get_value(self, hermetic_roots: Path) -> None:
        _project(hermetic_roots)
        out = _run_config(
            ["get", "offline", "--path", str(hermetic_roots / "pyproject.toml")]
        )
        assert out == "false\n"

    def test_get_http_backend_and_max_concurrency_defaults(
        self, hermetic_roots: Path
    ) -> None:
        _project(hermetic_roots)
        base = ["--path", str(hermetic_roots / "pyproject.toml")]
        assert _run_config(["get", "http-backend", *base]) == "urllib3\n"
        assert _run_config(["get", "max-concurrency", *base]) == "8\n"

    def test_get_build_group_reads_the_cli_override(self, hermetic_roots: Path) -> None:
        """``--project-build-group`` reaches the registry from this command too."""
        _project(hermetic_roots)
        base = ["get", "build-group", "--path", str(hermetic_roots / "pyproject.toml")]
        assert _run_config(base) == "<none>\n"
        assert _run_config([*base, "--project-build-group", "Build_Reqs"]) == (
            "build-reqs\n"
        )

    def test_get_base_group_renders_the_unset_marker(
        self, hermetic_roots: Path
    ) -> None:
        """An unset ``base-group`` prints the marker, not a bare ``None``."""
        _project(hermetic_roots)
        path = str(hermetic_roots / "pyproject.toml")

        assert _run_config(["get", "base-group", "--path", path]) == "<none>\n"

    def test_get_package_rules_renders_each_match(self, hermetic_roots: Path) -> None:
        """``package-rules`` prints the requirement each override matches on."""
        _project(
            hermetic_roots,
            '\n[[tool.nab.package-rules]]\nmatch = ["attrs"]\n'
            'dist-policy = "wheel-only"\n',
        )
        path = str(hermetic_roots / "pyproject.toml")

        assert _run_config(["get", "package-rules", "--path", path]) == "attrs\n"

    def test_get_uv_packages_renders_canonical_names(
        self, hermetic_roots: Path
    ) -> None:
        _project(hermetic_roots, "\n[tool.nab.uv-packages]\nMy_Package=true\n")
        path = str(hermetic_roots / "pyproject.toml")

        value = _run_config(["get", "uv-packages", "--path", path])

        assert tomli.loads("packages = " + value)["packages"] == {"my-package": True}

    @pytest.mark.parametrize(
        "setting",
        ["[]", '{"-"=false}', "{Example=true,example=false}", '{example="false"}'],
    )
    def test_get_uv_packages_rejects_malformed_values(
        self, hermetic_roots: Path, setting: str
    ) -> None:
        _project(hermetic_roots, f"uv-packages={setting}\n")
        path = str(hermetic_roots / "pyproject.toml")

        _run_config(["get", "uv-packages", "--path", path], status=1)

    def test_get_reads_new_user_env_vars(
        self, hermetic_roots: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _project(hermetic_roots)
        monkeypatch.setenv("NAB_HTTP_BACKEND", "httpx")
        monkeypatch.setenv("NAB_MAX_CONCURRENCY", "5")
        base = ["--path", str(hermetic_roots / "pyproject.toml")]
        assert _run_config(["get", "http-backend", *base]) == "httpx\n"
        assert _run_config(["get", "max-concurrency", *base]) == "5\n"

    def test_list_shows_new_user_knobs(self, hermetic_roots: Path) -> None:
        _project(hermetic_roots)
        out = _run_config(["list", "--path", str(hermetic_roots / "pyproject.toml")])
        assert "http-backend" in out
        assert "max-concurrency" in out

    def test_get_requires_key(self, hermetic_roots: Path) -> None:
        _project(hermetic_roots)

        _run_config(["get", "--path", str(hermetic_roots / "pyproject.toml")], status=1)

    def test_get_unknown_key_exits(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _project(hermetic_roots)
        with pytest.raises(SystemExit):
            config_command("get", "bogus", path=hermetic_roots / "pyproject.toml")
        assert "unknown config key" in capsys.readouterr().err


class TestConfigExplain:
    def test_explain_resolution_stack(self, hermetic_roots: Path) -> None:
        _project(hermetic_roots, 'resolution = "lowest"\n')
        out = _run_config(
            [
                "explain",
                "resolution",
                "--path",
                str(hermetic_roots / "pyproject.toml"),
                "--project-resolution",
                "highest",
            ]
        )
        assert out.splitlines()[0] == (
            "resolution (project, enum(highest|lowest|lowest-direct)) = highest"
        )
        assert any(line.startswith(">") for line in out.splitlines())
        assert "shadowed" in out

    def test_explain_prints_help_and_docs_under_the_header(
        self, hermetic_roots: Path
    ) -> None:
        """The two lines the row itself carries sit between header and stack."""
        _project(hermetic_roots)
        row = next(spec for spec in OPTIONS if spec.key == "resolution")

        out = _run_config(
            ["explain", "resolution", "--path", str(hermetic_roots / "pyproject.toml")]
        )

        header, help_line, docs_line, first_rung = out.splitlines()[:4]
        assert header.startswith("resolution (")
        assert help_line == f"  {row.help}"
        assert docs_line == f"  see {docs_url(row)}"
        assert first_rung.startswith(">")

    def test_explain_help_and_docs_never_carry_the_rung_gutter(
        self, hermetic_roots: Path
    ) -> None:
        """A gutter would read the row's own prose as a source that set it."""
        _project(hermetic_roots, 'resolution = "lowest"\n')
        out = _run_config(
            [
                "explain",
                "resolution",
                "--path",
                str(hermetic_roots / "pyproject.toml"),
                "--project-resolution",
                "highest",
            ]
        )

        gutters = [line for line in out.splitlines() if line.startswith(">")]
        assert len(gutters) == 1
        assert "winner" in gutters[0]

    def test_explain_marks_a_deprecated_key(self, hermetic_roots: Path) -> None:
        """The header appends the row's own ``deprecated`` field."""
        _project(hermetic_roots)
        out = _run_config(
            [
                "explain",
                "marker-environment",
                "--path",
                str(hermetic_roots / "pyproject.toml"),
            ]
        )

        assert out.splitlines()[0] == (
            "marker-environment (project, table(marker-var=str) [deprecated]) = <none>"
        )

    def test_the_explain_header_carries_the_effective_value(
        self, hermetic_roots: Path
    ) -> None:
        """The header and ``get`` print one value, so neither can drift."""
        _project(hermetic_roots, 'resolution = "lowest"\n')
        base = ["--path", str(hermetic_roots / "pyproject.toml")]

        header = _run_config(["explain", "resolution", *base]).splitlines()[0]
        printed = _run_config(["get", "resolution", *base]).strip()

        assert header.endswith(f" = {printed}")

    def test_explain_requires_key(self, hermetic_roots: Path) -> None:
        _project(hermetic_roots)

        _run_config(
            ["explain", "--path", str(hermetic_roots / "pyproject.toml")], status=1
        )

    def test_explain_include_rejected(
        self, hermetic_roots: Path, tmp_path: Path
    ) -> None:
        _project(hermetic_roots, 'resolution = "lowest"\n')
        _write(tmp_path / "usr" / "nab.toml", 'resolution = "highest"\n')
        out = _run_config(
            [
                "explain",
                "resolution",
                "--include-rejected",
                "--path",
                str(hermetic_roots / "pyproject.toml"),
            ]
        )
        assert "rejected" in out

    def test_explain_include_rejected_records_renamed_env(
        self, hermetic_roots: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # NAB_RESOLUTION (a renamed PROJECT name) crashes a real run, but
        # explain --include-rejected records the env layer instead.
        _project(hermetic_roots, 'resolution = "lowest"\n')
        monkeypatch.setenv("NAB_RESOLUTION", "highest")
        out = _run_config(
            [
                "explain",
                "resolution",
                "--include-rejected",
                "--path",
                str(hermetic_roots / "pyproject.toml"),
            ]
        )
        assert "rejected" in out
        assert "NAB_RESOLUTION" in out

    def test_explain_include_rejected_records_unknown_env(
        self, hermetic_roots: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _project(hermetic_roots)
        monkeypatch.setenv("NAB_OFLINE", "1")
        out = _run_config(
            [
                "explain",
                "offline",
                "--include-rejected",
                "--path",
                str(hermetic_roots / "pyproject.toml"),
            ]
        )
        # An unknown NAB_* var no longer crashes the inspector.
        assert "offline (user" in out

    def test_list_include_rejected_surfaces_unknown_env(
        self, hermetic_roots: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # An unknown NAB_* var attaches to no option, so explain cannot
        # reach it; `nab config list --include-rejected` surfaces it.
        _project(hermetic_roots)
        monkeypatch.setenv("NAB_OFLINE", "1")
        out = _run_config(
            [
                "list",
                "--include-rejected",
                "--path",
                str(hermetic_roots / "pyproject.toml"),
            ]
        )
        assert "rejected:" in out
        assert "NAB_OFLINE" in out

    def test_list_include_rejected_surfaces_known_key_gate(
        self, hermetic_roots: Path
    ) -> None:
        # A PROJECT key set in a user nab.toml attaches to its option, so it
        # is reachable from explain; `list --include-rejected` lists it too.
        _project(hermetic_roots)
        _write(hermetic_roots.parent / "usr" / "nab.toml", 'resolution = "lowest"\n')
        out = _run_config(
            [
                "list",
                "--include-rejected",
                "--path",
                str(hermetic_roots / "pyproject.toml"),
            ]
        )
        assert "rejected:" in out
        assert "resolution" in out

    def test_list_reports_unknown_pyproject_key(self, hermetic_roots: Path) -> None:
        # The inspector reports a typo'd [tool.nab] key the resolve would
        # reject, rather than silently accepting it.
        _project(hermetic_roots, 'resolutionn = "lowest"\n')
        err = io.StringIO()
        with redirect_stderr(err):
            _run_config(
                ["list", "--path", str(hermetic_roots / "pyproject.toml")], status=1
            )

        assert "not a valid nab setting" in err.getvalue()

    def test_explain_unknown_key_exits(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _project(hermetic_roots)
        with pytest.raises(SystemExit):
            config_command("explain", "bogus", path=hermetic_roots / "pyproject.toml")
        assert "unknown config key" in capsys.readouterr().err


class TestConfigRefusalSeverity:
    """Config file errors are fatal; unknown environment variables warn.

    A refused key in a config file is fatal without ``--include-rejected``,
    an unknown or renamed ``NAB_*`` var never is, and a refusal naming no
    option reaches ``list`` only.
    """

    def test_only_a_file_refusal_is_fatal(
        self,
        hermetic_roots: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _project(hermetic_roots)
        monkeypatch.setenv("NAB_OFLINE", "1")
        path = str(hermetic_roots / "pyproject.toml")

        # A typo'd NAB_* var warns and the command still runs.
        with caplog.at_level(logging.WARNING, logger="nab_project"):
            listed = _run_config(["list", "--path", path])

        assert "offline" in listed
        assert "NAB_OFLINE" in caplog.text

        # The same typo in a nab.toml exits instead.
        _write(hermetic_roots / "nab.toml", "ofline = true\n")
        _run_config(["list", "--path", path], status=1)

        assert "not a valid nab setting" in capsys.readouterr().err

    def test_a_refusal_naming_no_option_reaches_list_only(
        self, hermetic_roots: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _project(hermetic_roots)
        monkeypatch.setenv("NAB_OFLINE", "1")
        monkeypatch.setenv("NAB_RESOLUTION", "lowest")
        path = str(hermetic_roots / "pyproject.toml")
        flag = "--include-rejected"

        listed = _run_config(["list", flag, "--path", path])
        named = _run_config(["explain", "resolution", flag, "--path", path])
        unnamed = _run_config(["explain", "offline", flag, "--path", path])

        # NAB_RESOLUTION names a registry key, NAB_OFLINE names none.
        assert "NAB_OFLINE" in listed
        assert "NAB_RESOLUTION" in named
        assert "NAB_OFLINE" not in unnamed


def test_explain_source_shows_build_metadata_reuse(hermetic_roots: Path) -> None:
    path = hermetic_roots / "pyproject.toml"
    _write(
        path,
        '[[tool.nab.vcs-sources]]\nname="pkg"\nurl="git+https://example.com/pkg.git@main"\n'
        "cache-built-metadata=true\n",
    )

    output = _run_config(["explain", "vcs-sources", "--path", str(path)])
    assert (
        "pkg@git+https://example.com/pkg.git@main cache-built-metadata=true" in output
    )


_PROJECT_SETTINGS_WITHOUT_FLAGS = frozenset(
    {
        "plans",
        "input-sources",
        "archive-sources",
        "conflicts",
        "environment",
        "index",
        "indexes",
        "local-sources",
        "marker-environment",
        "matrix",
        "package-rules",
        "packages",
        "uv-packages",
        "import-uv-packages",
        "import-pdm-settings",
        "import-poetry-settings",
        "vcs",
        "vcs-sources",
        "workspace",
    }
)


def test_project_settings_without_a_dedicated_flag() -> None:
    """List project settings that have no flag of their own.

    The keys are listed rather than derived from ``type_label`` so that a
    new file-only option has to be added here deliberately.
    """
    file_only = {
        spec.key
        for spec in OPTIONS
        if spec.scope is Scope.PROJECT and spec.cli_flag is None
    }
    assert file_only == _PROJECT_SETTINGS_WITHOUT_FLAGS
    assert set(BY_PARENT) == {"matrix", "environment"}


class TestMatrixFlags:
    """``[tool.nab.matrix]`` set from the command line, through the inspector."""

    _ARGV = (
        "--project-mode",
        "universal",
        "--project-matrix-python",
        "==3.11",
        "--project-matrix-platforms",
        "linux_x86_64",
    )

    def test_config_reports_the_cli_matrix_as_the_winner(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A project with no ``[tool.nab]`` at all: the flags are the only source."""
        _project(hermetic_roots)
        base = ["--path", str(hermetic_roots / "pyproject.toml"), *self._ARGV]

        assert _run_config(["get", "matrix", *base]) == (
            "python===3.11, platforms=['linux_x86_64']\n"
        )

        explained = _run_config(["explain", "matrix", *base]).splitlines()
        (winner,) = [line for line in explained if line.startswith(">")]
        assert "winner" in winner
        assert winner.split()[-1] == "cli"

        listed = _run_config(["list", *base]).splitlines()
        (row,) = [line for line in listed if line.startswith("matrix ")]
        assert row.split()[-1] == "cli"

        err = capsys.readouterr().err
        assert "--project-matrix-python -> ==3.11" in err
        assert "--project-matrix-platforms -> linux_x86_64" in err


class TestTheFoldThroughTheInspector:
    """``nab config`` reports the merge, not the flags or the file alone."""

    _MATRIX = (
        'mode = "universal"\n'
        "[tool.nab.matrix]\n"
        'python = ">=3.11,<3.14"\n'
        'platforms = ["linux_x86_64", "macos_arm64"]\n'
    )

    def _narrowed(self, hermetic_roots: Path, action: str, *extra: str) -> list[str]:
        """Run one inspector action over a file matrix narrowed by one flag."""
        _project(hermetic_roots, self._MATRIX)
        return _run_config(
            [
                action,
                *extra,
                "--path",
                str(hermetic_roots / "pyproject.toml"),
                "--project-matrix-platforms",
                "macos_arm64",
            ]
        ).splitlines()

    def test_explain_shows_the_merged_value_and_marks_the_file_merged(
        self, hermetic_roots: Path
    ) -> None:
        """The file row supplied the rest of the table, so it is not shadowed."""
        lines = self._narrowed(hermetic_roots, "explain", "matrix")

        assert lines[0].endswith("= python=>=3.11,<3.14, platforms=['macos_arm64']")
        (winner,) = [line for line in lines if line.startswith(">")]
        assert winner.split()[-1] == "cli"
        (file_row,) = [line for line in lines if line.endswith("pyproject.toml")]
        assert "merged" in file_row
        assert "shadowed" not in file_row

    def test_explain_shows_only_the_keys_the_line_set_on_the_cli_row(
        self, hermetic_roots: Path
    ) -> None:
        """The winning row is what the user typed, not the merged whole."""
        lines = self._narrowed(hermetic_roots, "explain", "matrix")

        (winner,) = [line for line in lines if line.startswith(">")]
        assert "platforms=macos_arm64" in winner
        assert "python=" not in winner

    def test_explain_environment_with_no_file_table_has_one_row(
        self, hermetic_roots: Path
    ) -> None:
        """Nothing was laid over, so no row is marked ``merged``."""
        _project(hermetic_roots)
        lines = _run_config(
            [
                "explain",
                "environment",
                "--path",
                str(hermetic_roots / "pyproject.toml"),
                "--project-environment-python",
                "3.12",
            ]
        ).splitlines()

        rungs = [line for line in lines[3:] if line.strip()]
        assert len(rungs) == 1
        assert rungs[0].startswith(">")
        assert "winner" in rungs[0]
        assert "merged" not in "\n".join(lines)

    def test_explain_marks_only_the_row_the_fold_read(
        self, hermetic_roots: Path
    ) -> None:
        """A second project file at the same rank lost the tie, so it shadowed."""
        _project(hermetic_roots, self._MATRIX)
        _write(
            hermetic_roots / "nab.toml",
            'mode = "universal"\n[matrix]\n'
            'python = ">=3.11,<3.14"\n'
            'platforms = ["linux_x86_64", "macos_arm64"]\n',
        )

        lines = _run_config(
            [
                "explain",
                "matrix",
                "--path",
                str(hermetic_roots / "pyproject.toml"),
                "--project-matrix-platforms",
                "macos_arm64",
            ]
        ).splitlines()

        rungs = [line for line in lines[3:] if line.strip()]
        assert [_status(line) for line in rungs] == ["shadowed", "merged", "winner"]

    def test_list_shows_the_merged_value_under_cli(self, hermetic_roots: Path) -> None:
        """``list`` prints what the resolve sees, with the source that decided it."""
        lines = self._narrowed(hermetic_roots, "list")

        (row,) = [line for line in lines if line.startswith("matrix ")]
        assert "macos_arm64" in row
        assert row.split()[-1] == "cli"

    def test_a_partial_matrix_reads_bare_through_the_inspector(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The message names a flag, so a ``config error:`` prefix would misread."""
        _project(hermetic_roots)

        _run_config(
            [
                "list",
                "--path",
                str(hermetic_roots / "pyproject.toml"),
                "--project-matrix-platforms",
                "linux_x86_64",
            ],
            status=1,
        )

        err = capsys.readouterr().err
        assert "--project-matrix-platforms is set but" in err
        assert "config error:" not in err


class TestConfigErrors:
    def test_unknown_action_passed_directly(self, hermetic_roots: Path) -> None:
        _project(hermetic_roots)

        with pytest.raises(ValueError, match="unknown config action 'frobnicate'"):
            config_command("frobnicate", path=hermetic_roots / "pyproject.toml")

    def test_missing_path_exits(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # A typo'd --path must fail like nab lock, not print all-defaults.
        missing = hermetic_roots / "nope" / "pyproject.toml"
        with pytest.raises(SystemExit):
            config_command("list", path=missing)
        err = capsys.readouterr().err
        assert "not found" in err
        assert str(missing) in err

    def test_directory_path_exits(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            config_command("list", path=hermetic_roots)
        err = capsys.readouterr().err
        assert "is a directory" in err

    def test_pipe_path_exits(
        self,
        hermetic_roots: Path,
        capsys: pytest.CaptureFixture[str],
        as_fifo: Callable[[Path], AbstractContextManager[None]],
    ) -> None:
        # The shared guard's wording reaches every command that takes a
        # project path, so a pipe is named here the same way nab lock names it.
        path = _project(hermetic_roots)
        with as_fifo(path), pytest.raises(SystemExit):
            config_command("list", path=path)
        err = capsys.readouterr().err
        assert f"{path} exists but is not a regular file" in err
        assert "not found" not in err

    def test_unsearchable_parent_reports_the_errno(
        self,
        hermetic_roots: Path,
        capsys: pytest.CaptureFixture[str],
        deny_access: Callable[[Path], AbstractContextManager[None]],
    ) -> None:
        # An unsearchable parent lands EACCES on the presence check's stat.
        # The file is there, so the guard must not call it missing: the
        # read reports it, naming the errno.
        path = _project(hermetic_roots)
        with deny_access(path), pytest.raises(SystemExit):
            config_command("list", path=path)
        err = capsys.readouterr().err
        assert "not found" not in err
        assert "cannot read" in err
        assert "Permission denied" in err

    def test_gate_error_exits(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # offline in pyproject [tool.nab] is a category error.
        _project(hermetic_roots, "offline = true\n")
        with pytest.raises(SystemExit):
            config_command("list", path=hermetic_roots / "pyproject.toml")
        assert "project-scope only" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("body", "type_name"),
        [
            ('[tool]\nnab = "oops"\n', "str"),
            ("[tool]\nnab = 5\n", "int"),
            ("[[tool.nab]]\nx = 1\n", "list"),
        ],
    )
    @pytest.mark.parametrize("action", ["list", "get"])
    def test_non_table_tool_nab_exits(
        self,
        hermetic_roots: Path,
        capsys: pytest.CaptureFixture[str],
        action: str,
        body: str,
        type_name: str,
    ) -> None:
        _write(
            hermetic_roots / "pyproject.toml",
            '[project]\nname = "x"\nversion = "0"\ndependencies = []\n' + body,
        )
        args = (action, "mode") if action == "get" else (action,)
        with pytest.raises(SystemExit) as exc:
            config_command(*args, path=hermetic_roots / "pyproject.toml")
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "[tool.nab] must be a table" in err
        assert type_name in err

    def test_version_digit_run_past_int_limit_exits(
        self,
        hermetic_roots: Path,
        capsys: pytest.CaptureFixture[str],
        oversized_integer: str,
    ) -> None:
        # The read-only inspector hits the same validators as the resolve, so
        # a digit run past CPython's int limit exits with the one-line error.
        _project(
            hermetic_roots, 'environment = { python = "3.' + oversized_integer + '" }\n'
        )
        with pytest.raises(SystemExit) as exc:
            config_command("list", path=hermetic_roots / "pyproject.toml")
        assert exc.value.code == 1
        assert "environment.python must be a version like" in capsys.readouterr().err

    def test_cli_offline_override_layer(self, hermetic_roots: Path) -> None:
        _project(hermetic_roots)
        buf = io.StringIO()
        with redirect_stdout(buf):
            config_command(
                "get",
                "offline",
                path=hermetic_roots / "pyproject.toml",
                offline=True,
            )
        assert buf.getvalue() == "true\n"

    def test_cli_resolution_and_cache_dir_overrides(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _project(hermetic_roots)
        cache_dir = Path("/c/cli")
        config_command(
            "get",
            "cache-dir",
            path=hermetic_roots / "pyproject.toml",
            project_resolution="lowest",
            cache_dir=cache_dir,
        )
        captured = capsys.readouterr()
        assert captured.out == f"{cache_dir}\n"
        # The PROJECT resolution override emits the reproducibility notice.
        # The inspector produces no lock, so it makes no lock claim.
        assert "the lock they produce" not in captured.err
        assert "reflect that override" in captured.err
        assert "--project-resolution -> lowest" in captured.err

    def test_quiet_drops_the_notice_and_keeps_the_value(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``-q`` silences the notice; the value asked for still prints.

        The value is the artefact and carries no level.  The notice is a
        normal-level line about the run, so the two part company here.
        """
        _project(hermetic_roots)
        cache_dir = Path("/c/cli")
        _cli(
            "config",
            "get",
            "cache-dir",
            "--path",
            str(hermetic_roots / "pyproject.toml"),
            "--project-resolution",
            "lowest",
            "--cache-dir",
            str(cache_dir),
            "-q",
        )
        captured = capsys.readouterr()

        assert captured.out == f"{cache_dir}\n"
        assert "--project-resolution -> lowest" not in captured.err


class TestConfigProjectFileConflict:
    """The cross-file conflict surfaced through the config command."""

    def test_conflicting_project_files_exit(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _project(hermetic_roots, 'resolution = "highest"\n')
        _write(hermetic_roots / "nab.toml", 'resolution = "lowest"\n')
        with pytest.raises(SystemExit):
            config_command("list", path=hermetic_roots / "pyproject.toml")
        assert "conflicting values" in capsys.readouterr().err

    def test_reordered_identical_package_tables_lock(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        for name in ("alpha", "beta"):
            _write(
                hermetic_roots / name / "pyproject.toml",
                f'[project]\nname = "{name}"\nversion = "1"\n'
                f'dependencies = ["missing-{name}"]\n',
            )

        alpha = '[packages.alpha]\ndependencies = ["beta"]\n'
        beta = "[packages.beta]\ndependencies = []\n"
        pyproject = _write(
            hermetic_roots / "pyproject.toml",
            '[project]\nname = "app"\nversion = "1"\ndependencies = ["alpha"]\n'
            '[[tool.nab.local-sources]]\nname = "alpha"\npath = "alpha"\n'
            '[[tool.nab.local-sources]]\nname = "beta"\npath = "beta"\n'
            + (alpha + beta).replace("[packages.", "[tool.nab.packages."),
        )
        _write(hermetic_roots / "nab.toml", beta + alpha)

        output = hermetic_roots / "pylock.toml"
        arguments = (
            "lock",
            str(pyproject),
            "--offline",
            "--no-cache",
            "--no-workspace-discovery",
            "--output",
            str(output),
        )

        _cli("config", "get", "packages", "--path", str(pyproject))
        assert capsys.readouterr().out == "alpha, beta\n"

        with patch(
            "nab_project.resolve.FetchCoordinator",
            return_value=nullcontext(make_coordinator([])),
        ):
            _cli(*arguments)
            original = output.read_bytes()
            assert [
                package["name"]
                for package in tomli.loads(output.read_text())["packages"]
            ] == ["alpha", "beta"]

            _cli(*arguments, "--locked")

        assert output.read_bytes() == original


class TestCliFlagValues:
    """``config get`` prints the value each registry flag was given.

    ``test_cli_conformance.py`` pins which flags a command takes; these pin
    what one carries.  Every case's value differs from what the key reads
    with no flag, so a flag that stopped forwarding changes the output.
    """

    @pytest.mark.parametrize(("key", "argv_value", "printed"), _CLI_FLAG_CASES)
    def test_flag_value_wins(
        self, hermetic_roots: Path, key: str, argv_value: str, printed: str
    ) -> None:
        _project(hermetic_roots)
        base = ["get", key, "--path", str(hermetic_roots / "pyproject.toml")]

        assert _run_config(base) != f"{printed}\n"

        spec = next(spec for spec in OPTIONS if spec.name == key)
        if spec.kind is Kind.FLAG:
            flag = _CLI_FLAGS[key] if argv_value == "True" else "--no-" + key
            arguments = [*base, flag]
        else:
            arguments = [*base, _CLI_FLAGS[key], argv_value]

        assert _run_config(arguments) == f"{printed}\n"

    def test_every_flagged_option_has_a_case(self) -> None:
        covered = {key for key, _, _ in _CLI_FLAG_CASES}
        assert covered == set(_CLI_FLAGS)

    @pytest.mark.parametrize(
        "arguments",
        [
            ["--project-assume-universal-deps", "False"],
            ["--no-project-assume-universal-deps"],
        ],
    )
    def test_cli_can_cancel_the_file_assertion(
        self, hermetic_roots: Path, arguments: list[str]
    ) -> None:
        project = _project(hermetic_roots, "assume-universal-deps = true\n")
        command = ["get", "assume-universal-deps", "--path", str(project)]

        assert _run_config(command) == "true\n"
        assert _run_config([*command, *arguments]) == "false\n"


def _fold_run_settings(
    path: Path,
    *,
    cli_offline: bool | None = None,
    cli_cache_dir: Path | None = None,
    cli_http_backend: str | None = None,
    cli_max_concurrency: int | None = None,
) -> nab_run.RunSettings:
    """The run knobs a subcommand folds from ``path`` under these CLI flags.

    The assert reports a ladder holding a config error as itself, rather
    than as a subscript failure inside the fold.
    """
    overrides = nab_run.collect_cli_overrides(
        cli_resolution=None,
        cli_offline=cli_offline,
        cli_cache_dir=cli_cache_dir,
        cli_http_backend=cli_http_backend,
        cli_max_concurrency=cli_max_concurrency,
    )
    ladder = nab_run.read_config_ladder(path, overrides)
    assert not isinstance(ladder, SourceConfigError), ladder
    return nab_run.layered_run_settings(ladder)


class TestEffectiveConfigBridge:
    def test_effective_config_default_roots_callable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Exercise the real config_search_roots (no monkeypatch) but with a
        # project that has no nab.toml, so only defaults/pyproject apply.
        proj = _project(tmp_path)
        monkeypatch.delenv("NAB_OFFLINE", raising=False)
        monkeypatch.delenv("NAB_CACHE_DIR", raising=False)
        monkeypatch.delenv("NAB_RESOLUTION", raising=False)
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        effective = effective_config(proj)
        assert "resolution" in effective
        assert effective["resolution"].rejected == ()

    def test_layered_run_settings_defaults_noop(self, tmp_path: Path) -> None:
        proj = _project(tmp_path)
        settings = _fold_run_settings(proj)
        assert settings.resolution is None
        assert settings.offline is False
        assert settings.cache_dir is None
        assert settings.http_backend == "urllib3"
        assert settings.max_concurrency == 8

    def test_layered_run_settings_reads_project_toml(
        self, hermetic_roots: Path
    ) -> None:
        _project(hermetic_roots, 'resolution = "lowest"\n')
        settings = _fold_run_settings(hermetic_roots / "pyproject.toml")
        assert settings.resolution is ResolutionStrategy.LOWEST

    def test_layered_run_settings_cli_offline_set(self, hermetic_roots: Path) -> None:
        _project(hermetic_roots)
        settings = _fold_run_settings(
            hermetic_roots / "pyproject.toml", cli_offline=True
        )
        assert settings.offline is True

    def test_cli_no_offline_beats_env(
        self, hermetic_roots: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # CLI is the highest rung: --no-offline (offline=False) must override
        # a lower NAB_OFFLINE=1 env value.
        _project(hermetic_roots)
        monkeypatch.setenv("NAB_OFFLINE", "1")
        settings = _fold_run_settings(
            hermetic_roots / "pyproject.toml", cli_offline=False
        )
        assert settings.offline is False

    def test_cli_no_offline_beats_project_toml(self, hermetic_roots: Path) -> None:
        _project(hermetic_roots)
        _write(hermetic_roots / "nab.toml", "offline = true\n")
        settings = _fold_run_settings(
            hermetic_roots / "pyproject.toml", cli_offline=False
        )
        assert settings.offline is False

    def test_layered_run_settings_cli_cache_dir(self, hermetic_roots: Path) -> None:
        _project(hermetic_roots)
        settings = _fold_run_settings(
            hermetic_roots / "pyproject.toml", cli_cache_dir=Path("/c/cli")
        )
        assert settings.cache_dir == Path("/c/cli")

    def test_layered_run_settings_http_backend_and_max_concurrency(
        self, hermetic_roots: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Both new USER knobs layer from env and from a CLI override.
        _project(hermetic_roots)
        monkeypatch.setenv("NAB_HTTP_BACKEND", "httpx")
        monkeypatch.setenv("NAB_MAX_CONCURRENCY", "3")
        settings = _fold_run_settings(hermetic_roots / "pyproject.toml")
        assert settings.http_backend == "httpx"
        assert settings.max_concurrency == 3

        cli_settings = _fold_run_settings(
            hermetic_roots / "pyproject.toml",
            cli_http_backend="urllib3",
            cli_max_concurrency=16,
        )
        assert cli_settings.http_backend == "urllib3"
        assert cli_settings.max_concurrency == 16


def test_default_config_search_roots_xdg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    pyproject = tmp_path / "pyproject.toml"
    roots = nab_run.config_search_roots(pyproject)
    assert roots.user_toml == tmp_path / "xdg" / "nab" / "nab.toml"
    assert roots.system_toml == Path("/etc/nab/nab.toml")
    assert roots.project_dir == tmp_path.resolve()
    assert roots.pyproject == pyproject.resolve()


def test_config_search_roots_threads_custom_pyproject_name(tmp_path: Path) -> None:
    # A non-default pyproject name is threaded through so the registry's
    # pyproject layer reads the file the user actually pointed at.
    custom = tmp_path / "app.toml"
    roots = nab_run.config_search_roots(custom)
    assert roots.pyproject == custom.resolve()
    assert roots.project_dir == tmp_path.resolve()


def test_default_config_search_roots_no_xdg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(nab_run.Path, "home", lambda: tmp_path)
    roots = nab_run.config_search_roots(tmp_path / "pyproject.toml")
    assert roots.user_toml == tmp_path / ".config" / "nab" / "nab.toml"


def test_config_module_imports_cleanly() -> None:
    assert config_cmd.config_command is not None


def test_lock_exits_cleanly_on_layered_config_error(
    hermetic_roots: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A category error from the lock ladder exits 1 without a traceback."""
    # A user nab.toml setting the PROJECT resolution key is a category
    # error the pyproject parser never sees, so it surfaces through the
    # lock ladder's SourceConfigError handler.
    _project(hermetic_roots)
    _write(tmp_path / "usr" / "nab.toml", 'resolution = "lowest"\n')
    with pytest.raises(SystemExit):
        lock(hermetic_roots / "pyproject.toml", output=hermetic_roots / "pylock.toml")
    assert "config error" in capsys.readouterr().err


def test_lock_exits_on_pyproject_user_key_via_fold(
    hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The parser fold: a USER key in pyproject [tool.nab] exits 1 with the
    registry category message, not the old unknown-key error."""
    _project(hermetic_roots, "offline = true\n")
    with pytest.raises(SystemExit):
        lock(hermetic_roots / "pyproject.toml", output=hermetic_roots / "pylock.toml")
    err = capsys.readouterr().err
    assert (
        "'offline' is a user-scope option and cannot be set in pyproject [tool.nab]"
        in err
    )
    assert "user-scope option" in err


class TestNoOpLock:
    """Explicit user defaults preserve the lock written with no user config."""

    def _lock_bytes(self, proj: Path, out: Path) -> bytes:
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ) as mock_resolve:
            lock(proj, output=out, cache=False)
        # The config layer must not perturb the resolve knobs at defaults.
        kwargs = mock_resolve.call_args.kwargs
        assert kwargs["offline"] is False
        assert kwargs["resolution_strategy"] is None
        return out.read_bytes()

    def test_lock_output_byte_identical_at_defaults(
        self, tmp_path: Path, hermetic_roots: Path
    ) -> None:
        # Keep the cutoff and output argument stable in the recorded command.
        proj = _project(hermetic_roots, 'uploaded-prior-to = "2024-01-01T00:00:00Z"\n')
        out = tmp_path / "pylock.toml"
        first = self._lock_bytes(proj, out)

        _write(tmp_path / "usr" / "nab.toml", 'format = "pylock"\noffline = false\n')
        second = self._lock_bytes(proj, out)

        assert first == second
        (package,) = tomli.loads(first.decode("utf-8"))["packages"]
        assert (package["name"], package["version"]) == ("foo", "1.0")


class TestProjectCliOverrides:
    """``--project-*`` overrides flow through ``nab lock`` into the resolve."""

    def _lock_call(
        self, proj: Path, out: Path, extra: list[str]
    ) -> Mapping[str, object]:
        """The keywords this ``nab lock`` argv hands ``resolve_for_targets``."""
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ) as mock_resolve,
            patch("nab._commands.lock.write_lock"),
        ):
            _cli("lock", str(proj), "--no-cache", "--output", str(out), *extra)
        return mock_resolve.call_args.kwargs

    def _lock_inputs(self, proj: Path, out: Path, extra: list[str]) -> ResolveInputs:
        """The settings that argv hands the resolve."""
        inputs = self._lock_call(proj, out, extra)["inputs"]
        assert isinstance(inputs, ResolveInputs)
        return inputs

    def test_project_dist_policy_reaches_resolve(self, hermetic_roots: Path) -> None:
        proj = _project(hermetic_roots)
        inputs = self._lock_inputs(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-dist-policy", "sdist-only"],
        )
        assert inputs.dist_policy is DistPolicy.SDIST_ONLY

    @pytest.mark.parametrize("enabled", [True, False])
    def test_project_assume_universal_deps_reaches_resolve(
        self, hermetic_roots: Path, enabled: bool
    ) -> None:
        proj = _project(
            hermetic_roots,
            f"assume-universal-deps = {str(not enabled).lower()}\n",
        )

        inputs = self._lock_inputs(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-assume-universal-deps", str(enabled)],
        )

        assert inputs.assume_universal_deps is enabled

    @pytest.mark.parametrize(
        ("flag", "enabled"),
        [
            ("--project-allow-zip-sdists", True),
            ("--no-project-allow-zip-sdists", False),
        ],
    )
    def test_project_allow_zip_sdists_reaches_resolve(
        self, hermetic_roots: Path, flag: str, enabled: bool
    ) -> None:
        proj = _project(
            hermetic_roots, f"allow-zip-sdists = {str(not enabled).lower()}\n"
        )
        inputs = self._lock_inputs(proj, hermetic_roots / "pylock.toml", [flag])

        assert inputs.allow_zip_sdists is enabled
        assert inputs.build_policy is BuildPolicy.BUILD_LOCAL
        assert inputs.trust_unverified_sdist_deps is False

    @pytest.mark.parametrize(
        ("flag", "enabled"),
        [
            ("--project-cache-built-metadata", True),
            ("--no-project-cache-built-metadata", False),
        ],
    )
    def test_cache_built_metadata_flag_reaches_lock(
        self, hermetic_roots: Path, flag: str, enabled: bool
    ) -> None:
        proj = _project(
            hermetic_roots, f"cache-built-metadata = {str(not enabled).lower()}\n"
        )

        inputs = self._lock_inputs(proj, hermetic_roots / "pylock.toml", [flag])

        assert inputs.cache_built_metadata is enabled

    def test_project_dist_policy_override_replaces_trust(
        self, hermetic_roots: Path
    ) -> None:
        # The CLI dist-policy flag is a bare policy, so it replaces the whole
        # policy and resets the sdist-trust flag a lower layer set.
        proj = _project(
            hermetic_roots,
            'dist-policy = { policy = "wheel-or-sdist",'
            " trust-unverified-deps = true }\n",
        )
        inputs = self._lock_inputs(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-dist-policy", "sdist-only"],
        )
        assert inputs.dist_policy is DistPolicy.SDIST_ONLY
        assert inputs.trust_unverified_sdist_deps is False

    def test_project_build_requires_depth_reaches_resolve(
        self, hermetic_roots: Path
    ) -> None:
        # The file declares 1, so a resolve seeing 3 read it off the flag.
        proj = _project(hermetic_roots, "build-requires-depth = 1\n")
        inputs = self._lock_inputs(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-build-requires-depth", "3"],
        )
        assert inputs.build_requires_depth == 3

    def test_project_build_policy_reaches_resolve(self, hermetic_roots: Path) -> None:
        # The file declares build-remote, so a resolve seeing never read it
        # off the flag.
        proj = _project(hermetic_roots, 'build-policy = "build-remote"\n')
        inputs = self._lock_inputs(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-build-policy", "never"],
        )
        assert inputs.build_policy is BuildPolicy.NEVER

    def test_project_mode_specific_takes_one_lock_from_a_matrix(
        self, hermetic_roots: Path
    ) -> None:
        # How a universal project takes one single-environment lock:
        # --project-mode outranks [tool.nab], so the declared matrix does
        # not apply and --python names the environment to resolve for.
        proj = _project(hermetic_roots, _UNIVERSAL_TOOL_NAB)
        call = self._lock_call(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-mode", "specific", "--python", "3.13"],
        )

        (target,) = call["targets"]
        assert target.python_version == "3.13"

    def test_project_mode_universal_needs_a_declared_matrix(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # The other direction of the same flag: with no [tool.nab.matrix]
        # declared there are no targets, so universal mode is refused.
        proj = _project(hermetic_roots)
        out = hermetic_roots / "pylock.toml"

        _cli(
            "lock",
            str(proj),
            "--no-cache",
            "--output",
            str(out),
            "--project-mode",
            "universal",
            status=1,
        )

        err = capsys.readouterr().err

        assert "--project-mode universal needs a matrix\n    try:" in err
        assert "pass --project-matrix-python and --project-matrix-platforms" in err
        assert "a top-level [matrix] table to the project's nab.toml" in err

    def test_project_decision_order_reaches_resolve(self, hermetic_roots: Path) -> None:
        # The file declares stable, so a resolve seeing arrival read the flag.
        proj = _project(hermetic_roots, 'decision-order = "stable"\n')
        inputs = self._lock_inputs(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-decision-order", "arrival"],
        )
        assert inputs.decision_order is DecisionOrder.ARRIVAL

    def test_project_constraint_repeats_replace_the_file_list(
        self, hermetic_roots: Path
    ) -> None:
        # Repeats accumulate into the flag's own value, which then replaces
        # the declared list rather than extending it.
        proj = _project(hermetic_roots, 'constraints = ["a<1"]\n')
        inputs = self._lock_inputs(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-constraint", "b<2", "--project-constraint", "c<3"],
        )
        assert inputs.constraints == ("b<2", "c<3")

    def test_append_flag_does_not_swallow_positional_path(
        self, hermetic_roots: Path
    ) -> None:
        # An append flag on either side of the PATH must not consume it.
        proj = _project(hermetic_roots)
        out = hermetic_roots / "pylock.toml"
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ) as mock_resolve,
            patch("nab._commands.lock.write_lock"),
        ):
            _cli(
                "lock",
                "--project-constraint",
                "a<1",
                str(proj),
                "--project-constraint",
                "b<2",
                "--no-cache",
                "--output",
                str(out),
            )
        call = mock_resolve.call_args
        assert call.args[0] == proj
        assert call.kwargs["inputs"].constraints == ("a<1", "b<2")

    def test_project_override_prints_reproducibility_notice(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        proj = _project(hermetic_roots)
        self._lock_inputs(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-dist-policy", "sdist-only"],
        )
        assert "--project-dist-policy -> sdist-only" in capsys.readouterr().err

    def test_absolute_uploaded_prior_to_override_keeps_anchor_in_sync(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # An absolute --project-uploaded-prior-to sets the resolve window and
        # becomes the lock anchor, so the written created-at matches the
        # cutoff the resolve used.
        proj = _project(hermetic_roots)
        out = hermetic_roots / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ) as mock_resolve:
            _cli(
                "lock",
                str(proj),
                "--no-cache",
                "--output",
                str(out),
                "--project-uploaded-prior-to",
                "2024-06-01T00:00:00Z",
            )
        expected = datetime(2024, 6, 1, tzinfo=timezone.utc)
        assert mock_resolve.call_args.kwargs["inputs"].uploaded_prior_to == expected
        assert read_lockfile_anchor(out) == expected
        assert "--project-uploaded-prior-to -> 2024-06-01" in capsys.readouterr().err

    def test_lock_anchor_honors_absolute_cli_override(
        self, hermetic_roots: Path
    ) -> None:
        proj = _project(hermetic_roots)
        ladder = nab_run.read_config_ladder(
            proj, {"uploaded-prior-to": "2024-06-01T00:00:00Z"}
        )
        anchor = nab_run.lock_anchor(ladder)
        assert anchor == datetime(2024, 6, 1, tzinfo=timezone.utc)

    def test_relative_uploaded_prior_to_override_pins_no_anchor(
        self, hermetic_roots: Path
    ) -> None:
        # A P<n>D override sets the resolve window relative to the run but is
        # not a reusable absolute cutoff, so it pins no lock anchor.
        proj = _project(hermetic_roots)
        ladder = nab_run.read_config_ladder(proj, {"uploaded-prior-to": "P7D"})
        assert nab_run.lock_anchor(ladder) is None

    def test_lock_anchor_none_for_digit_run_past_int_limit(
        self, hermetic_roots: Path
    ) -> None:
        # A digit run past CPython's int limit raises a bare ValueError;
        # the ladder read holds it like any config error, so the anchor
        # read stays quiet.
        proj = _project(
            hermetic_roots, 'environment = { python = "3.' + "9" * 5000 + '" }\n'
        )
        assert nab_run.lock_anchor(nab_run.read_config_ladder(proj, {})) is None


class TestDownloadLadder:
    """``nab download`` shares ``nab lock``'s config ladder, not raw flags."""

    def _resolve_kwargs(
        self, proj: Path, out: Path, *, offline: bool | None = None
    ) -> Mapping[str, object]:
        download_result = DownloadResult(written=(), skipped=())
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ) as mock_resolve,
            patch("nab._commands.download.download_lock", return_value=download_result),
        ):
            download(proj / "pyproject.toml", output=out, cache=False, offline=offline)
        return mock_resolve.call_args.kwargs

    def test_project_toml_offline_honored(self, hermetic_roots: Path) -> None:
        # A project-dir nab.toml offline reaches the download resolve.
        _project(hermetic_roots)
        _write(hermetic_roots / "nab.toml", "offline = true\n")
        kwargs = self._resolve_kwargs(hermetic_roots, hermetic_roots / "out")
        assert kwargs["offline"] is True

    def test_env_offline_honored(
        self, hermetic_roots: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # NAB_OFFLINE reaches the download resolve.
        _project(hermetic_roots)
        monkeypatch.setenv("NAB_OFFLINE", "1")
        kwargs = self._resolve_kwargs(hermetic_roots, hermetic_roots / "out")
        assert kwargs["offline"] is True

    def test_project_toml_resolution_honored(self, hermetic_roots: Path) -> None:
        # A project-dir nab.toml resolution reaches the download resolve.
        _project(hermetic_roots, 'resolution = "lowest"\n')
        kwargs = self._resolve_kwargs(hermetic_roots, hermetic_roots / "out")
        assert kwargs["resolution_strategy"] is ResolutionStrategy.LOWEST

    def test_cli_offline_false_beats_env(
        self, hermetic_roots: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # CLI is the highest rung: --offline False overrides NAB_OFFLINE=1.
        _project(hermetic_roots)
        monkeypatch.setenv("NAB_OFFLINE", "1")
        kwargs = self._resolve_kwargs(
            hermetic_roots, hermetic_roots / "out", offline=False
        )
        assert kwargs["offline"] is False

    def test_layered_config_error_exits(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # A category error reached via the download ladder exits 1.
        _project(hermetic_roots)
        # The fixture's user_toml lives at <tmp>/usr; project_dir is <tmp>/proj.
        _write(hermetic_roots.parent / "usr" / "nab.toml", 'resolution = "lowest"\n')
        with pytest.raises(SystemExit):
            download(hermetic_roots / "pyproject.toml", output=hermetic_roots / "out")
        assert "config error" in capsys.readouterr().err


class TestDownloadCliOverrides:
    """``nab download``'s own flags reach the config the resolve reads."""

    def _resolve_kwargs(self, proj: Path, extra: list[str]) -> Mapping[str, object]:
        """The kwargs a ``nab download`` argv hands ``resolve_for_targets``."""
        download_result = DownloadResult(written=(), skipped=())
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ) as mock_resolve,
            patch("nab._commands.download.download_lock", return_value=download_result),
        ):
            _cli("download", str(proj), "--output", str(proj.parent / "out"), *extra)
        return mock_resolve.call_args.kwargs

    def _inputs(self, proj: Path, extra: list[str]) -> ResolveInputs:
        """The merged settings the resolve reads for this argv."""
        inputs = self._resolve_kwargs(proj, extra)["inputs"]
        assert isinstance(inputs, ResolveInputs)
        return inputs

    def test_project_overrides_reach_the_config(self, hermetic_roots: Path) -> None:
        # The file declares something other than each flag's value, so a value
        # the resolve sees came off the command line. ``default-groups`` stays
        # undeclared because its empty-tuple default already differs.
        proj = _project(
            hermetic_roots,
            'resolution = "highest"\n'
            'decision-order = "stable"\n'
            'constraints = ["a<1"]\n'
            'base-group = "file-base"\n'
            'build-group = "file-build"\n'
            'requires-python = ">=3.9"\n'
            "uploaded-prior-to = 2020-01-01T00:00:00Z\n"
            'dist-policy = "wheel-only"\n'
            'build-policy = "build-remote"\n'
            "build-requires-depth = 1\n",
        )

        kwargs = self._resolve_kwargs(
            proj, [arg for pair in _DOWNLOAD_PROJECT_ARGV for arg in pair]
        )
        inputs = kwargs["inputs"]

        assert isinstance(inputs, ResolveInputs)

        # --project-resolution keeps its own path into the resolver, so it is
        # the one flag here that does not land in the merged config.
        assert kwargs["resolution_strategy"] is ResolutionStrategy.LOWEST
        assert inputs.decision_order is DecisionOrder.ARRIVAL

        # Repeated --project-constraint accumulates, then replaces the list.
        assert inputs.constraints == ("b<2", "c<3")
        assert inputs.default_groups == ("dev",)
        assert inputs.base_group == "main-deps"
        assert inputs.build_group == "build-reqs"

        assert inputs.requires_python == ">=3.10"
        assert inputs.uploaded_prior_to == datetime(2024, 6, 1, tzinfo=timezone.utc)

        assert inputs.dist_policy is DistPolicy.SDIST_ONLY
        assert inputs.build_policy is BuildPolicy.NEVER
        assert inputs.allow_zip_sdists is True
        assert inputs.cache_built_metadata is True
        assert inputs.build_requires_depth == 3
        assert inputs.assume_universal_deps is True

    def test_no_allow_zip_sdists_replaces_project_true(
        self, hermetic_roots: Path
    ) -> None:
        proj = _project(hermetic_roots, "allow-zip-sdists = true\n")
        inputs = self._inputs(proj, ["--no-project-allow-zip-sdists"])

        assert inputs.allow_zip_sdists is False

    def test_every_project_flag_has_a_case(self) -> None:
        exercised = {flag for flag, _ in _DOWNLOAD_PROJECT_ARGV} | {"--project-mode"}
        assert exercised == {
            spec.cli_flag
            for spec in OPTIONS
            if spec.cli_flag is not None and spec.scope is Scope.PROJECT
        }

    def test_project_mode_specific_downloads_one_environment(
        self, hermetic_roots: Path
    ) -> None:
        # Same as the lock path: --project-mode specific shadows the declared
        # matrix, and --python names the environment to download for.
        proj = _project(hermetic_roots, _UNIVERSAL_TOOL_NAB)
        kwargs = self._resolve_kwargs(
            proj, ["--project-mode", "specific", "--python", "3.13"]
        )

        (target,) = kwargs["targets"]
        assert target.python_version == "3.13"

    def test_a_cli_matrix_reaches_the_download_resolve(
        self, hermetic_roots: Path
    ) -> None:
        """The matrix flags reach ``download``'s override call, not just lock's."""
        proj = _project(hermetic_roots)

        kwargs = self._resolve_kwargs(
            proj,
            [
                "--project-mode",
                "universal",
                "--project-matrix-python",
                "==3.11",
                "--project-matrix-platforms",
                "linux_x86_64",
                "macos_arm64",
            ],
        )

        assert [target.platform_id for target in kwargs["targets"]] == [
            "linux_x86_64",
            "macos_arm64",
        ]

    def test_cache_dir_flag_reaches_the_resolve(self, hermetic_roots: Path) -> None:
        proj = _project(hermetic_roots)
        cache_dir = hermetic_roots / "wheels-cache"
        kwargs = self._resolve_kwargs(proj, ["--cache-dir", str(cache_dir)])
        assert kwargs["cache_dir"] == cache_dir

    def test_no_cache_drops_the_cache_dir(self, hermetic_roots: Path) -> None:
        # --no-cache wins over a --cache-dir on the same command line.
        proj = _project(hermetic_roots)
        kwargs = self._resolve_kwargs(
            proj, ["--no-cache", "--cache-dir", str(hermetic_roots / "wheels-cache")]
        )
        assert kwargs["cache_dir"] is None

    def test_no_workspace_discovery_leaves_members_undiscovered(
        self, hermetic_roots: Path
    ) -> None:
        proj = _project(hermetic_roots, '[tool.nab.workspace]\nmembers = ["alpha"]\n')
        _write(
            hermetic_roots / "alpha" / "pyproject.toml",
            '[project]\nname = "alpha"\nversion = "0"\ndependencies = []\n',
        )
        assert [s.name for s in self._inputs(proj, []).local_sources] == ["alpha"]

        assert self._inputs(proj, ["--no-workspace-discovery"]).local_sources == ()
