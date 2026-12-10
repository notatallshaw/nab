from __future__ import annotations

import contextlib
import sys
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from unittest.mock import patch

import pytest
import tomli
from packaging.pylock import Pylock

from nab._commands.download import download
from nab._commands.lock import (
    lock,
)
from nab._resolve import (
    resolve_project_selection,
)
from nab._run import default_cache_dir
from nab.cli import run
from nab_project.download import DownloadResult
from nab_project.resolve import (
    ResolveResult,
    resolve_for_targets,
)
from nab_provider.targets.environment import (
    host_environment,
)
from nab_provider.targets.model import (
    ResolveTarget,
)
from nab_provider.testing import FakeFetchPort, make_metadata, make_wheel
from nab_test_support.coordinator import make_coordinator

from .._local_artifacts import make_wheel_archive, publish_artifacts
from .support import (
    V,
    lock_cli,
    make_pylock_with_groups,
    make_pyproject,
    make_universal_pyproject,
    resolved_target_result,
    stub_resolve_result,
)


def _python_compatibility_coordinator() -> FakeFetchPort:
    """Offer Python-specific releases with matching transitive dependencies."""
    listings = {
        "foo": [
            make_wheel(
                version,
                package="foo",
                requires_python=requires_python,
                hashes=(("sha256", "a" * 64),),
            )
            for version, requires_python in (
                ("2.0", ">=3.12"),
                ("1.0", ">=3.10,<3.12"),
            )
        ],
        "leaf": [
            make_wheel(version, package="leaf", hashes=(("sha256", "b" * 64),))
            for version in ("2.0", "1.0")
        ],
    }

    metadata = {}
    for name, wheels in listings.items():
        for wheel in wheels:
            dependencies = (f"leaf=={wheel.version}",) if name == "foo" else ()
            metadata[wheel.metadata_url] = make_metadata(
                name,
                str(wheel.version),
                *dependencies,
                requires_python=wheel.requires_python,
            )

    return make_coordinator(listings=listings, metadata_by_url=metadata)


class TestPythonFlag:
    """``--python`` retargets the resolve for one run."""

    def test_threads_the_python_version_to_the_resolver(
        self, hermetic_roots: Path
    ) -> None:
        pyproject = make_pyproject(
            hermetic_roots,
            '[project]\ndependencies = ["foo"]\n[tool.nab]\nbuild-policy = "never"\n',
        )
        out = hermetic_roots / "pylock.toml"
        with (
            patch(
                "nab_project.resolve.FetchCoordinator",
                return_value=contextlib.nullcontext(
                    _python_compatibility_coordinator()
                ),
            ),
            patch(
                "nab._resolve.resolve_for_targets", wraps=resolve_for_targets
            ) as mock_resolve,
        ):
            lock(pyproject, output=out, python="3.11", offline=True, cache=False)

        (target,) = mock_resolve.call_args.kwargs["targets"]
        assert target.python_version == "3.11"

        pylock = Pylock.from_dict(tomli.loads(out.read_text()))
        assert {package.name: str(package.version) for package in pylock.packages} == {
            "foo": "1.0",
            "leaf": "1.0",
        }
        assert {
            package.name: [wheel.url for wheel in package.wheels]
            for package in pylock.packages
        } == {
            name: [f"https://example.com/{name}-1.0-py3-none-any.whl"]
            for name in ("foo", "leaf")
        }

    def test_absent_flag_leaves_the_host_target(self, hermetic_roots: Path) -> None:
        pyproject = make_pyproject(
            hermetic_roots,
            '[project]\ndependencies = ["foo"]\n[tool.nab]\nbuild-policy = "never"\n',
        )
        out = hermetic_roots / "pylock.toml"
        with (
            patch(
                "nab_project.resolve.FetchCoordinator",
                return_value=contextlib.nullcontext(
                    _python_compatibility_coordinator()
                ),
            ),
            patch(
                "nab._resolve.resolve_for_targets", wraps=resolve_for_targets
            ) as mock_resolve,
        ):
            lock(pyproject, output=out, offline=True, cache=False)

        assert mock_resolve.call_args.kwargs["targets"] == (ResolveTarget.for_host(),)

        version = "2.0" if sys.version_info >= (3, 12) else "1.0"
        pylock = Pylock.from_dict(tomli.loads(out.read_text()))
        assert {package.name: str(package.version) for package in pylock.packages} == {
            "foo": version,
            "leaf": version,
        }
        assert {
            package.name: [wheel.url for wheel in package.wheels]
            for package in pylock.packages
        } == {
            name: [f"https://example.com/{name}-{version}-py3-none-any.whl"]
            for name in ("foo", "leaf")
        }

    def test_python_flag_keeps_the_declared_machine(self, hermetic_roots: Path) -> None:
        wheels = hermetic_roots / "wheels"
        archive = make_wheel_archive(
            "foo", "1", make_metadata("foo", "1"), "py3-none-any"
        )
        publish_artifacts(wheels, "foo", {"foo-1-py3-none-any.whl": archive})
        pyproject = make_pyproject(
            hermetic_roots,
            '[project]\nname = "app"\nversion = "1"\n'
            """dependencies = ['foo; sys_platform == "darwin" and platform_machine == "arm64" """
            """and platform_release == "23.1.0" and python_version == "3.11"']\n"""
            "[tool.nab.environment]\n"
            'python = "3.12"\n'
            'platform = { id = "macos_arm64", platform-release = "23.1.0" }\n'
            f'[[tool.nab.indexes]]\nname = "wheels"\nurl = "{wheels.as_uri()}"\n',
        )
        out = hermetic_roots / "pylock.toml"

        lock_cli(
            str(pyproject),
            "--output",
            str(out),
            "--python",
            "3.11",
            "--offline",
            "--no-cache",
        )

        pylock = Pylock.from_dict(tomli.loads(out.read_text(encoding="utf-8")))
        assert {package.name: str(package.version) for package in pylock.packages} == {
            "foo": "1"
        }

    @pytest.mark.parametrize("file", ["pyproject.toml", "nab.toml"])
    def test_retired_marker_environment_is_rejected(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str], file: str
    ) -> None:
        project = '[project]\nname = "app"\nversion = "1"\ndependencies = []\n'
        pyproject = make_pyproject(hermetic_roots, project)
        overlay = 'marker-environment]\npython_version = "3.12"\n'
        if file == "pyproject.toml":
            pyproject.write_text(project + "[tool.nab." + overlay, encoding="utf-8")
        else:
            (hermetic_roots / file).write_text("[" + overlay, encoding="utf-8")

        output = hermetic_roots / "pylock.toml"
        lock_cli(str(pyproject), "--output", str(output), "--offline", status=1)

        assert not output.exists()
        assert "'marker-environment'" in capsys.readouterr().err

    def test_invalid_value_is_a_flag_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A bad value names the flag; there is no [tool.nab] table to fix."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(pyproject, output=out, python="3.12.x")
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert (
            "error: --python must be a version like '3.12' or '3.12.4',"
            " got '3.12.x'" in err
        )
        assert "[tool.nab]" not in err
        assert not out.exists()

    @pytest.mark.parametrize("value", ["1!3.12", "3.12.post1", "3.12.0.1"])
    @pytest.mark.parametrize("locked", [False, True])
    def test_unsupported_python_is_a_flag_error(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        value: str,
        *,
        locked: bool,
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(pyproject, output=out, python=value, reproduce=locked)
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "--python" in err
        assert value in err
        assert "without an epoch" in err
        assert not out.exists()

    def test_download_invalid_value_is_a_flag_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        with pytest.raises(SystemExit) as exc:
            download(pyproject, output=tmp_path / "wheels", python="3.12.x")
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "error: --python must be a version like" in err
        assert "[tool.nab]" not in err

    def test_rejected_in_universal_mode(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The matrix declares the python axis, so the flag has nowhere to land."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(pyproject, output=out, python="3.11")
        assert exc.value.code == 1
        assert "--python is not supported in universal mode" in capsys.readouterr().err
        assert not out.exists()

    def test_download_threads_the_python_version(self, tmp_path: Path) -> None:
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "wheels"
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
            ) as mock_resolve,
            patch(
                "nab._commands.download.download_lock",
                return_value=DownloadResult(written=(out / "x.whl",), skipped=()),
            ),
        ):
            download(pyproject, output=out, python="3.11")

        (target,) = mock_resolve.call_args.kwargs["targets"]
        assert target.python_version == "3.11"

    def test_retargets_a_free_threaded_platform_onto_a_new_python(
        self, hermetic_roots: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--python`` retargets the free-threaded platform before validation."""
        env = {**host_environment(), "python_full_version": "3.12.11"}
        monkeypatch.setattr("nab.config.model.host_environment", lambda: env)

        pyproject = make_pyproject(
            hermetic_roots,
            '[project]\ndependencies = ["foo"]\n'
            '[tool.nab]\nbuild-policy = "never"\n'
            "[tool.nab.environment]\n"
            'platform = { id = "linux_x86_64", free-threaded = true }\n',
        )
        out = hermetic_roots / "pylock.toml"

        listings = {
            "foo": [
                make_wheel(
                    version,
                    package="foo",
                    tag=tag,
                    hashes=(("sha256", "a" * 64),),
                )
                for version, tag in (
                    ("2.0", "cp314-cp314-manylinux_2_28_x86_64"),
                    ("1.0", "cp314-cp314t-manylinux_2_28_x86_64"),
                )
            ],
            "leaf": [
                make_wheel(version, package="leaf", hashes=(("sha256", "b" * 64),))
                for version in ("2.0", "1.0")
            ],
        }

        metadata = {}
        for name, wheels in listings.items():
            for wheel in wheels:
                dependencies = (f"leaf=={wheel.version}",) if name == "foo" else ()
                metadata[wheel.metadata_url] = make_metadata(
                    name, str(wheel.version), *dependencies
                )

        with (
            patch(
                "nab_project.resolve.FetchCoordinator",
                return_value=contextlib.nullcontext(
                    make_coordinator(listings=listings, metadata_by_url=metadata)
                ),
            ),
            patch(
                "nab._resolve.resolve_for_targets", wraps=resolve_for_targets
            ) as mock_resolve,
        ):
            lock(pyproject, output=out, python="3.14", offline=True, cache=False)

        (target,) = mock_resolve.call_args.kwargs["targets"]
        assert target.python_version == "3.14"

        pylock = Pylock.from_dict(tomli.loads(out.read_text()))
        assert {package.name: str(package.version) for package in pylock.packages} == {
            "foo": "1.0",
            "leaf": "1.0",
        }

        assert {
            package.name: [wheel.url for wheel in package.wheels]
            for package in pylock.packages
        } == {
            "foo": [
                "https://example.com/foo-1.0-cp314-cp314t-manylinux_2_28_x86_64.whl"
            ],
            "leaf": ["https://example.com/leaf-1.0-py3-none-any.whl"],
        }

    def test_rejected_beside_a_cli_matrix(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A matrix set by the flags is universal mode too, file or no file."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(
                pyproject,
                output=out,
                python="3.12",
                project_mode="universal",
                project_matrix_python="==3.11",
                project_matrix_platforms=("linux_x86_64",),
            )
        assert exc.value.code == 1
        assert "--python is not supported in universal mode" in capsys.readouterr().err
        assert not out.exists()

    def test_the_short_form_and_the_long_form_agree(self, tmp_path: Path) -> None:
        """One path and one resulting configuration, whichever flag was typed."""
        pyproject = make_pyproject(tmp_path)

        seen = []
        for keywords in (
            {"python": "3.11"},
            {"project_environment_python": "3.11"},
        ):
            with patch(
                "nab._resolve.resolve_for_targets",
                return_value=stub_resolve_result(),
            ) as mock_resolve:
                lock(pyproject, output=tmp_path / "pylock.toml", **keywords)
            seen.append(mock_resolve.call_args.kwargs)

        short, long = seen
        assert short["targets"] == long["targets"]
        assert short["inputs"] == long["inputs"]

    def test_writing_both_is_refused(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """--python and --project-environment-python together: the run refuses."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
            ) as mock_resolve,
            pytest.raises(SystemExit) as exc,
        ):
            lock(
                pyproject,
                output=out,
                python="3.12",
                project_environment_python="3.12",
            )

        assert exc.value.code == 1
        assert (
            "error: --python and --project-environment-python both set the"
            " python axis\n    try: pass one of them" in capsys.readouterr().err
        )
        assert not out.exists()

        mock_resolve.assert_not_called()

    def test_the_python_flag_is_recorded_and_noticed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The flag changes the resolved set, so it is a recorded project override."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ):
            lock(pyproject, output=out, python="3.12")

        assert "--python -> 3.12" in capsys.readouterr().err
        block = tomli.loads(out.read_text())["tool"]["nab"]
        assert block["cli-project-overrides"] == ["--python=3.12"]

    def test_download_rejects_it_in_universal_mode(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_universal_pyproject(tmp_path)
        with pytest.raises(SystemExit) as exc:
            download(pyproject, output=tmp_path / "wheels", python="3.11")
        assert exc.value.code == 1
        assert "--python is not supported in universal mode" in capsys.readouterr().err


class TestProjectFlagErrors:
    """A bad ``--project-*`` value reads as a flag error, not a table one.

    These overrides fold through the same ``[tool.nab]`` parse the file
    uses. The error names the flag because the project may lack the
    ``[tool.nab]`` table.
    """

    def test_requires_python_bad_value_names_the_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(pyproject, output=out, project_requires_python="@@@")
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert (
            "error: --project-requires-python must be a PEP 440 specifier,"
            " got '@@@'" in err
        )
        assert "[tool.nab]" not in err
        assert not out.exists()

    def test_uploaded_prior_to_bad_value_names_the_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(pyproject, output=out, project_uploaded_prior_to="not-a-date")
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "error: --project-uploaded-prior-to must be an" in err
        assert "[tool.nab]" not in err
        assert not out.exists()

    def test_constraint_bad_value_names_the_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(pyproject, output=out, project_constraint=("this is not pep508 !!!",))
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "error: --project-constraint[0] is not a valid requirement" in err
        assert "[tool.nab]" not in err
        assert not out.exists()

    def test_requires_python_digit_run_past_int_limit_names_the_flag(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        oversized_integer: str,
    ) -> None:
        # Version() raises a bare ValueError for a digit run past CPython's
        # int limit, so the flag parse must reject it like any bad value.
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(
                pyproject,
                output=out,
                project_requires_python=">=3." + oversized_integer,
            )
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "error: --project-requires-python must be a PEP 440 specifier" in err
        assert "[tool.nab]" not in err
        assert not out.exists()

    def test_download_requires_python_bad_value_names_the_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        with pytest.raises(SystemExit) as exc:
            download(
                pyproject, output=tmp_path / "wheels", project_requires_python="@@@"
            )
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "error: --project-requires-python must be a" in err
        assert "[tool.nab]" not in err

    def test_download_build_group_bad_value_names_the_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``--project-build-group`` reaches the registry from this command too."""
        pyproject = make_pyproject(tmp_path)
        with pytest.raises(SystemExit) as exc:
            download(pyproject, output=tmp_path / "wheels", project_build_group="-no-")
        assert exc.value.code == 1
        assert "error: --project-build-group '-no-'" in capsys.readouterr().err

    def test_an_unknown_platform_knob_names_the_flag_family(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A table key has no flag of its own, so the family label is the ``where``."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(
                pyproject,
                output=out,
                project_mode="universal",
                project_matrix_python="==3.11",
                project_matrix_platforms=("linux_x86_64", "libcc=musl"),
            )
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert (
            "error: --project-matrix-*.platforms[0] has unknown keys: ['libcc']" in err
        )
        assert "[tool.nab]" not in err
        assert not out.exists()

    def test_a_partial_cli_matrix_exits_naming_the_missing_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The project declares no matrix table, so the fold refuses the lone flag."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(
                pyproject,
                output=out,
                project_mode="universal",
                project_matrix_platforms=("linux_x86_64",),
            )

        assert exc.value.code == 1
        assert (
            "error: --project-matrix-platforms is set but"
            " --project-matrix-python is not;" in capsys.readouterr().err
        )
        assert not out.exists()

    def test_an_unreadable_table_token_exits_naming_its_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The tokens are read before any file is, so the flag is what is named."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(
                pyproject,
                output=out,
                project_environment_platform=("runs-on-macos=14.0",),
            )

        assert exc.value.code == 1
        assert (
            "error: --project-environment-platform reads 'runs-on-macos=14.0'"
            " as a key on the item before it" in capsys.readouterr().err
        )
        assert not out.exists()

    def test_valid_override_threads_through(self, tmp_path: Path) -> None:
        """The value has to admit the host: the run plans its target first."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ) as mock_resolve:
            lock(pyproject, output=out, project_requires_python=">=3.10")

        assert mock_resolve.call_args.kwargs["inputs"].requires_python == ">=3.10"

    def test_a_bad_file_value_is_named_by_the_file_that_set_it(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """One wording, under the source: the file here, the flag above."""
        pyproject = make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n[tool.nab]\nrequires-python = "@@@"\n',
        )
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(pyproject, output=out)
        assert exc.value.code == 1
        err = capsys.readouterr().err

        assert f"error: {pyproject}: requires-python must be a PEP 440" in err


class TestTableFlagsEndToEnd:
    """A ``--project-<table>-<key>`` flag narrows the table the project declares."""

    _NARROW = (
        '[project]\ndependencies = ["foo"]\n'
        "[tool.nab]\n"
        'mode = "universal"\n'
        "[tool.nab.matrix]\n"
        'python = "==3.11"\n'
        'platforms = ["linux_x86_64", "macos_arm64"]\n'
    )

    @staticmethod
    def _resolve_the_targets(*_args: object, **kwargs: object) -> ResolveResult:
        """Resolve whatever targets the run planned, so the lock matches them."""
        targets = kwargs["targets"]
        assert isinstance(targets, tuple)
        return ResolveResult(
            targets=targets,
            target_results=[
                resolved_target_result(t, {"foo": V("1.0")}) for t in targets
            ],
        )

    def test_a_file_matrix_narrowed_by_one_flag_locks_that_platform(
        self, tmp_path: Path
    ) -> None:
        """The file already sets the mode, so the command line is one flag."""
        pyproject = make_pyproject(tmp_path, self._NARROW)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", side_effect=self._resolve_the_targets
        ) as mock_resolve:
            lock(pyproject, output=out, project_matrix_platforms=("macos_arm64",))

        assert [
            target.platform_id for target in mock_resolve.call_args.kwargs["targets"]
        ] == ["macos_arm64"]
        assert tomli.loads(out.read_text())["tool"]["nab"]["platforms"] == [
            "macos_arm64"
        ]

    def test_the_same_narrowing_works_for_download(self, tmp_path: Path) -> None:
        pyproject = make_pyproject(tmp_path, self._NARROW)
        out = tmp_path / "wheels"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=self._resolve_the_targets,
            ) as mock_resolve,
            patch(
                "nab._commands.download.download_lock",
                return_value=DownloadResult(written=(out / "x.whl",), skipped=()),
            ),
        ):
            download(pyproject, output=out, project_matrix_platforms=("macos_arm64",))

        assert [
            target.platform_id for target in mock_resolve.call_args.kwargs["targets"]
        ] == ["macos_arm64"]

    def test_an_environment_platform_flag_locks_a_declared_target(
        self, tmp_path: Path
    ) -> None:
        """One item, its knobs, and a declared machine the host is not."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", side_effect=self._resolve_the_targets
        ) as mock_resolve:
            lock(
                pyproject,
                output=out,
                project_environment_platform=("macos_arm64",),
                project_build_policy="never",
            )

        (target,) = mock_resolve.call_args.kwargs["targets"]
        assert target.marker_env["sys_platform"] == "darwin"
        block = tomli.loads(out.read_text())["tool"]["nab"]
        assert (
            "--project-environment-platform=macos_arm64"
            in block["cli-project-overrides"]
        )

    def test_the_locked_refresh_line_respells_a_table_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The tokens come back as typed, so the printed command re-runs."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(
                pyproject,
                output=out,
                reproduce=True,
                project_environment_platform=("macos_arm64", "runs-on-macos=14.0"),
                project_build_policy="never",
            )

        assert exc.value.code == 1
        assert (
            "--project-environment-platform macos_arm64 runs-on-macos=14.0"
            in capsys.readouterr().err
        )

    def test_the_refresh_line_carries_python_once(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``--python`` is a project override now, so nothing else emits it."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(pyproject, output=out, reproduce=True, python="3.12")

        assert exc.value.code == 1
        assert capsys.readouterr().err.count("--python 3.12") == 1


class TestConfigErrors:
    """Errors in [tool.nab] surface as exit 1 with a clear message."""

    def test_source_subdirectory_sibling_project_rejected(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        base = tmp_path / "base"
        outside = tmp_path / "source-root" / "demo"
        base.mkdir()
        outside.mkdir(parents=True)
        make_pyproject(
            base,
            '[project]\nname = "demo"\nversion = "1.0"\ndependencies = []\n',
        )
        make_pyproject(
            outside,
            '[project]\nname = "demo"\nversion = "2.0"\ndependencies = []\n',
        )

        project = tmp_path / "application"
        project.mkdir()
        pyproject = make_pyproject(
            project,
            '[project]\nname = "application"\nversion = "0"\n'
            'dependencies = ["demo==2.0"]\n'
            '[tool.nab]\nbuild-policy = "never"\n'
            '[[tool.nab.local-sources]]\nname = "demo"\npath = "../base"\n'
            'subdirectory = "../source-root/demo"\n',
        )
        output = project / "pylock.toml"

        lock_cli(
            str(pyproject), "--offline", "--no-cache", "--output", str(output), status=1
        )

        err = capsys.readouterr().err
        assert "../source-root/demo" in err
        assert "escapes the source tree" in err

        assert not output.exists()

    def test_invalid_config_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Bad TOML in [tool.nab] prints the parse error and exits 1."""
        pyproject = make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n'
            '[tool.nab]\ndist-policy = "wrong-value"\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject)
        assert "dist-policy must be one of" in capsys.readouterr().err

    def test_workspace_discovery_error_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A malformed workspace surfaces as exit 1 with a clear prefix."""
        # Workspace root with a glob in members; nab refuses globs.
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["pkg/*"]\n',
        )
        member_dir = tmp_path / "pkg" / "alpha"
        member_dir.mkdir(parents=True)
        member = member_dir / "pyproject.toml"
        member.write_text('[project]\nname = "alpha"\nversion = "0"\n')
        with pytest.raises(SystemExit, match="1"):
            lock(member)
        assert "workspace discovery error" in capsys.readouterr().err

    def test_symlink_loop_in_the_path_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A symlink loop makes the CLI exit 1 and report the project path."""
        (tmp_path / "loop").symlink_to("loop")
        pyproject = tmp_path / "loop" / "pyproject.toml"
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject)
        assert str(pyproject) in capsys.readouterr().err


class TestGroupAndExtraSelection:
    """Selection guards for ``--all-groups`` / ``--all-extras``.

    Tests cover the mutually-exclusive guards and the
    ``FileNotFoundError`` fallback when the pyproject is missing.
    Both surface through ``lock(...)`` so the exit-on-error path
    is exercised end-to-end.
    """

    def test_all_groups_with_explicit_groups_rejected(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, all_groups=True, groups=("dev",))
        assert "mutually exclusive" in capsys.readouterr().err

    def test_all_extras_with_explicit_extras_rejected(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, all_extras=True, extras=("test",))
        assert "mutually exclusive" in capsys.readouterr().err

    def test_all_groups_missing_file_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Exit 1 with a descriptive message if the pyproject vanished.

        ``--all-groups`` reads the file between the outer guard and
        the inner read; the helper guards against the race.
        """
        with pytest.raises(SystemExit, match="1"):
            resolve_project_selection(
                tmp_path / "missing.toml", groups=(), all_groups=True
            )
        assert "not found" in capsys.readouterr().err

    @pytest.mark.parametrize("command", ["lock", "download"])
    def test_all_extras_refuses_a_backend_defined_table(
        self,
        hermetic_roots: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        command: str,
    ) -> None:
        monkeypatch.chdir(hermetic_roots)
        project = hermetic_roots / "pyproject.toml"
        project.write_text(
            '[project]\nname="demo"\nversion="1"\ndynamic=["optional-dependencies"]\n',
            encoding="utf-8",
        )
        assert run((command, str(project), "--all-extras", "--offline")) == 1
        assert (
            "[project.optional-dependencies] is declared dynamic"
            in capsys.readouterr().err
        )

    def test_all_extras_missing_file_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Symmetric guard for ``--all-extras``."""
        with pytest.raises(SystemExit, match="1"):
            resolve_project_selection(
                tmp_path / "missing.toml", extras=(), all_extras=True
            )
        assert "not found" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "select",
        [
            pytest.param(
                lambda path: resolve_project_selection(
                    path, groups=(), all_groups=True
                ),
                id="all-groups",
            ),
            pytest.param(
                lambda path: resolve_project_selection(
                    path, extras=(), all_extras=True
                ),
                id="all-extras",
            ),
        ],
    )
    def test_selection_reports_an_unreadable_project(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        deny_access: Callable[[Path], AbstractContextManager[None]],
        select: Callable[[Path], tuple[tuple[str, ...], tuple[str, ...]]],
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        with deny_access(pyproject), pytest.raises(SystemExit, match="1"):
            select(pyproject)

        err = capsys.readouterr().err
        assert "cannot read" in err
        assert "Permission denied" in err

    def test_all_groups_on_a_pylock_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A lock passed as the project is named as one, not read for groups."""
        pylock = make_pylock_with_groups(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            resolve_project_selection(pylock, groups=(), all_groups=True)
        assert "is a PEP 751 lockfile" in capsys.readouterr().err

    def test_all_extras_on_a_pylock_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Symmetric guard for ``--all-extras`` on a lock."""
        pylock = make_pylock_with_groups(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            resolve_project_selection(pylock, extras=(), all_extras=True)
        assert "is a PEP 751 lockfile" in capsys.readouterr().err

    def test_all_groups_reads_defined_groups(self, tmp_path: Path) -> None:
        """Selection equals the keys of ``[dependency-groups]``.

        When the file exists and defines groups, ``--all-groups``
        expands to every key in the table.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            "[project]\nname = 'x'\n[dependency-groups]\ndev = []\nlint = []\n",
        )
        result = resolve_project_selection(pyproject, groups=(), all_groups=True)
        assert result == (("dev", "lint"), ())

    def test_all_extras_reads_defined_extras(self, tmp_path: Path) -> None:
        """Symmetric to ``--all-groups`` for optional-dependencies.

        ``--all-extras`` returns the union of keys in
        ``[project.optional-dependencies]``.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            "[project]\nname = 'x'\n"
            "[project.optional-dependencies]\ntest = []\nci = []\n",
        )
        result = resolve_project_selection(pyproject, extras=(), all_extras=True)
        assert result == ((), ("test", "ci"))

    def test_no_selection_skips_read(self, tmp_path: Path) -> None:
        assert resolve_project_selection(tmp_path / "missing.toml") == ((), ())

    @pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
    def test_groups_and_extras_share_one_read(
        self,
        record_parses: Callable[[], AbstractContextManager[list[str]]],
        tmp_path: Path,
        newline: str,
    ) -> None:
        body = newline.join(
            (
                "[project]",
                'name = "example"',
                "[project.optional-dependencies]",
                "docs = []",
                "[dependency-groups]",
                "test = []",
                "",
            )
        )
        path = tmp_path / "pyproject.toml"
        path.write_bytes(body.encode("utf-8"))

        with record_parses() as parsed:
            selection = resolve_project_selection(
                path, all_groups=True, all_extras=True
            )

        assert selection == (("test",), ("docs",))
        assert parsed.count(body) == 1

    def test_explicit_groups_returns_deduplicated(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            "[project]\nname = 'x'\n[dependency-groups]\ndev = []\nlint = []\n",
        )
        result = resolve_project_selection(
            pyproject, groups=("dev", "lint", "dev"), all_groups=False
        )
        assert result == (("dev", "lint"), ())

    def test_explicit_extras_returns_deduplicated(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            "[project]\nname = 'x'\n"
            "[project.optional-dependencies]\ntest = []\nci = []\n",
        )
        result = resolve_project_selection(
            pyproject, extras=("test", "ci", "test"), all_extras=False
        )
        assert result == ((), ("test", "ci"))

    def test_all_groups_non_table_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("dependency-groups = 'oops'\n[project]\nname = 'x'\n")
        with pytest.raises(SystemExit, match="1"):
            resolve_project_selection(pyproject, groups=(), all_groups=True)
        assert "[dependency-groups] must be a table" in capsys.readouterr().err

    def test_all_groups_malformed_toml_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("[project]\nname = 'x'\n[dependency-groups]\ndev = ['a'\n")
        with pytest.raises(SystemExit, match="1"):
            resolve_project_selection(pyproject, groups=(), all_groups=True)
        assert "is not valid TOML" in capsys.readouterr().err

    def test_all_groups_non_utf8_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_bytes(b"[project]\nname = '\xe9'\n[dependency-groups]\n")
        with pytest.raises(SystemExit, match="1"):
            resolve_project_selection(pyproject, groups=(), all_groups=True)
        assert "is not valid TOML" in capsys.readouterr().err

    def test_all_groups_oversized_integer_exits(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        oversized_integer: str,
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            f"[project]\nname = 'x'\n[tool.other]\ncount = {oversized_integer}\n"
        )
        with pytest.raises(SystemExit, match="1"):
            resolve_project_selection(pyproject, groups=(), all_groups=True)
        assert "is not valid TOML" in capsys.readouterr().err

    def test_all_extras_malformed_toml_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            "[project]\nname = 'x'\n[project.optional-dependencies]\ntest = ['a'\n"
        )
        with pytest.raises(SystemExit, match="1"):
            resolve_project_selection(pyproject, extras=(), all_extras=True)
        assert "is not valid TOML" in capsys.readouterr().err

    def test_all_extras_non_utf8_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_bytes(b"[project]\nname = '\xe9'\n")
        with pytest.raises(SystemExit, match="1"):
            resolve_project_selection(pyproject, extras=(), all_extras=True)
        assert "is not valid TOML" in capsys.readouterr().err

    def test_explicit_groups_non_table_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("dependency-groups = 'oops'\n[project]\nname = 'x'\n")
        with pytest.raises(SystemExit, match="1"):
            resolve_project_selection(pyproject, groups=("dev",), all_groups=False)
        assert "[dependency-groups] must be a table" in capsys.readouterr().err

    def test_all_extras_non_table_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("[project]\nname = 'x'\noptional-dependencies = 'oops'\n")
        with pytest.raises(SystemExit, match="1"):
            resolve_project_selection(pyproject, extras=(), all_extras=True)
        assert "[project.optional-dependencies] must be a table" in (
            capsys.readouterr().err
        )

    def test_explicit_extras_non_table_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("[project]\nname = 'x'\noptional-dependencies = 'oops'\n")
        with pytest.raises(SystemExit, match="1"):
            resolve_project_selection(pyproject, extras=("foo",), all_extras=False)
        assert "[project.optional-dependencies] must be a table" in (
            capsys.readouterr().err
        )


class TestCacheFlags:
    """Default cache location when the XDG variable is absent."""

    def test_default_cache_dir_falls_back_to_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Default falls back to ~/.cache/nab when XDG is unset."""
        monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
        monkeypatch.setattr("nab._run.Path.home", lambda: tmp_path)
        assert default_cache_dir() == tmp_path / ".cache" / "nab"
