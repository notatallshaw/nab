from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from packaging.pylock import Pylock
from packaging.version import Version

from nab._cli.definition.model import Scope
from nab._commands.lock import lock
from nab._resolve import load_config_or_exit
from nab.config.registry import OPTIONS
from nab_project.inputs import ResolveInputs
from nab_project.lockfile.builder import read_lockfile_anchor
from nab_project.project_input.prepared import PreparedProjectInput
from nab_project.resolve import resolve_for_targets
from nab_project.toml_io import load_path
from nab_provider.provider import (
    BuildPolicy,
    DecisionOrder,
    DistPolicy,
    MetadataPolicy,
    ResolutionStrategy,
)
from nab_provider.testing import make_metadata

from .._http_server import serve_directory
from .._local_artifacts import make_wheel_archive, make_zip_sdist, publish_artifacts
from .support import run_cli, write_project_with_settings, write_toml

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


def _wheel(name: str, version: str, *requires: str) -> tuple[str, bytes]:
    filename = f"{name}-{version}-py3-none-any.whl"
    return filename, make_wheel_archive(
        name, version, make_metadata(name, version, *requires), "py3-none-any"
    )


def _indexed_project(
    root: Path,
    dependencies: tuple[str, ...],
    settings: str = "",
    *,
    index_url: str | None = None,
) -> Path:
    if index_url is None:
        index_url = (root / "simple").as_uri()
    return write_toml(
        root / "pyproject.toml",
        '[project]\nname = "root"\nversion = "1"\n'
        f"dependencies = {json.dumps(dependencies)}\n"
        f"[tool.nab]\n{settings}\n"
        f'[[tool.nab.indexes]]\nname = "fixture"\nurl = "{index_url}"\n',
    )


def _read_lock(path: Path) -> Pylock:
    result = Pylock.from_dict(load_path(path))
    result.validate()
    return result


def test_resolve_configuration_reads_the_guarded_project_once(
    hermetic_roots: Path,
    record_parses: Callable[[], AbstractContextManager[list[str]]],
) -> None:
    path = hermetic_roots / "pyproject.toml"
    body = (
        '[project]\nname = "demo"\nversion = "1"\n[tool.nab]\nresolution = "lowest"\n'
    )
    path.write_bytes(body.encode("utf-8"))

    with record_parses() as parsed:
        config = load_config_or_exit(path, discover_workspace=False)

    assert config.resolution is ResolutionStrategy.LOWEST
    assert parsed.count(body) == 1


def test_download_shares_one_project_parse_with_selection_and_resolution(
    hermetic_roots: Path,
    record_parses: Callable[[], AbstractContextManager[list[str]]],
) -> None:
    path = hermetic_roots / "pyproject.toml"
    body = '[project]\nname = "app"\n[dependency-groups]\ndev = []\n'
    path.write_bytes(body.encode())

    with record_parses() as parsed:
        run_cli(
            "download",
            str(path),
            "--all-groups",
            "--offline",
            "--output",
            str(hermetic_roots / "wheels"),
        )

    assert parsed.count(body) == 1


def test_lock_rejects_a_member_edit_instead_of_switching_inputs(
    hermetic_roots: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = hermetic_roots / "pyproject.toml"
    root.write_text(
        '[project]\nname="root"\nversion="1"\ndependencies=["member"]\n'
        '[tool.nab.workspace]\nmembers=["member"]\n',
        encoding="utf-8",
    )
    member = root.parent / "member" / "pyproject.toml"
    member.parent.mkdir()
    member.write_text('[project]\nname="member"\nversion="1"\n', encoding="utf-8")
    read = Path.read_bytes
    reads = []

    def edit_after_discovery(path: Path) -> bytes:
        data = read(path)
        if path == member:
            reads.append(data)
            if len(reads) == 1:
                member.write_text(
                    '[project]\nname="member"\nversion="2"\ndependencies=["missing"]\n',
                    encoding="utf-8",
                )
        return data

    monkeypatch.setattr(Path, "read_bytes", edit_after_discovery)
    run_cli("lock", str(root), "--offline", status=1)

    assert "project inputs changed while locking" in capsys.readouterr().err
    assert len(reads) == 2  # Discovery and the final validation.
    assert not (root.parent / "pylock.toml").exists()


def test_resolve_configuration_refuses_a_changed_prepared_project(
    hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_project_with_settings(hermetic_roots, 'resolution = "lowest"\n')
    original = load_path(path)
    prepared = PreparedProjectInput(
        path, original, original, identity={}, local_inputs=()
    )
    write_project_with_settings(hermetic_roots, 'resolution = "highest"\n')

    with pytest.raises(SystemExit, match="1"):
        load_config_or_exit(path, discover_workspace=False, project_input=prepared)

    assert "project inputs changed while locking" in capsys.readouterr().err


def _resolve_arguments(
    command: str, project: Path, output: Path, *flags: str
) -> Mapping[str, object]:
    """Observe settings at the resolver boundary while completing the command."""
    with patch(
        "nab._resolve.resolve_for_targets", wraps=resolve_for_targets
    ) as observed:
        run_cli(
            command,
            str(project),
            "--output",
            str(output),
            "--offline",
            "--no-cache",
            *flags,
        )

    (call,) = observed.call_args_list
    return call.kwargs


@pytest.mark.parametrize("command", ["lock", "download"])
def test_command_rejects_a_project_setting_in_user_config(
    command: str,
    hermetic_roots: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project = write_project_with_settings(hermetic_roots)
    output = hermetic_roots / ("pylock.toml" if command == "lock" else "vendor")
    write_toml(
        tmp_path / "usr" / "nab.toml", 'uploaded-prior-to = "2024-06-01T00:00:00Z"\n'
    )

    run_cli(command, str(project), "--offline", "--output", str(output), status=1)

    error = capsys.readouterr().err
    assert "config error" in error
    assert "'uploaded-prior-to' is a project-scope option" in error
    assert not output.exists()


def test_lock_exits_on_pyproject_user_key_via_fold(
    hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The parser fold: a USER key in pyproject [tool.nab] exits 1 with the
    registry category message, not the old unknown-key error."""
    write_project_with_settings(hermetic_roots, "offline = true\n")
    with pytest.raises(SystemExit):
        lock(hermetic_roots / "pyproject.toml", output=hermetic_roots / "pylock.toml")
    err = capsys.readouterr().err
    assert (
        "'offline' is a user-scope option and cannot be set in pyproject [tool.nab]"
        in err
    )
    assert "user-scope option" in err


def test_explicit_user_defaults_preserve_lock_bytes(hermetic_roots: Path) -> None:
    publish_artifacts(
        hermetic_roots / "simple",
        "foo",
        dict([_wheel("foo", "1.0")]),
        upload_time="2023-01-01T00:00:00Z",
    )
    project = _indexed_project(
        hermetic_roots, ("foo",), 'uploaded-prior-to = "2024-01-01T00:00:00Z"\n'
    )
    output = hermetic_roots / "pylock.toml"
    arguments = ("lock", str(project), "--output", str(output), "--no-cache")

    run_cli(*arguments)

    first = output.read_bytes()
    (package,) = _read_lock(output).packages
    assert (package.name, package.version) == ("foo", Version("1.0"))

    write_toml(
        hermetic_roots.parent / "usr" / "nab.toml",
        'format = "pylock"\noffline = false\n',
    )
    run_cli(*arguments)

    assert output.read_bytes() == first


@pytest.mark.parametrize("command", ["lock", "download"])
def test_specific_mode_replaces_the_project_matrix(
    hermetic_roots: Path, command: str
) -> None:
    index = hermetic_roots / "simple"
    publish_artifacts(index, "old", dict([_wheel("old", "1.0")]))
    filename, wheel = _wheel("new", "1.0")
    publish_artifacts(index, "new", {filename: wheel})
    project = _indexed_project(
        hermetic_roots,
        ("old; python_version < '3.13'", "new; python_version >= '3.13'"),
        _UNIVERSAL_TOOL_NAB,
    )
    output = hermetic_roots / ("pylock.toml" if command == "lock" else "wheels")

    run_cli(
        command,
        str(project),
        "--output",
        str(output),
        "--offline",
        "--no-cache",
        "--project-mode",
        "specific",
        "--python",
        "3.13",
    )

    if command == "lock":
        assert [package.name for package in _read_lock(output).packages] == ["new"]
    else:
        assert {path.name: path.read_bytes() for path in output.iterdir()} == {
            filename: wheel
        }


class TestProjectCliOverrides:
    """``--project-*`` overrides flow through ``nab lock`` into the resolve."""

    def _lock_inputs(self, proj: Path, out: Path, extra: list[str]) -> ResolveInputs:
        """The settings that argv hands the resolve."""
        inputs = _resolve_arguments("lock", proj, out, *extra)["inputs"]
        assert isinstance(inputs, ResolveInputs)
        return inputs

    def test_sdist_only_override_refuses_a_wheel_only_release(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        publish_artifacts(
            hermetic_roots / "simple", "foo", dict([_wheel("foo", "1.0")])
        )
        project = _indexed_project(
            hermetic_roots, ("foo",), 'dist-policy = "wheel-only"\n'
        )
        output = hermetic_roots / "pylock.toml"
        arguments = (
            "lock",
            str(project),
            "--output",
            str(output),
            "--offline",
            "--no-cache",
        )

        run_cli(*arguments)
        saved = output.read_bytes()
        capsys.readouterr()
        run_cli(*arguments, "--project-dist-policy", "sdist-only", status=1)

        diagnostic = capsys.readouterr().err
        assert "--project-dist-policy -> sdist-only" in diagnostic
        assert 'dist-policy = "sdist-only" excluded' in diagnostic
        assert output.read_bytes() == saved

    @pytest.mark.parametrize("enabled", [True, False])
    def test_project_assume_universal_deps_reaches_resolve(
        self, hermetic_roots: Path, enabled: bool
    ) -> None:
        proj = write_project_with_settings(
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
            ("--project-cache-built-metadata", True),
            ("--no-project-cache-built-metadata", False),
        ],
    )
    def test_cache_built_metadata_flag_reaches_lock(
        self, hermetic_roots: Path, flag: str, enabled: bool
    ) -> None:
        proj = write_project_with_settings(
            hermetic_roots, f"cache-built-metadata = {str(not enabled).lower()}\n"
        )

        inputs = self._lock_inputs(proj, hermetic_roots / "pylock.toml", [flag])

        assert inputs.cache_built_metadata is enabled

    def test_project_dist_policy_override_replaces_trust(
        self, hermetic_roots: Path
    ) -> None:
        # The CLI dist-policy flag is a bare policy, so it replaces the whole
        # policy and resets the sdist-trust flag a lower layer set.
        proj = write_project_with_settings(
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
        proj = write_project_with_settings(hermetic_roots, "build-requires-depth = 1\n")
        inputs = self._lock_inputs(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-build-requires-depth", "3"],
        )
        assert inputs.build_requires_depth == 3

    def test_project_build_policy_reaches_resolve(self, hermetic_roots: Path) -> None:
        # The file declares build-remote, so a resolve seeing never read it
        # off the flag.
        proj = write_project_with_settings(
            hermetic_roots, 'build-policy = "build-remote"\n'
        )
        inputs = self._lock_inputs(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-build-policy", "never"],
        )
        assert inputs.build_policy is BuildPolicy.NEVER

    def test_project_mode_universal_needs_a_declared_matrix(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # The other direction of the same flag: with no [tool.nab.matrix]
        # declared there are no targets, so universal mode is refused.
        proj = write_project_with_settings(hermetic_roots)
        out = hermetic_roots / "pylock.toml"

        run_cli(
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
        proj = write_project_with_settings(
            hermetic_roots, 'decision-order = "stable"\n'
        )
        inputs = self._lock_inputs(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-decision-order", "arrival"],
        )
        assert inputs.decision_order is DecisionOrder.ARRIVAL

    def test_repeated_constraints_replace_project_constraints(
        self, hermetic_roots: Path
    ) -> None:
        index = hermetic_roots / "simple"
        for name in ("a", "b", "c"):
            publish_artifacts(
                index, name, dict(_wheel(name, version) for version in ("1.0", "2.0"))
            )
        project = _indexed_project(
            hermetic_roots, ("a", "b", "c"), 'constraints = ["a<2"]\n'
        )
        output = hermetic_roots / "pylock.toml"

        # Each side of the project path supplies one of the replacement constraints.
        run_cli(
            "lock",
            "--project-constraint",
            "b<2",
            str(project),
            "--project-constraint",
            "c<2",
            "--output",
            str(output),
            "--offline",
            "--no-cache",
        )

        assert {
            package.name: package.version for package in _read_lock(output).packages
        } == {
            "a": Version("2.0"),
            "b": Version("1.0"),
            "c": Version("1.0"),
        }

    @pytest.mark.parametrize(
        ("remote", "expected_version"),
        [pytest.param(True, "1.0", id="http"), pytest.param(False, "2.0", id="local")],
    )
    def test_absolute_cutoff_controls_selection_and_the_lock_anchor(
        self,
        hermetic_roots: Path,
        capsys: pytest.CaptureFixture[str],
        remote: bool,
        expected_version: str,
    ) -> None:
        index = hermetic_roots / "simple"
        publish_artifacts(
            index,
            "foo",
            dict([_wheel("foo", "1.0")]),
            upload_time="2024-01-01T00:00:00Z",
        )
        listing = index / "foo" / "index.html"
        older = listing.read_text(encoding="utf-8")
        publish_artifacts(
            index,
            "foo",
            dict([_wheel("foo", "2.0")]),
            upload_time="2024-12-01T00:00:00Z",
        )
        listing.write_text(
            older + listing.read_text(encoding="utf-8"), encoding="utf-8"
        )
        output = hermetic_roots / "pylock.toml"
        server = serve_directory(index) if remote else nullcontext(index.as_uri())
        with server as url:
            project = _indexed_project(hermetic_roots, ("foo",), index_url=f"{url}/")
            run_cli(
                "lock",
                str(project),
                "--output",
                str(output),
                "--no-cache",
                "--project-uploaded-prior-to",
                "2024-06-01T00:00:00Z",
            )

        (package,) = _read_lock(output).packages
        assert package.version == Version(expected_version)
        assert read_lockfile_anchor(output) == datetime(2024, 6, 1, tzinfo=timezone.utc)
        assert "--project-uploaded-prior-to -> 2024-06-01" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["lock", "download"])
@pytest.mark.parametrize(
    ("project_config", "file_config", "flags", "root_version", "leaf_version"),
    [
        pytest.param("", "", (), "2.0", "2.0", id="default"),
        pytest.param("", 'resolution = "lowest"\n', (), "1.0", "1.0", id="nab-toml"),
        pytest.param(
            'resolution = "highest"\n',
            "",
            ("--project-resolution", "lowest"),
            "1.0",
            "1.0",
            id="cli",
        ),
        pytest.param(
            'resolution = "highest"\n',
            "",
            ("--setting", 'project.resolution="lowest"'),
            "1.0",
            "1.0",
            id="named-setting",
        ),
        pytest.param(
            "",
            'resolution = "lowest"\n',
            ("--project-resolution", "lowest-direct"),
            "1.0",
            "2.0",
            id="lowest-direct",
        ),
    ],
)
def test_resolution_settings_select_root_and_dependency_versions(
    hermetic_roots: Path,
    command: str,
    project_config: str,
    file_config: str,
    flags: tuple[str, ...],
    root_version: str,
    leaf_version: str,
) -> None:
    index = hermetic_roots / "simple"
    roots = dict(_wheel("example", version, "leaf>=1") for version in ("1.0", "2.0"))
    leaves = dict(_wheel("leaf", version) for version in ("1.0", "2.0"))
    publish_artifacts(index, "example", roots)
    publish_artifacts(index, "leaf", leaves)
    project = _indexed_project(hermetic_roots, ("example",), project_config)
    if file_config:
        write_toml(hermetic_roots / "nab.toml", file_config)
    output = hermetic_roots / ("pylock.toml" if command == "lock" else "wheels")

    run_cli(
        command,
        str(project),
        "--output",
        str(output),
        "--offline",
        "--no-cache",
        *flags,
    )

    if command == "lock":
        assert {
            package.name: str(package.version)
            for package in _read_lock(output).packages
        } == {
            "example": root_version,
            "leaf": leaf_version,
        }
    else:
        names = (
            f"example-{root_version}-py3-none-any.whl",
            f"leaf-{leaf_version}-py3-none-any.whl",
        )
        expected = {names[0]: roots[names[0]], names[1]: leaves[names[1]]}
        assert {path.name: path.read_bytes() for path in output.iterdir()} == expected


def test_plan_resolution_is_used_for_locking_and_reproduction(
    hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    publish_artifacts(
        hermetic_roots / "simple",
        "example",
        dict(_wheel("example", version) for version in ("1.0", "2.0")),
    )
    project = _indexed_project(
        hermetic_roots,
        ("example",),
        'resolution = "highest"\n[tool.nab.plans.oldest.settings]\nresolution = "lowest"\n',
    )
    output = hermetic_roots / "pylock.oldest.toml"
    arguments = ("lock", str(project), "--plan", "oldest", "--offline", "--no-cache")
    override = ("--project-resolution", "highest")

    run_cli(*arguments)

    (locked,) = _read_lock(output).packages
    assert locked.version == Version("1.0")
    saved = output.read_bytes()
    run_cli(*arguments, "--locked")
    run_cli(*arguments, "--reproduce")
    capsys.readouterr()

    run_cli(*arguments, *override, "--reproduce", status=1)
    assert "out of date" in capsys.readouterr().err
    assert output.read_bytes() == saved

    run_cli(*arguments, *override)
    (updated,) = _read_lock(output).packages
    assert updated.version == Version("2.0")


def test_download_reports_a_layered_config_error(
    hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = write_project_with_settings(hermetic_roots)
    write_toml(hermetic_roots.parent / "usr" / "nab.toml", 'resolution = "lowest"\n')
    output = hermetic_roots / "wheels"

    run_cli("download", str(project), "--output", str(output), "--no-cache", status=1)

    assert "config error" in capsys.readouterr().err
    assert not output.exists()


class TestDownloadCliOverrides:
    """``nab download``'s own flags reach the config the resolve reads."""

    def test_project_overrides_reach_the_config(self, hermetic_roots: Path) -> None:
        # The file declares something other than each flag's value, so a value
        # the resolve sees came off the command line. ``default-groups`` stays
        # undeclared because its empty-tuple default already differs.
        proj = write_project_with_settings(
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

        with proj.open("a", encoding="utf-8") as stream:
            stream.write(
                "[dependency-groups]\ndev = []\n[build-system]\nrequires = []\n"
            )

        kwargs = _resolve_arguments(
            "download",
            proj,
            hermetic_roots / "wheels",
            *(arg for pair in _DOWNLOAD_PROJECT_ARGV for arg in pair),
        )
        inputs = kwargs["inputs"]

        assert isinstance(inputs, ResolveInputs)

        assert inputs.resolution is ResolutionStrategy.LOWEST
        assert inputs.decision_order is DecisionOrder.ARRIVAL

        # Repeated --project-constraint accumulates, then replaces the list.
        assert inputs.constraints == ("b<2", "c<3")
        assert inputs.default_groups == ("dev",)
        assert inputs.base_group == "main-deps"
        assert inputs.build_group == "build-reqs"

        assert inputs.requires_python == ">=3.10"
        assert inputs.uploaded_prior_to == datetime(2024, 6, 1, tzinfo=timezone.utc)

        assert inputs.dist_policy is DistPolicy.SDIST_ONLY
        assert inputs.metadata_policy is MetadataPolicy.PREFER_WHEEL
        assert inputs.build_policy is BuildPolicy.NEVER
        assert inputs.allow_zip_sdists is True
        assert inputs.cache_built_metadata is True
        assert inputs.build_requires_depth == 3
        assert inputs.assume_universal_deps is True
        assert inputs.assume_consistent_metadata is True

    def test_every_project_flag_has_a_case(self) -> None:
        exercised = {flag for flag, _ in _DOWNLOAD_PROJECT_ARGV} | {"--project-mode"}
        assert exercised == {
            spec.cli_flag
            for spec in OPTIONS
            if spec.cli_flag is not None and spec.scope is Scope.PROJECT
        }


@pytest.mark.parametrize("command", ["lock", "download"])
@pytest.mark.parametrize(
    ("flag", "enabled"),
    [
        pytest.param("--project-allow-zip-sdists", True, id="allow-zip"),
        pytest.param("--no-project-allow-zip-sdists", False, id="deny-zip"),
    ],
)
def test_zip_sdist_flags_override_the_project_setting(
    hermetic_roots: Path, command: str, flag: str, enabled: bool
) -> None:
    wheel_filename, wheel = _wheel("foo", "1.0")
    zip_filename = "foo-2.0.zip"
    sdist = make_zip_sdist("foo", "2.0")
    publish_artifacts(
        hermetic_roots / "simple", "foo", {wheel_filename: wheel, zip_filename: sdist}
    )
    project = _indexed_project(
        hermetic_roots, ("foo",), f"allow-zip-sdists = {str(not enabled).lower()}\n"
    )
    output = hermetic_roots / ("pylock.toml" if command == "lock" else "wheels")

    run_cli(
        command, str(project), "--output", str(output), "--offline", "--no-cache", flag
    )

    if command == "lock":
        (package,) = _read_lock(output).packages
        assert package.version == Version("2.0" if enabled else "1.0")
    else:
        expected = {zip_filename: sdist} if enabled else {wheel_filename: wheel}
        assert {path.name: path.read_bytes() for path in output.iterdir()} == expected


def test_download_collects_files_for_the_cli_matrix(hermetic_roots: Path) -> None:
    versions = dict(_wheel("foo", version) for version in ("1.0", "2.0"))
    publish_artifacts(hermetic_roots / "simple", "foo", versions)
    project = _indexed_project(
        hermetic_roots,
        (
            "foo==1.0; python_version == '3.11' and sys_platform == 'linux'",
            "foo==2.0; python_version == '3.11' and sys_platform == 'darwin'",
        ),
    )
    output = hermetic_roots / "wheels"

    run_cli(
        "download",
        str(project),
        "--output",
        str(output),
        "--offline",
        "--no-cache",
        "--project-mode",
        "universal",
        "--project-matrix-python",
        "==3.11",
        "--project-matrix-platforms",
        "linux_x86_64",
        "macos_arm64",
    )

    assert {path.name: path.read_bytes() for path in output.iterdir()} == versions


def test_download_bypasses_workspace_members_when_discovery_is_disabled(
    hermetic_roots: Path,
) -> None:
    filename, wheel = _wheel("alpha", "1.0")
    publish_artifacts(hermetic_roots / "simple", "alpha", {filename: wheel})
    project = _indexed_project(
        hermetic_roots, ("alpha",), '[tool.nab.workspace]\nmembers = ["alpha"]\n'
    )
    write_toml(
        hermetic_roots / "alpha" / "pyproject.toml",
        '[project]\nname = "alpha"\nversion = "0"\ndependencies = []\n',
    )
    output = hermetic_roots / "wheels"
    args = (
        "download",
        str(project),
        "--output",
        str(output),
        "--offline",
        "--no-cache",
    )

    run_cli(*args)
    assert not list(output.iterdir())

    run_cli(*args, "--no-workspace-discovery")

    assert {path.name: path.read_bytes() for path in output.iterdir()} == {
        filename: wheel
    }
