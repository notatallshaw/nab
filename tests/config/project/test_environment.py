from __future__ import annotations

import re
from pathlib import Path

import pytest
from packaging.markers import Marker, default_environment
from packaging.specifiers import SpecifierSet

from nab.config.model import (
    EnvironmentConfig,
    NabProjectConfig,
    _check_requires_python_admits_target,
    declared_target,
    plan_targets,
    read_pyproject_config,
)
from nab_provider.errors import ConfigError
from nab_provider.targets.environment import (
    host_environment,
)
from nab_provider.targets.model import (
    ResolveTarget,
)
from nab_provider.targets.selectors import (
    declared_range_marker,
)
from nab_provider.targets.tags import PlatformSpec
from nab_test_support import get_int_max_str_digits

from ..support import (
    UNIVERSAL_MATRIX,
    assemble_environment_flags,
    assemble_matrix_flags,
    inspect_setting,
    write_pyproject,
)

requires_int_limit = pytest.mark.skipif(
    get_int_max_str_digits() == 0, reason="requires an enabled integer conversion limit"
)


class TestRequiresPython:
    """``requires-python`` declares the supported range; it is not a target.

    The resolve target is the host (or ``[tool.nab.environment]``), so a
    specifier finer than the host's Python is paired with the environment
    that satisfies it; one that admits no target at all is an error.
    """

    def test_round_trip_specifier(self, tmp_path: Path) -> None:
        """A valid PEP 440 specifier round-trips as the raw string."""
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nrequires-python = "==3.12.0"\n'
            '[tool.nab.environment]\npython = "3.12.0"\n',
        )
        assert read_pyproject_config(path).requires_python == "==3.12.0"

    def test_range_specifier_round_trips(self, tmp_path: Path) -> None:
        """A range specifier (``>=X,<Y``) round-trips as written."""
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nrequires-python = ">=3.13,<3.14"\n'
            '[tool.nab.environment]\npython = "3.13"\n',
        )
        assert read_pyproject_config(path).requires_python == ">=3.13,<3.14"

    def test_excluding_the_resolve_target_is_an_error(self, tmp_path: Path) -> None:
        """It names its own table and the knobs that move the target.

        ``requires-python`` is a key of both tables, so the message names the
        table it read. The ``[project]`` case below follows the same rule.
        """
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nrequires-python = "==3.9.*"\n'
            '[tool.nab.environment]\npython = "3.12"\n',
        )
        config = read_pyproject_config(path)
        with pytest.raises(
            ConfigError,
            match=r"pyproject\.toml: tool\.nab\.requires-python = '==3\.9\.\*' excludes the"
            r" resolve target Python 3\.12[\s\S]*--python",
        ):
            plan_targets(config)

    def test_equal_project_bounds_name_both_files(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nrequires-python = "<3"\n')
        config_file = tmp_path / "nab.toml"
        config_file.write_text('requires-python = "<3"\n')

        with pytest.raises(ConfigError) as caught:
            plan_targets(read_pyproject_config(path))

        message = str(caught.value)
        assert f"{path}: tool.nab.requires-python" in message
        assert f"{config_file}: requires-python" in message

    def test_every_matrix_target_is_checked(self, tmp_path: Path) -> None:
        """The lock carries the declaration and the targets, so they must agree.

        A target the declaration excludes would be a lock that contradicts
        itself, and a PEP 751 installer refuses it.
        """
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\nrequires-python = ">=3.13"\n'
            '[tool.nab.matrix]\npython = ">=3.11,<3.14"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        config = read_pyproject_config(path)
        with pytest.raises(
            ConfigError, match=r"excludes the resolve target Python 3\.12"
        ):
            plan_targets(config)

    def test_a_matrix_the_declaration_admits_plans(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\nrequires-python = ">=3.11"\n'
            '[tool.nab.matrix]\npython = ">=3.12,<3.13"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        (target,) = plan_targets(read_pyproject_config(path))
        assert target.python_version == "3.12"

    def test_a_release_candidate_host_satisfies_its_own_release(
        self, tmp_path: Path
    ) -> None:
        """``>=3.14`` has to admit a 3.14 candidate, as it does under pip.

        A specifier admits no prerelease unless it names one, so comparing the
        marker value would refuse to lock at all on a release candidate.
        """
        path = write_pyproject(tmp_path, '[tool.nab]\nrequires-python = ">=3.14"\n')
        config = read_pyproject_config(path)
        target = ResolveTarget.for_host(
            env_source=lambda: {
                **default_environment(),
                "python_version": "3.14",
                "python_full_version": "3.14.0rc1",
            },
        )
        assert target.admits_requires_python(SpecifierSet(">=3.14"))
        _check_requires_python_admits_target(
            config.requires_python,
            target,
            source=config.requires_python_source,
            matrix=None,
        )

    def test_a_python_override_rescues_a_declaration_the_host_fails(
        self, tmp_path: Path
    ) -> None:
        """``--python`` is the knob the error names, so it has to work.

        The check runs against the target the resolve actually uses, and
        ``--python`` moves that target after the config is read.  Without it a
        library capped below the interpreter locking it could not be locked at
        all.  nab itself needs 3.10, so a project declaring only 3.9 is never
        the host, whatever runs the suite.
        """
        path = write_pyproject(tmp_path, '[tool.nab]\nrequires-python = "==3.9.*"\n')
        config = read_pyproject_config(path)
        with pytest.raises(ConfigError, match="excludes the resolve target"):
            plan_targets(config)

        retargeted = read_pyproject_config(
            path,
            cli_overrides={"environment": assemble_environment_flags(python="3.9")},
        )
        (target,) = plan_targets(retargeted)
        assert target.python_version == "3.9"

    def test_project_table_is_the_fallback_source(self, tmp_path: Path) -> None:
        """``[project].requires-python`` is recorded when [tool.nab] sets none."""
        path = write_pyproject(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\nrequires-python = ">=3.8"\n',
        )
        assert read_pyproject_config(path).requires_python == ">=3.8"

    def test_tool_nab_wins_over_the_project_table(self, tmp_path: Path) -> None:
        """The nab key overrides the project's own declaration."""
        path = write_pyproject(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\nrequires-python = ">=3.8"\n'
            '[tool.nab]\nrequires-python = ">=3.9"\n',
        )
        assert read_pyproject_config(path).requires_python == ">=3.9"

    def test_matrix_target_message_names_the_matrix_knobs(self, tmp_path: Path) -> None:
        """A matrix target is moved by the matrix, not by --python.

        Both knobs the host wording names are hard errors under a matrix, so
        the message may not name either; it names ``matrix.python`` instead.
        """
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\nrequires-python = ">=3.12"\n'
            '[tool.nab.matrix]\npython = ">=3.11,<3.13"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        config = read_pyproject_config(path)
        with pytest.raises(ConfigError) as exc:
            plan_targets(config)
        message = str(exc.value)
        assert "excludes the resolve target Python 3.11" in message
        assert "matrix.python" in message
        assert "python-patches" not in message
        assert "--python" not in message
        assert "[tool.nab.environment]" not in message

    @pytest.mark.parametrize(
        ("shared_python", "override", "key"),
        [
            (
                "==3.12",
                'python = "==3.11"\n',
                "matrix.overrides.implementations.pypy.python",
            ),
            ("==3.11", 'platforms = ["windows_amd64"]\n', "matrix.python"),
            ("==3.11", "", "matrix.python"),
        ],
    )
    def test_matrix_target_error_names_the_setting_that_can_rescue_it(
        self, tmp_path: Path, shared_python: str, override: str, key: str
    ) -> None:
        """The suggested Python setting actually moves the excluded target."""
        body = (
            '[tool.nab]\nmode = "universal"\nrequires-python = ">=3.12"\n'
            f'[tool.nab.matrix]\npython = "{shared_python}"\n'
            'platforms = ["linux_x86_64"]\nimplementations = ["pypy"]\n'
            "[tool.nab.matrix.overrides.implementations.pypy]\n"
        )
        path = write_pyproject(tmp_path, body + override)
        with pytest.raises(ConfigError) as exc:
            plan_targets(read_pyproject_config(path))
        assert f"change {key}" in str(exc.value)

        if key == "matrix.python":
            rescued = read_pyproject_config(
                path, cli_overrides={"matrix": assemble_matrix_flags(python="==3.12")}
            )
        else:
            rescued = read_pyproject_config(
                write_pyproject(tmp_path, body + 'python = "==3.12"\n')
            )
        assert [target.python_version for target in plan_targets(rescued)] == ["3.12"]

    def test_included_python_outside_requires_python_can_be_rescued(
        self, tmp_path: Path
    ) -> None:
        body = (
            '[tool.nab]\nmode = "universal"\nrequires-python = ">=3.12"\n'
            '[tool.nab.matrix]\npython = "==3.12"\nplatforms = ["linux_x86_64"]\n'
            '[[tool.nab.matrix.include]]\nimplementations = ["pypy"]\n'
        )
        path = write_pyproject(tmp_path, body + 'python = "==3.11"\n')
        with pytest.raises(ConfigError) as exc:
            plan_targets(read_pyproject_config(path))
        assert "include entries" in str(exc.value)
        assert "Python 3.11" in str(exc.value)
        rescued = read_pyproject_config(
            write_pyproject(tmp_path, body + 'python = "==3.12"\n')
        )
        assert [target.python_version for target in plan_targets(rescued)] == [
            "3.12",
            "3.12",
        ]

    def test_a_micro_floor_admits_the_whole_matrix_minor(self, tmp_path: Path) -> None:
        """A micro Requires-Python floor admits the language minor it names.

        ``>= "3.11.4"`` declares the 3.11 language, so the 3.11 target the
        matrix expands is admitted rather than excluded at its synthetic ``.0``
        floor.
        """
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\nrequires-python = ">=3.11.4"\n'
            '[tool.nab.matrix]\npython = ">=3.11,<3.12"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        (target,) = plan_targets(read_pyproject_config(path))
        assert target.python_version == "3.11"

    def test_a_pinned_minor_admits_a_micro_environment(self, tmp_path: Path) -> None:
        """``==3.12`` names the 3.12 language, which a 3.12.13 target speaks.

        Read as a version instead, it would zero-pad to ``3.12.0`` and reject
        every environment naming the micro it actually runs.
        """
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nrequires-python = "==3.12"\n'
            '[tool.nab.environment]\npython = "3.12.13"\n',
        )
        (target,) = plan_targets(read_pyproject_config(path))
        assert target.python_full_version == "3.12.13"

    def test_python_patches_pins_the_matrix_target(self, tmp_path: Path) -> None:
        """python-patches pins the minor to one concrete deployment micro."""
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\nrequires-python = ">=3.11.4"\n'
            '[tool.nab.matrix]\npython = ">=3.11,<3.12"\n'
            'platforms = ["linux_x86_64"]\n'
            '[tool.nab.matrix.python-patches]\n"3.11" = "3.11.4"\n',
        )
        (target,) = plan_targets(read_pyproject_config(path))
        assert target.python_full_version == "3.11.4"

    def test_project_table_declaration_names_its_table(self, tmp_path: Path) -> None:
        """A [project] value is not a [tool.nab] one; the error says so."""
        path = write_pyproject(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\nrequires-python = "<3"\n',
        )
        config = read_pyproject_config(path)
        with pytest.raises(
            ConfigError,
            match=r"\[project\] requires-python = '<3' excludes the resolve target",
        ):
            plan_targets(config)

    def test_project_table_specifier_is_validated(self, tmp_path: Path) -> None:
        """A malformed [project].requires-python fails loud, not silently."""
        path = write_pyproject(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\nrequires-python = "3.9"\n',
        )
        with pytest.raises(
            ConfigError, match="requires-python must be a PEP 440 specifier"
        ):
            read_pyproject_config(path)

    def test_bare_version_rejected(self, tmp_path: Path) -> None:
        """A bare version is not a valid specifier; reject with guidance."""
        path = write_pyproject(tmp_path, '[tool.nab]\nrequires-python = "3.12"\n')
        with pytest.raises(
            ConfigError,
            match="requires-python must be a PEP 440 specifier",
        ):
            read_pyproject_config(path)

    def test_garbage_rejected(self, tmp_path: Path) -> None:
        """Free-form text is rejected with the same error."""
        path = write_pyproject(tmp_path, '[tool.nab]\nrequires-python = "not a spec"\n')
        with pytest.raises(
            ConfigError,
            match="requires-python must be a PEP 440 specifier",
        ):
            read_pyproject_config(path)

    def test_must_be_string(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab]\nrequires-python = 3\n")
        with pytest.raises(ConfigError, match="requires-python must be a string"):
            read_pyproject_config(path)


_FREE_THREADED_NO_PYTHON = (
    "[tool.nab.environment]\n"
    'platform = { id = "linux_x86_64", free-threaded = true }\n'
    '[tool.nab]\nbuild-policy = "never"\n'
)


def _host_python(monkeypatch: pytest.MonkeyPatch, full_version: str) -> None:
    """Report ``full_version`` as the running interpreter to the planner."""
    env = {**host_environment(), "python_full_version": full_version}
    monkeypatch.setattr("nab.config.model.host_environment", lambda: env)


class TestEnvironment:
    """``[tool.nab.environment]``: the one environment to resolve for."""

    def test_absent_is_the_host(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nresolution = "highest"\n')
        config = read_pyproject_config(path)
        assert config.environment is None
        assert plan_targets(config) == (ResolveTarget.for_host(),)

    def test_empty_environment_uses_the_host(self) -> None:
        config = NabProjectConfig(environment=EnvironmentConfig())
        assert plan_targets(config) == (ResolveTarget.for_host(),)

    @pytest.mark.parametrize("python", [None, "3.12"])
    def test_an_implementation_needs_a_platform_when_planning_directly(
        self, python: str | None
    ) -> None:
        config = NabProjectConfig(
            environment=EnvironmentConfig(python=python, implementation="pypy")
        )
        with pytest.raises(ConfigError, match="implementation 'pypy' needs a platform"):
            plan_targets(config)

    def test_declared_target_requires_a_platform(self) -> None:
        with pytest.raises(ConfigError, match="platform"):
            declared_target(EnvironmentConfig(python="3.12"))

    def test_python_only_retargets_the_host_python(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab.environment]\npython = "3.10"\n')
        config = read_pyproject_config(path)
        assert config.environment == EnvironmentConfig(python="3.10")
        (target,) = plan_targets(config)
        assert target.python_full_version == "3.10.0"
        assert target.platform_id == "host"

    def test_platform_declares_a_target(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab.environment]\n"
            'python = "3.11"\n'
            'platform = "macos_arm64"\n'
            'implementation = "pypy"\n'
            '[tool.nab]\nbuild-policy = "never"\n',
        )
        config = read_pyproject_config(path)
        assert config.environment == EnvironmentConfig(
            python="3.11",
            platform=PlatformSpec("macos_arm64"),
            implementation="pypy",
        )
        (target,) = plan_targets(config)
        assert target.marker_env["sys_platform"] == "darwin"
        assert target.implementation == "pypy"
        assert target.platform_id == "macos_arm64"

    def test_environment_zero_micro_pins_whole(self, tmp_path: Path) -> None:
        """A ``python = "3.12.0"`` environment names one micro, resolved whole."""
        path = write_pyproject(
            tmp_path,
            '[tool.nab.environment]\npython = "3.12.0"\n'
            'platform = "linux_x86_64"\n'
            '[tool.nab]\nbuild-policy = "never"\n',
        )
        (target,) = plan_targets(read_pyproject_config(path))
        assert not target.is_minor_interval
        assert 'python_full_version == "3.12.0"' in declared_range_marker(target)

    def test_environment_bare_minor_is_an_interval(self, tmp_path: Path) -> None:
        """A ``python = "3.12"`` environment is a bare minor, resolved as a range."""
        path = write_pyproject(
            tmp_path,
            '[tool.nab.environment]\npython = "3.12"\n'
            'platform = "linux_x86_64"\n'
            '[tool.nab]\nbuild-policy = "never"\n',
        )
        (target,) = plan_targets(read_pyproject_config(path))
        assert target.is_minor_interval
        assert "python_full_version" not in declared_range_marker(target)

    def test_environment_no_platform_zero_micro_pins_whole(
        self, tmp_path: Path
    ) -> None:
        """A ``python = "3.12.0"`` with no platform still names one whole micro."""
        path = write_pyproject(tmp_path, '[tool.nab.environment]\npython = "3.12.0"\n')
        (target,) = plan_targets(read_pyproject_config(path))
        assert not target.is_minor_interval
        assert 'python_full_version == "3.12.0"' in declared_range_marker(target)

    def test_environment_no_platform_bare_minor_is_an_interval(
        self, tmp_path: Path
    ) -> None:
        """A ``python = "3.12"`` with no platform is a bare-minor interval."""
        path = write_pyproject(tmp_path, '[tool.nab.environment]\npython = "3.12"\n')
        (target,) = plan_targets(read_pyproject_config(path))
        assert target.is_minor_interval
        assert "python_full_version" not in declared_range_marker(target)

    @pytest.mark.parametrize(
        ("declared", "full"),
        [
            ("3.14rc1", "3.14.0rc1"),
            ("3.14a1", "3.14.0a1"),
            ("3.14.dev0", "3.14.0.dev0"),
            ("3.14+local", "3.14.0+local"),
        ],
    )
    def test_environment_tagged_python_without_a_micro_pins_whole(
        self, tmp_path: Path, declared: str, full: str
    ) -> None:
        """A tagged python names one build even when written without a micro."""
        path = write_pyproject(
            tmp_path,
            f'[tool.nab.environment]\npython = "{declared}"\n'
            'platform = "linux_x86_64"\n'
            '[tool.nab]\nbuild-policy = "never"\n',
        )
        (target,) = plan_targets(read_pyproject_config(path))

        assert target.python_full_version == full
        assert target.marker_env["implementation_version"] == full
        assert not target.is_minor_interval
        assert f'python_full_version == "{full}"' in declared_range_marker(target)

    def test_environment_release_candidate_is_below_its_release(
        self, tmp_path: Path
    ) -> None:
        """``python_full_version >= "3.14"`` is False on a 3.14 candidate."""
        path = write_pyproject(
            tmp_path,
            '[tool.nab.environment]\npython = "3.14rc1"\n'
            'platform = "linux_x86_64"\n'
            '[tool.nab]\nbuild-policy = "never"\n',
        )
        (target,) = plan_targets(read_pyproject_config(path))

        assert not Marker('python_full_version >= "3.14"').evaluate(target.marker_env)
        assert Marker('python_full_version == "3.14.0rc1"').evaluate(target.marker_env)

    def test_python_override_keeps_a_release_candidate_tag(
        self, tmp_path: Path
    ) -> None:
        """``--python 3.14rc1`` pins the candidate on a project with a platform."""
        path = write_pyproject(
            tmp_path,
            '[tool.nab.environment]\npython = "3.13"\n'
            'platform = "linux_x86_64"\n'
            '[tool.nab]\nbuild-policy = "never"\n',
        )
        config = read_pyproject_config(
            path,
            cli_overrides={"environment": assemble_environment_flags(python="3.14rc1")},
        )
        (target,) = plan_targets(config)

        assert target.python_full_version == "3.14.0rc1"
        assert not target.is_minor_interval

    def test_windows_arm64_bare_id_declares_a_target(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.environment]\npython = "3.12"\nplatform = "windows_arm64"\n'
            '[tool.nab]\nbuild-policy = "never"\n',
        )
        config = read_pyproject_config(path)
        assert config.environment == EnvironmentConfig(
            python="3.12", platform=PlatformSpec("windows_arm64")
        )
        (target,) = plan_targets(config)
        assert target.marker_env["platform_machine"] == "ARM64"
        assert target.tags.accepts("somepkg-1.0-cp312-cp312-win_arm64.whl")

    def test_linux_i686_table_declares_a_target(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.environment]\npython = "3.12"\n'
            'platform = { id = "linux_i686" }\n'
            '[tool.nab]\nbuild-policy = "never"\n',
        )
        config = read_pyproject_config(path)
        assert config.environment == EnvironmentConfig(
            python="3.12", platform=PlatformSpec("linux_i686")
        )
        (target,) = plan_targets(config)
        assert target.marker_env["platform_machine"] == "i686"
        assert target.tags.accepts("somepkg-1.0-cp312-cp312-manylinux2014_i686.whl")

    def test_linux_armv7l_table_with_runs_on_libc_override(
        self, tmp_path: Path
    ) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.environment]\npython = "3.12"\n'
            'platform = { id = "linux_armv7l", runs-on-libc = "2.34" }\n'
            '[tool.nab]\nbuild-policy = "never"\n',
        )
        config = read_pyproject_config(path)
        assert config.environment == EnvironmentConfig(
            python="3.12", platform=PlatformSpec("linux_armv7l", runs_on_libc=(2, 34))
        )
        (target,) = plan_targets(config)
        assert target.marker_env["platform_machine"] == "armv7l"
        assert target.tags.accepts("somepkg-1.0-cp312-cp312-manylinux_2_34_armv7l.whl")

    def test_platform_without_python_takes_the_host_python(
        self, tmp_path: Path
    ) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.environment]\nplatform = "linux_x86_64"\n'
            '[tool.nab]\nbuild-policy = "never"\n',
        )
        (target,) = plan_targets(read_pyproject_config(path))
        host = ResolveTarget.for_host()
        assert target.python_full_version == host.python_full_version
        assert target.platform_id == "linux_x86_64"

    def test_platform_table_declares_the_tag_knobs(self, tmp_path: Path) -> None:
        """The table form of matrix.platforms works on the one environment too."""
        path = write_pyproject(
            tmp_path,
            "[tool.nab.environment]\n"
            'python = "3.12"\n'
            'platform = { id = "macos_arm64", runs-on-macos = "14.0" }\n'
            '[tool.nab]\nbuild-policy = "never"\n',
        )
        config = read_pyproject_config(path)
        assert config.environment == EnvironmentConfig(
            python="3.12", platform=PlatformSpec("macos_arm64", runs_on_macos=(14, 0))
        )
        (target,) = plan_targets(config)
        wheel = "somepkg-1.0-cp312-cp312-macosx_14_0_arm64.whl"
        assert target.tags.accepts(wheel)
        assert "platform=macos_arm64[runs-on-macos=14.0]" in inspect_setting(
            path, "environment"
        )

    def test_the_inspector_renders_a_knobless_table(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.environment]\nplatform = { id = "linux_x86_64" }\n'
            '[tool.nab]\nbuild-policy = "never"\n',
        )
        assert "platform=linux_x86_64" in inspect_setting(path, "environment")

    def test_bare_platform_id_accepts_any_level(self, tmp_path: Path) -> None:
        """Without runs-on-macos any level is accepted, so a newer wheel passes."""
        path = write_pyproject(
            tmp_path,
            "[tool.nab.environment]\n"
            'python = "3.12"\n'
            'platform = "macos_arm64"\n'
            '[tool.nab]\nbuild-policy = "never"\n',
        )
        (target,) = plan_targets(read_pyproject_config(path))
        wheel = "somepkg-1.0-cp312-cp312-macosx_14_0_arm64.whl"
        assert target.tags.accepts(wheel)

    def test_platform_table_rejects_a_foreign_knob(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab.environment]\n"
            'platform = { id = "linux_x86_64", runs-on-macos = "14.0" }\n',
        )
        with pytest.raises(
            ConfigError,
            match=r"environment.platform declares \['runs-on-macos'\]",
        ):
            read_pyproject_config(path)

    def test_platform_table_needs_an_id(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab.environment]\nplatform = { runs-on-macos = "14.0" }\n'
        )
        with pytest.raises(
            ConfigError, match=r"environment\.platform missing required key 'id'"
        ):
            read_pyproject_config(path)

    def test_platform_table_rejects_a_bad_knob_value(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.environment]\nplatform = { id = "linux_x86_64", libc = 1 }\n',
        )
        with pytest.raises(ConfigError, match=r"environment\.platform\.libc must be a"):
            read_pyproject_config(path)

    def test_platform_table_rejects_an_unknown_knob(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.environment]\nplatform = { id = "linux_x86_64", cpu = "8" }\n',
        )
        with pytest.raises(
            ConfigError, match=r"environment.platform has unknown keys: \['cpu'\]"
        ):
            read_pyproject_config(path)

    def test_platform_must_be_an_id_or_a_table(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab.environment]\nplatform = 3\n")
        with pytest.raises(
            ConfigError,
            match=r"environment\.platform must be a platform id or a table, got int",
        ):
            read_pyproject_config(path)

    def test_unknown_platform_id_in_a_table_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab.environment]\nplatform = { id = "freebsd_amd64" }\n'
        )
        with pytest.raises(
            ConfigError, match=r"unknown environment\.platform 'freebsd_amd64'"
        ):
            read_pyproject_config(path)

    def test_free_threaded_platform_takes_the_t_abi(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab.environment]\n"
            'python = "3.13"\n'
            'platform = { id = "linux_x86_64", free-threaded = true }\n'
            '[tool.nab]\nbuild-policy = "never"\n',
        )
        (target,) = plan_targets(read_pyproject_config(path))
        assert target.tags.accepts("somepkg-1.0-cp313-cp313t-manylinux_2_28_x86_64.whl")
        assert not target.tags.accepts(
            "somepkg-1.0-cp313-cp313-manylinux_2_28_x86_64.whl"
        )

    def test_free_threaded_rejects_python_below_3_13(self, tmp_path: Path) -> None:
        """3.12 has no free-threaded build, so its cp312t ABI matches nothing."""
        path = write_pyproject(
            tmp_path,
            "[tool.nab.environment]\n"
            'python = "3.12"\n'
            'platform = { id = "linux_x86_64", free-threaded = true }\n'
            '[tool.nab]\nbuild-policy = "never"\n',
        )
        with pytest.raises(ConfigError, match=r"needs CPython 3\.13 or newer"):
            read_pyproject_config(path)

    def test_free_threaded_rejects_pypy(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab.environment]\n"
            'python = "3.13"\n'
            'implementation = "pypy"\n'
            'platform = { id = "linux_x86_64", free-threaded = true }\n'
            '[tool.nab]\nbuild-policy = "never"\n',
        )
        with pytest.raises(ConfigError, match="needs CPython, not"):
            read_pyproject_config(path)

    def test_free_threaded_rejects_pypy_without_a_python_axis(
        self, tmp_path: Path
    ) -> None:
        """No flag moves the implementation axis, so the parse still checks it."""
        path = write_pyproject(
            tmp_path,
            "[tool.nab.environment]\n"
            'implementation = "pypy"\n'
            'platform = { id = "linux_x86_64", free-threaded = true }\n'
            '[tool.nab]\nbuild-policy = "never"\n',
        )
        with pytest.raises(ConfigError, match="needs CPython, not"):
            read_pyproject_config(path)

    def test_free_threaded_without_python_accepts_a_newer_override(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The floor is checked against the python ``--python`` picked."""
        _host_python(monkeypatch, "3.12.11")
        path = write_pyproject(tmp_path, _FREE_THREADED_NO_PYTHON)
        config = read_pyproject_config(
            path,
            cli_overrides={"environment": assemble_environment_flags(python="3.14")},
        )
        (target,) = plan_targets(config)

        assert target.python_version == "3.14"
        assert target.tags.accepts("somepkg-1.0-cp314-cp314t-manylinux_2_28_x86_64.whl")

    def test_free_threaded_without_python_still_rejects_an_old_host(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With no ``--python`` the host is the target, and 3.12 is too old."""
        _host_python(monkeypatch, "3.12.11")
        path = write_pyproject(tmp_path, _FREE_THREADED_NO_PYTHON)
        config = read_pyproject_config(path)
        with pytest.raises(ConfigError, match=r"needs CPython 3\.13 or newer"):
            plan_targets(config)

    def test_free_threaded_rejects_an_old_python_override(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A python set for one run is held to the same floor a declared one is."""
        _host_python(monkeypatch, "3.14.0")
        path = write_pyproject(tmp_path, _FREE_THREADED_NO_PYTHON)
        with pytest.raises(ConfigError, match=r"needs CPython 3\.13 or newer"):
            read_pyproject_config(
                path,
                cli_overrides={
                    "environment": assemble_environment_flags(python="3.12")
                },
            )

    def test_an_implementation_flag_alone_still_needs_a_platform(
        self, tmp_path: Path
    ) -> None:
        """The file rule applies to the merged table however it was written."""
        path = write_pyproject(tmp_path, '[project]\nname = "x"\nversion = "0"\n')

        with pytest.raises(
            ConfigError,
            match=r"\[tool\.nab\.environment\]\.implementation needs a platform",
        ):
            read_pyproject_config(
                path,
                discover_workspace=False,
                cli_overrides={
                    "environment": assemble_environment_flags(implementation="pypy")
                },
            )

    def test_must_be_table(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nenvironment = "no"\n')
        with pytest.raises(ConfigError, match="environment must be a table"):
            read_pyproject_config(path)

    def test_unknown_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab.environment]\nlibc = "musl"\n')
        with pytest.raises(
            ConfigError, match=r"environment has unknown keys: \['libc'\]"
        ):
            read_pyproject_config(path)

    def test_value_must_be_string(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab.environment]\npython = 3\n")
        with pytest.raises(ConfigError, match=r"environment\.python must be a string"):
            read_pyproject_config(path)

    def test_python_must_be_a_version(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab.environment]\npython = ">=3.12"\n')
        with pytest.raises(
            ConfigError, match=r"environment\.python must be a version like"
        ):
            read_pyproject_config(path)

    def test_unknown_platform_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab.environment]\nplatform = "freebsd_amd64"\n'
        )
        with pytest.raises(
            ConfigError, match=r"unknown environment\.platform 'freebsd_amd64'"
        ):
            read_pyproject_config(path)

    def test_unknown_implementation_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.environment]\nplatform = "linux_x86_64"\n'
            'implementation = "jython"\n',
        )
        with pytest.raises(
            ConfigError, match=r"unknown environment\.implementation 'jython'"
        ):
            read_pyproject_config(path)

    def test_implementation_without_platform_rejected(self, tmp_path: Path) -> None:
        """An interpreter is modelled on a declared machine, not the host's."""
        path = write_pyproject(
            tmp_path, '[tool.nab.environment]\nimplementation = "pypy"\n'
        )
        with pytest.raises(
            ConfigError,
            match=r"\[tool.nab.environment\].implementation needs a platform",
        ):
            read_pyproject_config(path)

    def test_implementation_without_platform_named_for_nab_toml(
        self, tmp_path: Path
    ) -> None:
        """The repair goes in the file that declared the environment."""
        path = write_pyproject(tmp_path, '[project]\nname = "x"\nversion = "0"\n')
        (tmp_path / "nab.toml").write_text(
            '[environment]\nimplementation = "pypy"\n', encoding="utf-8"
        )

        with pytest.raises(ConfigError) as excinfo:
            read_pyproject_config(path, discover_workspace=False)

        message = str(excinfo.value)
        assert "[environment].implementation needs a platform" in message
        assert "tool.nab" not in message

    def test_implementation_without_platform_named_for_nab_toml_under_a_flag(
        self, tmp_path: Path
    ) -> None:
        """A flag on another axis does not move the repair out of nab.toml."""
        path = write_pyproject(tmp_path, '[project]\nname = "x"\nversion = "0"\n')
        (tmp_path / "nab.toml").write_text(
            '[environment]\nimplementation = "pypy"\n', encoding="utf-8"
        )

        with pytest.raises(ConfigError) as excinfo:
            read_pyproject_config(
                path,
                discover_workspace=False,
                cli_overrides={
                    "environment": assemble_environment_flags(python="3.12")
                },
            )

        message = str(excinfo.value)
        assert "[environment].implementation needs a platform" in message
        assert "tool.nab" not in message

    @pytest.mark.parametrize("python", [None, "3.12"])
    @pytest.mark.parametrize("project_filename", ["pyproject.toml", "custom.toml"])
    def test_missing_platform_repair_updates_both_environment_tables(
        self, tmp_path: Path, python: str | None, project_filename: str
    ) -> None:
        """Apply the platform edit only to tables and files named by the diagnostic."""
        path = tmp_path / project_filename
        path.write_text(
            '[tool.nab.environment]\nimplementation = "pypy"\n', encoding="utf-8"
        )
        (tmp_path / "nab.toml").write_text(
            '[environment]\nimplementation = "pypy"\n', encoding="utf-8"
        )
        overrides = (
            {}
            if python is None
            else {"environment": assemble_environment_flags(python=python)}
        )

        with pytest.raises(ConfigError) as excinfo:
            read_pyproject_config(
                path, discover_workspace=False, cli_overrides=overrides
            )

        repairs = re.findall(
            r"\[(tool\.nab\.environment|environment)\] in (.*?\.toml)(?= and |\.$)",
            str(excinfo.value),
        )
        for table, filename in repairs:
            target = tmp_path / filename
            target.write_text(
                target.read_text(encoding="utf-8").replace(
                    f"[{table}]\n", f'[{table}]\nplatform = "linux_x86_64"\n'
                ),
                encoding="utf-8",
            )

        config = read_pyproject_config(
            path, discover_workspace=False, cli_overrides=overrides
        )
        assert config.environment == EnvironmentConfig(
            python=python, platform=PlatformSpec("linux_x86_64"), implementation="pypy"
        )

    def test_rejected_alongside_a_matrix(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\n'
            + UNIVERSAL_MATRIX
            + '[tool.nab.environment]\npython = "3.12"\n',
        )
        with pytest.raises(
            ConfigError,
            match=r"\[tool.nab.matrix\] and \[tool.nab.environment\] cannot both",
        ):
            read_pyproject_config(path)

    def test_nab_toml_matrix_and_environment_named_at_top_level(
        self, tmp_path: Path
    ) -> None:
        """nab.toml takes both tables at the top level, so neither is prefixed."""
        path = write_pyproject(tmp_path, '[project]\nname = "x"\nversion = "0"\n')
        (tmp_path / "nab.toml").write_text(
            'mode = "universal"\n'
            '[matrix]\npython = ">=3.11,<3.12"\nplatforms = ["linux_x86_64"]\n'
            '[environment]\npython = "3.11"\n',
            encoding="utf-8",
        )

        with pytest.raises(ConfigError) as excinfo:
            read_pyproject_config(path, discover_workspace=False)

        message = str(excinfo.value)
        assert "[matrix] and [environment] cannot both be set" in message
        assert "tool.nab" not in message

    def test_environment_in_nab_toml_named_for_its_own_file(
        self, tmp_path: Path
    ) -> None:
        """A matrix in pyproject.toml keeps its prefix beside a nab.toml environment."""
        path = write_pyproject(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\n'
            '[tool.nab]\nmode = "universal"\n' + UNIVERSAL_MATRIX,
        )
        (tmp_path / "nab.toml").write_text(
            '[environment]\npython = "3.11"\n', encoding="utf-8"
        )

        with pytest.raises(ConfigError) as excinfo:
            read_pyproject_config(path, discover_workspace=False)

        assert "[tool.nab.matrix] and [environment] cannot both be set" in str(
            excinfo.value
        )

    def test_matrix_in_nab_toml_named_for_its_own_file(self, tmp_path: Path) -> None:
        """A matrix in nab.toml drops its prefix beside a pyproject.toml environment."""
        path = write_pyproject(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\n'
            '[tool.nab.environment]\npython = "3.11"\n',
        )
        (tmp_path / "nab.toml").write_text(
            'mode = "universal"\n'
            '[matrix]\npython = ">=3.11,<3.12"\nplatforms = ["linux_x86_64"]\n',
            encoding="utf-8",
        )

        with pytest.raises(ConfigError) as excinfo:
            read_pyproject_config(path, discover_workspace=False)

        assert "[matrix] and [tool.nab.environment] cannot both be set" in str(
            excinfo.value
        )


# Longer than CPython's default 4300-digit limit on int-from-string conversion.
_PAST_INT_LIMIT = "9" * 5000


@requires_int_limit
class TestDigitRunPastIntLimit:
    """A digit run past CPython's int limit is a config error.

    ``Version()`` raises a bare ``ValueError`` for one (not
    ``InvalidVersion``), and a specifier defers the conversion to its first
    comparison, so each version validator forces it and reports the key.
    ``int()`` rejects the same run when it is a ``P<n>D`` day count.
    """

    def test_environment_python(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, f'[tool.nab.environment]\npython = "3.{_PAST_INT_LIMIT}"\n'
        )
        with pytest.raises(
            ConfigError, match=r"environment\.python must be a version like"
        ):
            read_pyproject_config(path)

    def test_environment_platform_runs_on_macos(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab.environment]\nplatform ="
            f' {{ id = "macos_arm64", runs-on-macos = "{_PAST_INT_LIMIT}.0" }}\n',
        )
        with pytest.raises(
            ConfigError, match=r"runs-on-macos must be a 'major\.minor' version"
        ):
            read_pyproject_config(path)

    def test_environment_python_flag(self, tmp_path: Path) -> None:
        """The long form lands in the table, so its refusal names the key."""
        path = write_pyproject(tmp_path, "[tool.nab]\n")
        with pytest.raises(
            ConfigError, match=r"environment\.python must be a version like"
        ):
            read_pyproject_config(
                path,
                cli_overrides={
                    "environment": assemble_environment_flags(
                        python=f"3.{_PAST_INT_LIMIT}"
                    )
                },
            )

    def test_matrix_python_clause(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            f'python = ">=3.{_PAST_INT_LIMIT}"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        with pytest.raises(ConfigError, match="is not a valid version"):
            read_pyproject_config(path)

    def test_matrix_python_patches(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = ">=3.11,<3.12"\n'
            'platforms = ["linux_x86_64"]\n'
            "[tool.nab.matrix.python-patches]\n"
            f'"3.11" = "3.11.{_PAST_INT_LIMIT}"\n',
        )
        with pytest.raises(ConfigError, match="python-patches expects version"):
            read_pyproject_config(path)

    def test_matrix_platform_runs_on_libc(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = ">=3.11,<3.12"\n'
            "platforms ="
            f' [{{ id = "linux_x86_64", runs-on-libc = "2.{_PAST_INT_LIMIT}" }}]\n',
        )
        with pytest.raises(
            ConfigError, match=r"runs-on-libc must be a 'major\.minor' version"
        ):
            read_pyproject_config(path)

    def test_requires_python(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, f'[tool.nab]\nrequires-python = ">=3.{_PAST_INT_LIMIT}"\n'
        )
        with pytest.raises(
            ConfigError, match="requires-python must be a PEP 440 specifier"
        ):
            read_pyproject_config(path)

    def test_constraints(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, f'[tool.nab]\nconstraints = ["widget >= {_PAST_INT_LIMIT}"]\n'
        )
        with pytest.raises(
            ConfigError, match=r"constraints\[0\] is not a valid requirement"
        ):
            read_pyproject_config(path)

    def test_packages_selector(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            f'[tool.nab.packages."widget >= {_PAST_INT_LIMIT}"]\n'
            'dist-policy = "sdist-only"\n',
        )
        with pytest.raises(ConfigError, match="is not a valid PEP 508 requirement"):
            read_pyproject_config(path, discover_workspace=False)

    def test_package_rules_match(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.package-rules]]\n"
            f'match = ["widget >= {_PAST_INT_LIMIT}"]\n'
            'dist-policy = "sdist-only"\n',
        )
        with pytest.raises(ConfigError, match="is not a valid PEP 508 requirement"):
            read_pyproject_config(path, discover_workspace=False)

    def test_package_override_requires_python(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            f'[tool.nab.packages.widget]\nrequires-python = ">={_PAST_INT_LIMIT}"\n',
        )
        with pytest.raises(
            ConfigError, match="requires-python must be a PEP 440 specifier"
        ):
            read_pyproject_config(path, discover_workspace=False)

    def test_package_override_dependencies(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab.packages.widget]\n"
            f'dependencies = ["gadget >= {_PAST_INT_LIMIT}"]\n',
        )
        with pytest.raises(
            ConfigError, match=r"dependencies\[0\] is not a valid PEP 508 requirement"
        ):
            read_pyproject_config(path, discover_workspace=False)

    def test_uploaded_prior_to_duration(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, f'[tool.nab]\nuploaded-prior-to = "P{_PAST_INT_LIMIT}D"\n'
        )
        with pytest.raises(ConfigError, match="duration is too large"):
            read_pyproject_config(path)


class TestPyPyAbiConfiguration:
    @pytest.mark.parametrize("surface", ["matrix", "environment"])
    def test_pypy_abi_reaches_target(self, tmp_path: Path, surface: str) -> None:
        body = (
            'python = "==3.11"\nimplementations = ["pypy"]\nplatforms = [{ id = "windows_amd64", pypy-abi = "pp80" }]\n'
            if surface == "matrix"
            else 'python = "3.11"\nimplementation = "pypy"\nplatform = { id = "windows_amd64", pypy-abi = "pp80" }\n'
        )
        path = write_pyproject(
            tmp_path,
            ('[tool.nab]\nmode = "universal"\n' if surface == "matrix" else "")
            + f"[tool.nab.{surface}]\n{body}",
        )
        config = read_pyproject_config(path)
        (target,) = plan_targets(config)
        assert target.platform_spec == PlatformSpec("windows_amd64", pypy_abi="pp80")
        assert target.tags.accepts("demo-1.0-pp311-pypy311_pp80-win_amd64.whl")
        assert not target.tags.accepts("demo-1.0-pp311-pypy311_pp73-win_amd64.whl")

    @pytest.mark.parametrize("value", ["80", "[]", "{}", '""', '"pypy311_pp80"'])
    def test_bad_pypy_abi_is_a_config_error(self, tmp_path: Path, value: str) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.matrix]\npython = "==3.11"\nimplementations = ["pypy"]\nplatforms = [{ id = "windows_amd64", pypy-abi = '
            + value
            + " }]\n",
        )
        with pytest.raises(ConfigError, match="pypy-abi"):
            read_pyproject_config(path)

    @pytest.mark.parametrize("surface", ["matrix", "environment"])
    def test_cpython_cannot_declare_pypy_abi(
        self, tmp_path: Path, surface: str
    ) -> None:
        body = (
            'python = "==3.11"\nplatforms = [{ id = "windows_amd64", pypy-abi = "pp80" }]\n'
            if surface == "matrix"
            else 'python = "3.11"\nplatform = { id = "windows_amd64", pypy-abi = "pp80" }\n'
        )
        path = write_pyproject(
            tmp_path,
            ('[tool.nab]\nmode = "universal"\n' if surface == "matrix" else "")
            + f"[tool.nab.{surface}]\n{body}",
        )
        with pytest.raises(ConfigError, match="pypy-abi requires"):
            read_pyproject_config(path)


@pytest.mark.parametrize("value", ["1!3.12.0", "3.12.0.post1", "3.12.0.1"])
@pytest.mark.parametrize(
    "table",
    [
        "environment",
        "matrix",
    ],
)
def test_unsupported_python_version_names_its_config(
    tmp_path: Path, value: str, table: str
) -> None:
    if table == "environment":
        body = f'[tool.nab.environment]\npython = "{value}"\n'
    else:
        body = (
            '[tool.nab.matrix]\npython = "==3.12"\nplatforms = ["linux_x86_64"]\n'
            f'python-patches = {{"3.12" = "{value}"}}\n'
        )
    pyproject = write_pyproject(tmp_path, body)
    with pytest.raises(ConfigError, match="without an epoch") as exc:
        read_pyproject_config(pyproject)
    assert table in str(exc.value)
    assert value in str(exc.value)
