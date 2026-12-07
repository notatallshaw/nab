from __future__ import annotations

import contextlib
import json
import os
import re
import stat
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from unittest.mock import patch

import pytest
import tomli
from packaging.pylock import Pylock

from nab._commands.lock import (
    _RenderedFile,
    _write_requirements_files,
    lock,
)
from nab_project.lockfile.disjointness import DisjointnessError
from nab_project.lockfile.errors import (
    DivergentBaseDependencyError,
    MissingHashError,
)
from nab_project.lockfile.model import (
    IndexPin,
    TargetLock,
    WheelArtifact,
)
from nab_project.resolve import (
    ResolveResult,
    TargetResult,
)
from nab_provider.errors import ConfigError, HttpError
from nab_provider.provider import (
    InvalidUploadTimeError,
    MissingExtraError,
)
from nab_provider.requirements.project import InvalidProjectRequirementError
from nab_provider.sources.vcs_admission import UnsupportedVcsError
from nab_provider.targets.markers import (
    IntractableMarkerError,
)
from nab_provider.targets.model import (
    ResolveTarget,
)
from nab_provider.targets.tags import PlatformSpec
from nab_provider.testing import make_metadata, make_wheel
from nab_resolver.errors import ResolutionError
from nab_test_support.coordinator import make_coordinator

from .._local_artifacts import make_wheel_archive, publish_artifacts
from .support import (
    V,
    begin_quiet,
    failed_target_result,
    foo_index_pin,
    lock_cli,
    make_pyproject,
    make_target,
    make_universal_pyproject,
    malformed_simple_error,
    multi_tuple_universal_result,
    resolved_target_result,
    run_cli,
    universal_result,
)


def _one_tuple_failed() -> ResolveResult:
    """A two-tuple resolve where linux pins ``foo==1.0`` and windows fails."""
    ok_tuple = make_target()
    bad_tuple = make_target(platform_id="windows_amd64")
    return ResolveResult(
        targets=(ok_tuple, bad_tuple),
        target_results=[
            resolved_target_result(ok_tuple, {"foo": V("1.0")}),
            failed_target_result(bad_tuple, ResolutionError("conflict")),
        ],
    )


def _multi_tuple_failed_result(error: ResolutionError | None) -> ResolveResult:
    """Two tuples where the second fails with ``error``; the first resolves."""
    ok, bad = (make_target(py_minor) for py_minor in ("3.11", "3.12"))
    return ResolveResult(
        targets=(ok, bad),
        target_results=[
            resolved_target_result(ok, {"foo": V("1.0")}),
            failed_target_result(bad, error),
        ],
    )


def _forked_universal_result() -> ResolveResult:
    """One matrix tuple that ``[tool.nab].conflicts`` forked into two.

    Only the ``cpu`` fork pins ``bar``, so the two forks differ.
    """
    pins = {
        "cpu": {"bar": V("2.0"), "foo": V("1.0")},
        "gpu": {"foo": V("1.0")},
    }
    results = [
        resolved_target_result(make_target(selection=(("extra", extra),)), fork_pins)
        for extra, fork_pins in pins.items()
    ]
    return ResolveResult(
        targets=tuple(result.target for result in results), target_results=results
    )


def _two_libc_universal_result() -> ResolveResult:
    """Two tuples on one platform_id, differing only in their libc."""
    tuples = tuple(
        ResolveTarget.for_declared(
            python_version="3.11",
            spec=PlatformSpec("linux_x86_64", libc=libc),
        )
        for libc in ("glibc", "musl")
    )
    return ResolveResult(
        targets=tuples,
        target_results=[
            resolved_target_result(tup, {"foo": V("1.0")}) for tup in tuples
        ],
    )


def _two_implementation_universal_result() -> ResolveResult:
    """Two Pythons on one platform, each in a CPython and a PyPy flavour.

    ``python_version`` varies, so a template can name it, but the
    implementation pairs still land on one path.
    """
    tuples = tuple(
        ResolveTarget.for_declared(
            python_version=py_minor,
            spec=PlatformSpec("linux_x86_64"),
            implementation=implementation,
            multi_implementation=True,
        )
        for py_minor in ("3.11", "3.12")
        for implementation in ("cpython", "pypy")
    )
    return ResolveResult(
        targets=tuples,
        target_results=[
            resolved_target_result(tup, {"foo": V("1.0")}) for tup in tuples
        ],
    )


def _mixed_implementation_universal_result() -> ResolveResult:
    """A CPython 3.11 tuple, plus a CPython and a PyPy 3.12 tuple.

    The first pair to collide under a ``{platform_id}`` template differs
    in ``python_version``, but naming it leaves the two 3.12 tuples on
    one path.
    """
    tuples = tuple(
        ResolveTarget.for_declared(
            python_version=py_minor,
            spec=PlatformSpec("linux_x86_64"),
            implementation=implementation,
            multi_implementation=True,
        )
        for py_minor, implementation in (
            ("3.11", "cpython"),
            ("3.12", "cpython"),
            ("3.12", "pypy"),
        )
    )
    return ResolveResult(
        targets=tuples,
        target_results=[
            resolved_target_result(tup, {"foo": V("1.0")}) for tup in tuples
        ],
    )


def _late_hashless_universal_result() -> ResolveResult:
    """Two tuples, where only the second one pins a hashless artefact.

    A dependency marker selects the package for one target.
    """
    first, second = (make_target(py_minor) for py_minor in ("3.11", "3.12"))
    hashless = IndexPin(
        name="priv",
        version="1.0",
        index="pypi",
        wheels=(
            WheelArtifact(
                filename="priv-1.0-py3-none-any.whl",
                url="https://example.com/priv-1.0-py3-none-any.whl",
                hashes=(),
            ),
        ),
    )
    return ResolveResult(
        targets=(first, second),
        target_results=[
            resolved_target_result(first, {"foo": V("1.0")}),
            TargetResult(
                target=second,
                success=True,
                pins={"foo": V("1.0"), "priv": V("1.0")},
                lock=TargetLock(
                    target=second,
                    pins={"foo": foo_index_pin(), "priv": hashless},
                    dependencies={},
                ),
            ),
        ],
    )


class TestScopedDiagnosticRemedies:
    """Scoped hints name edits that admit the file the project filter refused."""

    @pytest.mark.parametrize(
        ("field", "restrictive", "permissive", "diagnosis"),
        [
            (
                "uploaded-prior-to",
                "2015-01-01T00:00:00Z",
                "false",
                "uploaded-prior-to excluded every file",
            ),
            (
                "dist-policy",
                '"sdist-only"',
                '"wheel-or-sdist"',
                'dist-policy = "sdist-only" excluded every file',
            ),
        ],
        ids=["cutoff", "dist-policy"],
    )
    @pytest.mark.parametrize("verbose", [False, True], ids=["default", "verbose"])
    @pytest.mark.parametrize(
        "entry",
        [
            '[tool.nab.packages."foo<2"]\n',
            '[[tool.nab.package-rules]]\nmatch = ["foo<2"]\n',
        ],
        ids=["package-table", "rule"],
    )
    def test_scoped_remedies_admit_the_refused_file(
        self,
        hermetic_roots: Path,
        directory_index: tuple[Path, str],
        capsys: pytest.CaptureFixture[str],
        field: str,
        restrictive: str,
        permissive: str,
        diagnosis: str,
        verbose: bool,
        entry: str,
    ) -> None:
        """A scoped exception must relax the filter to admit the refused file."""
        index, index_url = directory_index
        wheel = make_wheel_archive(
            "foo",
            "2.0",
            "Metadata-Version: 2.2\nName: foo\nVersion: 2.0\n",
            "py3-none-any",
        )
        publish_artifacts(
            index,
            "foo",
            {"foo-2.0-py3-none-any.whl": wheel},
            upload_time="2030-01-01T00:00:00Z",
        )

        project = (
            '[project]\nname = "proj"\nversion = "0"\ndependencies = ["foo==2.0"]\n'
            f'[tool.nab]\nbuild-policy = "never"\n{field} = {restrictive}\n'
            f'[[tool.nab.indexes]]\nname = "fixture"\nurl = "{index_url}/"\n'
        )
        body = project + entry + f"{field} = {restrictive}\n"
        pyproject = make_pyproject(hermetic_roots, body)

        arguments = (
            *(("-v",) if verbose else ()),
            "lock",
            str(pyproject),
            "--no-cache",
            "--no-workspace-discovery",
            "--no-progress",
            "--python",
            "3.12",
            "--format",
            "requirements-without-hashes",
            "--output",
            "-",
        )
        run_cli(*arguments, status=1)
        refused = capsys.readouterr()
        assert diagnosis in refused.err

        remedy = re.search(
            r"add a package-rules entry with match = (\[.*?\]) and (.*?)(?:, or|$)",
            refused.err,
            re.MULTILINE,
        )
        assert remedy is not None, refused.err
        exception = f"\n[[tool.nab.package-rules]]\nmatch = {remedy[1]}\n{remedy[2]}\n"

        pyproject.write_text(
            body
            + exception.replace(f"{field} = {permissive}", f"{field} = {restrictive}")
        )
        run_cli(*arguments, status=1)
        assert diagnosis in capsys.readouterr().err

        pyproject.write_text(body + exception)
        run_cli(*arguments)
        assert capsys.readouterr().out == "foo==2.0\n"

        pyproject.write_text(
            project.replace(f"{field} = {restrictive}\n", "")
            + entry
            + f"{field} = {restrictive}\n"
        )
        run_cli(*arguments)
        assert capsys.readouterr().out == "foo==2.0\n"


class TestLockCommandUniversal:
    """Tests for `nab lock` in universal mode."""

    def test_a_cli_matrix_locks_without_a_file_matrix(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The flags declare the matrix a project carrying no ``[tool.nab]`` lacks."""
        pyproject = make_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=universal_result(success=True),
        ) as mock_resolve:
            lock(
                pyproject,
                output=Path("-"),
                format="requirements-without-hashes",
                project_mode="universal",
                project_matrix_python="==3.11",
                project_matrix_platforms=("linux_x86_64", "macos_arm64"),
            )

        captured = capsys.readouterr()
        assert captured.out == "foo==1.0\n"
        assert [
            target.platform_id for target in mock_resolve.call_args.kwargs["targets"]
        ] == ["linux_x86_64", "macos_arm64"]
        assert "experimental" in captured.err
        assert "--project-matrix-python -> ==3.11" in captured.err
        assert "--project-matrix-platforms -> linux_x86_64 macos_arm64" in captured.err

    def test_the_lockfile_records_the_cli_matrix(self, tmp_path: Path) -> None:
        """Each flag is recorded by its own name with the value it set."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=universal_result(success=True),
        ):
            lock(
                pyproject,
                output=out,
                project_mode="universal",
                project_matrix_python="==3.11",
                project_matrix_platforms=("linux_x86_64",),
            )

        block = tomli.loads(out.read_text())["tool"]["nab"]
        assert block["cli-project-overrides"] == [
            "--project-mode=universal",
            "--project-matrix-python===3.11",
            "--project-matrix-platforms=linux_x86_64",
        ]
        assert block["python-specifier"] == "==3.11"
        assert block["platforms"] == ["linux_x86_64"]

    def test_invalid_requirement_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A malformed dependency string exits 1 instead of tracebacking."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=InvalidProjectRequirementError("invalid requirement 'x y'"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        assert "invalid requirement" in capsys.readouterr().err

    def test_invalid_upload_time_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A naive index upload-time exits 1 with a clean message, not a traceback."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=InvalidUploadTimeError("foo 1.0 has a naive upload time"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        assert "naive upload time" in capsys.readouterr().err

    def test_config_error_during_resolve_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A ConfigError raised by the universal resolve exits 1."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=ConfigError(
                    "[tool.nab].conflicts names extra 'gpuu', which the project"
                    " does not declare in [project.optional-dependencies]"
                ),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        err = capsys.readouterr().err
        assert "[tool.nab].conflicts names extra 'gpuu'" in err
        assert "gpuu" in err

    def test_not_implemented_vcs_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An admitted VCS dep hits the unimplemented universal path and exits 1, not a traceback."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=NotImplementedError("resolver path is not implemented"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        assert "resolver path is not implemented" in capsys.readouterr().err

    def test_string_project_table_exits_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A non-table [project] in universal mode exits 1, not a traceback."""
        pyproject = make_pyproject(
            tmp_path,
            'project = "hello"\n'
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = "==3.11"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=tmp_path / "pylock.toml")
        err = capsys.readouterr().err
        assert "[project] must be a table" in err
        assert "Traceback" not in err

    def test_conflicting_groups_exit_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Two directly conflicting groups exit 1 with a message, not a traceback."""
        pyproject = make_pyproject(
            tmp_path,
            '[project]\nname = "probe"\nversion = "0.1.0"\ndependencies = []\n'
            "[dependency-groups]\n"
            'alpha = ["idna<3"]\n'
            'beta = ["idna>=3"]\n'
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = "==3.11"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=Path("-"), groups=("alpha", "beta"), offline=True)

        err = capsys.readouterr().err
        assert "resolution failed:" in err
        assert "'alpha' and 'beta' conflict on 'idna'" in err
        assert "Traceback" not in err

    def test_untileable_micro_marker_exits_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A consulted marker that cannot tile a minor exits 1, not a traceback."""
        pyproject = make_pyproject(
            tmp_path,
            '[project]\nname = "probe"\nversion = "0.1.0"\n'
            "dependencies = [\"somepkg; python_full_version in '3.12.1 3.12.2'\"]\n"
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = ">=3.12,<3.13"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=Path("-"), offline=True)

        err = capsys.readouterr().err
        assert "cannot lock: consulted marker clause" in err
        assert "cannot tile the py312-linux_x86_64 minor interval" in err
        assert "Traceback" not in err

    def test_wildcard_micro_marker_exits_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``< "3.12.*"`` is a valid marker whose specifier form is not.

        PEP 508 accepts the literal and PEP 440 accepts a ``.*`` suffix only
        under ``==``/``!=``, so the clause parses and the specifier does not.
        """
        pyproject = make_pyproject(
            tmp_path,
            '[project]\nname = "probe"\nversion = "0.1.0"\n'
            "dependencies = [\"somepkg; python_full_version < '3.12.*'\"]\n"
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = ">=3.12,<3.13"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=Path("-"), offline=True)

        err = capsys.readouterr().err
        assert "cannot lock: consulted marker clause" in err
        assert 'python_full_version < "3.12.*"' in err
        assert "Traceback" not in err

    def test_pylock_writes_universal_lock(self, tmp_path: Path) -> None:
        """Universal + pylock format runs the real merge + write pipeline."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=universal_result(success=True),
        ):
            lock(pyproject, output=out)
        text = out.read_text()
        assert 'lock-version = "1.0"' in text
        assert 'name = "foo"' in text

    def test_full_disk_keeps_committed_requirements(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        cap_writes: Callable[[int], AbstractContextManager[None]],
    ) -> None:
        """A requirements write that runs out of space keeps the committed file."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        committed = b"foo==0.9\n"
        out.write_bytes(committed)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=universal_result(success=True),
            ),
            cap_writes(4),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out, format="requirements")
        assert "cannot write output" in capsys.readouterr().err
        assert out.read_bytes() == committed

    def test_default_groups_from_config_not_cli_groups(
        self, hermetic_roots: Path
    ) -> None:
        """Universal pylock records ``default-groups`` from config, not ``--groups``."""
        pyproject = make_pyproject(
            hermetic_roots,
            '[project]\ndependencies = ["foo"]\n'
            "[dependency-groups]\n"
            'dev = ["devonly"]\n'
            'test = ["testonly"]\n'
            'unused = ["unavailable"]\n'
            "[tool.nab]\n"
            'mode = "universal"\n'
            'default-groups = ["dev"]\n'
            "[tool.nab.matrix]\n"
            'python = "==3.11"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        listings = {
            name: [make_wheel("1.0", package=name, hashes=(("sha256", "a" * 64),))]
            for name in ("foo", "devonly", "testonly", "leaf")
        }
        metadata = {
            wheels[0].metadata_url: make_metadata(name, "1.0")
            for name, wheels in listings.items()
        }
        metadata[listings["testonly"][0].metadata_url] = make_metadata(
            "testonly", "1.0", "leaf==1.0"
        )
        coordinator = make_coordinator(listings=listings, metadata_by_url=metadata)
        out = hermetic_roots / "pylock.toml"
        with patch(
            "nab_project.resolve.FetchCoordinator",
            return_value=contextlib.nullcontext(coordinator),
        ):
            lock(pyproject, output=out, groups=("test",), offline=True, cache=False)
        pylock = Pylock.from_dict(tomli.loads(out.read_text()))
        assert pylock.dependency_groups == ["test"]
        assert pylock.default_groups == ["dev"]

        assert {package.name: str(package.version) for package in pylock.packages} == {
            "foo": "1.0",
            "devonly": "1.0",
            "testonly": "1.0",
            "leaf": "1.0",
        }

        for groups, expected in (
            (None, {"foo", "devonly"}),
            ((), {"foo"}),
            (("test",), {"foo", "testonly", "leaf"}),
            (("dev", "test"), {"foo", "devonly", "testonly", "leaf"}),
        ):
            selected = {
                package.name
                for package, _artifact in pylock.select(
                    environment=dict(make_target().marker_env), dependency_groups=groups
                )
            }
            assert selected == expected, groups

    def test_offline_and_http_backend_passed_to_universal(self, tmp_path: Path) -> None:
        """--http-backend and --offline reach resolve_for_targets."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=universal_result(success=True),
        ) as mock_resolve:
            lock(pyproject, output=out, http_backend="urllib3", offline=True)
        assert mock_resolve.call_args.kwargs["offline"] is True
        # The transport is the second positional argument.
        assert mock_resolve.call_args.args[1] is not None

    def test_requirements_with_hashes_single_tuple_to_file(
        self, tmp_path: Path
    ) -> None:
        """Single-tuple matrix + fixed output path writes that tuple's pins."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=universal_result(success=True),
        ):
            lock(pyproject, format="requirements", output=out)
        text = out.read_text()
        # No multi-block header; just the pins for the one tuple.
        assert "foo==1.0" in text
        assert "--hash=sha256:" in text
        assert "# py311-linux_x86_64" not in text

    def test_pylock_to_stdout(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Universal + pylock + --output - writes lock text to stdout."""
        pyproject = make_universal_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=universal_result(success=True),
        ):
            lock(pyproject, output=Path("-"))
        out = capsys.readouterr().out
        assert 'lock-version = "1.0"' in out

    def test_pylock_default_output_filename(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Universal + pylock with no --output writes pylock.toml in cwd."""
        monkeypatch.chdir(tmp_path)
        pyproject = make_universal_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=universal_result(success=True),
        ):
            lock(pyproject)
        assert (tmp_path / "pylock.toml").exists()

    def test_pylock_missing_hash_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A MissingHashError during universal pylock surfaces as exit 1."""
        pyproject = make_universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=universal_result(success=True),
            ),
            patch(
                "nab._commands.lock.write_lock", side_effect=MissingHashError("no hash")
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml")
        assert "cannot lock" in capsys.readouterr().err

    def test_pylock_disjointness_error_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A DisjointnessError during universal pylock surfaces as exit 1.

        The conflict hint carried by the error reaches the user as a
        clean ``Error: ...`` line instead of a traceback.
        """
        pyproject = make_universal_pyproject(tmp_path)
        hint = (
            "foo: 2 entries fire under env='py311-linux_x86_64'. If these are"
            " intentionally mutually exclusive, declare them in"
            " [tool.nab].conflicts so the colliding context is pruned"
        )
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=universal_result(success=True),
            ),
            patch("nab._commands.lock.write_lock", side_effect=DisjointnessError(hint)),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml")
        err = capsys.readouterr().err
        assert f"error: {hint}\n" in err

    def test_pylock_intractable_marker_error_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A render refusal reaches the user as one error line and exit 1."""
        pyproject = make_universal_pyproject(tmp_path)
        message = "conflict-respecting selections exceed 100000"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=universal_result(success=True),
            ),
            patch(
                "nab._commands.lock.write_lock",
                side_effect=IntractableMarkerError(message),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml")
        err = capsys.readouterr().err
        assert f"error: cannot lock: {message}\n" in err
        assert "Traceback" not in err

    def test_base_group_naming_a_declared_group_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The configured name is already a group of the project's own.

        Refused as the config is read, so nothing here has to stand in
        for a resolve.
        """
        pyproject = make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n'
            '[dependency-groups]\ndev = ["foo"]\ndefault = ["foo"]\n'
            '[tool.nab]\nbase-group = "default"\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=tmp_path / "pylock.toml", groups=("dev",))
        err = capsys.readouterr().err
        assert "error: base-group 'default' and" in err
        assert "--project-base-group" not in err
        assert "Traceback" not in err

    def test_the_flag_naming_a_declared_group_names_the_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The project file may not hold the value the run is refusing."""
        pyproject = make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n[dependency-groups]\ndev = ["foo"]\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(
                pyproject,
                output=tmp_path / "pylock.toml",
                groups=("dev",),
                project_base_group="dev",
            )

        assert "--project-base-group 'dev' and" in capsys.readouterr().err

    def test_the_build_group_flag_names_the_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The project file may not hold the value the run is refusing."""
        pyproject = make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n'
            '[build-system]\nrequires = ["foo"]\n'
            '[dependency-groups]\ndev = ["foo"]\n'
            '[tool.nab]\nbase-group = "main"\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(
                pyproject,
                output=tmp_path / "pylock.toml",
                project_build_group="dev",
            )

        assert "--project-build-group 'dev' and" in capsys.readouterr().err

    def test_pylock_divergent_base_dep_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A DivergentBaseDependencyError during universal pylock
        surfaces as exit 1 with a clean ``Error: ...`` line instead of
        a traceback."""
        pyproject = make_universal_pyproject(tmp_path)
        message = (
            "shared: the conflict forks of one environment pin this base"
            " dependency differently (cpu -> 1.0, gpu -> 2.0)"
        )
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=universal_result(success=True),
            ),
            patch(
                "nab._commands.lock.write_lock",
                side_effect=DivergentBaseDependencyError(message),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml")
        assert f"error: {message}\n" in capsys.readouterr().err

    def test_universal_lock_collision_without_conflict_shows_hint(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """End-to-end: two conflict-fork pins for the same package with no
        ``[tool.nab].conflicts`` declared.  The real validator fires
        :class:`DisjointnessError` and the hint reaches stderr, so a
        rename of the hint text breaks this test."""
        pyproject = make_pyproject(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\ndependencies = []\n'
            "[project.optional-dependencies]\n"
            'cpu = ["foo==1.0"]\n'
            'gpu = ["foo==2.0"]\n'
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = "==3.11"\n'
            'platforms = ["linux_x86_64"]\n',
        )

        tuples = tuple(
            make_target(selection=(("extra", member),)) for member in ("cpu", "gpu")
        )
        result = ResolveResult(
            targets=tuples,
            target_results=[
                resolved_target_result(tup, {"foo": V(version)})
                for tup, version in zip(tuples, ("1.0", "2.0"), strict=True)
            ],
        )

        with (
            patch("nab._resolve.resolve_for_targets", return_value=result),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(
                pyproject,
                output=tmp_path / "pylock.toml",
                extras=("cpu", "gpu"),
            )
        err = capsys.readouterr().err
        assert "error:" in err
        assert "foo" in err
        assert "[tool.nab].conflicts" in err

    def test_unsupported_vcs_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A refused direct-URL requirement exits 1 in universal mode."""
        pyproject = make_universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=UnsupportedVcsError("refusing direct-URL requirement"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml")
        err = capsys.readouterr().err
        assert "cannot lock" in err
        assert "refusing direct-URL requirement" in err

    def test_per_tuple_pins_to_stdout_by_default(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Universal + requirements-without-hashes prints per-tuple blocks.

        A matrix of several tuples has no one installable file, so the
        stdout dump separates them with ``# label`` headers.
        """
        pyproject = make_universal_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=multi_tuple_universal_result(),
        ):
            lock(pyproject, format="requirements-without-hashes")
        captured = capsys.readouterr()
        assert "experimental" in captured.err
        assert "lockfile format" in captured.err
        assert "resolver loop" not in captured.err

        assert captured.out == (
            "# py311-linux_x86_64\nbar==2.0\nfoo==1.0\n\n"
            "# py312-linux_x86_64\nfoo==1.0\n"
        )

    def test_per_tuple_pins_to_explicit_file_single_tuple(self, tmp_path: Path) -> None:
        """Single-tuple matrix + fixed path: just the pins, no header.

        Same shape as a single-environment requirements file.
        """
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "pins.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=universal_result(success=True),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        text = out.read_text()
        assert "foo==1.0" in text
        assert "# py311-linux_x86_64" not in text

    def test_per_tuple_pins_to_dash_stdout(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An explicit ``--output -`` prints the same per-tuple blocks."""
        pyproject = make_universal_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=multi_tuple_universal_result(),
        ):
            lock(pyproject, format="requirements-without-hashes", output=Path("-"))
        assert capsys.readouterr().out == (
            "# py311-linux_x86_64\nbar==2.0\nfoo==1.0\n\n"
            "# py312-linux_x86_64\nfoo==1.0\n"
        )

    def test_per_tuple_pins_to_dash_stdout_single_tuple(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Single-tuple matrix + ``--output -``: just the pins, no header."""
        pyproject = make_universal_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=universal_result(success=True),
        ):
            lock(pyproject, format="requirements-without-hashes", output=Path("-"))
        assert capsys.readouterr().out == "foo==1.0\n"

    def test_failed_tuple_exits_1(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A failed tuple makes the run exit 1."""
        pyproject = make_universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_multi_tuple_failed_result(ResolutionError("conflict")),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        err = capsys.readouterr().err
        assert "FAILED" in err
        assert "#   ResolutionError: conflict" in err

    def test_failed_tuple_writes_no_pins_to_stdout(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A failed target leaves stdout empty under ``--output -``."""
        pyproject = make_universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_multi_tuple_failed_result(ResolutionError("conflict")),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=Path("-"))

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "# py312-linux_x86_64: FAILED" in captured.err

    def test_failed_tuple_writes_no_requirements_files(self, tmp_path: Path) -> None:
        """A failed target prevents all per-target requirements files."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "constraints-{python_version}.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_multi_tuple_failed_result(ResolutionError("conflict")),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)

        assert list(tmp_path.glob("constraints-*")) == []

    def test_failed_tuple_writes_no_pylock(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A failed target prevents pylock output and reports on stderr."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_multi_tuple_failed_result(ResolutionError("conflict")),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="pylock", output=out)

        assert not out.exists()
        assert "# py312-linux_x86_64: FAILED" in capsys.readouterr().err

    def test_failed_tuple_multi_line_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Multi-line errors render as one comment line per source line."""
        pyproject = make_universal_pyproject(tmp_path)
        multi = "first line\nsecond line\nthird line"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_multi_tuple_failed_result(ResolutionError(multi)),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        err = capsys.readouterr().err
        assert "#   ResolutionError: first line" in err
        assert "#   second line" in err
        assert "#   third line" in err

    def test_failed_tuple_no_error_message(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A failed tuple with no error string still emits the FAILED line."""
        pyproject = make_universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_multi_tuple_failed_result(None),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        assert "FAILED" in capsys.readouterr().err

    def test_single_tuple_matrix_failure_is_single_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A one-tuple matrix failure reads as one error, not a block.

        A single-tuple matrix pins under one target on every surface (see
        ``test_per_tuple_pins_to_explicit_file_single_tuple``), so its
        failure is the run's error, matching a single-environment resolve.
        """
        pyproject = make_universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=universal_result(
                    success=False, error=ResolutionError("conflict")
                ),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        err = capsys.readouterr().err
        assert "resolution failed: conflict" in err
        assert "FAILED" not in err

    def test_missing_project_table_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_universal_pyproject(tmp_path)
        pyproject.write_text(
            '[tool.nab]\nmode = "universal"\n[tool.nab.matrix]\n'
            'python = ">=3.13,<3.14"\nplatforms = ["linux_x86_64"]\n'
        )
        with pytest.raises(SystemExit, match="1"):
            lock(
                pyproject,
                format="requirements-without-hashes",
                offline=True,
                cache=False,
            )
        assert "has no [project] table" in capsys.readouterr().err

    def test_lookup_error_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """LookupError (e.g. unknown group) exits 1 with the message."""
        pyproject = make_universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=LookupError("unknown group 'ghost'"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        assert "unknown group" in capsys.readouterr().err

    def test_http_error_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An index HTTP failure during a tuple resolve exits 1, not a traceback."""
        pyproject = make_universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=HttpError("GET https://pypi.org/simple/foo/ failed: 503"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        err = capsys.readouterr().err
        assert "cannot lock" in err
        assert "503" in err

    def test_missing_extra_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A root extra the package does not declare exits 1, not a traceback."""
        pyproject = make_universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=MissingExtraError(
                    "foo==1.0 does not provide extra 'nonexistent'"
                ),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        err = capsys.readouterr().err
        assert "does not provide extra 'nonexistent'" in err
        assert "Traceback" not in err

    def test_malformed_simple_response_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A malformed Simple-API listing exits 1 without a traceback."""
        error = malformed_simple_error()
        pyproject = make_universal_pyproject(tmp_path)
        with (
            patch("nab._resolve.resolve_for_targets", side_effect=error),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        err = capsys.readouterr().err
        assert "cannot lock" in err
        assert "malformed Simple-API" in err

    def test_requirements_missing_hash_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``MissingHashError`` raised by the requirements writer exits 1."""
        pyproject = make_universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=universal_result(success=True),
            ),
            patch(
                "nab._commands.lock.write_requirements_with_hashes",
                side_effect=MissingHashError("no hash"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements")
        assert "cannot lock" in capsys.readouterr().err

    def test_print_blocks_includes_succeeded_tuples(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """When some tuples succeed and one fails, both render as blocks.

        ``_report_failures`` runs whenever any tuple failed; it must
        print the failing tuple's ``# label: FAILED`` block AND each
        successful tuple's ``# label`` + pins block.
        """
        pyproject = make_universal_pyproject(tmp_path)
        mixed = _one_tuple_failed()
        with (
            patch("nab._resolve.resolve_for_targets", return_value=mixed),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        err = capsys.readouterr().err
        assert "# py311-linux_x86_64" in err
        assert "foo==1.0" in err
        assert "# py311-windows_amd64: FAILED" in err

    def test_print_blocks_open_with_the_error_token(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The many-target report reads as one error, like the one-target one.

        Both shapes open with ``error: resolution failed:``, so a reader
        does not have to count targets to recognize a failed run.
        """
        pyproject = make_universal_pyproject(tmp_path)
        mixed = _one_tuple_failed()
        with (
            patch("nab._resolve.resolve_for_targets", return_value=mixed),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")

        err = capsys.readouterr().err
        assert "error: resolution failed:\n# py311-linux_x86_64\nfoo==1.0\n" in err

    def test_print_blocks_survive_the_quietest_level(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A failure report is an error, so ``-qq`` does not drop it.

        Going through the printer is what put the blocks on a level at all;
        the level they went onto has to be the one nothing suppresses.
        """
        begin_quiet(2)
        pyproject = make_universal_pyproject(tmp_path)
        mixed = _one_tuple_failed()
        with (
            patch("nab._resolve.resolve_for_targets", return_value=mixed),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")

        assert "# py311-windows_amd64: FAILED" in capsys.readouterr().err

    def test_print_blocks_surfaces_base_pass_failure(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # All per-tuple pins succeeded, the first env's base pass
        # succeeded, and the second env's base pass failed: only the
        # failed one renders a ``base/<label>: FAILED`` block.  One
        # tuple has to fail so ``_report_failures`` runs at all.
        pyproject = make_universal_pyproject(tmp_path)
        env_a = make_target()
        env_b = make_target("3.12")
        mixed = ResolveResult(
            targets=(env_a, env_b),
            target_results=[
                resolved_target_result(env_a, {"foo": V("1.0")}),
                failed_target_result(env_b, ResolutionError("conflict")),
            ],
            base_results=[
                resolved_target_result(env_a, {"foo": V("1.0")}),
                failed_target_result(
                    env_b, ResolutionError("base unresolvable\nDiagnostics: missing")
                ),
            ],
        )
        with (
            patch("nab._resolve.resolve_for_targets", return_value=mixed),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        err = capsys.readouterr().err
        assert "foo==1.0" in err
        # The succeeded base pass contributes no block: only the failed
        # one renders, and the per-tuple labels stay distinct.
        assert "# base/py311-linux_x86_64: FAILED" not in err
        assert "# base/py312-linux_x86_64: FAILED" in err
        assert "#   ResolutionError: base unresolvable" in err
        assert "#   Diagnostics: missing" in err

    def _cutoff_refused(
        self, tmp_path: Path, directory_index: tuple[Path, str], *platforms: str
    ) -> Path:
        """A universal project whose only candidate the upload cutoff refuses."""
        index, index_url = directory_index
        wheel = make_wheel_archive(
            "foo",
            "1.0",
            "Metadata-Version: 2.2\nName: foo\nVersion: 1.0\n",
            "py3-none-any",
        )
        publish_artifacts(
            index,
            "foo",
            {"foo-1.0-py3-none-any.whl": wheel},
            upload_time="2030-01-01T00:00:00Z",
        )
        return make_pyproject(
            tmp_path,
            '[project]\nname = "proj"\nversion = "0"\ndependencies = ["foo"]\n'
            "[tool.nab]\n"
            'mode = "universal"\n'
            'uploaded-prior-to = "2026-05-01T00:00:00Z"\n'
            "[tool.nab.matrix]\n"
            'python = "==3.11"\n'
            f"platforms = {json.dumps(platforms)}\n"
            f'[[tool.nab.indexes]]\nname = "fixture"\nurl = "{index_url}/"\n',
        )

    def _lock_against_a_refused_listing(
        self, pyproject: Path, *, verbose: bool = False
    ) -> None:
        """Run a real resolve over one wheel uploaded after the cutoff."""
        run_cli(
            *(("-v",) if verbose else ()),
            "lock",
            str(pyproject),
            "--no-cache",
            "--no-progress",
            "--format",
            "requirements-without-hashes",
            "--output",
            "-",
            status=1,
        )

    def test_a_diagnostics_line_reaches_stderr(
        self,
        hermetic_roots: Path,
        directory_index: tuple[Path, str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A one-target failure prints the cause and the setting that lifts it."""
        self._lock_against_a_refused_listing(
            self._cutoff_refused(hermetic_roots, directory_index, "linux_x86_64")
        )

        assert capsys.readouterr().err.endswith(
            "\nDiagnostics: (-v for detail)\n"
            "  - foo: uploaded-prior-to excluded every file\n"
            '    try: set packages."foo".uploaded-prior-to = false\n'
        )

    def test_the_verbose_level_keeps_the_action_and_adds_evidence(
        self,
        hermetic_roots: Path,
        directory_index: tuple[Path, str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """``-v`` keeps the line and prints the clauses and context under it."""
        self._lock_against_a_refused_listing(
            self._cutoff_refused(hermetic_roots, directory_index, "linux_x86_64"),
            verbose=True,
        )

        assert capsys.readouterr().err.endswith(
            "\nDiagnostics:\n"
            "  - foo: uploaded-prior-to excluded every file\n"
            "    the uploaded-prior-to cutoff 2026-05-01T00:00:00+00:00 excluded"
            " 1 file uploaded at 2030-01-01T00:00:00Z (1.0)\n"
            "    the files nab read hold no sdist to build from\n"
            '    try: set packages."foo".uploaded-prior-to = false\n'
            "         The project-wide uploaded-prior-to setting rejected these files.\n"
        )

    def test_a_diagnostics_line_survives_the_per_tuple_block(
        self,
        hermetic_roots: Path,
        directory_index: tuple[Path, str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A matrix failure keeps each suggestion indented under its package."""
        self._lock_against_a_refused_listing(
            self._cutoff_refused(
                hermetic_roots, directory_index, "linux_x86_64", "windows_amd64"
            )
        )

        err = capsys.readouterr().err
        assert "# py311-linux_x86_64: FAILED" in err
        assert "#   Diagnostics:" in err
        assert ("#     - foo: uploaded-prior-to excluded every file") in err
        assert '#       try: set packages."foo".uploaded-prior-to = false' in err

    def test_the_verbose_level_reaches_the_per_tuple_block(
        self,
        hermetic_roots: Path,
        directory_index: tuple[Path, str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A matrix block deepens at ``-v`` the way the single-target one does."""
        self._lock_against_a_refused_listing(
            self._cutoff_refused(
                hermetic_roots, directory_index, "linux_x86_64", "windows_amd64"
            ),
            verbose=True,
        )

        err = capsys.readouterr().err

        assert (
            "#       the uploaded-prior-to cutoff 2026-05-01T00:00:00+00:00"
            " excluded 1 file uploaded at 2030-01-01T00:00:00Z (1.0)"
        ) in err
        assert ('#       try: set packages."foo".uploaded-prior-to = false') in err
        assert (
            "#            The project-wide uploaded-prior-to setting rejected these files."
        ) in err

    def test_template_writes_one_file_per_tuple(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Each file holds its own tuple's pins, and its summary line names it."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "constraints-{python_version}.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=multi_tuple_universal_result(),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)

        py311 = tmp_path / "constraints-3.11.txt"
        py312 = tmp_path / "constraints-3.12.txt"
        assert py311.read_text() == "bar==2.0\nfoo==1.0\n"
        assert py312.read_text() == "foo==1.0\n"
        assert not (tmp_path / "constraints-{python_version}.txt").exists()

        err = capsys.readouterr().err
        assert f"Wrote {py311} (2 packages, tuple py311-linux_x86_64)" in err
        assert f"Wrote {py312} (1 package, tuple py312-linux_x86_64)" in err

    def test_template_with_platform_id(self, tmp_path: Path) -> None:
        """``{platform_id}`` is also a valid template variable."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "constraints-{python_version}-{platform_id}.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=multi_tuple_universal_result(),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        py311 = tmp_path / "constraints-3.11-linux_x86_64.txt"
        py312 = tmp_path / "constraints-3.12-linux_x86_64.txt"
        assert py311.read_text() == "bar==2.0\nfoo==1.0\n"
        assert py312.read_text() == "foo==1.0\n"

    def test_template_with_hashes(self, tmp_path: Path) -> None:
        """With hashes, each file still pins only its own tuple."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=multi_tuple_universal_result(),
        ):
            lock(pyproject, format="requirements", output=out)

        py311_text = (tmp_path / "req-3.11.txt").read_text()
        assert "foo==1.0" in py311_text
        assert "bar==2.0" in py311_text
        assert "--hash=sha256:" in py311_text

        py312_text = (tmp_path / "req-3.12.txt").read_text()
        assert "foo==1.0" in py312_text
        assert "bar==" not in py312_text

    def test_multi_tuple_without_template_errors(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Multiple tuples + plain --output fails with a clear message.

        The two tuples differ only in their Python, so the remedy names
        ``{python_version}`` and not the variables that would add nothing.
        """
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=multi_tuple_universal_result(),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err
        assert "produced 2 tuples" in err
        assert "{python_version}" in err
        assert "{platform_id}" not in err
        # No partial output written.
        assert not out.exists()

    @pytest.mark.parametrize("later_version", ["1.0", "2.0"])
    def test_micro_slices_share_only_identical_requirements(
        self, tmp_path: Path, later_version: str
    ) -> None:
        pyproject = make_universal_pyproject(tmp_path)
        target = make_target("3.12")
        early = target.with_micro_slice("3.12.0", ('python_full_version < "3.12.4"',))
        late = target.with_micro_slice("3.12.4", ('python_full_version >= "3.12.4"',))
        result = ResolveResult(
            targets=(early, late),
            target_results=[
                resolved_target_result(early, {"foo": V("1.0")}),
                resolved_target_result(late, {"foo": V(later_version)}),
            ],
        )
        template = tmp_path / "constraints-{python_version}.txt"
        output = tmp_path / "constraints-3.12.txt"

        with patch("nab._resolve.resolve_for_targets", return_value=result):
            if later_version == "1.0":
                lock(pyproject, format="requirements-without-hashes", output=template)
                assert output.read_text() == "foo==1.0\n"
            else:
                with pytest.raises(SystemExit, match="1"):
                    lock(
                        pyproject, format="requirements-without-hashes", output=template
                    )
                assert not output.exists()

    def test_partial_template_collision_errors(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A template missing ``{platform_id}`` on a multi-platform matrix exits 1."""
        tuples = tuple(
            make_target(platform_id=platform_id)
            for platform_id in ("linux_x86_64", "windows_amd64")
        )
        result = ResolveResult(
            targets=tuples,
            target_results=[
                resolved_target_result(tup, {"foo": V("1.0")}) for tup in tuples
            ],
        )
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "constraints-{python_version}.txt"
        with (
            patch("nab._resolve.resolve_for_targets", return_value=result),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err
        assert "both map to" in err
        assert "{platform_id}" in err
        assert not (tmp_path / "constraints-3.11.txt").exists()

    def test_platform_directories_leading_to_one_file_are_refused(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        project = make_pyproject(
            tmp_path,
            '[project]\ndependencies = []\n[tool.nab]\nmode = "universal"\n'
            '[tool.nab.matrix]\npython = "==3.12"\n'
            'platforms = ["linux_x86_64", "windows_amd64"]\n',
        )
        for directory in ("linux_x86_64", "windows_amd64"):
            (tmp_path / directory).mkdir()
        destination = tmp_path / "requirements.txt"
        destination.write_text("previous pins\n", encoding="utf-8")
        template = tmp_path / "{platform_id}" / ".." / destination.name

        with pytest.raises(SystemExit, match="1"):
            lock(
                project,
                offline=True,
                format="requirements-without-hashes",
                output=template,
            )

        assert destination.read_text(encoding="utf-8") == "previous pins\n"
        assert "put {platform_id} in the filename" in capsys.readouterr().err

    def test_template_unknown_placeholder_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A stray placeholder in --output exits 1 instead of a traceback."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}-{foo}.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=universal_result(success=True),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err
        assert "unknown template placeholder" in err
        assert "{foo}" in err

    def test_template_malformed_braces_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An unbalanced brace in --output exits 1 instead of a traceback."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}-{.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=universal_result(success=True),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        assert "not a valid template" in capsys.readouterr().err

    def test_template_invalid_format_spec_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A bad format spec on a tuple var exits 1 instead of a raw ValueError."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}-{platform_id:d}.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=universal_result(success=True),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        assert "not a valid template" in capsys.readouterr().err
        assert not (tmp_path / "req-3.11-linux_x86_64.txt").exists()

    def test_template_conversion_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A ``!r`` conversion exits 1 instead of writing a quoted filename."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "req-{platform_id}-{python_version!r}.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=universal_result(success=True),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        assert "not a valid template" in capsys.readouterr().err
        assert list(tmp_path.glob("req-*.txt")) == []

    def test_template_with_one_tuple_writes_one_file(self, tmp_path: Path) -> None:
        """A template with a single-tuple matrix still works."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "constraints-{python_version}.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=universal_result(success=True),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        assert (tmp_path / "constraints-3.11.txt").read_text().strip() == "foo==1.0"

    def test_template_with_selection_writes_one_file_per_fork(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``{selection}`` in --output gives each conflict fork its own pins."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "req-{selection}.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_forked_universal_result(),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)

        cpu = tmp_path / "req-extra-cpu.txt"
        gpu = tmp_path / "req-extra-gpu.txt"
        assert cpu.read_text() == "bar==2.0\nfoo==1.0\n"
        assert gpu.read_text() == "foo==1.0\n"

        err = capsys.readouterr().err
        assert f"Wrote {cpu} (2 packages, tuple py311-linux_x86_64-extra-cpu)" in err
        assert f"Wrote {gpu} (1 package, tuple py311-linux_x86_64-extra-gpu)" in err

    def test_forked_collision_points_at_selection(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Two forks of one tuple collide; the message names ``{selection}``."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}-{platform_id}.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_forked_universal_result(),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err
        assert "both map to" in err
        assert "{selection}" in err
        assert not (tmp_path / "req-3.11-linux_x86_64.txt").exists()

    def test_forked_plain_output_points_at_selection(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A plain --output over a forked resolve names ``{selection}`` only."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_forked_universal_result(),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err
        assert "2 tuples" in err
        assert "{selection}" in err
        assert "{python_version}" not in err
        assert not out.exists()

    def test_collision_with_no_variable_to_add_says_so(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Tuples differing only in a knob no variable names cannot be written.

        A musl and a glibc target share one ``platform_id`` and one
        ``python_version``, so no template can tell them apart.
        """
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}-{platform_id}-{selection}.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_two_libc_universal_result(),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err
        assert "both map to" in err
        assert "tells them apart" in err
        assert list(tmp_path.glob("req-*.txt")) == []

    def test_plain_output_with_no_variable_to_add_says_so(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A plain --output over indistinguishable tuples says no variable helps."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_two_libc_universal_result(),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err
        assert "tells them apart" in err
        assert not out.exists()

    def test_plain_output_offers_no_template_that_would_collide(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A variable that varies but leaves a collision is not offered as a fix."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_two_implementation_universal_result(),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err

        assert "4 tuples" in err
        assert "tells them apart" in err
        assert "try: emit pylock output instead" in err
        assert "{python_version}" not in err
        assert not out.exists()

    def test_collision_offers_no_template_that_would_collide(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A variable that separates the colliding pair only is not offered."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "req-{platform_id}.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_mixed_implementation_universal_result(),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err

        assert "both map to" in err
        assert "tells them apart" in err
        assert "try: emit pylock output instead" in err
        assert "{python_version}" not in err
        assert list(tmp_path.glob("req-*.txt")) == []

    def test_template_missing_hash_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A MissingHashError during a per-tuple write surfaces as exit 1."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=universal_result(success=True),
            ),
            patch(
                "nab._commands.lock.write_requirements_with_hashes",
                side_effect=MissingHashError("no hash"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements", output=out)
        assert "cannot lock" in capsys.readouterr().err

    def test_template_missing_hash_writes_no_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A refusal on the second tuple leaves the first tuple's file alone.

        The hashless pin is reachable only from the 3.12 tuple, so the run
        must refuse before req-3.11.txt has been rewritten.
        """
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}.txt"
        first = tmp_path / "req-3.11.txt"
        first.write_text("stale==0.1\n")
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_late_hashless_universal_result(),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements", output=out)
        err = capsys.readouterr().err
        assert "no acceptable hash" in err
        assert "Wrote" not in err
        assert first.read_text() == "stale==0.1\n"
        assert not (tmp_path / "req-3.12.txt").exists()

    @pytest.mark.skipif(os.name == "nt", reason="POSIX filename limits")
    def test_template_accepts_filenames_at_the_filesystem_limit(
        self, tmp_path: Path
    ) -> None:
        pyproject = make_universal_pyproject(tmp_path)
        maximum = os.pathconf(tmp_path, "PC_NAME_MAX")
        if maximum == -1:
            pytest.skip("filesystem has no fixed filename limit")
        prefix = "x" * (maximum - len("3.11.txt"))
        template = tmp_path / (prefix + "{python_version}.txt")
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=multi_tuple_universal_result(),
        ):
            lock(pyproject, format="requirements-without-hashes", output=template)

        for python in ("3.11", "3.12"):
            assert (tmp_path / f"{prefix}{python}.txt").is_file()

    def test_template_unwritable_path_writes_no_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An unwritable path on the second tuple leaves the first alone.

        A directory sits where req-3.12.txt would go, so the first tuple's
        file keeps its contents and no stage is left behind.
        """
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}.txt"
        first = tmp_path / "req-3.11.txt"
        first.write_text("stale==0.1\n")
        (tmp_path / "req-3.12.txt").mkdir()
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=multi_tuple_universal_result(),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err
        assert "cannot write output" in err
        assert "Wrote" not in err
        assert first.read_text() == "stale==0.1\n"
        assert not list(tmp_path.glob("*.tmp"))

    def test_template_stages_are_discarded_on_interrupt(
        self,
        hermetic_roots: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Interrupting the second staged write preserves both destinations."""
        pyproject = make_pyproject(
            hermetic_roots,
            '[project]\nname = "demo"\nversion = "1.0"\ndependencies = []\n'
            '[tool.nab]\nmode = "universal"\n'
            '[tool.nab.matrix]\npython = ">=3.11,<3.13"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        destinations = [
            hermetic_roots / f"requirements-{version}.txt"
            for version in ("3.11", "3.12")
        ]
        for path in destinations:
            path.write_text("previous generation\n")

        stages: list[Path] = []
        real_write_text = Path.write_text

        def interrupt_second_stage(
            path: Path,
            text: str,
            encoding: str | None = None,
            errors: str | None = None,
            newline: str | None = None,
        ) -> int:
            """Interrupt after two stage files have been written and closed."""
            written = real_write_text(
                path, text, encoding=encoding, errors=errors, newline=newline
            )
            if path.parent == hermetic_roots and path.suffix == ".tmp":
                stages.append(path)
                if len(stages) == 2:
                    raise KeyboardInterrupt
            return written

        monkeypatch.setattr(Path, "write_text", interrupt_second_stage)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=multi_tuple_universal_result(),
        ):
            lock_cli(
                str(pyproject),
                "--offline",
                "--no-cache",
                "--http-backend",
                "urllib3",
                "--format",
                "requirements-without-hashes",
                "--output",
                str(hermetic_roots / "requirements-{python_version}.txt"),
                status=130,
            )

        assert len(stages) == 2
        assert [path.read_text() for path in destinations] == [
            "previous generation\n",
            "previous generation\n",
        ]
        assert not list(hermetic_roots.glob("*.tmp"))

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "error: interrupted" in captured.err
        assert "Wrote" not in captured.err

    @pytest.mark.parametrize("error", [KeyboardInterrupt, OSError])
    def test_template_stages_are_discarded_when_close_fails(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        error: type[BaseException],
    ) -> None:
        """A failure closing the second stage removes both temporary files."""
        destinations = [tmp_path / f"req-{version}.txt" for version in ("3.11", "3.12")]
        for path in destinations:
            path.write_text("previous generation\n")
        rendered = [
            _RenderedFile(path, version, "demo==1.0\n", 1)
            for path, version in zip(destinations, ("3.11", "3.12"), strict=True)
        ]

        closed_fds: list[int] = []
        real_close = os.close

        def fail_second_close(fd: int) -> None:
            real_close(fd)
            closed_fds.append(fd)
            if len(closed_fds) == 2:
                raise error

        monkeypatch.setattr("nab._commands.lock.os.close", fail_second_close)
        with pytest.raises(error):
            _write_requirements_files(rendered)

        assert len(closed_fds) == 2
        assert [path.read_text() for path in destinations] == [
            "previous generation\n",
            "previous generation\n",
        ]
        assert not list(tmp_path.glob("*.tmp"))

    @pytest.mark.parametrize("error", [PermissionError, KeyboardInterrupt])
    def test_failed_replacement_discards_unpublished_stages(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        error: type[BaseException],
    ) -> None:
        paths = [tmp_path / f"req-{number}.txt" for number in range(3)]
        for path in paths:
            path.write_text("previous\n")
        files = [
            _RenderedFile(path, str(number), f"pkg=={number}\n", 1)
            for number, path in enumerate(paths)
        ]
        replace = Path.replace

        def refuse_middle(source: Path, target: Path) -> Path:
            if target == paths[1]:
                raise error

            return replace(source, target)

        with monkeypatch.context() as patcher:
            patcher.setattr(Path, "replace", refuse_middle)
            with pytest.raises(error):
                _write_requirements_files(files)

        assert [path.read_text() for path in paths] == [
            "pkg==0\n",
            "previous\n",
            "previous\n",
        ]
        assert not list(tmp_path.glob("*.tmp"))

        _write_requirements_files(files)
        assert [path.read_text() for path in paths] == [item.text for item in files]

    def test_template_files_keep_the_permissions_a_write_would_give(
        self, tmp_path: Path
    ) -> None:
        """Staged files carry the mode a direct write would have left."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}.txt"
        first = tmp_path / "req-3.11.txt"
        first.write_text("stale==0.1\n")
        before = stat.S_IMODE(first.stat().st_mode)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=multi_tuple_universal_result(),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        assert first.read_text() == "bar==2.0\nfoo==1.0\n"
        assert stat.S_IMODE(first.stat().st_mode) == before
        fresh = stat.S_IMODE((tmp_path / "req-3.12.txt").stat().st_mode)
        assert fresh == before

    def test_failed_tuples_are_skipped_in_template_emit(self, tmp_path: Path) -> None:
        """Only successful tuples produce a file."""
        pyproject = make_universal_pyproject(tmp_path)
        # Build a mixed matrix: 3.11 succeeds, 3.12 fails.
        good_tup = make_target()
        bad_tup = make_target("3.12")
        mixed = ResolveResult(
            targets=(good_tup, bad_tup),
            target_results=[
                resolved_target_result(good_tup, {"foo": V("1.0")}),
                failed_target_result(bad_tup, ResolutionError("boom")),
            ],
        )
        out = tmp_path / "constraints-{python_version}.txt"
        with (
            patch("nab._resolve.resolve_for_targets", return_value=mixed),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        # A failed result triggers the stdout-block emit path, so neither
        # file is written.
        assert not (tmp_path / "constraints-3.11.txt").exists()
        assert not (tmp_path / "constraints-3.12.txt").exists()
