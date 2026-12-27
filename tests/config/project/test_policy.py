from __future__ import annotations

import errno
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from nab.config.errors import SourceConfigError
from nab.config.ladder import (
    EffectiveValue,
    Origin,
    SourceKind,
)
from nab.config.lock_plans import LockPlan
from nab.config.model import (
    NabProjectConfig,
    _option_label,
    read_pyproject_config,
)
from nab.config.registry import OPTIONS
from nab.config.values.scalars import parse_decision_order
from nab_project.conflicts import (
    ConflictKind,
    ConflictMember,
    ConflictSet,
)
from nab_project.inputs import ResolveInputs
from nab_provider.errors import ConfigError
from nab_provider.index.config import (
    DEFAULT_INDEX_NAME,
    DEFAULT_INDEX_URL,
    IndexConfig,
    SimpleSerialization,
)
from nab_provider.overrides import IndexOverride
from nab_provider.policy import ResolveMode
from nab_provider.provider import (
    BuildPolicy,
    DecisionOrder,
    DistPolicy,
    ResolutionStrategy,
)
from nab_provider.sources.model import ArchiveSource, LocalSource, VcsSource
from nab_provider.sources.vcs_admission import VcsConfig, VcsPolicy
from nab_provider.testing import pkg_override

from ..support import write_pyproject


class TestDefaults:
    def test_no_tool_nab_table_returns_defaults(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[project]\nname = "x"\nversion = "0"\n')
        config = read_pyproject_config(path)
        assert config == NabProjectConfig()
        # Default index is PyPI
        assert config.indexes[0].name == DEFAULT_INDEX_NAME
        assert config.indexes[0].url == DEFAULT_INDEX_URL
        assert config.indexes[0].serialization is SimpleSerialization.NEGOTIATE
        assert config.mode is ResolveMode.SPECIFIC
        assert config.dist_policy is DistPolicy.WHEEL_OR_SDIST
        assert config.build_policy is BuildPolicy.BUILD_LOCAL
        assert config.vcs == VcsConfig()
        assert config.matrix is None

    def test_empty_tool_nab_table_returns_defaults(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab]\n")
        config = read_pyproject_config(path)
        assert config == NabProjectConfig()

    def test_non_table_tool_returns_defaults(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, 'tool = "not-a-table"\n')
        assert read_pyproject_config(path) == NabProjectConfig()


class TestTopLevelKeys:
    def test_unknown_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nbogus = "x"\n')
        with pytest.raises(ConfigError, match=r"unknown \[tool\.nab\] keys"):
            read_pyproject_config(path)

    def test_tool_nab_must_be_table(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool]\nnab = "a string, not a table"\n')
        with pytest.raises(ConfigError, match=r"\[tool\.nab\] must be a table"):
            read_pyproject_config(path)

    def test_invalid_toml_rejected(self, tmp_path: Path) -> None:
        # A TOML syntax error (here a duplicated table) is reported as a
        # ConfigError, not a raw TOMLDecodeError, so the CLI renders it
        # under "error: in [tool.nab]" like every other config problem.
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages.foo]\nindex = "a"\n'
            '[tool.nab.packages.foo]\ndist-policy = "wheel-only"\n',
        )
        with pytest.raises(ConfigError, match="not valid TOML"):
            read_pyproject_config(path)

    def test_non_utf8_rejected(self, tmp_path: Path) -> None:
        # TOML is UTF-8, so a latin-1 byte makes the file invalid TOML.
        path = tmp_path / "pyproject.toml"
        path.write_bytes(b'[project]\nname = "demo"\ndescription = "\xe9"\n')
        with pytest.raises(ConfigError, match="not valid TOML"):
            read_pyproject_config(path)

    def test_oversized_integer_rejected(
        self, tmp_path: Path, oversized_integer: str
    ) -> None:
        # The literal sits in a table nab never reads, and still fails the parse.
        path = write_pyproject(tmp_path, f"[tool.other]\ncount = {oversized_integer}\n")
        with pytest.raises(ConfigError, match="not valid TOML"):
            read_pyproject_config(path)

    def test_over_nested_inline_arrays_rejected(self, tmp_path: Path) -> None:
        # tomli reports nesting this deep as a RecursionError, not a decode error.
        depth = 1100
        path = write_pyproject(
            tmp_path, "[tool.other]\nvalue = " + "[" * depth + "]" * depth + "\n"
        )
        with pytest.raises(ConfigError, match="not valid TOML"):
            read_pyproject_config(path)

    def test_unreadable_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[project]\nname = "demo"\n')
        denied = PermissionError(errno.EACCES, "Permission denied", str(path))
        with (
            patch.object(Path, "open", side_effect=denied),
            pytest.raises(ConfigError, match=r"cannot read .*Permission denied"),
        ):
            read_pyproject_config(path)

    def test_symlink_loop_in_the_path_rejected(self, tmp_path: Path) -> None:
        """A loop reaches the read, so the error names the errno."""
        (tmp_path / "loop").symlink_to("loop")
        with pytest.raises(ConfigError, match="cannot read"):
            read_pyproject_config(tmp_path / "loop" / "pyproject.toml")

    @pytest.mark.parametrize("user_key", ["offline = true", 'cache-dir = "x"'])
    def test_user_scope_key_in_pyproject_rejected(
        self, tmp_path: Path, user_key: str
    ) -> None:
        # A USER-scope registry option in pyproject [tool.nab] surfaces the
        # registry category error (single parse path), not the generic
        # unknown-key error.  This pins the reject_user_keys_in_pyproject
        # call ahead of the unknown-key check inside _parse_nab_table.
        path = write_pyproject(tmp_path, f"[tool.nab]\n{user_key}\n")
        with pytest.raises(
            SourceConfigError,
            match="user-scope option and cannot be set in pyproject",
        ):
            read_pyproject_config(path)

    @pytest.mark.parametrize(
        "removed_key",
        [
            "dist-policy-package",
            "build-policy-package",
            "uploaded-prior-to-package",
            "index-overrides",
            "trust-unverified-sdist-deps",
        ],
    )
    def test_removed_legacy_key_rejected(
        self, tmp_path: Path, removed_key: str
    ) -> None:
        # The pre-1.0 clean break removed these keys with no alias; they now
        # fail loud as unknown [tool.nab] keys rather than being silently
        # ignored.
        path = write_pyproject(tmp_path, f'[tool.nab]\n{removed_key} = "x"\n')
        with pytest.raises(ConfigError, match=r"unknown \[tool\.nab\] keys"):
            read_pyproject_config(path)


class TestConstraints:
    def test_constraints_round_trip(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab]\nconstraints = ["urllib3<2", "click>=8"]\n'
        )
        config = read_pyproject_config(path)
        assert config.constraints == ("urllib3<2", "click>=8")

    def test_constraints_must_be_list(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nconstraints = "urllib3<2"\n')
        with pytest.raises(ConfigError, match="constraints must be a list"):
            read_pyproject_config(path)

    def test_constraints_entries_must_be_strings(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab]\nconstraints = [1, 2]\n")
        with pytest.raises(ConfigError, match="constraints\\[0\\] must be a string"):
            read_pyproject_config(path)

    def test_constraints_entries_must_be_valid_pep508(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nconstraints = ["urllib3 (((not valid pep508"]\n',
        )
        with pytest.raises(
            ConfigError, match="constraints\\[0\\] is not a valid requirement"
        ):
            read_pyproject_config(path)

    def test_constraints_entry_cannot_carry_extras(self, tmp_path: Path) -> None:
        """Config load rejects extras, matching the resolve path."""
        path = write_pyproject(
            tmp_path, '[tool.nab]\nconstraints = ["httpx[http2]>=0.27"]\n'
        )
        with pytest.raises(
            ConfigError,
            match=r"constraints\[0\] cannot have extras: httpx\[http2\]>=0\.27",
        ):
            read_pyproject_config(path)

    def test_constraints_entry_cannot_be_direct_url(self, tmp_path: Path) -> None:
        """Config load rejects a direct reference, matching the resolve path."""
        path = write_pyproject(
            tmp_path, '[tool.nab]\nconstraints = ["torch @ https://ex.com/t.whl"]\n'
        )
        with pytest.raises(
            ConfigError,
            match="constraints\\[0\\] cannot be a direct reference",
        ):
            read_pyproject_config(path)

    def test_constraints_entry_may_carry_a_marker(self, tmp_path: Path) -> None:
        """A name with a specifier and a marker is still a valid constraint."""
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\nconstraints = ['urllib3<2 ; python_version < \"3.12\"']\n",
        )
        config = read_pyproject_config(path)
        assert config.constraints == ('urllib3<2 ; python_version < "3.12"',)

    def test_constraints_entry_vcs_url_is_rejected(self, tmp_path: Path) -> None:
        """A VCS reference is a direct reference, so it is rejected too."""
        url = "foo @ git+https://github.com/foo/bar.git"
        path = write_pyproject(tmp_path, f'[tool.nab]\nconstraints = ["{url}"]\n')
        with pytest.raises(
            ConfigError,
            match="constraints\\[0\\] cannot be a direct reference",
        ):
            read_pyproject_config(path)


class TestDefaultGroups:
    def test_default_is_empty(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab]\n")
        assert read_pyproject_config(path).default_groups == ()

    def test_round_trip(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab]\ndefault-groups = ["dev", "test"]\n'
        )
        assert read_pyproject_config(path).default_groups == ("dev", "test")

    def test_must_be_list(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\ndefault-groups = "dev"\n')
        with pytest.raises(ConfigError, match="default-groups must be a list"):
            read_pyproject_config(path)

    def test_entries_must_be_strings(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab]\ndefault-groups = [1]\n")
        with pytest.raises(ConfigError, match="default-groups\\[0\\] must be a string"):
            read_pyproject_config(path)


class TestMainGroup:
    """``base-group`` names the project's own dependencies in a lock."""

    def test_base_group_is_normalised(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nbase-group = "Runtime_Deps"\n')
        assert read_pyproject_config(path).base_group == "runtime-deps"

    def test_base_group_names_every_declaration_it_collides_with(
        self, tmp_path: Path
    ) -> None:
        """Two forms of one group name appear in order in the message."""
        path = write_pyproject(
            tmp_path,
            "[dependency-groups]\nDefault = []\nDEFAULT = []\n"
            '[tool.nab]\nbase-group = "default"\n',
        )
        with pytest.raises(ConfigError, match="'DEFAULT', 'Default' are the same"):
            read_pyproject_config(path)

    def test_base_group_rejects_a_non_name(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nbase-group = "-nope-"\n')
        with pytest.raises(ConfigError, match="not a valid group name"):
            read_pyproject_config(path)

    def test_build_group_is_normalised(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab]\nbase-group = "main"\nbuild-group = "Build_Deps"\n'
        )
        assert read_pyproject_config(path).build_group == "build-deps"

    def test_build_group_rejects_a_non_name(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab]\nbase-group = "main"\nbuild-group = "-nope-"\n'
        )
        with pytest.raises(ConfigError, match="build-group '-nope-'"):
            read_pyproject_config(path)

    def test_build_group_without_a_base_group_is_refused(self, tmp_path: Path) -> None:
        """Unnamed, the project's own dependencies come with every group."""
        path = write_pyproject(tmp_path, '[tool.nab]\nbuild-group = "build"\n')
        with pytest.raises(ConfigError, match="but base-group is unset"):
            read_pyproject_config(path)

    def test_a_cli_build_group_without_a_base_group_names_the_flag(
        self, tmp_path: Path
    ) -> None:
        """The project file may not hold the value the run is refusing."""
        path = write_pyproject(tmp_path, "")
        with pytest.raises(ConfigError, match=r"^--project-build-group is 'build',"):
            read_pyproject_config(
                path,
                discover_workspace=False,
                cli_overrides={"build-group": "build"},
            )

    def test_a_base_group_alone_is_fine(self, tmp_path: Path) -> None:
        """The dependency runs one way: naming the rest needs no build group."""
        path = write_pyproject(tmp_path, '[tool.nab]\nbase-group = "main"\n')
        assert read_pyproject_config(path).base_group == "main"

    def test_build_group_rejects_a_declared_group_name(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[dependency-groups]\nbuild = ["pytest"]\n'
            '[tool.nab]\nbase-group = "main"\nbuild-group = "build"\n',
        )
        with pytest.raises(ConfigError, match="build-group 'build' and"):
            read_pyproject_config(path)

    def test_a_base_group_conflicting_with_a_default_group_is_refused(
        self, tmp_path: Path
    ) -> None:
        """An install given no selection would otherwise get neither side."""
        path = write_pyproject(
            tmp_path,
            "[dependency-groups]\ndev = []\n"
            "[tool.nab]\n"
            'base-group = "main"\n'
            'default-groups = ["dev"]\n'
            'conflicts = [[{ group = "main" }, { group = "dev" }]]\n',
        )
        with pytest.raises(ConfigError, match="would install neither"):
            read_pyproject_config(path)

    def test_two_default_groups_still_report_themselves(self, tmp_path: Path) -> None:
        """base-group being set does not make every clash its fault."""
        path = write_pyproject(
            tmp_path,
            "[dependency-groups]\na = []\nb = []\n"
            "[tool.nab]\n"
            'base-group = "main"\n'
            'default-groups = ["a", "b"]\n'
            'conflicts = [[{ group = "a" }, { group = "b" }]]\n',
        )
        with pytest.raises(ConfigError, match="which are declared") as info:
            read_pyproject_config(path)
        assert "base-group" not in str(info.value)

    def test_an_exclusive_set_of_configured_names_is_allowed(
        self, tmp_path: Path
    ) -> None:
        """Only at-least-one is refused; the exclusive policies are the point."""
        for policy in ("at-most-one", "exactly-one"):
            path = write_pyproject(
                tmp_path,
                "[build-system]\nrequires = []\n"
                "[tool.nab]\n"
                'base-group = "main"\n'
                'build-group = "build"\n'
                "conflicts = [{ members = ["
                '{ group = "main" }, { group = "build" }],'
                f' policy = "{policy}" }}]\n',
            )
            assert read_pyproject_config(path).build_group == "build"

    def test_a_main_build_conflict_is_not_a_default_clash(self, tmp_path: Path) -> None:
        """build-group is never a default, so the pair can be declared."""
        path = write_pyproject(
            tmp_path,
            "[build-system]\nrequires = []\n"
            "[tool.nab]\n"
            'base-group = "main"\n'
            'build-group = "build"\n'
            'conflicts = [[{ group = "main" }, { group = "build" }]]\n',
        )
        assert read_pyproject_config(path).base_group == "main"

    def test_an_at_least_one_set_naming_a_configured_group_is_refused(
        self, tmp_path: Path
    ) -> None:
        """A configured member cannot be deselected, so the minimum is free."""
        path = write_pyproject(
            tmp_path,
            "[dependency-groups]\ndev = []\n"
            "[tool.nab]\n"
            'base-group = "main"\n'
            'conflicts = [{ members = [{ group = "main" }, { group = "dev" }],'
            ' policy = "at-least-one" }]\n',
        )
        with pytest.raises(ConfigError, match="decides nothing"):
            read_pyproject_config(path)

    def test_a_base_group_conflicting_with_an_extra_is_refused(
        self, tmp_path: Path
    ) -> None:
        """An extra installs on top of the project's own dependencies."""
        path = write_pyproject(
            tmp_path,
            '[project.optional-dependencies]\ncli = ["clitool"]\n'
            "[tool.nab]\n"
            'base-group = "main"\n'
            'conflicts = [[{ group = "main" }, { extra = "cli" }]]\n',
        )
        with pytest.raises(ConfigError, match="nothing could install that extra"):
            read_pyproject_config(path)

    def test_a_base_group_extra_set_is_refused_under_exactly_one(
        self, tmp_path: Path
    ) -> None:
        """The extra makes the pair impossible, whichever exclusive policy is set."""
        path = write_pyproject(
            tmp_path,
            '[project.optional-dependencies]\ncli = ["clitool"]\n'
            "[tool.nab]\n"
            'base-group = "main"\n'
            'conflicts = [{ members = [{ group = "main" }, { extra = "cli" }],'
            ' policy = "exactly-one" }]\n',
        )
        with pytest.raises(ConfigError, match="nothing could install that extra"):
            read_pyproject_config(path)

    def test_a_build_group_may_conflict_with_an_extra(self, tmp_path: Path) -> None:
        """The project's dependencies stay in every fork of that set."""
        path = write_pyproject(
            tmp_path,
            '[project.optional-dependencies]\ncli = ["clitool"]\n'
            "[build-system]\nrequires = []\n"
            "[tool.nab]\n"
            'base-group = "main"\n'
            'build-group = "build"\n'
            'conflicts = [[{ group = "build" }, { extra = "cli" }]]\n',
        )
        assert read_pyproject_config(path).build_group == "build"

    def test_build_group_rejects_the_base_group_name(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nbase-group = "shared"\nbuild-group = "Shared"\n',
        )
        with pytest.raises(ConfigError, match="build-group and base-group"):
            read_pyproject_config(path)

    def test_a_cli_pair_naming_one_group_names_both_flags(self, tmp_path: Path) -> None:
        """Each half of the message follows the surface that set it."""
        path = write_pyproject(tmp_path, "")
        with pytest.raises(
            ConfigError,
            match=r"^--project-build-group and --project-base-group are both 'shared'",
        ):
            read_pyproject_config(
                path,
                discover_workspace=False,
                cli_overrides={"base-group": "shared", "build-group": "shared"},
            )

    def test_a_file_only_option_has_no_flag_to_be_labelled_by(self) -> None:
        """No such row is CLI-settable, so a CLI origin on one is a bug."""
        spec = next(row for row in OPTIONS if row.cli_flag is None)
        value = EffectiveValue(spec, None, Origin(SourceKind.CLI, "cli"), ())
        with pytest.raises(RuntimeError, match="has no CLI flag"):
            _option_label(value)


class TestUploadedPriorTo:
    def test_iso_string_with_z(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab]\nuploaded-prior-to = "2026-05-01T00:00:00Z"\n'
        )
        dt = read_pyproject_config(path).uploaded_prior_to
        assert dt == datetime(2026, 5, 1, tzinfo=timezone.utc)

    def test_iso_string_with_offset(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nuploaded-prior-to = "2026-05-01T05:30:00+05:30"\n',
        )
        dt = read_pyproject_config(path).uploaded_prior_to
        assert dt is not None
        assert dt.utcoffset() == timedelta(hours=5, minutes=30)
        # Equivalent to 00:00 UTC.
        assert dt.astimezone(timezone.utc) == datetime(2026, 5, 1, tzinfo=timezone.utc)

    def test_iso_string_with_fractional_seconds(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab]\nuploaded-prior-to = "2026-05-01T00:00:00.5Z"\n'
        )
        dt = read_pyproject_config(path).uploaded_prior_to
        assert dt == datetime(2026, 5, 1, 0, 0, 0, 500000, tzinfo=timezone.utc)

    def test_naive_iso_string_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab]\nuploaded-prior-to = "2026-05-01T00:00:00"\n'
        )
        with pytest.raises(
            ConfigError, match="must include an explicit timezone offset"
        ):
            read_pyproject_config(path)

    def test_native_toml_datetime(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\nuploaded-prior-to = 2026-05-01T00:00:00Z\n",
        )
        dt = read_pyproject_config(path).uploaded_prior_to
        assert dt == datetime(2026, 5, 1, tzinfo=timezone.utc)

    def test_naive_toml_datetime_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\nuploaded-prior-to = 2026-05-01T00:00:00\n",
        )
        with pytest.raises(ConfigError, match="must have an explicit timezone offset"):
            read_pyproject_config(path)

    def test_duration_days(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nuploaded-prior-to = "P4D"\n')
        before = datetime.now(timezone.utc) - timedelta(days=4)
        dt = read_pyproject_config(path).uploaded_prior_to
        after = datetime.now(timezone.utc) - timedelta(days=4)
        assert dt is not None
        assert before <= dt <= after
        assert dt.tzinfo is timezone.utc

    def test_duration_uses_explicit_anchor(self, tmp_path: Path) -> None:
        # When the caller passes an anchor, ``P<n>D`` resolves against
        # that anchor instead of ``now()``; this is the basis for
        # lockfile-anchored re-locks.
        path = write_pyproject(tmp_path, '[tool.nab]\nuploaded-prior-to = "P4D"\n')
        anchor = datetime(2024, 1, 5, tzinfo=timezone.utc)
        config = read_pyproject_config(path, anchor=anchor)
        assert config.uploaded_prior_to == datetime(2024, 1, 1, tzinfo=timezone.utc)

    def test_prepared_plan_duration_uses_each_project_anchor(
        self, tmp_path: Path
    ) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nuploaded-prior-to = "P1D"\n')
        plan = LockPlan.read(
            "docs", {"docs": {"settings": {"uploaded-prior-to": "P4D"}}}
        )
        settings = plan.settings_layer(path)
        anchor = datetime(2024, 1, 5, tzinfo=timezone.utc)

        original = read_pyproject_config(path, anchor=anchor, plan_settings=settings)
        later = read_pyproject_config(
            path, anchor=anchor + timedelta(days=1), plan_settings=settings
        )
        overridden = read_pyproject_config(
            path,
            anchor=anchor,
            plan_settings=settings,
            cli_overrides={"uploaded-prior-to": "P2D"},
        )

        assert original.uploaded_prior_to == anchor - timedelta(days=4)
        assert later.uploaded_prior_to == anchor - timedelta(days=3)
        assert overridden.uploaded_prior_to == anchor - timedelta(days=2)
        assert settings.values["uploaded-prior-to"] == "P4D"

    def test_prepared_plan_duration_cannot_precede_year_one(
        self, tmp_path: Path
    ) -> None:
        path = write_pyproject(tmp_path, "")
        plan = LockPlan.read(
            "docs", {"docs": {"settings": {"uploaded-prior-to": "P1D"}}}
        )
        settings = plan.settings_layer(path)
        anchor = datetime(1, 1, 1, tzinfo=timezone.utc)

        with pytest.raises(SourceConfigError, match="duration is too large"):
            read_pyproject_config(path, anchor=anchor, plan_settings=settings)

    def test_duration_zero_days(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nuploaded-prior-to = "P0D"\n')
        before = datetime.now(timezone.utc)
        dt = read_pyproject_config(path).uploaded_prior_to
        after = datetime.now(timezone.utc)
        assert dt is not None
        assert before <= dt <= after

    def test_duration_negative_rejected(self, tmp_path: Path) -> None:
        # ``P-1D`` is not a valid PnD duration; the regex requires \d+.
        path = write_pyproject(tmp_path, '[tool.nab]\nuploaded-prior-to = "P-1D"\n')
        with pytest.raises(ConfigError, match="must be an ISO 8601 datetime"):
            read_pyproject_config(path)

    def test_duration_non_integer_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nuploaded-prior-to = "P1.5D"\n')
        with pytest.raises(ConfigError, match="must be an ISO 8601 datetime"):
            read_pyproject_config(path)

    def test_duration_other_unit_rejected(self, tmp_path: Path) -> None:
        # Hours, weeks, months are not supported; only days.
        path = write_pyproject(tmp_path, '[tool.nab]\nuploaded-prior-to = "PT4H"\n')
        with pytest.raises(ConfigError, match="must be an ISO 8601 datetime"):
            read_pyproject_config(path)

    def test_duration_overflow_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab]\nuploaded-prior-to = "P99999999999999999999D"\n'
        )
        with pytest.raises(ConfigError, match="duration is too large"):
            read_pyproject_config(path)

    def test_invalid_string_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab]\nuploaded-prior-to = "not-a-date"\n'
        )
        with pytest.raises(ConfigError, match="must be an ISO 8601 datetime"):
            read_pyproject_config(path)

    def test_toml_local_date_rejected(self, tmp_path: Path) -> None:
        # Bare TOML date (no time) parses as ``datetime.date``; reject
        # with the type-mismatch path so the user gets a clear message
        # to add a timezone-aware datetime.
        path = write_pyproject(tmp_path, "[tool.nab]\nuploaded-prior-to = 2026-05-01\n")
        with pytest.raises(
            ConfigError,
            match=(
                "must be a TOML offset-date-time, an ISO 8601"
                " datetime string with timezone, or a 'PnD' duration"
            ),
        ):
            read_pyproject_config(path)

    def test_wrong_type(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab]\nuploaded-prior-to = 1\n")
        with pytest.raises(
            ConfigError,
            match=(
                "must be a TOML offset-date-time, an ISO 8601"
                " datetime string with timezone, or a 'PnD' duration"
            ),
        ):
            read_pyproject_config(path)


class TestPolicies:
    @pytest.mark.parametrize("enabled", [False, True])
    def test_allow_zip_sdists_reaches_resolve_inputs(
        self, tmp_path: Path, enabled: bool
    ) -> None:
        path = write_pyproject(
            tmp_path,
            f"[tool.nab]\nallow-zip-sdists = {str(enabled).lower()}\n",
        )
        config = read_pyproject_config(path)

        assert config.allow_zip_sdists is enabled
        assert config.resolve_inputs().allow_zip_sdists is enabled
        assert config.build_policy is BuildPolicy.BUILD_LOCAL
        assert config.trust_unverified_sdist_deps is False

    def test_allow_zip_sdists_defaults_false(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab]\n")
        config = read_pyproject_config(path)

        assert config.allow_zip_sdists is False
        assert config.resolve_inputs().allow_zip_sdists is False

    def test_sdist_and_build_round_trip(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\ndist-policy = "wheel-only"\nbuild-policy = "build-local"\n',
        )
        config = read_pyproject_config(path)
        assert config.dist_policy is DistPolicy.WHEEL_ONLY
        assert config.build_policy is BuildPolicy.BUILD_LOCAL
        assert config.trust_unverified_sdist_deps is False

    def test_each_dist_value_round_trips(self, tmp_path: Path) -> None:
        for value, expected in (
            ("wheel-only", DistPolicy.WHEEL_ONLY),
            ("wheel-or-sdist", DistPolicy.WHEEL_OR_SDIST),
            ("sdist-if-needed", DistPolicy.SDIST_IF_NEEDED),
            ("sdist-only", DistPolicy.SDIST_ONLY),
        ):
            path = write_pyproject(tmp_path, f'[tool.nab]\ndist-policy = "{value}"\n')
            assert read_pyproject_config(path).dist_policy is expected

    def test_dist_policy_table_with_trust(self, tmp_path: Path) -> None:
        # The global dist-policy table folds in the sdist-trust flag.
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'dist-policy = { policy = "sdist-only", trust-unverified-deps = true }\n',
        )
        config = read_pyproject_config(path)
        assert config.dist_policy is DistPolicy.SDIST_ONLY
        assert config.trust_unverified_sdist_deps is True

    def test_dist_policy_table_without_trust_defaults_false(
        self, tmp_path: Path
    ) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\ndist-policy = { policy = "sdist-only" }\n',
        )
        config = read_pyproject_config(path)
        assert config.dist_policy is DistPolicy.SDIST_ONLY
        assert config.trust_unverified_sdist_deps is False

    def test_dist_policy_table_unknown_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\ndist-policy = { policy = "sdist-only", bogus = true }\n',
        )
        with pytest.raises(ConfigError, match="unknown key"):
            read_pyproject_config(path)

    def test_dist_policy_table_missing_policy_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\ndist-policy = { trust-unverified-deps = true }\n",
        )
        with pytest.raises(ConfigError, match="table must set 'policy'"):
            read_pyproject_config(path)

    def test_dist_policy_table_trust_must_be_bool(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\ndist-policy = { policy = "sdist-only",'
            ' trust-unverified-deps = "x" }\n',
        )
        with pytest.raises(ConfigError, match="must be a boolean"):
            read_pyproject_config(path)

    def test_invalid_dist_policy(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\ndist-policy = "wrong"\n')
        with pytest.raises(ConfigError, match="dist-policy must be one of"):
            read_pyproject_config(path)

    def test_invalid_build_policy(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nbuild-policy = "wrong"\n')
        with pytest.raises(ConfigError, match="build-policy must be one of"):
            read_pyproject_config(path)

    def test_policy_must_be_string(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab]\ndist-policy = 0\n")
        with pytest.raises(ConfigError, match="dist-policy must be a string"):
            read_pyproject_config(path)

    @pytest.mark.parametrize("value", ["-1", "true", '"1"'])
    def test_invalid_build_requires_depth(self, tmp_path: Path, value: str) -> None:
        """A nested-build count must be a nonnegative integer."""
        path = write_pyproject(
            tmp_path, f"[tool.nab]\nbuild-requires-depth = {value}\n"
        )
        with pytest.raises(ConfigError, match="must be a non-negative integer"):
            read_pyproject_config(path)

    def test_build_requires_depth_reaches_the_config(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab]\nbuild-requires-depth = 2\n")
        assert read_pyproject_config(path).build_requires_depth == 2

    def test_invalid_decision_order(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\ndecision-order = "eventually"\n')
        with pytest.raises(ConfigError, match="decision-order must be one of"):
            read_pyproject_config(path)

    def test_decision_order_reaches_the_config(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\ndecision-order = "arrival"\n')

        assert read_pyproject_config(path).decision_order is DecisionOrder.ARRIVAL

    def test_decision_order_defaults_to_stable(self, tmp_path: Path) -> None:
        assert NabProjectConfig().decision_order is DecisionOrder.STABLE
        assert parse_decision_order(None, "decision-order") is DecisionOrder.STABLE

        path = write_pyproject(tmp_path, "[tool.nab]\n")

        assert read_pyproject_config(path).decision_order is DecisionOrder.STABLE


class TestResolution:
    def test_default_is_highest(self, tmp_path: Path) -> None:
        """Without a [tool.nab].resolution key, the default is HIGHEST."""
        path = write_pyproject(tmp_path, "[tool.nab]\n")
        assert read_pyproject_config(path).resolution is ResolutionStrategy.HIGHEST

    def test_lowest(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nresolution = "lowest"\n')
        assert read_pyproject_config(path).resolution is ResolutionStrategy.LOWEST

    def test_lowest_direct(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nresolution = "lowest-direct"\n')
        assert (
            read_pyproject_config(path).resolution is ResolutionStrategy.LOWEST_DIRECT
        )

    def test_invalid_value_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nresolution = "bogus"\n')
        with pytest.raises(ConfigError, match="resolution must be one of"):
            read_pyproject_config(path)

    def test_must_be_string(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab]\nresolution = 1\n")
        with pytest.raises(ConfigError, match="resolution must be a string"):
            read_pyproject_config(path)


_SEAM_CUTOFF = datetime(2026, 5, 1, tzinfo=timezone.utc)

# What stays with the host: how it chose the targets to resolve for, and
# where it read the settings from.
_STAYS_IN_NAB = frozenset(
    {
        "environment",
        "import_uv_packages",
        "import_pdm_settings",
        "import_poetry_settings",
        "matrix",
        "mode",
        "requires_python_source",
        "requires_python_declarations",
        "workspace",
        "workspace_member_names",
    }
)


def _config_off_every_slot_default(tmp_path: Path) -> NabProjectConfig:
    """A project config with every seam slot set away from its default.

    A slot left at its default would make the checks below vacuous: a value
    that failed to cross would read back as the one it was meant to carry.
    """
    return NabProjectConfig(
        archive_sources=(
            ArchiveSource("blob", "https://example.invalid/b-1.0.tar.gz"),
        ),
        base_group="project",
        build_group="build",
        build_policy=BuildPolicy.BUILD_REMOTE,
        build_requires_depth=1,
        conflicts=(ConflictSet(members=(ConflictMember(ConflictKind.EXTRA, "cpu"),)),),
        constraints=("setuptools<70",),
        decision_order=DecisionOrder.STABLE,
        default_groups=("dev",),
        dist_policy=DistPolicy.SDIST_ONLY,
        index_overrides={
            "internal": IndexOverride(
                uploaded_prior_to=_SEAM_CUTOFF, build_policy=BuildPolicy.BUILD_REMOTE
            )
        },
        indexes=(IndexConfig("internal", "https://example.invalid/simple/"),),
        local_sources=(LocalSource("plugin", str(tmp_path / "plugin")),),
        package_overrides=(
            pkg_override(
                "hatchling",
                uploaded_prior_to=_SEAM_CUTOFF,
                build_policy=BuildPolicy.BUILD_REMOTE,
            ),
        ),
        requires_python=">=3.11",
        resolution=ResolutionStrategy.LOWEST,
        trust_unverified_sdist_deps=True,
        assume_universal_deps=True,
        uploaded_prior_to=_SEAM_CUTOFF,
        vcs=VcsConfig(policy=VcsPolicy.ALLOW),
        vcs_sources=(VcsSource("tool", "git+https://example.invalid/tool.git@v1"),),
    )


class TestSeamPartition:
    """What crosses into nab-project, and what the host keeps."""

    def test_every_config_field_crosses_the_seam_or_stays_in_nab(self) -> None:
        """A new ``[tool.nab]`` setting is either a slot or named as the host's."""
        names = set(NabProjectConfig.__match_args__)

        assert names == set(ResolveInputs.__slots__) | _STAYS_IN_NAB

    def test_the_projection_carries_every_slot(self, tmp_path: Path) -> None:
        """Every slot arrives holding what the project declared.

        The name sets can agree while a value never crosses.
        """
        config = _config_off_every_slot_default(tmp_path)

        inputs = config.resolve_inputs()

        assert {name: getattr(inputs, name) for name in ResolveInputs.__slots__} == {
            name: getattr(config, name) for name in ResolveInputs.__slots__
        }

    def test_a_bare_instance_takes_the_configs_defaults(self) -> None:
        """What a project declaring no ``[tool.nab]`` resolves under."""
        bare = ResolveInputs()
        default = NabProjectConfig()

        assert {name: getattr(bare, name) for name in ResolveInputs.__slots__} == {
            name: getattr(default, name) for name in ResolveInputs.__slots__
        }


class TestAssumeUniversalDeps:
    """The assertion follows the global and scoped configuration rules."""

    @pytest.mark.parametrize("enabled", [True, False])
    def test_global_value_reaches_resolve_inputs(
        self, tmp_path: Path, enabled: bool
    ) -> None:
        path = write_pyproject(
            tmp_path,
            f"[tool.nab]\nassume-universal-deps = {str(enabled).lower()}\n",
        )

        config = read_pyproject_config(path)

        assert config.assume_universal_deps is enabled
        assert config.resolve_inputs().assume_universal_deps is enabled

    @pytest.mark.parametrize(
        "surface",
        [
            '[tool.nab.packages."widget < 2"]\n',
            '[[tool.nab.package-rules]]\nmatch = ["widget < 2"]\n',
            "[tool.nab.index.pypi]\n",
        ],
    )
    @pytest.mark.parametrize("enabled", [True, False])
    def test_scoped_value_preserves_explicit_false(
        self, tmp_path: Path, surface: str, enabled: bool
    ) -> None:
        path = write_pyproject(
            tmp_path,
            surface + f"assume-universal-deps = {str(enabled).lower()}\n",
        )

        config = read_pyproject_config(path)
        overrides = (
            tuple(config.index_overrides.values())
            if config.index_overrides
            else config.package_overrides
        )

        assert len(overrides) == 1
        assert overrides[0].assume_universal_deps is enabled
        assert config.assume_universal_deps is False

    @pytest.mark.parametrize(
        "surface",
        [
            "[tool.nab]\n",
            "[tool.nab.packages.widget]\n",
            '[[tool.nab.package-rules]]\nmatch = ["widget"]\n',
            "[tool.nab.index.pypi]\n",
        ],
    )
    def test_non_boolean_is_rejected(self, tmp_path: Path, surface: str) -> None:
        path = write_pyproject(tmp_path, surface + "assume-universal-deps = 1\n")

        with pytest.raises(ConfigError, match=r"assume-universal-deps.*boolean"):
            read_pyproject_config(path)

    @pytest.mark.parametrize("right", ["true", "false"])
    def test_overlapping_assertions_are_rejected(
        self, tmp_path: Path, right: str
    ) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages."widget < 3"]\n'
            "assume-universal-deps = true\n"
            '[[tool.nab.package-rules]]\nmatch = ["widget >= 2"]\n'
            f"assume-universal-deps = {right}\n",
        )

        with pytest.raises(
            ConfigError, match=r"assume-universal-deps.*overlapping versions"
        ):
            read_pyproject_config(path)

    def test_disjoint_assertions_are_preserved(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages."widget < 2"]\n'
            "assume-universal-deps = true\n"
            '[[tool.nab.package-rules]]\nmatch = ["widget >= 2"]\n'
            "assume-universal-deps = false\n",
        )

        overrides = read_pyproject_config(path).package_overrides

        assert [str(entry.requirement) for entry in overrides] == [
            "widget<2",
            "widget>=2",
        ]
        assert [entry.assume_universal_deps for entry in overrides] == [True, False]
