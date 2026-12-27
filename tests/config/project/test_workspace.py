from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from nab.config.discovery import SourceRoots, discover_layers, read_env_layer
from nab.config.errors import SourceConfigError
from nab.config.ladder import (
    build_cli_layer,
    resolve_config,
)
from nab.config.model import (
    EnvironmentConfig,
    NabProjectConfig,
    read_pyproject_config,
)
from nab.config.report import render_explain
from nab_project.project_input.document import InputFormat
from nab_project.project_input.workspace import WorkspaceConfig
from nab_project.toml_io import loads
from nab_provider.errors import ConfigError
from nab_provider.policy import ResolveMode
from nab_provider.provider import (
    BuildPolicy,
    DistPolicy,
)
from nab_provider.sources.model import LocalSource
from nab_provider.sources.vcs_admission import VcsPolicy
from nab_provider.targets.tags import PlatformSpec

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager
from ..support import (
    UNIVERSAL_MATRIX,
    assemble_environment_flags,
    assemble_matrix_flags,
    inspect_setting,
    write_pyproject,
)


class TestCliOverridesFold:
    """``--project-*`` overrides fold into the resolved config."""

    def test_cli_override_beats_file_scalar(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\ndist-policy = "wheel-or-sdist"\n')
        config = read_pyproject_config(
            path, discover_workspace=False, cli_overrides={"dist-policy": "sdist-only"}
        )
        assert config.dist_policy is DistPolicy.SDIST_ONLY

    def test_cli_overrides_none_matches_no_overrides(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\ndist-policy = "sdist-only"\n')
        plain = read_pyproject_config(path, discover_workspace=False)
        explicit_none = read_pyproject_config(
            path, discover_workspace=False, cli_overrides=None
        )
        assert plain == explicit_none

    def test_cli_list_replaces_the_file_list(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nconstraints = ["a<1"]\n')
        config = read_pyproject_config(
            path, discover_workspace=False, cli_overrides={"constraints": ["b<2"]}
        )
        assert config.constraints == ("b<2",)

    def test_cli_mode_universal_requires_matrix(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[project]\nname = "x"\nversion = "0"\n')
        with pytest.raises(ConfigError) as excinfo:
            read_pyproject_config(
                path, discover_workspace=False, cli_overrides={"mode": "universal"}
            )
        message = str(excinfo.value)
        assert "pass --project-matrix-python and --project-matrix-platforms" in message
        assert "[tool.nab.matrix] to the project's pyproject.toml" in message
        assert "top-level [matrix] table to the project's nab.toml" in message
        assert "there is no --project-matrix" not in message

    def test_cli_mode_universal_satisfied_by_nab_toml_matrix(
        self, tmp_path: Path
    ) -> None:
        """A top-level [matrix] in nab.toml satisfies --project-mode universal."""
        path = write_pyproject(tmp_path, '[project]\nname = "x"\nversion = "0"\n')
        (tmp_path / "nab.toml").write_text(
            '[matrix]\npython = ">=3.11,<3.13"\nplatforms = ["linux_x86_64"]\n',
            encoding="utf-8",
        )
        config = read_pyproject_config(
            path, discover_workspace=False, cli_overrides={"mode": "universal"}
        )
        assert config.mode is ResolveMode.UNIVERSAL
        assert config.matrix is not None
        assert config.matrix.platforms == (PlatformSpec("linux_x86_64"),)

    def test_a_cli_matrix_narrows_the_file_matrix(self, tmp_path: Path) -> None:
        """A key no flag names keeps the value the project file declared."""
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\n'
            '[tool.nab.matrix]\npython = ">=3.11,<3.13"\n'
            'platforms = ["windows_amd64"]\n'
            'implementations = ["cpython", "pypy"]\n',
        )

        config = read_pyproject_config(
            path,
            discover_workspace=False,
            cli_overrides={
                "matrix": assemble_matrix_flags(
                    python="==3.11", platforms=("linux_x86_64",)
                )
            },
        )

        assert config.matrix is not None
        assert config.matrix.implementations == ("cpython", "pypy")
        assert config.matrix.platforms == (PlatformSpec("linux_x86_64"),)
        assert config.matrix.python == "==3.11"

    def test_cli_mode_specific_shadows_declared_matrix(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\n'
            '[tool.nab.matrix]\npython = ">=3.11,<3.13"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        config = read_pyproject_config(
            path, discover_workspace=False, cli_overrides={"mode": "specific"}
        )
        assert config.mode is ResolveMode.SPECIFIC
        assert config.matrix is None

    def test_a_complete_cli_matrix_takes_the_documented_defaults(
        self, tmp_path: Path
    ) -> None:
        """Flags with no file table get the documented defaults for the axes they omit."""
        path = write_pyproject(tmp_path, '[project]\nname = "x"\nversion = "0"\n')

        config = read_pyproject_config(
            path,
            discover_workspace=False,
            cli_overrides={
                "mode": "universal",
                "matrix": assemble_matrix_flags(
                    python=">=3.11,<3.13", platforms=("linux_x86_64",)
                ),
            },
        )

        assert config.matrix is not None
        assert config.matrix.python_order == "desc"
        assert config.matrix.implementations == ("cpython",)
        assert not config.matrix.python_patches

    def test_a_python_flag_folds_onto_a_declared_platform(self, tmp_path: Path) -> None:
        """The python axis moves and the declared machine stays."""
        path = write_pyproject(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\n'
            '[tool.nab.environment]\nplatform = "macos_arm64"\n',
        )

        config = read_pyproject_config(
            path,
            discover_workspace=False,
            cli_overrides={"environment": assemble_environment_flags(python="3.12")},
        )

        assert config.environment is not None
        assert config.environment.python == "3.12"
        assert config.environment.platform == PlatformSpec("macos_arm64")

    def test_an_environment_python_flag_names_the_key_not_the_flag(
        self, tmp_path: Path
    ) -> None:
        """The merged table is checked by the same hook a file table is."""
        path = write_pyproject(tmp_path, '[project]\nname = "x"\nversion = "0"\n')

        with pytest.raises(
            ConfigError, match=r"environment\.python must be a version like"
        ):
            read_pyproject_config(
                path,
                discover_workspace=False,
                cli_overrides={
                    "environment": assemble_environment_flags(python="3.12.x")
                },
            )


class TestWorkspace:
    """``[tool.nab.workspace]`` parses into a typed :class:`WorkspaceConfig`."""

    def test_absent_workspace_is_none(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab]\n")
        assert read_pyproject_config(path).workspace is None

    def test_members_round_trip(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab.workspace]\n"
            'members = ["airflow-core", "task-sdk", "providers/amazon"]\n',
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert config.workspace == WorkspaceConfig(
            members=("airflow-core", "task-sdk", "providers/amazon"),
        )

    def test_empty_members_round_trip(self, tmp_path: Path) -> None:
        # ``members = []`` is still a valid workspace declaration.
        path = write_pyproject(tmp_path, "[tool.nab.workspace]\nmembers = []\n")
        config = read_pyproject_config(path, discover_workspace=False)
        assert config.workspace == WorkspaceConfig(members=())

    def test_must_be_table(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nworkspace = "not-a-table"\n')
        with pytest.raises(ConfigError, match="workspace must be a table"):
            read_pyproject_config(path, discover_workspace=False)

    def test_unknown_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab.workspace]\nmembers = []\nbogus = 1\n",
        )
        with pytest.raises(ConfigError, match="workspace has unknown keys"):
            read_pyproject_config(path, discover_workspace=False)

    def test_members_reject_non_string_non_table_entries(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab.workspace]\nmembers = [1]\n")
        with pytest.raises(ConfigError, match=r"workspace.members\[0\]"):
            read_pyproject_config(path, discover_workspace=False)


class TestWorkspaceDiscoveryIntegration:
    """``read_pyproject_config`` runs workspace discovery by default."""

    def _ws(self, root: Path) -> Path:
        ws_pyproject = root / "pyproject.toml"
        ws_pyproject.parent.mkdir(parents=True, exist_ok=True)
        ws_pyproject.write_text(
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["pkg"]\n',
        )
        member_dir = root / "pkg"
        member_dir.mkdir(parents=True, exist_ok=True)
        (member_dir / "pyproject.toml").write_text(
            '[project]\nname = "alpha"\nversion = "0"\n',
        )
        return member_dir / "pyproject.toml"

    def test_member_document_controls_discovery_and_relative_sources(
        self, tmp_path: Path
    ) -> None:
        member = self._ws(tmp_path)
        document = loads(
            b'[project]\nname = "app"\n'
            b'[[tool.nab.local-sources]]\nname = "lib"\npath = "../lib"\n'
        )
        member.write_text(
            '[project]\nname = "edited"\n[tool.nab.workspace]\nmembers = []\n'
        )

        config = read_pyproject_config(member, project_document=document)

        assert config.workspace_member_names == {"app"}
        assert {src.name: src.path for src in config.local_sources} == {
            "app": str(member.parent.resolve()),
            "lib": str(tmp_path.resolve() / "lib"),
        }

    def test_default_discovery_synthesises_local_sources(self, tmp_path: Path) -> None:
        member = self._ws(tmp_path)
        config = read_pyproject_config(member)
        assert config.local_sources == (
            LocalSource(
                name="alpha",
                path=str(member.parent),
                editable=True,
                workspace_member_path="pkg",
            ),
        )
        assert config.build_policy is BuildPolicy.BUILD_LOCAL

    @pytest.mark.parametrize("filename", ["pyproject.toml", "nab.toml"])
    def test_discovery_skips_a_named_pipe_in_an_ancestor(
        self,
        tmp_path: Path,
        as_fifo: Callable[[Path], AbstractContextManager[None]],
        filename: str,
    ) -> None:
        (tmp_path / "pyproject.toml").write_text(
            '[tool.nab.workspace]\nmembers = ["projects/app"]\n'
        )
        directory = tmp_path / "projects" / "app"
        directory.mkdir(parents=True)
        app = directory / "pyproject.toml"
        app.write_text('[project]\nname = "app"\nversion = "1"\n')

        candidate = directory.parent / filename
        table = "tool.nab.workspace" if filename == "pyproject.toml" else "workspace"
        candidate.write_text(f"[{table}]\nmembers = []\n")
        with as_fifo(candidate):
            config = read_pyproject_config(app)

        assert config.workspace_member_names == {"app"}

    def test_explicit_local_source_wins_over_workspace_member(
        self, tmp_path: Path
    ) -> None:
        member = self._ws(tmp_path)
        # Bare ``/explicit/...`` is drive-relative on Windows; use tmp_path.
        explicit = (tmp_path / "explicit-alpha").resolve()
        member.write_text(
            '[project]\nname = "alpha"\nversion = "0"\n'
            "[tool.nab]\n"
            "[[tool.nab.local-sources]]\n"
            'name = "alpha"\n'
            f'path = "{explicit.as_posix()}"\n',
        )
        config = read_pyproject_config(member)
        assert config.local_sources == (LocalSource(name="alpha", path=str(explicit)),)

    def test_shadowed_member_excluded_from_workspace_member_names(
        self, tmp_path: Path
    ) -> None:
        member = self._ws(tmp_path)
        explicit = (tmp_path / "explicit-alpha").resolve()
        member.write_text(
            '[project]\nname = "alpha"\nversion = "0"\n'
            "[tool.nab]\n"
            "[[tool.nab.local-sources]]\n"
            'name = "alpha"\n'
            f'path = "{explicit.as_posix()}"\n',
        )
        config = read_pyproject_config(member)
        assert config.workspace_member_names == frozenset()

    def test_member_colliding_with_vcs_source_rejected(self, tmp_path: Path) -> None:
        """A discovered member sharing a vcs-source name is rejected at parse."""
        root = tmp_path / "pyproject.toml"
        root.write_text(
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["pkg"]\n'
            '[tool.nab.vcs]\npolicy = "allow"\n'
            "[[tool.nab.vcs-sources]]\n"
            'name = "Alpha"\n'
            'url = "git+https://github.com/me/alpha.git@abc"\n',
        )
        member_dir = tmp_path / "pkg"
        member_dir.mkdir()
        (member_dir / "pyproject.toml").write_text(
            '[project]\nname = "alpha"\nversion = "0"\n',
        )
        with pytest.raises(ConfigError, match="duplicate canonical name"):
            read_pyproject_config(root)

    def test_member_colliding_with_archive_source_rejected(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "pyproject.toml"
        root.write_text(
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["pkg"]\n'
            "[[tool.nab.archive-sources]]\n"
            'name = "alpha"\n'
            'url = "https://ex.com/alpha-1.0.tar.gz#sha256=' + "e" * 64 + '"\n',
        )
        member_dir = tmp_path / "pkg"
        member_dir.mkdir()
        (member_dir / "pyproject.toml").write_text(
            '[project]\nname = "alpha"\nversion = "0"\n',
        )
        with pytest.raises(ConfigError, match="duplicate canonical name"):
            read_pyproject_config(root)

    def test_workspace_keeps_an_explicit_never(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A workspace does not raise an explicit ``never``."""
        member = self._ws(tmp_path)
        member.write_text(
            '[project]\nname = "alpha"\nversion = "0"\n'
            "[tool.nab]\n"
            'build-policy = "never"\n',
        )
        with caplog.at_level("INFO", logger="nab.config.model"):
            config = read_pyproject_config(member)
        assert config.build_policy is BuildPolicy.NEVER
        assert not [
            record for record in caplog.records if "build-policy" in record.getMessage()
        ]

    def test_user_build_remote_policy_not_downgraded(self, tmp_path: Path) -> None:
        member = self._ws(tmp_path)
        member.write_text(
            '[project]\nname = "alpha"\nversion = "0"\n'
            "[tool.nab]\n"
            'build-policy = "build-remote"\n',
        )
        config = read_pyproject_config(member)
        assert config.build_policy is BuildPolicy.BUILD_REMOTE

    def test_universal_member_keeps_never(self, tmp_path: Path) -> None:
        """Universal mode forces never, and a workspace does not lift it."""
        member = self._ws(tmp_path)
        member.write_text(
            '[project]\nname = "alpha"\nversion = "0"\n'
            "[tool.nab]\n"
            'mode = "universal"\n' + UNIVERSAL_MATRIX,
        )
        config = read_pyproject_config(member)
        assert config.build_policy is BuildPolicy.NEVER

    def test_declared_platform_member_keeps_never(self, tmp_path: Path) -> None:
        """A declared platform forbids host builds, workspace or not."""
        member = self._ws(tmp_path)
        member.write_text(
            '[project]\nname = "alpha"\nversion = "0"\n'
            "[tool.nab]\n"
            'build-policy = "never"\n'
            "[tool.nab.environment]\n"
            'platform = "linux_x86_64"\n',
        )
        config = read_pyproject_config(member)
        assert config.build_policy is BuildPolicy.NEVER

    def test_declared_python_member_keeps_never(self, tmp_path: Path) -> None:
        """A python-only retarget stays on the host but still honours ``never``."""
        member = self._ws(tmp_path)
        member.write_text(
            '[project]\nname = "alpha"\nversion = "0"\n'
            "[tool.nab]\n"
            'build-policy = "never"\n'
            "[tool.nab.environment]\n"
            'python = "3.9"\n',
        )
        config = read_pyproject_config(member)
        assert config.build_policy is BuildPolicy.NEVER

    def test_declared_python_member_still_permits_a_build(self, tmp_path: Path) -> None:
        """A python-only retarget does not force ``never`` on its own.

        The platform axis is what forbids host builds; moving only the
        python axis leaves the default policy alone, so a member with
        dynamic metadata still builds.
        """
        member = self._ws(tmp_path)
        member.write_text(
            '[project]\nname = "alpha"\nversion = "0"\n'
            "[tool.nab.environment]\n"
            'python = "3.9"\n',
        )
        config = read_pyproject_config(member)
        assert config.build_policy is BuildPolicy.BUILD_LOCAL

    def test_discovery_carries_members_and_not_the_root_base_group(
        self, tmp_path: Path
    ) -> None:
        """A member takes the root's sources, never the name it gives its own.

        Discovery reads the root's ``members`` list and nothing else from
        it, so the two files each name their own dependencies.
        """
        member = self._ws(tmp_path)
        root = tmp_path / "pyproject.toml"
        root.write_text(
            root.read_text(encoding="utf-8") + '[tool.nab]\nbase-group = "root"\n',
            encoding="utf-8",
        )

        assert read_pyproject_config(root).base_group == "root"

        config = read_pyproject_config(member)
        assert config.base_group is None
        assert config.local_sources == (
            LocalSource(
                name="alpha",
                path=str(member.parent),
                editable=True,
                workspace_member_path="pkg",
            ),
        )

    def test_a_member_group_may_take_the_root_base_group_name(
        self, tmp_path: Path
    ) -> None:
        """Root and member dependency groups have separate marker namespaces.

        The root can reuse a member's group name for its base group. That
        name collides with a base group declared in the member's file.
        """
        member = self._ws(tmp_path)
        member.write_text(
            member.read_text(encoding="utf-8")
            + '[dependency-groups]\nroot = ["iniconfig"]\n',
            encoding="utf-8",
        )
        root = tmp_path / "pyproject.toml"
        root.write_text(
            root.read_text(encoding="utf-8") + '[tool.nab]\nbase-group = "root"\n',
            encoding="utf-8",
        )

        assert read_pyproject_config(root).base_group == "root"
        assert read_pyproject_config(member).base_group is None

        member.write_text(
            member.read_text(encoding="utf-8") + '[tool.nab]\nbase-group = "root"\n',
            encoding="utf-8",
        )
        with pytest.raises(ConfigError, match=r"^base-group 'root' and"):
            read_pyproject_config(member)

    def test_no_discovery_skips_walk(self, tmp_path: Path) -> None:
        member = self._ws(tmp_path)
        config = read_pyproject_config(member, discover_workspace=False)
        assert config.local_sources == ()
        assert config.build_policy is BuildPolicy.BUILD_LOCAL

    def test_no_workspace_ancestor_returns_unchanged_config(
        self, tmp_path: Path
    ) -> None:
        path = write_pyproject(tmp_path, '[project]\nname = "x"\nversion = "0"\n')
        config = read_pyproject_config(path)
        assert config == NabProjectConfig()

    def test_empty_members_adds_no_sources(self, tmp_path: Path) -> None:
        # A workspace root with members = [] is still a workspace, but
        # there are no LocalSources to add.
        ws_pyproject = tmp_path / "pyproject.toml"
        ws_pyproject.write_text(
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\nmembers = []\n",
        )
        member_dir = tmp_path / "pkg"
        member_dir.mkdir()
        member = member_dir / "pyproject.toml"
        member.write_text('[project]\nname = "alpha"\nversion = "0"\n')
        config = read_pyproject_config(member)
        assert config.local_sources == ()
        assert config.build_policy is BuildPolicy.BUILD_LOCAL

    def test_root_conflicts_and_defaults_do_not_flow_to_member(
        self, tmp_path: Path
    ) -> None:
        # Per the documented scope, only workspace members cross the
        # root/member boundary; conflicts, default-groups, and constraints
        # stay scoped to the file being locked.
        ws_pyproject = tmp_path / "pyproject.toml"
        ws_pyproject.write_text(
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab]\n"
            'default-groups = ["dev"]\n'
            'constraints = ["foo<2"]\n'
            'conflicts = [[{ extra = "cpu" }, { extra = "gpu" }]]\n'
            "[tool.nab.workspace]\n"
            'members = ["pkg"]\n',
        )
        member_dir = tmp_path / "pkg"
        member_dir.mkdir()
        member = member_dir / "pyproject.toml"
        member.write_text('[project]\nname = "alpha"\nversion = "0"\n')
        config = read_pyproject_config(member)
        assert config.default_groups == ()
        assert config.constraints == ()
        assert config.conflicts == ()

    def test_workspace_in_non_pyproject_project_file(self, tmp_path: Path) -> None:
        # ``nab lock alt.toml`` reads [tool.nab] from that file, so its
        # workspace drives discovery even though the walk-up would never
        # consider a file by that name.
        alt = tmp_path / "alt.toml"
        alt.write_text(
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["pkg"]\n',
        )

        member_dir = tmp_path / "pkg"
        member_dir.mkdir()
        (member_dir / "pyproject.toml").write_text(
            '[project]\nname = "alpha"\nversion = "0"\n',
        )

        config = read_pyproject_config(alt)

        assert config.local_sources == (
            LocalSource(
                name="alpha",
                path=str(member_dir),
                editable=True,
                workspace_member_path="pkg",
            ),
        )
        assert config.workspace_member_names == frozenset({"alpha"})

    def test_member_lock_finds_root_workspace_in_nab_toml(self, tmp_path: Path) -> None:
        # The root declares its workspace in nab.toml, so locking a member
        # has to walk up to it.
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "ws"\nversion = "0"\n',
        )
        (tmp_path / "nab.toml").write_text('[workspace]\nmembers = ["pkg"]\n')

        member_dir = tmp_path / "pkg"
        member_dir.mkdir()
        member = member_dir / "pyproject.toml"
        member.write_text(
            '[project]\nname = "alpha"\nversion = "0"\n'
            "[tool.nab]\n"
            'build-policy = "never"\n',
        )

        config = read_pyproject_config(member)

        assert config.local_sources == (
            LocalSource(
                name="alpha",
                path=str(member_dir),
                editable=True,
                workspace_member_path="pkg",
            ),
        )
        assert config.workspace_member_names == frozenset({"alpha"})
        assert config.build_policy is BuildPolicy.NEVER


def _explain(path: Path, key: str) -> str:
    roots = SourceRoots(project_dir=path.parent.resolve(), pyproject=path.resolve())
    layers = discover_layers(roots)
    effective = resolve_config(layers, read_env_layer({}), build_cli_layer({}))
    return render_explain(effective, key)


class TestProjectNabTomlConfiguresResolve:
    """A project-dir ``nab.toml`` functionally configures every PROJECT key.

    Each test sets a value ONLY in a project-dir ``nab.toml`` (never in
    pyproject) and asserts (a) ``read_pyproject_config`` (what the resolve
    consumes) reflects it and (b) ``nab config get/explain`` (the
    inspector) agrees, one representative key per structural type.
    """

    def _write(self, tmp_path: Path, pyproject: str, nab_toml: str) -> Path:
        path = tmp_path / "pyproject.toml"
        path.write_text(pyproject)
        (tmp_path / "nab.toml").write_text(nab_toml)
        return path

    def test_scalar_build_policy(self, tmp_path: Path) -> None:
        path = self._write(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\n',
            'build-policy = "never"\n',
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert config.build_policy is BuildPolicy.NEVER
        assert inspect_setting(path, "build-policy") == "never"
        assert "project" in _explain(path, "build-policy")

    def test_scalar_dist_policy_folds_trust(self, tmp_path: Path) -> None:
        path = self._write(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\n',
            '[dist-policy]\npolicy = "wheel-only"\ntrust-unverified-deps = true\n',
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert config.dist_policy is DistPolicy.WHEEL_ONLY
        assert config.trust_unverified_sdist_deps is True
        assert "wheel-only" in inspect_setting(path, "dist-policy")

    def test_table_vcs(self, tmp_path: Path) -> None:
        path = self._write(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\n',
            '[vcs]\npolicy = "allow"\nallowed-schemes = ["git+https"]\n',
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert config.vcs.policy is VcsPolicy.ALLOW
        assert config.vcs.allowed_schemes == frozenset({"git+https"})
        assert "policy=allow" in inspect_setting(path, "vcs")

    def test_table_environment(self, tmp_path: Path) -> None:
        path = self._write(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\n',
            '[environment]\npython = "3.12"\n',
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert config.environment == EnvironmentConfig(python="3.12")
        assert "python=3.12" in inspect_setting(path, "environment")

    def test_list_constraints(self, tmp_path: Path) -> None:
        path = self._write(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\n',
            'constraints = ["foo<2"]\n',
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert config.constraints == ("foo<2",)
        assert inspect_setting(path, "constraints") == "foo<2"

    def test_array_of_tables_indexes(self, tmp_path: Path) -> None:
        path = self._write(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\n',
            "[[indexes]]\n"
            'name = "internal"\n'
            'url = "https://pkgs.example.com/simple/"\n',
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert [i.name for i in config.indexes] == ["internal"]
        assert "internal=https://pkgs.example.com/simple/" in inspect_setting(
            path, "indexes"
        )

    def test_override_table_packages(self, tmp_path: Path) -> None:
        path = self._write(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\n',
            '[packages.numpy]\nbuild-policy = "never"\n',
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert override.name == "numpy"
        assert override.build_policy is BuildPolicy.NEVER
        assert "numpy" in inspect_setting(path, "packages")

    def test_override_table_index(self, tmp_path: Path) -> None:
        path = self._write(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\n',
            "[[indexes]]\n"
            'name = "internal"\n'
            'url = "https://pkgs.example.com/simple/"\n'
            '[index.internal]\ndist-policy = "wheel-only"\n',
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert config.index_overrides["internal"].dist_policy is DistPolicy.WHEEL_ONLY
        assert "internal" in inspect_setting(path, "index")

    def test_cross_field_matrix_and_mode(self, tmp_path: Path) -> None:
        path = self._write(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\n',
            'mode = "universal"\n'
            "[matrix]\n"
            'python = ">=3.11,<3.13"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert config.mode is ResolveMode.UNIVERSAL
        assert config.matrix is not None
        assert config.matrix.platforms == (PlatformSpec("linux_x86_64"),)
        # Universal mode forces build-policy to never even though the
        # project-nab.toml set no build-policy.
        assert config.build_policy is BuildPolicy.NEVER
        assert inspect_setting(path, "mode") == "universal"

    def test_uploaded_prior_to_duration_anchored(self, tmp_path: Path) -> None:
        # A P<n>D duration set in the project nab.toml anchors against the
        # lock anchor the resolve threads, not a fresh now().
        path = self._write(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\n',
            'uploaded-prior-to = "P4D"\n',
        )
        anchor = datetime(2024, 1, 5, tzinfo=timezone.utc)
        config = read_pyproject_config(path, discover_workspace=False, anchor=anchor)
        assert config.uploaded_prior_to == datetime(2024, 1, 1, tzinfo=timezone.utc)

    def test_table_workspace(self, tmp_path: Path) -> None:
        member_dir = tmp_path / "libs" / "foo"
        member_dir.mkdir(parents=True)
        (member_dir / "pyproject.toml").write_text(
            '[project]\nname = "foo"\nversion = "1.0"\n',
        )
        path = self._write(
            tmp_path,
            '[project]\nname = "root"\nversion = "0"\n'
            "[tool.nab]\n"
            'build-policy = "never"\n',
            '[workspace]\nmembers = ["libs/foo"]\n',
        )
        config = read_pyproject_config(path)
        assert config.local_sources == (
            LocalSource(
                name="foo",
                path=str(member_dir),
                editable=True,
                workspace_member_path="libs/foo",
            ),
        )
        assert config.workspace_member_names == frozenset({"foo"})
        assert config.build_policy is BuildPolicy.NEVER
        assert "members=['libs/foo']" in inspect_setting(path, "workspace")


class TestProjectNabTomlGateAndConflict:
    """The category check and cross-file conflict run on the resolve path."""

    def test_user_key_in_pyproject_still_rejected(self, tmp_path: Path) -> None:
        # A USER-scope key in pyproject [tool.nab] fails the category check. It
        # must still error when a project nab.toml is present.
        path = tmp_path / "pyproject.toml"
        path.write_text(
            '[project]\nname = "x"\nversion = "0"\n[tool.nab]\noffline = true\n'
        )
        (tmp_path / "nab.toml").write_text('resolution = "lowest"\n')
        with pytest.raises(
            SourceConfigError,
            match="user-scope option and cannot be set in pyproject",
        ):
            read_pyproject_config(path, discover_workspace=False)

    def test_conflict_across_project_files_rejected(self, tmp_path: Path) -> None:
        # The same scalar key set to different values in pyproject and the
        # project nab.toml is a hard error on the resolve path.
        path = tmp_path / "pyproject.toml"
        path.write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            '[tool.nab]\nbuild-policy = "build-local"\n'
        )
        (tmp_path / "nab.toml").write_text('build-policy = "never"\n')
        with pytest.raises(SourceConfigError, match="conflicting values"):
            read_pyproject_config(path, discover_workspace=False)

    def test_list_conflict_across_project_files_rejected(self, tmp_path: Path) -> None:
        # A list is compared whole like a scalar, so two project files
        # declaring different constraints is the same hard error.
        path = tmp_path / "pyproject.toml"
        path.write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            '[tool.nab]\nconstraints = ["foo<2"]\n'
        )
        (tmp_path / "nab.toml").write_text('constraints = ["bar<3"]\n')
        with pytest.raises(SourceConfigError, match="conflicting values"):
            read_pyproject_config(path, discover_workspace=False)

    def test_table_conflict_across_project_files_rejected(self, tmp_path: Path) -> None:
        # A table is compared whole too, so disjoint sub-keys across the two
        # files conflict rather than folding into an environment neither
        # file declares.
        path = tmp_path / "pyproject.toml"
        path.write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            '[tool.nab.environment]\npython = "3.12"\n'
        )
        (tmp_path / "nab.toml").write_text('[environment]\nplatform = "linux_x86_64"\n')
        with pytest.raises(SourceConfigError, match="conflicting values"):
            read_pyproject_config(path, discover_workspace=False)


class TestPyprojectParseCount:
    """Dependency declarations and the settings layer share one TOML parse."""

    def test_the_key_check_and_requires_python_share_a_parse(
        self,
        record_parses: Callable[[], AbstractContextManager[list[str]]],
        tmp_path: Path,
    ) -> None:
        """The unknown-key check and ``[project].requires-python`` read once."""
        body = (
            '[project]\nname = "x"\nversion = "0"\nrequires-python = ">=3.9"\n'
            '[tool.nab]\nresolution = "lowest"\n'
        )
        path = tmp_path / "pyproject.toml"
        path.write_bytes(body.encode())

        with record_parses() as parsed:
            config = read_pyproject_config(path, discover_workspace=False)

        assert parsed.count(body) == 1
        assert config.requires_python == ">=3.9"
        assert config.resolution.value == "lowest"

    def test_script_requirements_and_settings_share_a_parse(
        self,
        record_parses: Callable[[], AbstractContextManager[list[str]]],
        tmp_path: Path,
    ) -> None:
        body = (
            'requires-python = ">=3.10"\ndependencies = []\n'
            '[tool.nab]\nresolution = "lowest"'
        )
        path = tmp_path / "tool.py"
        comments = "".join(f"# {line}\n" for line in body.splitlines())
        path.write_text(f"# /// script\n{comments}# ///\n", encoding="utf-8")

        with record_parses() as parsed:
            config = read_pyproject_config(path, input_format=InputFormat.SCRIPT)

        assert parsed.count(body) == 1
        assert config.requires_python == ">=3.10"
        assert config.resolution.value == "lowest"

    def test_the_declared_group_check_shares_that_parse(
        self,
        record_parses: Callable[[], AbstractContextManager[list[str]]],
        tmp_path: Path,
    ) -> None:
        """``base-group`` is checked against ``[dependency-groups]`` off it too."""
        body = (
            '[project]\nname = "x"\nversion = "0"\n'
            "[dependency-groups]\ndev = []\n"
            '[tool.nab]\nbase-group = "dev"\n'
        )
        path = tmp_path / "pyproject.toml"
        path.write_bytes(body.encode())

        with (
            record_parses() as parsed,
            pytest.raises(ConfigError, match="are the same name"),
        ):
            read_pyproject_config(path, discover_workspace=False)

        assert parsed.count(body) == 1
