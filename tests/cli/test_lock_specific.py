from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
import tomli
from packaging import markers as packaging_markers
from packaging.pylock import Pylock
from packaging.requirements import Requirement

from nab._commands.lock import (
    lock,
)
from nab.config.discovery import SourceRoots
from nab.config.model import plan_targets, read_pyproject_config
from nab_index.simple.local import LocalIndexClient, UnreadableLocalIndexError
from nab_project.fetch.coordinator import FetchCoordinator
from nab_project.lockfile.errors import (
    MissingHashError,
    MissingSdistError,
)
from nab_project.lockfile.model import (
    IndexPin,
    TargetLock,
    WheelArtifact,
)
from nab_project.resolve import (
    ResolveResult,
    TargetResult,
    resolve_for_targets,
)
from nab_provider.errors import ConfigError, HttpError
from nab_provider.provider import (
    InvalidUploadTimeError,
    MissingExtraError,
    ResolutionStrategy,
    SiblingMetadataDivergenceError,
)
from nab_provider.requirements.project import InvalidProjectRequirementError
from nab_provider.sources.vcs_admission import UnsupportedVcsError
from nab_provider.targets.environment import (
    host_environment,
)
from nab_provider.targets.model import (
    ResolveTarget,
)
from nab_provider.testing import FakeFetchPort, make_metadata, make_wheel
from nab_resolver.errors import ResolutionError
from nab_test_support import get_int_max_str_digits
from nab_test_support.coordinator import make_coordinator

from .._local_artifacts import make_wheel_archive, publish_artifacts
from .support import (
    SidecarTransport,
    V,
    begin_quiet,
    failed_target_result,
    lock_cli,
    make_pyproject,
    malformed_simple_error,
    mismatched_local_source_project,
    resolved_target_result,
    sidecarless_wheel,
    source_name_mismatch_message,
    stub_resolve_result,
)

requires_int_limit = pytest.mark.skipif(
    get_int_max_str_digits() == 0, reason="requires an enabled integer conversion limit"
)


def _hashless_resolve_result() -> ResolveResult:
    """A host resolve whose one wheel carries no hash at all."""
    target = ResolveTarget.for_host()
    pin = IndexPin(
        name="foo",
        version="1.0",
        index="pypi",
        wheels=(
            WheelArtifact(
                filename="foo-1.0-py3-none-any.whl",
                url="https://example.com/foo-1.0-py3-none-any.whl",
                hashes=(),
            ),
        ),
    )
    return ResolveResult(
        targets=(target,),
        target_results=[
            TargetResult(
                target=target,
                success=True,
                pins={"foo": V("1.0")},
                lock=TargetLock(target=target, pins={"foo": pin}),
            )
        ],
    )


def _sdist_archive(name: str = "foo", version: str = "1.0") -> bytes:
    """Build sdist bytes whose PKG-INFO declares one dependency."""
    pkg_info = (
        f"Metadata-Version: 2.2\nName: {name}\nVersion: {version}\n"
        "Requires-Dist: tampered-dep\n"
    ).encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(f"{name}-{version}/PKG-INFO")
        info.size = len(pkg_info)
        tar.addfile(info, io.BytesIO(pkg_info))
    return buf.getvalue()


def _static_sdist_archive(name: str = "foo", version: str = "1.0") -> bytes:
    """Build sdist bytes with static project metadata and no dependencies."""
    pyproject = (
        f'[project]\nname = "{name}"\nversion = "{version}"\ndependencies = []\n'
    ).encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(f"{name}-{version}/pyproject.toml")
        info.size = len(pyproject)
        tar.addfile(info, io.BytesIO(pyproject))
    return buf.getvalue()


requires_data_filter = pytest.mark.skipif(
    not hasattr(tarfile, "data_filter"),
    reason="sdist extraction requires the tar data filter (PEP 706)",
)


@pytest.mark.parametrize("full", ["3.13.2+", "3.15.0a8+", "3.15.0a8+dev"])
@pytest.mark.parametrize("declared_platform", [False, True])
def test_source_build_python_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    full: str,
    *,
    declared_platform: bool,
) -> None:
    """Lock root and transitive Python-marked dependencies on a source build."""
    marker_environment = packaging_markers.default_environment()
    marker_environment["python_full_version"] = full
    marker_environment["python_version"] = ".".join(full.split(".")[:2])
    monkeypatch.setattr(
        packaging_markers, "default_environment", marker_environment.copy
    )

    def source_host_environment(_source: object = None) -> dict[str, str]:
        return host_environment(lambda: marker_environment)

    monkeypatch.setattr("nab.config.model.host_environment", source_host_environment)
    monkeypatch.setattr(
        "nab_provider.targets.model.host_environment", source_host_environment
    )

    for name, dependencies in (
        ("first", ['second; python_full_version >= "3.9"']),
        ("second", []),
    ):
        member = tmp_path / name
        member.mkdir()
        (member / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "1.0"\n'
            f"dependencies = {json.dumps(dependencies)}\n",
            encoding="utf-8",
        )
    pyproject = make_pyproject(
        tmp_path,
        '[project]\nname = "root"\nversion = "0"\n'
        "dependencies = ['first; python_version >= \"3.9\"']\n"
        + "".join(
            f'[[tool.nab.local-sources]]\nname = "{name}"\npath = "{name}"\n'
            for name in ("first", "second")
        )
        + (
            '[tool.nab.environment]\nplatform = "linux_x86_64"\n'
            if declared_platform
            else ""
        ),
    )
    out = tmp_path / "pylock.toml"
    with patch(
        "nab_project.resolve.FetchCoordinator",
        return_value=contextlib.nullcontext(make_coordinator([])),
    ):
        lock_cli(str(pyproject), "--offline", "--no-cache", "--output", str(out))
    written = tomli.loads(out.read_text())
    assert [pkg["name"] for pkg in written["packages"]] == ["first", "second"]
    (target,) = plan_targets(read_pyproject_config(pyproject))
    assert all(
        packaging_markers.Marker(row).evaluate(
            {**target.marker_env, "python_full_version": full}
        )
        for row in written["environments"]
    )


def _make_archive_source_project(
    tmp_path: Path, *, percent_encoded: bool
) -> tuple[Path, str]:
    """Write a project backed by a local archive whose filename has a space."""
    archive = tmp_path / "foo 1.0.tar.gz"
    data = _static_sdist_archive()
    archive.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    encoded_url = archive.as_uri()
    url = encoded_url if percent_encoded else encoded_url.replace("%20", " ")
    source_url = f"{url}#sha256={digest}"
    pyproject = make_pyproject(
        tmp_path,
        '[project]\nname = "probe"\nversion = "0.1"\ndependencies = ["foo"]\n'
        '[[tool.nab.archive-sources]]\nname = "foo"\n'
        f'url = "{source_url}"\n',
    )
    return pyproject, source_url


_BUILD_SYSTEM_PROJECT = (
    '[project]\nname = "proj"\ndependencies = ["runtime-only"]\n'
    '[build-system]\nrequires = ["foo"]\n'
)


def _publish_lock_wheels(project: Path, body: str) -> Path:
    """Write a project that can resolve runtime and build wheels offline."""
    index = project / "simple"
    for name in ("foo", "builder"):
        version = "1.0"
        wheel = make_wheel_archive(
            name, version, make_metadata(name, version), "py3-none-any"
        )
        publish_artifacts(
            index,
            name,
            {f"{name}-{version}-py3-none-any.whl": wheel},
            upload_time="2023-01-01T00:00:00Z",
        )

    return make_pyproject(
        project,
        body + f'\n[[tool.nab.indexes]]\nname = "wheels"\nurl = "{index.as_uri()}"\n',
    )


def _lock_in_directory(directory: Path, project: Path, *flags: str) -> None:
    """Run the installed command with a working directory chosen by the test."""
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("NAB_")
    }
    environment["XDG_CONFIG_HOME"] = str(directory / "config")
    subprocess.run(  # noqa: S603 - run the checked CLI module with test arguments
        [
            sys.executable,
            "-m",
            "nab",
            "lock",
            str(project),
            "--offline",
            "--no-cache",
            *flags,
        ],
        cwd=directory,
        env=environment,
        timeout=30,
        check=True,
    )


class TestLockCommandSpecific:
    """Tests for `nab lock` in single-environment mode."""

    def test_pylock_default(self, tmp_path: Path) -> None:
        """Default format writes a real pylock.toml at the requested path."""
        pyproject = _publish_lock_wheels(
            tmp_path, '[project]\ndependencies = ["foo"]\n'
        )
        output = tmp_path / "pylock.requested.toml"
        lock_cli(str(pyproject), "--output", str(output), "--offline", "--no-cache")

        resolved = Pylock.from_dict(tomli.loads(output.read_text(encoding="utf-8")))
        assert [(item.name, str(item.version)) for item in resolved.packages] == [
            ("foo", "1.0")
        ]

    @pytest.mark.parametrize("build", [False, True], ids=["runtime", "build"])
    @pytest.mark.parametrize(
        ("lock_format", "runtime_name", "build_name"),
        [
            pytest.param(None, "pylock.toml", "pylock.build.toml", id="pylock"),
            pytest.param("uv", "uv.lock", "build.uv.lock", id="uv"),
            pytest.param("pdm", "pdm.lock", "build.pdm.lock", id="pdm"),
            pytest.param("poetry", "poetry.lock", "build.poetry.lock", id="poetry"),
            pytest.param(
                "requirements",
                "requirements.txt",
                "build-requirements.txt",
                id="requirements",
            ),
            pytest.param(
                "requirements-without-hashes",
                "requirements.txt",
                "build-requirements.txt",
                id="plain-requirements",
            ),
        ],
    )
    def test_default_lock_output(
        self,
        tmp_path: Path,
        lock_format: str | None,
        runtime_name: str,
        build_name: str,
        *,
        build: bool,
    ) -> None:
        """Default names in the working directory preserve runtime and build pins."""
        pyproject = _publish_lock_wheels(
            tmp_path / "project",
            '[project]\nname = "project"\nversion = "1"\ndependencies = ["foo"]\n'
            '[build-system]\nrequires = ["builder"]\n',
        )
        format_flags = ("--format", lock_format) if lock_format is not None else ()
        build_flags = ("--build-requirements",) if build else ()
        _lock_in_directory(tmp_path, pyproject, *format_flags, *build_flags)

        filename = build_name if build else runtime_name
        other = runtime_name if build else build_name
        resolved = "builder" if build else "foo"
        text = (tmp_path / filename).read_text(encoding="utf-8")
        assert not (tmp_path / other).exists()
        assert not (pyproject.parent / filename).exists()
        if lock_format in ("requirements", "requirements-without-hashes"):
            pin, *hashes = (part.strip() for part in text.strip().split("\\\n"))
            assert str(Requirement(pin)) == f"{resolved}==1.0"
            if lock_format == "requirements":
                wheel = (
                    pyproject.parent
                    / "simple"
                    / resolved
                    / f"{resolved}-1.0-py3-none-any.whl"
                )
                digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
                assert hashes == [f"--hash=sha256:{digest}"]
            else:
                assert hashes == []
        else:
            packages = tomli.loads(text)[
                "packages" if lock_format is None else "package"
            ]
            assert {
                (package["name"], package["version"])
                for package in packages
                if package["name"] != "project"
            } == {(resolved, "1.0")}

    def test_build_lock_reuses_its_own_prior_anchor(self, tmp_path: Path) -> None:
        """The build lock's cutoff comes from the build lock, not pylock.toml."""
        recorded = datetime(2024, 1, 1, tzinfo=timezone.utc)
        (tmp_path / "pylock.build.toml").write_text(
            f"[tool.nab]\ncreated-at = {recorded.isoformat()}\n"
        )
        (tmp_path / "pylock.toml").write_text(
            "[tool.nab]\ncreated-at = 2020-01-01T00:00:00+00:00\n"
        )
        pyproject = _publish_lock_wheels(tmp_path, _BUILD_SYSTEM_PROJECT)
        _lock_in_directory(tmp_path, pyproject, "--build-requirements")

        written = tomli.loads((tmp_path / "pylock.build.toml").read_text())
        assert written["tool"]["nab"]["created-at"] == recorded

    def test_build_lock_records_no_group_selection(self, tmp_path: Path) -> None:
        """The project's group settings describe a selection it does not have."""
        pyproject = _publish_lock_wheels(
            tmp_path,
            '[project]\nname = "proj"\ndependencies = ["runtime-only"]\n'
            '[build-system]\nrequires = ["foo"]\n'
            '[dependency-groups]\ndev = ["foo"]\n'
            '[tool.nab]\ndefault-groups = ["dev"]\nbase-group = "default"\n',
        )
        out = tmp_path / "pylock.build.toml"
        lock_cli(
            str(pyproject),
            "--output",
            str(out),
            "--build-requirements",
            "--offline",
            "--no-cache",
        )

        written = tomli.loads(out.read_text())
        assert "default-groups" not in written
        assert "dependency-groups" not in written
        assert [package["name"] for package in written["packages"]] == ["foo"]

    def test_build_group_reaches_the_lock(self, tmp_path: Path) -> None:
        """The writer offers and selects on the configured name."""
        pyproject = _publish_lock_wheels(
            tmp_path,
            '[project]\nname = "proj"\ndependencies = ["foo"]\n'
            '[build-system]\nrequires = ["builder"]\n'
            '[tool.nab]\nbase-group = "main"\nbuild-group = "build"\n',
        )
        out = tmp_path / "pylock.toml"
        lock_cli(str(pyproject), "--output", str(out), "--offline", "--no-cache")

        written = tomli.loads(out.read_text())
        assert written["dependency-groups"] == ["build", "main"]
        assert written["default-groups"] == ["main"]
        assert {package["name"] for package in written["packages"]} == {
            "builder",
            "foo",
        }

    def test_build_group_naming_a_declared_group_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The name for the build requirements is already a group's own."""
        pyproject = make_pyproject(
            tmp_path,
            '[project]\nname = "proj"\ndependencies = ["foo"]\n'
            '[build-system]\nrequires = ["foo"]\n'
            '[dependency-groups]\nbuild = ["foo"]\n'
            '[tool.nab]\nbase-group = "main"\nbuild-group = "build"\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=tmp_path / "pylock.toml")
        err = capsys.readouterr().err
        assert "build-group 'build' and [dependency-groups] 'build'" in err
        assert "Traceback" not in err

    def test_build_requirements_locks_the_build_requires(self, tmp_path: Path) -> None:
        """End to end: the emitted lock holds the build requirement alone."""
        pyproject = make_pyproject(
            tmp_path,
            '[project]\nname = "proj"\ndependencies = ["runtime-only"]\n'
            '[build-system]\nrequires = ["builder"]\n'
            + "".join(
                f'[[tool.nab.local-sources]]\nname = "{name}"\npath = "{name}"\n'
                for name in ("runtime-only", "builder")
            ),
        )
        for name in ("runtime-only", "builder"):
            member = tmp_path / name
            member.mkdir()
            (member / "pyproject.toml").write_text(
                f'[project]\nname = "{name}"\nversion = "1.0"\n'
            )
        out = tmp_path / "pylock.build.toml"
        lock_cli(
            str(pyproject),
            "--output",
            str(out),
            "--build-requirements",
            "--offline",
            "--no-cache",
        )

        written = tomli.loads(out.read_text())
        assert [pkg["name"] for pkg in written["packages"]] == ["builder"]

    @pytest.mark.parametrize(
        "selection",
        [
            {"groups": ("dev",)},
            {"all_groups": True},
            {"extras": ("gpu",)},
            {"all_extras": True},
            {"project_default_group": ("dev",)},
            {"project_base_group": "default"},
            {"project_build_group": "build"},
        ],
    )
    def test_build_requirements_refuses_a_selection(
        self, tmp_path: Path, selection: dict[str, object]
    ) -> None:
        """[build-system].requires is one flat list with nothing to select."""
        pyproject = make_pyproject(tmp_path, _BUILD_SYSTEM_PROJECT)
        err = io.StringIO()
        with (
            contextlib.redirect_stderr(err),
            pytest.raises(SystemExit) as exc,
        ):
            lock(pyproject, build_requirements=True, **selection)
        assert exc.value.code == 1
        assert "no groups or extras to select" in err.getvalue()

    def test_requirements_writes_to_file(self, tmp_path: Path) -> None:
        """`requirements` format renders --hash lines."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ):
            lock(pyproject, output=out, format="requirements")
        text = out.read_text()
        assert "foo==1.0" in text
        assert "--hash=sha256:" in text

    def test_archive_source_unescaped_space_exits_cleanly(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A URL that requirements syntax would split is rejected at config load."""
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        pyproject, source_url = _make_archive_source_project(
            tmp_path, percent_encoded=False
        )
        url = source_url.partition("#")[0]
        out = tmp_path / "requirements.txt"

        with pytest.raises(SystemExit, match="1"):
            lock(
                pyproject,
                output=out,
                format="requirements",
                cache_dir=tmp_path / "cache",
            )

        err = capsys.readouterr().err
        assert f"archive URL {url!r} contains an unescaped space" in err
        assert "percent-encode spaces as %20" in err
        assert "Traceback" not in err
        assert not out.exists()

    @requires_data_filter
    def test_archive_source_percent_encoded_space_renders_requirement(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A percent-encoded local archive resolves to a parseable requirement."""
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        pyproject, source_url = _make_archive_source_project(
            tmp_path, percent_encoded=True
        )
        out = tmp_path / "requirements.txt"

        lock(
            pyproject,
            output=out,
            format="requirements",
            cache_dir=tmp_path / "cache",
        )

        rendered = out.read_text().strip()
        assert "%20" in rendered
        requirement = Requirement(rendered)
        assert requirement.url == source_url

    def test_requirements_without_hashes_writes_to_file(self, tmp_path: Path) -> None:
        """requirements-without-hashes renders one name==version per line."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ):
            lock(pyproject, output=out, format="requirements-without-hashes")
        text = out.read_text()
        assert text.strip() == "foo==1.0"

    def test_hashless_pin_locks_without_hashes(self, tmp_path: Path) -> None:
        """A pin whose artefact lacks a usable hash still locks plain pins."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        result = _hashless_resolve_result()
        with patch("nab._resolve.resolve_for_targets", return_value=result):
            lock(pyproject, output=out, format="requirements-without-hashes")
        assert out.read_text().strip() == "foo==1.0"

    def test_hashless_pin_fails_pylock(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The same hashless pin is fatal for the hash-bearing pylock format."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        result = _hashless_resolve_result()
        with (
            patch("nab._resolve.resolve_for_targets", return_value=result),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out, format="pylock")
        assert "has no hash" in capsys.readouterr().err

    def test_failed_target_reports_resolution_failure(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """One environment has one error, so it is the run's error."""
        pyproject = make_pyproject(tmp_path)
        target = ResolveTarget.for_host()
        result = ResolveResult(
            targets=(target,),
            target_results=[failed_target_result(target, ResolutionError("conflict"))],
        )
        with (
            patch("nab._resolve.resolve_for_targets", return_value=result),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml")
        assert "resolution failed: conflict" in capsys.readouterr().err

    def test_forked_specific_failure_reports_per_fork_blocks(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A conflict fork in specific mode reports every fork, not one error.

        Directly co-selecting two members of a declared conflict set
        forks a single-environment resolve into one target per member,
        so a failed fork has a sibling that resolved.  The report labels
        each fork and keeps the succeeded fork's pins using matrix formatting.
        """
        pyproject = make_pyproject(
            tmp_path,
            '[project]\nname = "x"\nversion = "1"\ndependencies = ["torch"]\n'
            "[project.optional-dependencies]\n"
            'cpu = ["torch"]\n'
            'gpu = ["torch"]\n'
            "[tool.nab]\n"
            'conflicts = [[{ extra = "cpu" }, { extra = "gpu" }]]\n',
        )
        host = ResolveTarget.for_host()
        cpu = host.with_selection((("extra", "cpu"),))
        gpu = host.with_selection((("extra", "gpu"),))
        result = ResolveResult(
            targets=(cpu, gpu),
            target_results=[
                resolved_target_result(cpu, {"torch": V("2.3.0")}),
                failed_target_result(
                    gpu, ResolutionError("no compatible torch-cuda wheel")
                ),
            ],
        )
        with (
            patch("nab._resolve.resolve_for_targets", return_value=result),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(
                pyproject,
                format="requirements-without-hashes",
                extras=("cpu", "gpu"),
            )
        err = capsys.readouterr().err
        assert "# host-extra-cpu" in err
        assert "torch==2.3.0" in err
        assert "# host-extra-gpu: FAILED" in err
        assert "#   ResolutionError: no compatible torch-cuda wheel" in err

    def test_pylock_to_stdout(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """`--output -` routes pylock format to stdout."""
        pyproject = make_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ):
            lock(pyproject, output=Path("-"))
        out = capsys.readouterr().out
        assert 'lock-version = "1.0"' in out
        assert 'name = "foo"' in out

    def test_requirements_to_stdout(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """`--output -` routes requirements format to stdout."""
        pyproject = make_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ):
            lock(pyproject, output=Path("-"), format="requirements")
        out = capsys.readouterr().out
        assert "foo==1.0" in out
        assert "--hash=sha256:" in out

    @pytest.mark.parametrize(
        "output_path", ["-", "./-", "././-", "absolute", "sub/../-"]
    )
    @pytest.mark.parametrize("existing", [False, True])
    def test_cli_dash_output_destination(
        self,
        hermetic_roots: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        output_path: str,
        existing: bool,
    ) -> None:
        monkeypatch.chdir(hermetic_roots)
        dependency = hermetic_roots / "dep"
        dependency.mkdir()
        make_pyproject(dependency, '[project]\nname="dep"\nversion="1.0"\n')
        make_pyproject(
            hermetic_roots,
            '[project]\nname="app"\nversion="1.0"\ndependencies=["dep"]\n'
            '[[tool.nab.local-sources]]\nname="dep"\npath="dep"\n',
        )
        (hermetic_roots / "sub").mkdir()
        destination = hermetic_roots / "-"
        previous = "old-package==0.1\n"
        if existing:
            destination.write_text(previous)
        argument = str(destination) if output_path == "absolute" else output_path

        with patch(
            "nab_project.resolve.FetchCoordinator",
            return_value=contextlib.nullcontext(make_coordinator([])),
        ):
            lock_cli(
                "--offline",
                "--no-cache",
                "--format",
                "requirements-without-hashes",
                "--output",
                argument,
            )

        expected = f"dep @ {dependency.as_uri()}\n"
        captured = capsys.readouterr()
        if output_path == "-":
            assert captured.out == expected
            if existing:
                assert destination.read_text() == previous
            else:
                assert not destination.exists()
        else:
            assert captured.out == ""
            assert destination.read_text() == expected

    def test_requirements_without_hashes_to_stdout(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """`--output -` routes requirements-without-hashes to stdout."""
        pyproject = make_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ):
            lock(pyproject, output=Path("-"), format="requirements-without-hashes")
        assert capsys.readouterr().out.strip() == "foo==1.0"

    def test_resolution_error_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=ResolutionError("conflict"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        assert "resolution failed" in capsys.readouterr().err

    def test_unknown_group_exits_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A typo'd --group with a present table exits 1, not a raw traceback."""
        pyproject = make_pyproject(
            tmp_path,
            '[project]\nname = "x"\nversion = "1"\ndependencies = ["foo"]\n'
            "[dependency-groups]\n"
            'dev = ["ruff"]\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, groups=("typo",), offline=True, cache=False)
        assert "Dependency group 'typo' not found" in capsys.readouterr().err

    def test_unsupported_vcs_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=UnsupportedVcsError("refusing direct-URL requirement"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        assert "refusing direct-URL requirement" in capsys.readouterr().err

    def test_invalid_upload_time_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A naive index upload-time exits 1 with a clean message, not a traceback."""
        pyproject = make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=InvalidUploadTimeError("foo 1.0 has a naive upload time"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        assert "naive upload time" in capsys.readouterr().err

    def test_not_implemented_vcs_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A VCS URL admitted by policy but unimplemented exits 1, not a traceback."""
        pyproject = make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=NotImplementedError("resolver path is not implemented"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        assert "resolver path is not implemented" in capsys.readouterr().err

    def test_config_error_during_resolve_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A ConfigError raised mid-resolve (e.g. constraint with extras) exits 1."""
        pyproject = make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=ConfigError("Constraints cannot have extras: idna[foo]<3"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        assert "Constraints cannot have extras" in capsys.readouterr().err

    def test_missing_project_table_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path, "[build-system]\nrequires = []\n")
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, offline=True, cache=False)
        assert "has no [project] table" in capsys.readouterr().err

    def test_string_project_table_exits_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A non-table [project] exits 1 with a diagnostic, not a traceback."""
        pyproject = make_pyproject(tmp_path, 'project = "hello"\n')
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject)
        err = capsys.readouterr().err
        assert "[project] must be a table" in err
        assert "Traceback" not in err

    def test_array_project_table_exits_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An array [project] exits 1 with a diagnostic, not a traceback."""
        pyproject = make_pyproject(tmp_path, 'project = ["a", "b"]\n')
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject)
        err = capsys.readouterr().err
        assert "[project] must be a table" in err
        assert "Traceback" not in err

    def test_missing_hash_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=MissingHashError("no hash"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        assert "cannot lock" in capsys.readouterr().err

    def test_invalid_requirement_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A malformed dependency string exits 1 instead of tracebacking."""
        pyproject = make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=InvalidProjectRequirementError("invalid requirement 'x y'"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        assert "invalid requirement" in capsys.readouterr().err

    def test_http_error_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An index HTTP failure during resolve exits 1, not a traceback."""
        pyproject = make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=HttpError("GET https://pypi.org/simple/foo/ failed: 503"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        err = capsys.readouterr().err
        assert "cannot lock" in err
        assert "503" in err

    def test_malformed_simple_response_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A malformed Simple-API listing exits 1 without a traceback."""
        error = malformed_simple_error()
        pyproject = make_pyproject(tmp_path)
        with (
            patch("nab._resolve.resolve_for_targets", side_effect=error),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        err = capsys.readouterr().err
        assert "malformed Simple-API" in err
        assert "Traceback" not in err

    def test_unreadable_local_index_exits(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """An unreadable file:// index exits 1 without a traceback.

        A local index makes no request, so its failures are not HTTP errors.
        Raises the local client's real error so the test tracks whatever type
        a wheelhouse the process cannot list produces.
        """
        wheelhouse = tmp_path / "wheelhouse"
        wheelhouse.mkdir()
        (wheelhouse / "foo-1.0-py3-none-any.whl").write_bytes(b"")

        # A real chmod would not do: root ignores the mode bits and Windows
        # has none.
        real_iterdir = Path.iterdir

        def denied(self: Path) -> Iterator[Path]:
            if self == wheelhouse:
                raise PermissionError(errno.EACCES, "Permission denied", str(self))

            return real_iterdir(self)

        monkeypatch.setattr(Path, "iterdir", denied)

        client = LocalIndexClient(wheelhouse.as_uri())
        with pytest.raises(UnreadableLocalIndexError) as caught:
            asyncio.run(client.get_listing("foo"))

        pyproject = make_pyproject(tmp_path)
        with (
            patch("nab._resolve.resolve_for_targets", side_effect=caught.value),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)

        err = capsys.readouterr().err
        assert "Permission denied" in err
        assert "Traceback" not in err

    def test_missing_sdist_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """MissingSdistError exits 1 with the message instead of a traceback."""
        pyproject = make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=MissingSdistError("foo==1.0 has no sdist"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        assert "cannot lock" in capsys.readouterr().err

    def test_lookup_error_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``LookupError`` exits 1 with the message instead of a traceback.

        Surface for unknown group / extra selections; the resolver
        raises ``LookupError`` so the user sees the typo immediately.
        """
        pyproject = make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=LookupError("unknown group 'ghost'"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        assert "unknown group" in capsys.readouterr().err

    def test_missing_extra_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A root extra the package does not declare exits 1, not a traceback."""
        pyproject = make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=MissingExtraError(
                    "foo==1.0 does not provide extra 'nonexistent'"
                ),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        err = capsys.readouterr().err
        assert "cannot lock" in err
        assert "does not provide extra 'nonexistent'" in err
        assert "Traceback" not in err

    def test_unevaluable_root_marker_exits_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``~= "3"`` is a valid marker no comparison decides.

        PEP 440 gives the compatible-release operator no meaning over a
        single-component release, so PEP 508 accepts the clause and nothing
        evaluates it. The default host target is enough to reach the error.
        """
        pyproject = make_pyproject(
            tmp_path,
            '[project]\nname = "probe"\nversion = "0.1.0"\n'
            "dependencies = [\"somepkg; python_full_version ~= '3'\"]\n",
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=Path("-"), offline=True)

        err = capsys.readouterr().err
        assert 'cannot lock: marker python_full_version ~= "3"' in err
        assert "cannot be evaluated" in err
        assert "Traceback" not in err

    def test_unnormalizable_extra_name_exits_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An extra PEP 751 will not accept exits 1, not a traceback.

        ``_cli`` canonicalizes to ``-cli``, which the top-level ``extras``
        array cannot hold. The refusal quotes the key as the pyproject
        writes it, and a lock already on disk survives it.
        """
        pyproject = make_pyproject(
            tmp_path,
            '[project]\nname = "proj"\nversion = "0.1"\ndependencies = []\n'
            "[project.optional-dependencies]\n_cli = []\n",
        )
        out = tmp_path / "pylock.toml"
        out.write_text("prior lock\n")

        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=out, all_extras=True, offline=True)

        err = capsys.readouterr().err
        assert "cannot lock: extra '_cli' normalizes to '-cli'" in err
        assert "Traceback" not in err

        assert out.read_text() == "prior lock\n"

    def test_sibling_metadata_divergence_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The CLI reports divergence between equally ranked wheels as a lock error."""
        pyproject = make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=SiblingMetadataDivergenceError(
                    "foo 1.0 has tie-ranked wheels foo-1.0-cp311.cp312-none-any.whl "
                    "and foo-1.0-cp312.cp313-none-any.whl that declare different "
                    "dependencies for this target"
                ),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        err = capsys.readouterr().err
        assert "cannot lock" in err
        assert "tie-ranked wheels" in err
        assert "Traceback" not in err

    def test_metadata_hash_mismatch_exits(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A PEP 658 sidecar failing its published hash exits 1, not a traceback.

        Drives a real resolve against a fake index that serves a wheel
        advertising a ``core-metadata`` sha256 the sidecar bytes do not match.
        """
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        pyproject = make_pyproject(tmp_path)

        wheel_url = "https://files.example.com/foo-1.0-py3-none-any.whl"
        listing = {
            "files": [
                {
                    "filename": "foo-1.0-py3-none-any.whl",
                    "url": wheel_url,
                    "core-metadata": {"sha256": "0" * 64},
                }
            ]
        }
        transport = SidecarTransport(
            {
                "https://pypi.org/simple/foo/": json.dumps(listing).encode(),
                f"{wheel_url}.metadata": (
                    b"Metadata-Version: 2.1\nName: foo\nVersion: 1.0\n\n"
                ),
            }
        )

        with (
            patch("nab._resolve._make_urllib3_transport", return_value=transport),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml", cache=False)

        err = capsys.readouterr().err

        assert "cannot lock" in err
        assert "sha256 mismatch" in err
        assert "0" * 64 in err
        assert "Traceback" not in err

    def test_metadata_hash_mismatch_below_prefetch_window_exits(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A pin no prefetch covers still has its sidecar checked.

        The coordinator warms the newest ``PREFETCH_METADATA_COUNT`` versions
        as soon as a listing lands and forwards the published digest itself.
        Pinning an older version leaves the provider's own request as the only
        carrier of that digest.
        """
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )

        # Guards the premise: the pin has to sit outside the prefetch window.
        versions = ("1.0", "2.0", "3.0")
        pinned = versions[0]

        assert len(versions) > FetchCoordinator.PREFETCH_METADATA_COUNT

        pyproject = make_pyproject(
            tmp_path, f'[project]\ndependencies = ["foo=={pinned}"]\n'
        )

        files: list[dict[str, object]] = []
        bodies: dict[str, bytes] = {}
        for version in versions:
            url = f"https://files.example.com/foo-{version}-py3-none-any.whl"
            sidecar = f"Metadata-Version: 2.1\nName: foo\nVersion: {version}\n\n"
            bodies[f"{url}.metadata"] = sidecar.encode()

            # Only the pin advertises a digest its sidecar bytes do not match.
            published = (
                "0" * 64
                if version == pinned
                else hashlib.sha256(sidecar.encode()).hexdigest()
            )
            files.append(
                {
                    "filename": f"foo-{version}-py3-none-any.whl",
                    "url": url,
                    "core-metadata": {"sha256": published},
                }
            )

        bodies["https://pypi.org/simple/foo/"] = json.dumps({"files": files}).encode()
        transport = SidecarTransport(bodies)

        with (
            patch("nab._resolve._make_urllib3_transport", return_value=transport),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml", cache=False)

        err = capsys.readouterr().err

        assert "cannot lock" in err
        assert "sha256 mismatch" in err
        assert "0" * 64 in err
        assert not (tmp_path / "pylock.toml").exists()

    def test_wheel_hash_mismatch_exits(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A full-body wheel failing its published hash exits 1, not a traceback.

        Drives a real resolve against a fake index that publishes a sha256 for
        a sidecar-less wheel.  The transport ignores ``Range``, so the read
        steps down to the whole body and checks it against that digest.
        """
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        pyproject = make_pyproject(tmp_path)

        wheel_url = "https://files.example.com/foo-1.0-py3-none-any.whl"
        listing = {
            "files": [
                {
                    "filename": "foo-1.0-py3-none-any.whl",
                    "url": wheel_url,
                    "hashes": {"sha256": "0" * 64},
                }
            ]
        }
        transport = SidecarTransport(
            {
                "https://pypi.org/simple/foo/": json.dumps(listing).encode(),
                wheel_url: sidecarless_wheel(),
            }
        )

        with (
            patch("nab._resolve._make_urllib3_transport", return_value=transport),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml", cache=False)

        err = capsys.readouterr().err

        assert "cannot lock" in err
        assert "wheel sha256 mismatch" in err
        assert "0" * 64 in err
        assert "Traceback" not in err

    def test_sdist_hash_mismatch_exits(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """An sdist failing its published hash exits 1, not a traceback.

        Drives a real resolve against a fake index whose only file for ``foo``
        is an sdist published with a sha256 the served archive does not match.
        """
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        pyproject = make_pyproject(tmp_path)

        sdist_url = "https://files.example.com/foo-1.0.tar.gz"
        listing = {
            "files": [
                {
                    "filename": "foo-1.0.tar.gz",
                    "url": sdist_url,
                    "hashes": {"sha256": "0" * 64},
                }
            ]
        }
        transport = SidecarTransport(
            {
                "https://pypi.org/simple/foo/": json.dumps(listing).encode(),
                sdist_url: _sdist_archive(),
            }
        )

        with (
            patch("nab._resolve._make_urllib3_transport", return_value=transport),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml", cache=False)

        err = capsys.readouterr().err

        assert "cannot lock" in err
        assert "sdist sha256 mismatch" in err
        assert "0" * 64 in err
        assert "Traceback" not in err

    def test_dynamic_local_source_forbidden_build_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A local source needing a forbidden build exits 1, not a traceback.

        Dynamic metadata under build-policy never raises
        ``UnsupportedSdistError``, a ``MetadataError`` subclass.
        """
        member = tmp_path / "mylocal"
        member.mkdir()
        (member / "pyproject.toml").write_text(
            '[project]\nname = "mylocal"\nversion = "1.0"\ndynamic = ["dependencies"]\n'
        )
        pyproject = make_pyproject(
            tmp_path,
            '[project]\nname = "root"\nversion = "0"\n'
            'dependencies = ["mylocal"]\n'
            "[tool.nab]\n"
            'build-policy = "never"\n'
            "[[tool.nab.local-sources]]\n"
            'name = "mylocal"\n'
            'path = "mylocal"\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, offline=True, output=Path("-"), cache=False)
        err = capsys.readouterr().err
        assert "cannot lock" in err
        assert "has dynamic metadata" in err
        assert "Traceback" not in err

    def test_local_source_with_unparseable_pyproject_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A local source whose pyproject is not TOML names the parse error.

        The policy bars the build, so nothing has read the file and it cannot
        be reported as dynamic metadata.
        """
        member = tmp_path / "mylocal"
        member.mkdir()
        (member / "pyproject.toml").write_text(
            '[project]\nname = "mylocal"\nversion =\n', encoding="utf-8"
        )
        pyproject = make_pyproject(
            tmp_path,
            '[project]\nname = "root"\nversion = "0"\n'
            'dependencies = ["mylocal"]\n'
            "[tool.nab]\n"
            'build-policy = "never"\n'
            "[[tool.nab.local-sources]]\n"
            'name = "mylocal"\n'
            'path = "mylocal"\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, offline=True, output=Path("-"), cache=False)

        lines = capsys.readouterr().err.splitlines()
        assert len(lines) == 1
        assert lines[0].startswith(
            "error: cannot lock: local source 'mylocal': could not read"
            f" pyproject.toml at {member.resolve()}: "
        )
        assert "line 3" in lines[0]

    def test_local_source_unevaluable_marker_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A declared tree's undecidable marker exits 1, not a traceback."""
        member = tmp_path / "mylocal"
        member.mkdir()
        (member / "pyproject.toml").write_text(
            '[project]\nname = "mylocal"\nversion = "1.0"\n'
            "dependencies = [\"somepkg; sys_platform ~= 'linux'\"]\n"
        )
        pyproject = make_pyproject(
            tmp_path,
            '[project]\nname = "root"\nversion = "0"\n'
            'dependencies = ["mylocal"]\n'
            "[[tool.nab.local-sources]]\n"
            'name = "mylocal"\n'
            'path = "mylocal"\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, offline=True, output=Path("-"), cache=False)
        err = capsys.readouterr().err
        assert 'cannot lock: marker sys_platform ~= "linux"' in err
        assert "cannot be evaluated" in err
        assert "Traceback" not in err

    def test_local_source_constants_only_marker_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A marker with two constant operands exits 1, naming the marker."""
        member = tmp_path / "mylocal"
        member.mkdir()
        (member / "pyproject.toml").write_text(
            '[project]\nname = "mylocal"\nversion = "1.0"\n'
            'dependencies = [\'pytz>=1; "extra" == "gpu"\']\n'
        )
        pyproject = make_pyproject(
            tmp_path,
            '[project]\nname = "root"\nversion = "0"\n'
            'dependencies = ["mylocal"]\n'
            "[[tool.nab.local-sources]]\n"
            'name = "mylocal"\n'
            'path = "mylocal"\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, offline=True, output=Path("-"), cache=False)

        err = capsys.readouterr().err
        assert 'cannot lock: marker "extra" == "gpu" cannot be evaluated' in err
        assert "[project].dependencies" not in err
        assert "Traceback" not in err

    def test_local_source_without_a_project_file_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A source tree with no project file reports that, not the policy.

        No policy level can read metadata out of such a tree, so naming the
        policy would point at a setting that cannot help.
        """
        member = tmp_path / "mylocal"
        member.mkdir()
        (member / "README").write_text("nothing to build here\n")
        pyproject = make_pyproject(
            tmp_path,
            '[project]\nname = "root"\nversion = "0"\n'
            'dependencies = ["mylocal"]\n'
            "[tool.nab]\n"
            'build-policy = "never"\n'
            "[[tool.nab.local-sources]]\n"
            'name = "mylocal"\n'
            'path = "mylocal"\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, offline=True, output=Path("-"), cache=False)
        err = capsys.readouterr().err
        expected = (
            "error: cannot lock: local source 'mylocal':"
            f" no pyproject.toml or setup.py at {member}"
        )
        assert err.splitlines() == [expected]

    @requires_int_limit
    def test_oversized_marker_version_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A marker literal the algebra refuses exits 1, not a traceback."""
        literal = "1" * ((get_int_max_str_digits() or 4300) + 1)
        pyproject = make_pyproject(
            tmp_path,
            '[project]\nname = "root"\nversion = "0"\n'
            f"dependencies = ['somepkg; python_full_version < \"{literal}\"']\n",
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, offline=True, output=Path("-"), cache=False)

        err = capsys.readouterr().err
        assert "cannot lock: version literal" in err
        assert "parse limit" in err
        assert "Traceback" not in err

    def test_local_source_naming_another_project_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A local source whose tree is a different project exits 1, not a traceback."""
        pyproject = make_pyproject(tmp_path, mismatched_local_source_project(tmp_path))
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, offline=True, output=Path("-"), cache=False)
        err = capsys.readouterr().err
        assert err.splitlines() == [
            source_name_mismatch_message(tmp_path, "cannot lock")
        ]

    def test_missing_file_exits(self, tmp_path: Path) -> None:
        """Exit 1 when pyproject.toml doesn't exist."""
        with pytest.raises(SystemExit, match="1"):
            lock(tmp_path / "missing.toml")

    def test_directory_path_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A directory path exits 1 with a clean message, not a traceback."""
        with pytest.raises(SystemExit, match="1"):
            lock(tmp_path)
        assert "is a directory" in capsys.readouterr().err

    def test_pipe_path_exits(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        as_fifo: Callable[[Path], AbstractContextManager[None]],
    ) -> None:
        """A pipe is named for what it is, not reported as a missing file.

        ``nab lock <(...)`` hands the CLI a FIFO.  The file is there, so
        calling it absent sends the user looking for the wrong problem.
        """
        pyproject = make_pyproject(tmp_path)
        with as_fifo(pyproject), pytest.raises(SystemExit, match="1"):
            lock(pyproject)
        err = capsys.readouterr().err
        assert f"{pyproject} exists but is not a regular file" in err
        assert "not found" not in err

    def test_malformed_toml_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A TOML syntax error reports a clean message, not a traceback."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\ndependencies = ["foo"\n')
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=Path("-"))
        assert "is not valid TOML" in capsys.readouterr().err

    def test_non_utf8_toml_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A byte that will not decode reports a clean message, not a traceback."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_bytes(b'[project]\ndescription = "\xe9"\ndependencies = []\n')
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=Path("-"))
        assert "is not valid TOML" in capsys.readouterr().err

    def test_oversized_integer_toml_exits(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        oversized_integer: str,
    ) -> None:
        """An integer too long to convert reports a clean message, not a traceback."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            f"[project]\ndependencies = []\n[tool.other]\ncount = {oversized_integer}\n"
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=Path("-"))
        assert "is not valid TOML" in capsys.readouterr().err

    def test_unreadable_toml_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An unreadable pyproject reports a clean message, not a traceback."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nname = "demo"\ndependencies = []\n')
        denied = PermissionError(errno.EACCES, "Permission denied", str(pyproject))
        with (
            patch.object(Path, "open", side_effect=denied),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=Path("-"))
        err = capsys.readouterr().err
        # OSError renders its filename with repr, which doubles the
        # backslashes of a Windows path.
        assert err.splitlines() == [
            (
                f"error: cannot read {pyproject}:"
                f" [Errno {errno.EACCES}] Permission denied: {str(pyproject)!r}"
            )
        ]

    def test_pylock_passed_as_the_project_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A PEP 751 lock handed in where a pyproject belongs says so."""
        pylock = tmp_path / "pylock.toml"
        pylock.write_text(
            'lock-version = "1.0"\ncreated-by = "nab"\n\n'
            '[[packages]]\nname = "idna"\nversion = "3.10"\n'
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pylock)
        assert "is a PEP 751 lockfile" in capsys.readouterr().err

    def test_output_is_directory_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """--output naming an existing directory exits 1 without a traceback."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        out.mkdir()
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        assert "cannot write output" in capsys.readouterr().err

    def test_output_missing_parent_dir_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """--output under a missing directory exits 1 without a traceback."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "nope" / "pylock.toml"
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        assert "cannot write output" in capsys.readouterr().err

    def test_full_disk_keeps_committed_lock(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        cap_writes: Callable[[int], AbstractContextManager[None]],
    ) -> None:
        """A write that runs out of space leaves the committed lock in place."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        committed = b'lock-version = "1.0"\n'
        out.write_bytes(committed)
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
            ),
            cap_writes(64),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        assert "cannot write output" in capsys.readouterr().err
        assert out.read_bytes() == committed

    @pytest.fixture
    def strategy_coordinator(self) -> FakeFetchPort:
        """Offer two versions of a root and its transitive dependency."""
        listings = {
            name: [
                make_wheel(version, package=name, hashes=(("sha256", "a" * 64),))
                for version in ("2.0", "1.0")
            ]
            for name in ("foo", "leaf")
        }
        metadata = {
            wheel.metadata_url: make_metadata(
                name, str(wheel.version), *(["leaf>=1"] if name == "foo" else [])
            )
            for name, wheels in listings.items()
            for wheel in wheels
        }
        return make_coordinator(listings=listings, metadata_by_url=metadata)

    def test_resolution_flag_threads_to_resolver(
        self, hermetic_roots: Path, strategy_coordinator: FakeFetchPort
    ) -> None:
        """Explicit lowest overrides configured highest for roots and dependencies."""
        pyproject = make_pyproject(
            hermetic_roots,
            '[project]\ndependencies = ["foo>=1"]\n'
            '[tool.nab]\nresolution = "highest"\nbuild-policy = "never"\n',
        )
        out = hermetic_roots / "pylock.toml"
        with (
            patch(
                "nab_project.resolve.FetchCoordinator",
                return_value=contextlib.nullcontext(strategy_coordinator),
            ),
            patch(
                "nab._resolve.resolve_for_targets", wraps=resolve_for_targets
            ) as mock_resolve,
        ):
            lock(
                pyproject,
                output=out,
                project_resolution="lowest",
                offline=True,
                cache=False,
            )
        kwargs = mock_resolve.call_args.kwargs
        assert kwargs["resolution_strategy"] is ResolutionStrategy.LOWEST

        written = Pylock.from_dict(tomli.loads(out.read_text()))
        assert {pkg.name: str(pkg.version) for pkg in written.packages} == {
            "foo": "1.0",
            "leaf": "1.0",
        }

    def test_resolution_flag_default_none(
        self, hermetic_roots: Path, strategy_coordinator: FakeFetchPort
    ) -> None:
        """Omitting the strategy selects the highest root and dependency versions."""
        pyproject = make_pyproject(
            hermetic_roots,
            '[project]\ndependencies = ["foo>=1"]\n'
            '[tool.nab]\nbuild-policy = "never"\n',
        )
        out = hermetic_roots / "pylock.toml"
        with (
            patch(
                "nab_project.resolve.FetchCoordinator",
                return_value=contextlib.nullcontext(strategy_coordinator),
            ),
            patch(
                "nab._resolve.resolve_for_targets", wraps=resolve_for_targets
            ) as mock_resolve,
        ):
            lock(pyproject, output=out, offline=True, cache=False)
        assert mock_resolve.call_args.kwargs["resolution_strategy"] is None

        written = Pylock.from_dict(tomli.loads(out.read_text()))
        assert {pkg.name: str(pkg.version) for pkg in written.packages} == {
            "foo": "2.0",
            "leaf": "2.0",
        }

    def test_cli_project_override_prints_notice(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A CLI PROJECT override on ``nab lock`` is surfaced on stderr."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ):
            lock(pyproject, output=out, project_resolution="lowest")
        err = capsys.readouterr().err
        assert "does not derive from the committed" in err
        assert "--project-resolution -> lowest" in err

    def test_cli_project_override_notice_is_quietable(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The notice sits at the normal level, so ``-q`` drops it.

        It fires only when the user typed a ``--project-*`` flag on this
        line, so a ``-q`` they also typed is not hiding a surprise.
        """
        begin_quiet(1)
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ):
            lock(pyproject, output=out, project_resolution="lowest")

        assert "--project-resolution -> lowest" not in capsys.readouterr().err

    def test_no_cli_project_override_prints_no_notice(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No CLI PROJECT override: no reproducibility notice."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ):
            lock(pyproject, output=out)
        assert "does not derive from the committed" not in capsys.readouterr().err

    def test_config_layer_error_exits(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A cross-file conflict exits 1 via the shared [tool.nab] map."""
        pyproject = make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n[tool.nab]\nresolution = "highest"\n',
        )
        (tmp_path / "nab.toml").write_text('resolution = "lowest"\n')
        out = tmp_path / "pylock.toml"
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        # The project config loader checks for conflicts between the two files.
        err = capsys.readouterr().err
        assert "is set to conflicting values in pyproject [tool.nab]" in err
        assert "conflicting values" in err

    def test_standalone_nab_toml_malformed_exits(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A malformed standalone user nab.toml exits 1, not a traceback."""
        pyproject = make_pyproject(tmp_path)
        user = tmp_path / "usr" / "nab" / "nab.toml"
        user.parent.mkdir(parents=True)
        user.write_text("offline = \n")
        out = tmp_path / "pylock.toml"
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(user_toml=user, project_dir=p.parent, pyproject=p),
        )
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        assert "config error:" in capsys.readouterr().err

    def test_standalone_nab_toml_unknown_key_exits(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An unknown key in a standalone user nab.toml exits 1, not a traceback."""
        pyproject = make_pyproject(tmp_path)
        user = tmp_path / "usr" / "nab" / "nab.toml"
        user.parent.mkdir(parents=True)
        user.write_text("typoo = 1\n")
        out = tmp_path / "pylock.toml"
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(user_toml=user, project_dir=p.parent, pyproject=p),
        )
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        err = capsys.readouterr().err
        assert "config error:" in err
        assert "typoo" in err
