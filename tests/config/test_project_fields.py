from __future__ import annotations

import logging
from pathlib import Path

import pytest

from nab.config.discovery import (
    SourceRoots,
)
from nab.config.errors import SourceConfigError
from nab.config.ladder import (
    SourceKind,
)
from nab.config.registry import OPTIONS
from nab.config.report import (
    render_explain,
    render_get,
    render_list,
)
from nab_project.conflicts import (
    ConflictKind,
    ConflictMember,
    ConflictPolicy,
    ConflictSet,
)
from nab_project.project_input.workspace import WorkspaceConfig
from nab_provider.index.config import IndexConfig, SimpleSerialization
from nab_provider.policy import ResolveMode
from nab_provider.provider import (
    BuildPolicy,
    DistPolicy,
)
from nab_provider.sources.model import ArchiveSource, VcsSource
from nab_provider.sources.vcs_admission import VcsConfig, VcsPolicy
from nab_provider.targets.matrix import Matrix
from nab_provider.targets.tags import PlatformSpec

from .support import resolve_layers, write_project_with_settings, write_toml


class TestScalarProjectOptions:
    """The scalar PROJECT options: mode, requires-python, uploaded-prior-to,
    dist-policy, build-policy.  Each reuses the single-environment parser,
    so the value and validation messages match the pyproject path; the new
    surface is the project-dir nab.toml home, the category check, the
    cross-file conflict check, and nab config visibility.
    """

    @pytest.mark.parametrize("enabled", [False, True])
    def test_allow_zip_sdists_from_project_nab_toml(
        self, tmp_path: Path, enabled: bool
    ) -> None:
        write_project_with_settings(tmp_path)
        write_toml(
            tmp_path / "nab.toml", f"allow-zip-sdists = {str(enabled).lower()}\n"
        )
        effective = resolve_layers(SourceRoots(project_dir=tmp_path))[
            "allow-zip-sdists"
        ]

        assert effective.value is enabled
        assert effective.origin.kind is SourceKind.PROJECT_TOML

    @pytest.mark.parametrize("enabled", [False, True])
    def test_allow_zip_sdists_cli_overrides_project(
        self, tmp_path: Path, enabled: bool
    ) -> None:
        write_project_with_settings(
            tmp_path, f"allow-zip-sdists = {str(not enabled).lower()}\n"
        )
        effective = resolve_layers(
            SourceRoots(project_dir=tmp_path), cli={"allow-zip-sdists": enabled}
        )["allow-zip-sdists"]

        assert effective.value is enabled
        assert effective.origin.kind is SourceKind.CLI

    def test_allow_zip_sdists_conflicting_project_files(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, "allow-zip-sdists = true\n")
        write_toml(tmp_path / "nab.toml", "allow-zip-sdists = false\n")
        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_allow_zip_sdists_rejected_in_user_settings(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(tmp_path / "usr" / "nab.toml", "allow-zip-sdists = true\n")
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(SourceRoots(user_toml=user, project_dir=tmp_path))

    @pytest.mark.parametrize("value", ['"yes"', "1", "[]"])
    def test_allow_zip_sdists_rejects_non_boolean(
        self, tmp_path: Path, value: str
    ) -> None:
        write_project_with_settings(tmp_path, f"allow-zip-sdists = {value}\n")
        with pytest.raises(SourceConfigError, match="allow-zip-sdists must be"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_mode_from_pyproject(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'mode = "universal"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["mode"].value is ResolveMode.UNIVERSAL
        assert eff["mode"].origin.kind is SourceKind.PYPROJECT

    def test_mode_from_project_nab_toml(self, tmp_path: Path) -> None:
        # New capability: a PROJECT scalar set in the project-dir nab.toml.
        write_project_with_settings(tmp_path)
        write_toml(tmp_path / "nab.toml", 'mode = "universal"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["mode"].value is ResolveMode.UNIVERSAL
        assert eff["mode"].origin.kind is SourceKind.PROJECT_TOML

    def test_mode_in_user_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(tmp_path / "usr" / "nab" / "nab.toml", 'mode = "universal"\n')
        roots = SourceRoots(user_toml=user, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_mode_in_system_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        sys_toml = write_toml(tmp_path / "etc" / "nab.toml", 'mode = "universal"\n')
        roots = SourceRoots(system_toml=sys_toml, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_nab_mode_env_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        write_project_with_settings(tmp_path)
        with caplog.at_level(logging.WARNING, logger="nab_project"):
            resolve_layers(
                SourceRoots(project_dir=tmp_path), environ={"NAB_MODE": "universal"}
            )
        assert "NAB_MODE" in caplog.text
        assert "not env-settable" in caplog.text

    def test_mode_bad_value_keeps_existing_message(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'mode = "sideways"\n')
        with pytest.raises(SourceConfigError, match="mode must be one of"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_mode_cross_file_conflict(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'mode = "universal"\n')
        write_toml(tmp_path / "nab.toml", 'mode = "specific"\n')
        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_mode_identical_across_files_ok(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'mode = "universal"\n')
        write_toml(tmp_path / "nab.toml", 'mode = "universal"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["mode"].value is ResolveMode.UNIVERSAL

    def test_requires_python_from_project_nab_toml(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(tmp_path / "nab.toml", 'requires-python = ">=3.11"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["requires-python"].value == ">=3.11"
        assert eff["requires-python"].origin.kind is SourceKind.PROJECT_TOML

    def test_requires_python_in_user_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(
            tmp_path / "usr" / "nab" / "nab.toml", 'requires-python = ">=3.11"\n'
        )
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(SourceRoots(user_toml=user, project_dir=tmp_path))

    def test_requires_python_bad_specifier_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'requires-python = "3.11"\n')
        with pytest.raises(SourceConfigError, match="PEP 440 specifier"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_dist_policy_scalar_from_pyproject(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'dist-policy = "sdist-only"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["dist-policy"].value == (DistPolicy.SDIST_ONLY, False)

    def test_dist_policy_table_folds_trust(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            "[tool.nab.dist-policy]\n"
            'policy = "sdist-only"\n'
            "trust-unverified-deps = true\n",
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["dist-policy"].value == (DistPolicy.SDIST_ONLY, True)

    def test_dist_policy_in_user_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(
            tmp_path / "usr" / "nab" / "nab.toml", 'dist-policy = "sdist-only"\n'
        )
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(SourceRoots(user_toml=user, project_dir=tmp_path))

    def test_dist_policy_bad_value_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'dist-policy = "nonsense"\n')
        with pytest.raises(SourceConfigError, match="dist-policy must be one of"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_build_policy_from_project_nab_toml(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(tmp_path / "nab.toml", 'build-policy = "never"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["build-policy"].value is BuildPolicy.NEVER

    def test_build_policy_in_user_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(
            tmp_path / "usr" / "nab" / "nab.toml", 'build-policy = "never"\n'
        )
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(SourceRoots(user_toml=user, project_dir=tmp_path))

    def test_build_policy_bad_value_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'build-policy = "nonsense"\n')
        with pytest.raises(SourceConfigError, match="build-policy must be one of"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_uploaded_prior_to_absolute_normalised(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path, 'uploaded-prior-to = "2026-05-01T00:00:00Z"\n'
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert str(eff["uploaded-prior-to"].value) == "2026-05-01 00:00:00+00:00"

    def test_uploaded_prior_to_duration_carried_raw(self, tmp_path: Path) -> None:
        # Hazard: a P<n>D duration must not re-anchor to now in the registry
        # path, so it is carried as its raw string (anchor-free).
        write_project_with_settings(tmp_path, 'uploaded-prior-to = "P4D"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["uploaded-prior-to"].value == "P4D"

    def test_uploaded_prior_to_duration_identical_across_files_ok(
        self, tmp_path: Path
    ) -> None:
        # Two identical raw durations across the project files must not read
        # as conflicting (they would if each re-anchored to now).
        write_project_with_settings(tmp_path, 'uploaded-prior-to = "P4D"\n')
        write_toml(tmp_path / "nab.toml", 'uploaded-prior-to = "P4D"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["uploaded-prior-to"].value == "P4D"

    def test_uploaded_prior_to_duration_cross_file_conflict(
        self, tmp_path: Path
    ) -> None:
        write_project_with_settings(tmp_path, 'uploaded-prior-to = "P4D"\n')
        write_toml(tmp_path / "nab.toml", 'uploaded-prior-to = "P9D"\n')
        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_uploaded_prior_to_in_user_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(
            tmp_path / "usr" / "nab" / "nab.toml", 'uploaded-prior-to = "P4D"\n'
        )
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(SourceRoots(user_toml=user, project_dir=tmp_path))

    def test_uploaded_prior_to_bad_value_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'uploaded-prior-to = "not-a-date"\n')
        with pytest.raises(SourceConfigError, match="ISO 8601 datetime"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_scalar_keys_visible_in_list(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            'mode = "universal"\n'
            'requires-python = ">=3.11"\n'
            'build-policy = "never"\n'
            'dist-policy = "sdist-only"\n'
            'uploaded-prior-to = "P4D"\n'
            "[tool.nab.matrix]\n"
            'python = ">=3.11"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        out = render_list(eff)
        for key in (
            "mode",
            "requires-python",
            "uploaded-prior-to",
            "dist-policy",
            "build-policy",
        ):
            assert key in out

    def test_dist_policy_default_render(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["dist-policy"].spec.render(eff["dist-policy"].value) == (
            "wheel-or-sdist"
        )

    def test_uploaded_prior_to_default_render(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["uploaded-prior-to"].spec.render(None) == "<none>"

    def test_requires_python_default_render(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["requires-python"].spec.render(None) == "<none>"


class TestTableProjectOptions:
    """The PROJECT table options for VCS and workspaces.

    Set these tables in ``[tool.nab]`` or the adjacent ``nab.toml``. The
    tests cover rejected sources, conflicts between the two files, and
    inspection through ``nab config``. Both files use the same parser.
    """

    def test_vcs_from_pyproject(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            '[tool.nab.vcs]\npolicy = "allow"\nallowed-schemes = ["git+https"]\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        value = eff["vcs"].value
        assert value.policy is VcsPolicy.ALLOW
        assert value.allowed_schemes == frozenset({"git+https"})
        assert eff["vcs"].origin.kind is SourceKind.PYPROJECT

    def test_vcs_from_project_nab_toml(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(tmp_path / "nab.toml", '[vcs]\npolicy = "allow"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["vcs"].value.policy is VcsPolicy.ALLOW
        assert eff["vcs"].origin.kind is SourceKind.PROJECT_TOML

    def test_vcs_in_system_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        sys_toml = write_toml(
            tmp_path / "etc" / "nab.toml", '[vcs]\npolicy = "allow"\n'
        )
        roots = SourceRoots(system_toml=sys_toml, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_nab_vcs_env_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        write_project_with_settings(tmp_path)
        with caplog.at_level(logging.WARNING, logger="nab_project"):
            resolve_layers(SourceRoots(project_dir=tmp_path), environ={"NAB_VCS": "x"})
        assert "NAB_VCS" in caplog.text
        assert "not env-settable" in caplog.text

    def test_vcs_bad_value_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, '[tool.nab.vcs]\npolicy = "sometimes"\n')
        with pytest.raises(SourceConfigError, match=r"vcs\.policy must be one of"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_vcs_cross_file_conflict(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, '[tool.nab.vcs]\npolicy = "allow"\n')
        write_toml(tmp_path / "nab.toml", '[vcs]\npolicy = "block"\n')
        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_vcs_cross_file_disjoint_sub_keys_still_conflict(
        self, tmp_path: Path
    ) -> None:
        # vcs is compared as one value, not folded sub-key by sub-key, so
        # disjoint sub-keys across the two project files still conflict.
        write_project_with_settings(tmp_path, '[tool.nab.vcs]\npolicy = "allow"\n')
        write_toml(tmp_path / "nab.toml", "[vcs]\nrequire-pin = true\n")
        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_vcs_identical_across_files_ok(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, '[tool.nab.vcs]\npolicy = "allow"\n')
        write_toml(tmp_path / "nab.toml", '[vcs]\npolicy = "allow"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["vcs"].value.policy is VcsPolicy.ALLOW
        assert eff["vcs"].origin.kind is SourceKind.PROJECT_TOML

    def test_vcs_default_render(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["vcs"].spec.render(VcsConfig()) == "policy=declared"

    def test_vcs_render_full(self) -> None:
        spec = next(s for s in OPTIONS if s.key == "vcs")
        rendered = spec.render(
            VcsConfig(
                policy=VcsPolicy.ALLOW,
                allowed_schemes=frozenset({"git+https"}),
                allowed_repos=("https://example.test/repo",),
                require_pin=False,
            )
        )
        assert "policy=allow" in rendered
        assert "allowed-schemes=['git+https']" in rendered
        assert "allowed-repos=['https://example.test/repo']" in rendered
        assert "require-pin=false" in rendered

    def test_workspace_from_pyproject(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path, '[tool.nab.workspace]\nmembers = ["pkgs/a"]\n'
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["workspace"].value == WorkspaceConfig(members=("pkgs/a",))
        assert eff["workspace"].origin.kind is SourceKind.PYPROJECT

    def test_workspace_from_project_nab_toml(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(tmp_path / "nab.toml", '[workspace]\nmembers = ["pkgs/b"]\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["workspace"].value == WorkspaceConfig(members=("pkgs/b",))
        assert eff["workspace"].origin.kind is SourceKind.PROJECT_TOML

    def test_workspace_in_user_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(
            tmp_path / "usr" / "nab.toml", '[workspace]\nmembers = ["pkgs/a"]\n'
        )
        roots = SourceRoots(user_toml=user, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_nab_workspace_env_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        write_project_with_settings(tmp_path)
        with caplog.at_level(logging.WARNING, logger="nab_project"):
            resolve_layers(
                SourceRoots(project_dir=tmp_path), environ={"NAB_WORKSPACE": "x"}
            )
        assert "NAB_WORKSPACE" in caplog.text
        assert "not env-settable" in caplog.text

    def test_workspace_bad_value_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path, '[tool.nab.workspace]\nmember = ["pkgs/a"]\n'
        )
        with pytest.raises(SourceConfigError, match="workspace has unknown keys"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_workspace_cross_file_conflict(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path, '[tool.nab.workspace]\nmembers = ["pkgs/a"]\n'
        )
        write_toml(tmp_path / "nab.toml", '[workspace]\nmembers = ["pkgs/b"]\n')
        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_workspace_identical_across_files_ok(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path, '[tool.nab.workspace]\nmembers = ["pkgs/a"]\n'
        )
        write_toml(tmp_path / "nab.toml", '[workspace]\nmembers = ["pkgs/a"]\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["workspace"].value == WorkspaceConfig(members=("pkgs/a",))
        assert eff["workspace"].origin.kind is SourceKind.PROJECT_TOML

    def test_workspace_default_render(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["workspace"].value is None
        assert eff["workspace"].spec.render(None) == "<none>"

    def test_workspace_render_members(self) -> None:
        spec = next(s for s in OPTIONS if s.key == "workspace")
        assert spec.render(WorkspaceConfig(members=("a", "b"))) == "members=['a', 'b']"

    def test_table_keys_visible_in_config(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            "[tool.nab.vcs]\n"
            'policy = "allow"\n'
            "[tool.nab.workspace]\n"
            'members = ["pkgs/a"]\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        out = render_list(eff)
        for key in ("vcs", "workspace"):
            assert key in out
        assert render_get(eff, "vcs").strip().startswith("policy=allow")
        explained = render_explain(eff, "workspace")
        assert "members=['pkgs/a']" in explained

    def test_table_rows_are_file_only(self) -> None:
        for key in ("vcs", "workspace"):
            spec = next(s for s in OPTIONS if s.key == key)
            assert spec.cli_flag is None
            assert spec.cli_param is None


class TestArrayProjectOptions:
    """The PROJECT array options: constraints, default-groups.

    ``constraints`` and ``default-groups`` use the project list parser
    and appear in ``nab config``. The highest source supplies the whole
    list. Different lists in the two project files cause a conflict.
    """

    def test_constraints_from_pyproject(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'constraints = ["urllib3<2"]\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["constraints"].value == ("urllib3<2",)
        assert eff["constraints"].origin.kind is SourceKind.PYPROJECT

    def test_constraints_from_project_nab_toml(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(tmp_path / "nab.toml", 'constraints = ["certifi>=2024"]\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["constraints"].value == ("certifi>=2024",)
        assert eff["constraints"].origin.kind is SourceKind.PROJECT_TOML

    def test_constraints_in_user_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(
            tmp_path / "usr" / "nab.toml", 'constraints = ["urllib3<2"]\n'
        )
        roots = SourceRoots(user_toml=user, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_constraints_in_system_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        sys_toml = write_toml(tmp_path / "etc" / "nab.toml", 'constraints = ["a"]\n')
        roots = SourceRoots(system_toml=sys_toml, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_nab_constraints_env_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        write_project_with_settings(tmp_path)
        with caplog.at_level(logging.WARNING, logger="nab_project"):
            resolve_layers(
                SourceRoots(project_dir=tmp_path), environ={"NAB_CONSTRAINTS": "x"}
            )
        assert "NAB_CONSTRAINTS" in caplog.text
        assert "not env-settable" in caplog.text

    def test_constraints_bad_pep508_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'constraints = ["not a valid !! req"]\n')
        with pytest.raises(SourceConfigError, match="is not a valid requirement"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_constraints_non_list_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'constraints = "urllib3<2"\n')
        with pytest.raises(SourceConfigError, match="must be a list of strings"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_constraints_cross_file_conflict(self, tmp_path: Path) -> None:
        # A list at the same rung raises the hard error a scalar does.
        write_project_with_settings(tmp_path, 'constraints = ["urllib3<2"]\n')
        write_toml(tmp_path / "nab.toml", 'constraints = ["certifi>=2024"]\n')
        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_constraints_identical_lists_across_files_ok(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'constraints = ["urllib3<2"]\n')
        write_toml(tmp_path / "nab.toml", 'constraints = ["urllib3<2"]\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["constraints"].value == ("urllib3<2",)
        assert eff["constraints"].origin.kind is SourceKind.PROJECT_TOML

    def test_default_groups_from_pyproject(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'default-groups = ["dev"]\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["default-groups"].value == ("dev",)
        assert eff["default-groups"].origin.kind is SourceKind.PYPROJECT

    def test_default_groups_from_project_nab_toml(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(tmp_path / "nab.toml", 'default-groups = ["docs"]\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["default-groups"].value == ("docs",)
        assert eff["default-groups"].origin.kind is SourceKind.PROJECT_TOML

    def test_default_groups_in_user_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(tmp_path / "usr" / "nab.toml", 'default-groups = ["dev"]\n')
        roots = SourceRoots(user_toml=user, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_nab_default_groups_env_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        write_project_with_settings(tmp_path)
        with caplog.at_level(logging.WARNING, logger="nab_project"):
            resolve_layers(
                SourceRoots(project_dir=tmp_path),
                environ={"NAB_DEFAULT_GROUPS": "x"},
            )
        assert "NAB_DEFAULT_GROUPS" in caplog.text
        assert "not env-settable" in caplog.text

    def test_default_groups_non_string_item_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, "default-groups = [1]\n")
        with pytest.raises(SourceConfigError, match="must be a string"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_default_groups_cross_file_conflict(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'default-groups = ["dev"]\n')
        write_toml(tmp_path / "nab.toml", 'default-groups = ["docs"]\n')
        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_array_defaults_empty(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["constraints"].value == ()
        assert eff["constraints"].origin.kind is SourceKind.DEFAULT
        assert eff["default-groups"].value == ()

    def test_array_default_render(self) -> None:
        spec = next(s for s in OPTIONS if s.key == "constraints")
        assert spec.render(()) == "<none>"
        assert spec.render(("a", "b")) == "a, b"

    def test_array_keys_visible_in_config(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            'constraints = ["urllib3<2"]\ndefault-groups = ["dev"]\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        out = render_list(eff)
        for key in ("constraints", "default-groups"):
            assert key in out
        assert render_get(eff, "constraints").strip() == "urllib3<2"
        explained = render_explain(eff, "default-groups")
        assert "dev" in explained

    def test_array_explain_shows_both_project_files(self, tmp_path: Path) -> None:
        # Both project-file bindings show in the explain stack, ordered
        # low -> high, even though only the higher one is the value.
        write_project_with_settings(tmp_path, 'constraints = ["urllib3<2"]\n')
        write_toml(tmp_path / "nab.toml", 'constraints = ["urllib3<2"]\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        stack_kinds = [origin.kind for origin, _ in eff["constraints"].stack]
        assert stack_kinds == [SourceKind.PYPROJECT, SourceKind.PROJECT_TOML]

    def test_array_cli_flag_replaces_the_file_list(self, tmp_path: Path) -> None:
        # The CLI is the highest rung, so its list replaces the file's list.
        write_project_with_settings(tmp_path, 'constraints = ["urllib3<2"]\n')
        eff = resolve_layers(
            SourceRoots(project_dir=tmp_path), cli={"constraints": ("certifi>=2024",)}
        )
        assert eff["constraints"].value == ("certifi>=2024",)
        assert eff["constraints"].origin.kind is SourceKind.CLI
        explained = render_explain(eff, "constraints")
        assert "urllib3<2" in explained
        assert "shadowed" in explained
        assert render_get(eff, "constraints").strip() == "certifi>=2024"

    def test_array_project_rows_have_repeatable_cli_flags(self) -> None:
        for key, flag in (
            ("constraints", "--project-constraint"),
            ("default-groups", "--project-default-group"),
        ):
            spec = next(s for s in OPTIONS if s.key == key)
            assert spec.cli_flag == flag


class TestArrayOfTablesSources:
    """Project files declare indexes, local sources, and VCS sources.

    The same parser validates each file, and ``nab config`` shows the
    effective list. Each file rejects duplicate names within its list.
    Different lists in the two project files cause a conflict.
    """

    def test_indexes_from_pyproject(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            '[[tool.nab.indexes]]\nname = "pypi"\nurl = "https://pypi.org/simple/"\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        value = eff["indexes"].value
        assert [i.name for i in value] == ["pypi"]
        assert eff["indexes"].origin.kind is SourceKind.PYPROJECT

    def test_indexes_from_project_nab_toml(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(
            tmp_path / "nab.toml",
            '[[indexes]]\nname = "extra"\nurl = "https://extra/simple/"\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert [i.name for i in eff["indexes"].value] == ["extra"]
        assert eff["indexes"].origin.kind is SourceKind.PROJECT_TOML

    def test_indexes_default_is_pypi(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        value = eff["indexes"].value
        assert [i.name for i in value] == ["pypi"]
        assert eff["indexes"].origin.kind is SourceKind.DEFAULT

    def test_indexes_in_user_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(
            tmp_path / "usr" / "nab.toml",
            '[[indexes]]\nname = "pypi"\nurl = "https://pypi.org/simple/"\n',
        )
        roots = SourceRoots(user_toml=user, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_indexes_in_system_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        sys_toml = write_toml(
            tmp_path / "etc" / "nab.toml",
            '[[indexes]]\nname = "pypi"\nurl = "https://pypi.org/simple/"\n',
        )
        roots = SourceRoots(system_toml=sys_toml, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_nab_indexes_env_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        write_project_with_settings(tmp_path)
        with caplog.at_level(logging.WARNING, logger="nab_project"):
            resolve_layers(
                SourceRoots(project_dir=tmp_path), environ={"NAB_INDEXES": "x"}
            )
        assert "NAB_INDEXES" in caplog.text
        assert "not env-settable" in caplog.text

    def test_indexes_bad_shape_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'indexes = "pypi"\n')
        with pytest.raises(SourceConfigError, match="must be an array of tables"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_indexes_unknown_key_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            '[[tool.nab.indexes]]\nname = "x"\nurl = "u"\nbogus = "y"\n',
        )
        with pytest.raises(SourceConfigError, match=r"indexes\[0\] has unknown keys"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_indexes_cross_file_conflict(self, tmp_path: Path) -> None:
        # A second index is added by editing the file that declares them,
        # not by declaring a rival list in the other project file.
        write_project_with_settings(
            tmp_path,
            '[[tool.nab.indexes]]\nname = "pypi"\nurl = "https://pypi.org/simple/"\n',
        )
        write_toml(
            tmp_path / "nab.toml",
            '[[indexes]]\nname = "extra"\nurl = "https://extra/simple/"\n',
        )
        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_indexes_per_file_duplicate_name(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            '[[tool.nab.indexes]]\nname = "dup"\nurl = "u1"\n'
            '[[tool.nab.indexes]]\nname = "dup"\nurl = "u2"\n',
        )
        with pytest.raises(SourceConfigError, match="duplicate index name"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_indexes_render(self) -> None:
        spec = next(s for s in OPTIONS if s.key == "indexes")
        assert spec.render(()) == "<none>"
        rendered = spec.render(spec.rdefault)
        assert rendered == "pypi=https://pypi.org/simple/"

    def test_indexes_render_shows_a_pin(self) -> None:
        spec = next(s for s in OPTIONS if s.key == "indexes")
        value = (
            IndexConfig("pypi", "https://pypi.org/simple/"),
            IndexConfig(
                "internal",
                "https://internal/simple/",
                serialization=SimpleSerialization.JSON,
            ),
        )
        assert spec.render(value) == (
            "pypi=https://pypi.org/simple/,"
            " internal=https://internal/simple/ serialization=json"
        )

    def test_indexes_bad_serialization_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(
            tmp_path / "nab.toml",
            '[[indexes]]\nname = "x"\nurl = "https://a/"\nserialization = "xml"\n',
        )
        with pytest.raises(SourceConfigError, match="must be one of"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_indexes_file_url_pin_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(
            tmp_path / "nab.toml",
            '[[indexes]]\nname = "local"\nurl = "file:///x"\nserialization = "html"\n',
        )
        with pytest.raises(SourceConfigError, match="not settable on a file:// index"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_indexes_pin_is_per_entry(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(
            tmp_path / "nab.toml",
            '[[indexes]]\nname = "pypi"\nurl = "https://pypi.org/simple/"\n'
            '[[indexes]]\nname = "extra"\nurl = "https://extra/simple/"\n'
            'serialization = "html"\n',
        )
        value = resolve_layers(SourceRoots(project_dir=tmp_path))["indexes"].value
        assert [i.name for i in value] == ["pypi", "extra"]
        assert value[0].serialization is SimpleSerialization.NEGOTIATE
        assert value[1].serialization is SimpleSerialization.HTML

    def test_local_sources_from_pyproject(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            '[[tool.nab.local-sources]]\nname = "pkg"\npath = "./libs/pkg"\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        value = eff["local-sources"].value
        assert [s.name for s in value] == ["pkg"]
        # Path resolves relative to the declaring file's directory.
        assert value[0].path == str((tmp_path / "libs" / "pkg").resolve())
        assert eff["local-sources"].origin.kind is SourceKind.PYPROJECT

    def test_local_sources_from_project_nab_toml(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(
            tmp_path / "nab.toml",
            '[[local-sources]]\nname = "pkg"\npath = "./pkg"\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        value = eff["local-sources"].value
        assert value[0].path == str((tmp_path / "pkg").resolve())
        assert eff["local-sources"].origin.kind is SourceKind.PROJECT_TOML

    def test_local_sources_in_user_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(
            tmp_path / "usr" / "nab.toml",
            '[[local-sources]]\nname = "pkg"\npath = "./pkg"\n',
        )
        roots = SourceRoots(user_toml=user, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_nab_local_sources_env_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        write_project_with_settings(tmp_path)
        with caplog.at_level(logging.WARNING, logger="nab_project"):
            resolve_layers(
                SourceRoots(project_dir=tmp_path),
                environ={"NAB_LOCAL_SOURCES": "x"},
            )
        assert "NAB_LOCAL_SOURCES" in caplog.text
        assert "not env-settable" in caplog.text

    def test_local_sources_bad_shape_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'local-sources = "pkg"\n')
        with pytest.raises(SourceConfigError, match="must be an array of tables"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_local_sources_cross_file_conflict(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            '[[tool.nab.local-sources]]\nname = "a"\npath = "./a"\n',
        )
        write_toml(
            tmp_path / "nab.toml",
            '[[local-sources]]\nname = "b"\npath = "./b"\n',
        )
        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_local_sources_render(self, tmp_path: Path) -> None:
        spec = next(s for s in OPTIONS if s.key == "local-sources")
        assert spec.render(()) == "<none>"
        write_project_with_settings(
            tmp_path,
            '[[tool.nab.local-sources]]\nname = "pkg"\npath = "./pkg"\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        out = render_get(eff, "local-sources")
        assert out.startswith("pkg@")

    def test_vcs_sources_from_pyproject(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            '[[tool.nab.vcs-sources]]\nname = "pkg"\n'
            'url = "git+https://example/pkg.git@deadbeef"\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert [s.name for s in eff["vcs-sources"].value] == ["pkg"]
        assert eff["vcs-sources"].origin.kind is SourceKind.PYPROJECT

    def test_vcs_sources_from_project_nab_toml(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(
            tmp_path / "nab.toml",
            '[[vcs-sources]]\nname = "pkg"\nurl = "git+https://example/pkg.git@abc"\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert [s.name for s in eff["vcs-sources"].value] == ["pkg"]
        assert eff["vcs-sources"].origin.kind is SourceKind.PROJECT_TOML

    def test_vcs_sources_in_system_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        sys_toml = write_toml(
            tmp_path / "etc" / "nab.toml",
            '[[vcs-sources]]\nname = "pkg"\nurl = "git+https://e/p.git@a"\n',
        )
        roots = SourceRoots(system_toml=sys_toml, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_nab_vcs_sources_env_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        write_project_with_settings(tmp_path)
        with caplog.at_level(logging.WARNING, logger="nab_project"):
            resolve_layers(
                SourceRoots(project_dir=tmp_path),
                environ={"NAB_VCS_SOURCES": "x"},
            )
        assert "NAB_VCS_SOURCES" in caplog.text
        assert "not env-settable" in caplog.text

    def test_vcs_sources_bad_shape_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'vcs-sources = "pkg"\n')
        with pytest.raises(SourceConfigError, match="must be an array of tables"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_vcs_sources_cross_file_conflict(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            '[[tool.nab.vcs-sources]]\nname = "a"\nurl = "git+https://e/a.git@1"\n',
        )
        write_toml(
            tmp_path / "nab.toml",
            '[[vcs-sources]]\nname = "b"\nurl = "git+https://e/b.git@2"\n',
        )
        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_vcs_sources_render(self) -> None:
        spec = next(s for s in OPTIONS if s.key == "vcs-sources")
        assert spec.render(()) == "<none>"
        rendered = spec.render((VcsSource(name="pkg", url="git+https://e/p.git@a"),))
        assert rendered == "pkg@git+https://e/p.git@a"

    def test_archive_sources_render(self) -> None:
        spec = next(s for s in OPTIONS if s.key == "archive-sources")
        assert spec.render(()) == "<none>"
        url = "https://e/p.tar.gz#sha256=abc"
        rendered = spec.render((ArchiveSource(name="pkg", url=url),))
        assert rendered == f"pkg@{url}"

    def test_array_of_tables_rows_are_file_only(self) -> None:
        for key in ("indexes", "local-sources", "vcs-sources"):
            spec = next(s for s in OPTIONS if s.key == key)
            assert spec.cli_flag is None
            assert spec.cli_param is None

    def test_array_of_tables_keys_visible_in_config(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            '[[tool.nab.indexes]]\nname = "pypi"\nurl = "https://pypi.org/simple/"\n'
            '[[tool.nab.local-sources]]\nname = "pkg"\npath = "./pkg"\n'
            '[[tool.nab.vcs-sources]]\nname = "v"\nurl = "git+https://e/v.git@a"\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        out = render_list(eff)
        for key in ("indexes", "local-sources", "vcs-sources"):
            assert key in out


_CONFLICTS_PYPROJECT = 'conflicts = [[{ extra = "cpu" }, { extra = "gpu" }]]\n'

_MATRIX_PYPROJECT = (
    '[tool.nab.matrix]\npython = ">=3.11,<3.12"\nplatforms = ["linux_x86_64"]\n'
)

_MATRIX_PROJECT_TOML = (
    '[matrix]\npython = ">=3.11,<3.12"\nplatforms = ["linux_x86_64"]\n'
)


class TestCrossFieldProjectOptions:
    """The file-only cross-field PROJECT keys, ``conflicts`` and ``matrix``."""

    def test_conflicts_from_pyproject(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, _CONFLICTS_PYPROJECT)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        value = eff["conflicts"].value
        assert value == (
            ConflictSet(
                members=(
                    ConflictMember(ConflictKind.EXTRA, "cpu"),
                    ConflictMember(ConflictKind.EXTRA, "gpu"),
                ),
                policy=ConflictPolicy.AT_MOST_ONE,
            ),
        )
        assert eff["conflicts"].origin.kind is SourceKind.PYPROJECT

    def test_conflicts_from_project_nab_toml(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(tmp_path / "nab.toml", _CONFLICTS_PYPROJECT)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["conflicts"].origin.kind is SourceKind.PROJECT_TOML
        assert len(eff["conflicts"].value) == 1

    def test_conflicts_in_user_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(tmp_path / "usr" / "nab.toml", _CONFLICTS_PYPROJECT)
        roots = SourceRoots(user_toml=user, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_conflicts_in_system_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        sys_toml = write_toml(tmp_path / "etc" / "nab.toml", _CONFLICTS_PYPROJECT)
        roots = SourceRoots(system_toml=sys_toml, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_nab_conflicts_env_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        write_project_with_settings(tmp_path)
        with caplog.at_level(logging.WARNING, logger="nab_project"):
            resolve_layers(
                SourceRoots(project_dir=tmp_path), environ={"NAB_CONFLICTS": "x"}
            )
        assert "NAB_CONFLICTS" in caplog.text
        assert "not env-settable" in caplog.text

    def test_conflicts_bad_shape_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'conflicts = "cpu"\n')
        with pytest.raises(
            SourceConfigError, match="must be an array of conflict sets"
        ):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_conflicts_cross_file_conflict(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, _CONFLICTS_PYPROJECT)
        write_toml(
            tmp_path / "nab.toml",
            'conflicts = [[{ group = "test" }, { group = "docs" }]]\n',
        )
        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_conflicts_per_file_duplicate_member(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            'conflicts = [[{ extra = "cpu" }, { extra = "gpu" }],'
            ' [{ extra = "cpu" }, { extra = "tpu" }]]\n',
        )
        with pytest.raises(SourceConfigError, match="in more than one set"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_conflicts_default_render(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["conflicts"].value == ()
        assert eff["conflicts"].spec.render(()) == "<none>"

    def test_conflicts_render_lists_sets(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, _CONFLICTS_PYPROJECT)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        out = render_get(eff, "conflicts")
        assert "at-most-one" in out
        assert "cpu" in out

    def test_matrix_from_pyproject(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, _MATRIX_PYPROJECT)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        value = eff["matrix"].value
        assert value == Matrix(
            python=">=3.11,<3.12", platforms=(PlatformSpec("linux_x86_64"),)
        )
        assert eff["matrix"].origin.kind is SourceKind.PYPROJECT

    def test_matrix_from_project_nab_toml(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(tmp_path / "nab.toml", _MATRIX_PROJECT_TOML)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["matrix"].value == Matrix(
            python=">=3.11,<3.12", platforms=(PlatformSpec("linux_x86_64"),)
        )
        assert eff["matrix"].origin.kind is SourceKind.PROJECT_TOML

    def test_matrix_in_user_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(tmp_path / "usr" / "nab.toml", _MATRIX_PROJECT_TOML)
        roots = SourceRoots(user_toml=user, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_matrix_in_system_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        sys_toml = write_toml(tmp_path / "etc" / "nab.toml", _MATRIX_PROJECT_TOML)
        roots = SourceRoots(system_toml=sys_toml, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_nab_matrix_env_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        write_project_with_settings(tmp_path)
        with caplog.at_level(logging.WARNING, logger="nab_project"):
            resolve_layers(
                SourceRoots(project_dir=tmp_path), environ={"NAB_MATRIX": "x"}
            )
        assert "NAB_MATRIX" in caplog.text
        assert "not env-settable" in caplog.text

    def test_matrix_bad_shape_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, "matrix = 3\n")
        with pytest.raises(SourceConfigError, match="matrix must be a table"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_matrix_python_order_bad_type_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(
            tmp_path / "nab.toml", _MATRIX_PROJECT_TOML + 'python-order = ["desc"]\n'
        )
        with pytest.raises(
            SourceConfigError, match=r"matrix\.python-order must be a string, got list"
        ):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_matrix_cross_file_conflict(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, _MATRIX_PYPROJECT)
        write_toml(
            tmp_path / "nab.toml",
            '[matrix]\npython = ">=3.12,<3.13"\nplatforms = ["linux_x86_64"]\n',
        )
        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_matrix_identical_across_files_ok(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, _MATRIX_PYPROJECT)
        write_toml(tmp_path / "nab.toml", _MATRIX_PROJECT_TOML)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["matrix"].value == Matrix(
            python=">=3.11,<3.12", platforms=(PlatformSpec("linux_x86_64"),)
        )
        assert eff["matrix"].origin.kind is SourceKind.PROJECT_TOML

    def test_matrix_default_render(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["matrix"].value is None
        assert eff["matrix"].spec.render(None) == "<none>"

    def test_matrix_render_axes(self) -> None:
        spec = next(s for s in OPTIONS if s.key == "matrix")
        rendered = spec.render(
            Matrix(
                python=">=3.11",
                platforms=(PlatformSpec("linux_x86_64"), PlatformSpec("macos_arm64")),
            )
        )
        assert rendered == "python=>=3.11, platforms=['linux_x86_64', 'macos_arm64']"

    def test_cross_field_rows_shape(self) -> None:
        for key in ("conflicts", "matrix"):
            spec = next(s for s in OPTIONS if s.key == key)
            assert spec.cli_flag is None
            assert spec.cli_param is None

    def test_cross_field_keys_visible_in_config(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, _CONFLICTS_PYPROJECT + _MATRIX_PYPROJECT)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        out = render_list(eff)
        for key in ("conflicts", "matrix"):
            assert key in out
        explained = render_explain(eff, "matrix")
        assert "linux_x86_64" in explained
