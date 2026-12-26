from __future__ import annotations

from pathlib import Path

import pytest

from nab.config.model import (
    plan_targets,
    read_pyproject_config,
)
from nab_provider.errors import ConfigError
from nab_provider.policy import ResolveMode
from nab_provider.provider import (
    BuildPolicy,
)
from nab_provider.targets.matrix import (
    ImplementationOverride,
    Matrix,
    MatrixInclude,
)
from nab_provider.targets.tags import PlatformSpec

from ..support import (
    UNIVERSAL_MATRIX,
    assemble_environment_flags,
    assemble_matrix_flags,
    write_pyproject,
)


class TestMode:
    def test_specific_explicit(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nmode = "specific"\n')
        assert read_pyproject_config(path).mode is ResolveMode.SPECIFIC

    def test_universal_requires_matrix(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nmode = "universal"\n')
        with pytest.raises(ConfigError) as excinfo:
            read_pyproject_config(path)
        message = str(excinfo.value)
        assert "requires a [tool.nab.matrix] table in pyproject.toml" in message
        assert "--project-matrix" not in message

    def test_universal_from_nab_toml_requires_top_level_matrix(
        self, tmp_path: Path
    ) -> None:
        """A mode set in nab.toml is told to add [matrix] there, not to pyproject."""
        path = write_pyproject(tmp_path, '[project]\nname = "x"\nversion = "0"\n')
        (tmp_path / "nab.toml").write_text('mode = "universal"\n', encoding="utf-8")
        with pytest.raises(ConfigError) as excinfo:
            read_pyproject_config(path, discover_workspace=False)
        message = str(excinfo.value)
        assert "requires a top-level [matrix] table in nab.toml" in message
        assert "[tool.nab.matrix]" not in message
        assert "pyproject.toml" not in message

    def test_a_cli_matrix_under_specific_mode_names_the_flags(
        self, tmp_path: Path
    ) -> None:
        """An explicit specific mode refuses a multi-target CLI matrix."""
        path = write_pyproject(tmp_path, '[project]\nname = "x"\nversion = "0"\n')
        matrix = assemble_matrix_flags(
            python=">=3.11,<3.13", platforms=("linux_x86_64",)
        )

        with pytest.raises(ConfigError) as excinfo:
            read_pyproject_config(
                path,
                discover_workspace=False,
                cli_overrides={"matrix": matrix, "mode": "specific"},
            )

        assert str(excinfo.value) == (
            "--project-matrix-python and --project-matrix-platforms declare"
            " a matrix with multiple targets but mode is 'specific'\n    try: pass --project-mode universal"
            " as well, or drop the matrix flags."
        )

    def test_a_cli_matrix_over_a_file_environment_names_the_flags_written(
        self, tmp_path: Path
    ) -> None:
        """The refusal names the flags on the line, not a fixed family pair."""
        path = write_pyproject(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\n'
            '[tool.nab.environment]\npython = "3.12"\n'
            'platform = "linux_x86_64"\n',
        )
        tail = (
            " declares one environment; the matrix declares one environment"
            " per tuple, so the two contradict\n    try: drop one."
        )

        for written, flags in (
            (
                {"python": ">=3.12,<3.13", "platforms": ("macos_arm64",)},
                "--project-matrix-python and --project-matrix-platforms",
            ),
            (
                {
                    "python": ">=3.12,<3.13",
                    "platforms": ("macos_arm64",),
                    "implementations": ("cpython",),
                },
                (
                    "--project-matrix-python and --project-matrix-platforms"
                    " and --project-matrix-implementations"
                ),
            ),
        ):
            overrides = {
                "mode": "universal",
                "matrix": assemble_matrix_flags(**written),
            }

            with pytest.raises(ConfigError) as excinfo:
                read_pyproject_config(
                    path, discover_workspace=False, cli_overrides=overrides
                )

            assert str(excinfo.value) == (
                f"{flags} declare a matrix and [tool.nab.environment]{tail}"
            )

    def test_a_cli_environment_key_under_a_file_matrix_names_the_flag(
        self, tmp_path: Path
    ) -> None:
        """The droppable half is the one flag, so the refusal names it."""
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\n'
            '[tool.nab.matrix]\npython = ">=3.12,<3.13"\n'
            'platforms = ["linux_x86_64"]\n',
        )

        with pytest.raises(ConfigError) as excinfo:
            read_pyproject_config(
                path,
                discover_workspace=False,
                cli_overrides={
                    "environment": assemble_environment_flags(platform=("macos_arm64",))
                },
            )

        assert str(excinfo.value) == (
            "[tool.nab.matrix] declares a matrix and"
            " --project-environment-platform declares one environment; the"
            " matrix declares one environment per tuple, so the two"
            " contradict\n    try: drop one."
        )

    def test_both_tables_from_the_cli_still_contradict(self, tmp_path: Path) -> None:
        """Neither half is a file, so each half names its flags and agrees its verb."""
        path = write_pyproject(tmp_path, '[project]\nname = "x"\nversion = "0"\n')

        for environment, named in (
            (
                assemble_environment_flags(platform=("macos_arm64",)),
                "--project-environment-platform declares one",
            ),
            (
                assemble_environment_flags(python="3.12", platform=("macos_arm64",)),
                (
                    "--project-environment-python and"
                    " --project-environment-platform declare one"
                ),
            ),
        ):
            with pytest.raises(ConfigError) as excinfo:
                read_pyproject_config(
                    path,
                    discover_workspace=False,
                    cli_overrides={
                        "mode": "universal",
                        "matrix": assemble_matrix_flags(
                            python=">=3.12,<3.13", platforms=("linux_x86_64",)
                        ),
                        "environment": environment,
                    },
                )

            assert str(excinfo.value) == (
                "--project-matrix-python and --project-matrix-platforms declare"
                f" a matrix and {named} environment; the matrix declares one"
                " environment per tuple, so the two contradict\n    try: drop one."
            )

    def test_the_specific_mode_message_names_the_flags_written(
        self, tmp_path: Path
    ) -> None:
        """One narrowing flag is what the reader can drop, so it is what is named."""
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\n'
            '[tool.nab.matrix]\npython = ">=3.12,<3.14"\n'
            'platforms = ["linux_x86_64", "macos_arm64"]\n',
        )

        with pytest.raises(ConfigError) as excinfo:
            read_pyproject_config(
                path,
                discover_workspace=False,
                cli_overrides={
                    "mode": "specific",
                    "matrix": assemble_matrix_flags(platforms=("macos_arm64",)),
                },
            )

        assert str(excinfo.value) == (
            "--project-matrix-platforms declares a matrix with multiple targets but mode is"
            " 'specific'\n    try: pass --project-mode universal as well, or drop the"
            " matrix flags."
        )

    def test_a_declared_matrix_under_a_cli_mode_still_names_the_tables(
        self, tmp_path: Path
    ) -> None:
        """The matrix's own origin picks the wording, not the mode's.

        Only ``--project-mode`` comes from the command line here, so a
        refusal naming the flags would send the reader to a matrix they
        never wrote.
        """
        path = write_pyproject(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\n'
            '[tool.nab.matrix]\npython = ">=3.12,<3.13"\n'
            'platforms = ["macos_arm64"]\n'
            '[tool.nab.environment]\npython = "3.12"\n'
            'platform = "linux_x86_64"\n',
        )

        with pytest.raises(ConfigError) as excinfo:
            read_pyproject_config(
                path, discover_workspace=False, cli_overrides={"mode": "universal"}
            )

        assert str(excinfo.value) == (
            "[tool.nab.matrix] and [tool.nab.environment] cannot both be set:"
            " the matrix declares one environment per tuple, so a single"
            " declared environment would contradict it\n    try: drop one."
        )

    def test_matrix_without_mode_infers_universal(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.matrix]\npython = ">=3.11"\nplatforms = ["linux_x86_64"]\n',
        )
        config = read_pyproject_config(path)

        assert config.mode is ResolveMode.UNIVERSAL
        assert len(plan_targets(config)) > 1

    def test_nab_toml_explicit_specific_mode_names_its_matrix_table(
        self, tmp_path: Path
    ) -> None:
        """A matrix declared in nab.toml is named as the [matrix] table there."""
        path = write_pyproject(tmp_path, '[project]\nname = "x"\nversion = "0"\n')
        (tmp_path / "nab.toml").write_text(
            'mode = "specific"\n[matrix]\npython = ">=3.11"\nplatforms = ["linux_x86_64"]\n',
            encoding="utf-8",
        )
        with pytest.raises(ConfigError) as excinfo:
            read_pyproject_config(path, discover_workspace=False)
        message = str(excinfo.value)

        assert "[matrix] in nab.toml declares multiple targets" in message
        assert "[tool.nab.matrix]" not in message

    def test_matrix_with_specific_mode_in_same_file_rejected(
        self, tmp_path: Path
    ) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "specific"\n'
            '[tool.nab.matrix]\npython = ">=3.11"\nplatforms = ["linux_x86_64"]\n',
        )
        with pytest.raises(ConfigError, match="set mode = 'universal'"):
            read_pyproject_config(path)

    def test_invalid_mode_value(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nmode = "bogus"\n')
        with pytest.raises(ConfigError, match="mode must be one of"):
            read_pyproject_config(path)

    def test_mode_must_be_string(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab]\nmode = 1\n")
        with pytest.raises(ConfigError, match="mode must be a string"):
            read_pyproject_config(path)


_UNIVERSAL_RULE = '[[tool.nab.package-rules]]\nmatch = ["foo", "bar"]\n'


class TestUniversalBuildPolicy:
    """Universal mode cannot build on the host: build-policy is forced never."""

    def test_defaults_to_never(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\n' + UNIVERSAL_MATRIX,
        )
        assert read_pyproject_config(path).build_policy is BuildPolicy.NEVER

    def test_explicit_never_accepted(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\nbuild-policy = "never"\n'
            + UNIVERSAL_MATRIX,
        )
        assert read_pyproject_config(path).build_policy is BuildPolicy.NEVER

    def test_explicit_build_local_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\nbuild-policy = "build-local"\n'
            + UNIVERSAL_MATRIX,
        )
        with pytest.raises(
            ConfigError, match=r"declared target[\s\S]*build-policy[\s\S]*never"
        ):
            read_pyproject_config(path)

    def test_explicit_build_remote_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\nbuild-policy = "build-remote"\n'
            + UNIVERSAL_MATRIX,
        )
        with pytest.raises(
            ConfigError, match=r"declared target[\s\S]*build-policy[\s\S]*never"
        ):
            read_pyproject_config(path)

    def test_package_override_build_policy_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\n'
            + UNIVERSAL_MATRIX
            + '[tool.nab.packages.foo]\nbuild-policy = "build-remote"\n',
        )
        with pytest.raises(ConfigError, match=r"packages\.'foo' build-policy"):
            read_pyproject_config(path)

    def test_package_rule_build_policy_names_that_surface(self, tmp_path: Path) -> None:
        """One rule entry is one thing to edit, whatever its match list holds."""
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\n'
            + UNIVERSAL_MATRIX
            + _UNIVERSAL_RULE
            + 'build-policy = "build-remote"\n',
        )
        with pytest.raises(ConfigError) as raised:
            read_pyproject_config(path)

        message = str(raised.value)

        assert f"{path}: package-rules[0] build-policy = 'build-remote'" in message

        assert "packages.foo" not in message
        assert message.count("build-remote") == 1

    def test_the_prescribed_repairs_parse(self, tmp_path: Path) -> None:
        """Every repair the refusal names leaves a config that parses."""
        header = '[tool.nab]\nmode = "universal"\n' + UNIVERSAL_MATRIX
        offending = _UNIVERSAL_RULE + 'build-policy = "build-remote"\n'

        with pytest.raises(ConfigError) as raised:
            read_pyproject_config(write_pyproject(tmp_path, header + offending))

        assert "Remove the whole entry" in str(raised.value)

        # An entry with no body sets no policy and is rejected, so removing the
        # setting alone is a repair only where the entry keeps another key.
        setting_removed = _UNIVERSAL_RULE + 'dist-policy = "wheel-only"\n'
        entry_removed = ""
        set_to_never = _UNIVERSAL_RULE + 'build-policy = "never"\n'

        for repair in (setting_removed, entry_removed, set_to_never):
            path = write_pyproject(tmp_path, header + repair)
            assert read_pyproject_config(path).build_policy is BuildPolicy.NEVER

    def test_package_override_without_build_policy_ok(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\n'
            + UNIVERSAL_MATRIX
            + '[tool.nab.packages.foo]\ndist-policy = "wheel-only"\n',
        )
        assert read_pyproject_config(path).build_policy is BuildPolicy.NEVER

    def test_index_override_build_policy_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\n'
            + UNIVERSAL_MATRIX
            + '[tool.nab.index.pypi]\nbuild-policy = "build-remote"\n',
        )
        with pytest.raises(ConfigError, match=r"index\.pypi"):
            read_pyproject_config(path)

    def test_index_override_without_build_policy_ok(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\n'
            + UNIVERSAL_MATRIX
            + '[tool.nab.index.pypi]\ndist-policy = "wheel-only"\n',
        )
        assert read_pyproject_config(path).build_policy is BuildPolicy.NEVER

    def test_specific_mode_build_local_unaffected(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nbuild-policy = "build-local"\n')
        assert read_pyproject_config(path).build_policy is BuildPolicy.BUILD_LOCAL


class TestMatrix:
    def _matrix_body(self, **extra: str) -> str:
        body = (
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = ">=3.11,<3.14"\n'
            'platforms = ["linux_x86_64", "macos_arm64"]\n'
        )
        for k, v in extra.items():
            body += f"{k} = {v}\n"
        return body

    def test_minimal(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, self._matrix_body())
        config = read_pyproject_config(path)
        assert config.mode is ResolveMode.UNIVERSAL
        assert config.matrix == Matrix(
            python=">=3.11,<3.14",
            platforms=(PlatformSpec("linux_x86_64"), PlatformSpec("macos_arm64")),
        )

    def test_python_order_and_patches(self, tmp_path: Path) -> None:
        body = self._matrix_body(
            **{
                "python-order": '"desc"',
                "python-patches": '{ "3.11" = "3.11.4" }',
            }
        )
        path = write_pyproject(tmp_path, body)
        matrix = read_pyproject_config(path).matrix
        assert matrix is not None
        assert matrix.python_order == "desc"
        assert matrix.python_patches == {"3.11": "3.11.4"}

    def test_implementations_default_is_cpython(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, self._matrix_body())
        matrix = read_pyproject_config(path).matrix
        assert matrix is not None
        assert matrix.implementations == ("cpython",)

    def test_implementations_parsed(self, tmp_path: Path) -> None:
        body = self._matrix_body(implementations='["cpython", "pypy"]')
        matrix = read_pyproject_config(write_pyproject(tmp_path, body)).matrix
        assert matrix is not None
        assert matrix.implementations == ("cpython", "pypy")

    def test_implementations_empty_rejected(self, tmp_path: Path) -> None:
        body = self._matrix_body(implementations="[]")
        with pytest.raises(ConfigError, match="at least one implementation"):
            read_pyproject_config(write_pyproject(tmp_path, body))

    def test_implementation_python_replaces_shared_python_targets(
        self, tmp_path: Path
    ) -> None:
        body = self._matrix_body(
            implementations='["cpython", "pypy"]',
            overrides='{ implementations = { pypy = { python = "==3.10" } } }',
        )
        config = read_pyproject_config(write_pyproject(tmp_path, body))
        assert config.matrix is not None
        assert config.matrix.implementation_overrides == {
            "pypy": ImplementationOverride(python="==3.10")
        }
        assert [target.label for target in plan_targets(config)] == [
            "py313-linux_x86_64",
            "py313-macos_arm64",
            "py312-linux_x86_64",
            "py312-macos_arm64",
            "py311-linux_x86_64",
            "py311-macos_arm64",
            "pp310-linux_x86_64",
            "pp310-macos_arm64",
        ]

    @pytest.mark.parametrize(
        "overrides",
        ["{}", "{ implementations = {} }", "{ implementations = { pypy = {} } }"],
    )
    def test_empty_implementation_overrides_keep_the_shared_axes(
        self, tmp_path: Path, overrides: str
    ) -> None:
        config = read_pyproject_config(
            write_pyproject(tmp_path, self._matrix_body(overrides=overrides))
        )
        assert config.matrix is not None
        assert len(plan_targets(config)) == 6

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            ('"==3.11"', "must be a table"),
            ("{ jython = {} }", "unknown implementation"),
            ('{ pypy = "==3.11" }', "must be a table"),
            ('{ pypy = { unknown = "x" } }', "unknown keys"),
            ("{ pypy = { python = 311 } }", "must be a string PEP 440 specifier"),
            ('{ pypy = { python = "bad" } }', "must be a PEP 440 specifier"),
            ('{ pypy = { python = "===bad" } }', "not a valid version"),
            ('{ pypy = { python = ">=3.11.4" } }', "language .* version only"),
            ('{ pypy = { python = "==4.0" } }', "No known Python versions"),
            ("{ pypy = { platforms = [] } }", "at least one platform"),
            ('{ pypy = { platforms = "linux_x86_64" } }', "must be a list"),
            ('{ pypy = { platforms = ["freebsd_amd64"] } }', "Unknown platform"),
            (
                '{ pypy = { platforms = ["linux_x86_64", "linux_x86_64"] } }',
                "duplicate entry",
            ),
        ],
    )
    def test_bad_implementation_override_rejected(
        self, tmp_path: Path, overrides: str, message: str
    ) -> None:
        body = self._matrix_body(
            implementations='["cpython", "pypy"]',
            overrides="{ implementations = " + overrides + " }",
        )
        with pytest.raises(ConfigError, match=message):
            read_pyproject_config(write_pyproject(tmp_path, body))

    def test_cli_can_narrow_implementations_with_file_overrides(
        self, tmp_path: Path
    ) -> None:
        body = self._matrix_body(
            implementations='["cpython", "pypy"]',
            overrides='{ implementations = { pypy = { python = "==3.11" } } }',
        )
        config = read_pyproject_config(
            write_pyproject(tmp_path, body),
            cli_overrides={
                "matrix": assemble_matrix_flags(implementations=("cpython",))
            },
        )
        assert {
            target.marker_env["implementation_name"] for target in plan_targets(config)
        } == {"cpython"}

    def test_include_adds_explicit_axes_with_shared_defaults(
        self, tmp_path: Path
    ) -> None:
        body = self._matrix_body(
            include='[{python = "==3.10", implementations = ["pypy"]}]'
        )
        config = read_pyproject_config(write_pyproject(tmp_path, body))
        assert config.matrix is not None
        assert config.matrix.include == (
            MatrixInclude(python="==3.10", implementations=("pypy",)),
        )
        assert [target.label for target in plan_targets(config)] == [
            "py313-linux_x86_64",
            "py313-macos_arm64",
            "py312-linux_x86_64",
            "py312-macos_arm64",
            "py311-linux_x86_64",
            "py311-macos_arm64",
            "pp310-linux_x86_64",
            "pp310-macos_arm64",
        ]

    @pytest.mark.parametrize("include", ["[]", "[{}]", '[{python = ">=3.11,<3.14"}]'])
    def test_overlapping_include_entries_keep_one_target_each(
        self, tmp_path: Path, include: str
    ) -> None:
        config = read_pyproject_config(
            write_pyproject(tmp_path, self._matrix_body(include=include))
        )
        assert len(plan_targets(config)) == 6

    @pytest.mark.parametrize(
        ("include", "message"),
        [
            ('"pypy"', "must be an array of tables"),
            ("{}", "must be an array of tables"),
            ("[1]", "must be a table"),
            ('[{unknown = "x"}]', "unknown keys"),
            ("[{python = 311}]", "must be a string PEP 440 specifier"),
            ('[{python = "bad"}]', "must be a PEP 440 specifier"),
            ('[{python = "===bad"}]', "not a valid version"),
            ('[{python = ">=3.11.4"}]', "language .* version only"),
            ('[{python = "==4.0"}]', "No known Python versions"),
            ("[{platforms = []}]", "at least one platform"),
            ('[{platforms = "linux_x86_64"}]', "must be a list"),
            ('[{platforms = ["unknown"]}]', "Unknown platform"),
            ('[{platforms = ["linux_x86_64", "linux_x86_64"]}]', "duplicate entry"),
            ('[{implementations = ["unknown"]}]', "unknown entries"),
            ("[{implementations = []}]", "at least one implementation"),
            ('[{free-threaded = "true"}]', "must be a boolean"),
        ],
    )
    def test_invalid_include_entry_is_rejected(
        self, tmp_path: Path, include: str, message: str
    ) -> None:
        with pytest.raises(ConfigError, match=message):
            read_pyproject_config(
                write_pyproject(tmp_path, self._matrix_body(include=include))
            )

    def test_cli_changes_defaults_but_preserves_explicit_include_axes(
        self, tmp_path: Path
    ) -> None:
        body = self._matrix_body(
            include='[{python = "==3.10", implementations = ["pypy"]}]'
        )
        config = read_pyproject_config(
            write_pyproject(tmp_path, body),
            cli_overrides={
                "matrix": assemble_matrix_flags(implementations=("cpython",))
            },
        )
        assert {target.implementation for target in plan_targets(config)} == {
            "cpython",
            "pypy",
        }

    @pytest.mark.parametrize("key", ["implementation", "python-builds"])
    def test_removed_matrix_syntax_is_rejected(self, tmp_path: Path, key: str) -> None:
        with pytest.raises(ConfigError, match="unknown keys"):
            read_pyproject_config(
                write_pyproject(tmp_path, self._matrix_body(**{key: "{}"}))
            )

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            ('"pypy"', "overrides must be a table"),
            ("[]", "overrides must be a table"),
            ("{ implementation = {} }", "overrides has unknown keys"),
            ("{ platforms = {} }", "overrides has unknown keys"),
            ("{ pypy = {} }", "overrides has unknown keys"),
        ],
    )
    def test_override_container_rejects_invalid_shapes_and_categories(
        self, tmp_path: Path, overrides: str, message: str
    ) -> None:
        with pytest.raises(ConfigError, match=message):
            read_pyproject_config(
                write_pyproject(tmp_path, self._matrix_body(overrides=overrides))
            )

    def test_implementations_unknown_rejected(self, tmp_path: Path) -> None:
        body = self._matrix_body(implementations='["jython"]')
        with pytest.raises(
            ConfigError, match=r"matrix\.implementations has unknown entries"
        ):
            read_pyproject_config(write_pyproject(tmp_path, body))

    def test_duplicate_implementations_rejected(self, tmp_path: Path) -> None:
        # A duplicate makes len(implementations) > 1, which flips
        # multi_implementation on and emits a spurious implementation_name
        # marker a sole-cpython matrix omits.
        body = self._matrix_body(implementations='["cpython", "cpython"]')
        with pytest.raises(ConfigError, match="duplicate entry"):
            read_pyproject_config(write_pyproject(tmp_path, body))

    def test_must_be_table(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\nmatrix = "x"\n',
        )
        with pytest.raises(ConfigError, match="matrix must be a table"):
            read_pyproject_config(path)

    def test_unknown_key(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = ">=3.11"\n'
            'platforms = ["linux_x86_64"]\n'
            'bogus = "x"\n',
        )
        with pytest.raises(ConfigError, match="matrix has unknown keys"):
            read_pyproject_config(path)

    def test_missing_required_keys(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nmode = "universal"\n[tool.nab.matrix]\npython = ">=3.11"\n',
        )
        with pytest.raises(ConfigError, match="missing required key 'platforms'"):
            read_pyproject_config(path)

    def test_python_must_be_string(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            "python = 311\n"
            'platforms = ["linux_x86_64"]\n',
        )
        with pytest.raises(ConfigError, match=r"matrix\.python must be a string"):
            read_pyproject_config(path)

    def _python_axis_body(self, python: str) -> str:
        return (
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            f"python = {python!r}\n"
            'platforms = ["linux_x86_64"]\n'
        )

    @pytest.mark.parametrize(
        "python",
        [">=3.11", "==3.12", "<3.13", "~=3.11", ">=3.11,<3.14", "==3.11.*", ">=3", ""],
    )
    def test_python_minor_axis_accepted(self, tmp_path: Path, python: str) -> None:
        path = write_pyproject(tmp_path, self._python_axis_body(python))
        matrix = read_pyproject_config(path).matrix
        assert matrix is not None
        assert matrix.python == python

    @pytest.mark.parametrize(
        "python",
        [">=3.11.5", "==3.10.2", "~=3.11.5", "==3.11.0", "==3.11a1", "!=3.11.5"],
    )
    def test_python_finer_than_minor_rejected(
        self, tmp_path: Path, python: str
    ) -> None:
        path = write_pyproject(tmp_path, self._python_axis_body(python))
        with pytest.raises(ConfigError, match=r"language \(minor\) version"):
            read_pyproject_config(path)

    @pytest.mark.parametrize("python", ["3.11", "garbage", "===foo"])
    def test_python_unparseable_rejected(self, tmp_path: Path, python: str) -> None:
        path = write_pyproject(tmp_path, self._python_axis_body(python))
        with pytest.raises(ConfigError):
            read_pyproject_config(path)

    def test_empty_platforms(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = ">=3.11"\n'
            "platforms = []\n",
        )
        with pytest.raises(
            ConfigError, match=r"matrix\.platforms must list at least one"
        ):
            read_pyproject_config(path)

    def _platforms_body(self, platforms: str) -> str:
        return (
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = "==3.12"\n'
            f"platforms = {platforms}\n"
        )

    def test_android_api_level_reaches_the_target(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.matrix]\npython = "==3.13"\n'
            'platforms = [{ id = "android_arm64_v8a", android-api-level = 24 }]\n',
        )
        (target,) = plan_targets(read_pyproject_config(path))

        assert target.tags.accepts("demo-1-cp313-cp313-android_24_arm64_v8a.whl")
        assert not target.tags.accepts("demo-1-cp313-cp313-android_25_arm64_v8a.whl")
        assert not target.tags.accepts("demo-1-cp313-cp313-android_24_x86_64.whl")

    def test_platform_table_form(self, tmp_path: Path) -> None:
        """A table entry reaches the tag knobs a bare id cannot."""

        path = write_pyproject(
            tmp_path,
            self._platforms_body(
                '["macos_arm64", { id = "linux_x86_64", libc = "musl",'
                ' runs-on-libc = "1.2" }]'
            ),
        )
        matrix = read_pyproject_config(path).matrix
        assert matrix is not None
        assert matrix.platforms == (
            PlatformSpec("macos_arm64"),
            PlatformSpec("linux_x86_64", libc="musl", runs_on_libc=(1, 2)),
        )

    @pytest.mark.parametrize("threaded", [False, True])
    def test_matrix_free_threaded_flag(self, tmp_path: Path, threaded: bool) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.matrix]\npython = "==3.15"\nplatforms = ["linux_x86_64"]\n'
            f"free-threaded = {str(threaded).lower()}\n",
        )
        config = read_pyproject_config(path)
        assert config.matrix is not None
        assert config.matrix.free_threaded is threaded
        assert [target.label for target in plan_targets(config)] == [
            "py315-linux_x86_64" + ("-ft" if threaded else "")
        ]

    @pytest.mark.parametrize("value", ['"true"', "1", "[0]", '[false, "true"]'])
    def test_invalid_matrix_feature_flag(self, tmp_path: Path, value: str) -> None:
        with pytest.raises(ConfigError, match="free-threaded must be a boolean"):
            read_pyproject_config(
                write_pyproject(tmp_path, self._matrix_body(**{"free-threaded": value}))
            )

    @pytest.mark.parametrize("value", ["[]", "[false, false]"])
    def test_empty_or_repeated_feature_values_are_rejected(
        self, tmp_path: Path, value: str
    ) -> None:
        with pytest.raises(
            ConfigError, match="at least one boolean without duplicates"
        ):
            read_pyproject_config(
                write_pyproject(tmp_path, self._matrix_body(**{"free-threaded": value}))
            )

    @pytest.mark.parametrize(
        "value", ["[false]", "[true]", "[false, true]", "[true, false]"]
    )
    def test_feature_lists_expand_in_declared_order(
        self, tmp_path: Path, value: str
    ) -> None:
        body = '[tool.nab.matrix]\npython="==3.15"\nplatforms=["linux_x86_64"]\n'
        config = read_pyproject_config(
            write_pyproject(tmp_path, body + f"free-threaded={value}\n")
        )
        expected = {
            "[false]": ["py315-linux_x86_64"],
            "[true]": ["py315-linux_x86_64-ft"],
            "[false, true]": ["py315-linux_x86_64", "py315-linux_x86_64-ft"],
            "[true, false]": ["py315-linux_x86_64-ft", "py315-linux_x86_64"],
        }
        assert [target.label for target in plan_targets(config)] == expected[value]

    @pytest.mark.parametrize("threaded", [False, True])
    @pytest.mark.parametrize("where", ["base", "override", "include"])
    def test_scalar_and_singleton_list_share_one_setting(
        self, tmp_path: Path, threaded: bool, where: str
    ) -> None:
        value = str(threaded).lower()
        header = {
            "base": "",
            "override": "[tool.nab.matrix.overrides.implementations.cpython]\n",
            "include": "[[tool.nab.matrix.include]]\n",
        }[where]
        body = '[tool.nab.matrix]\npython="==3.15"\nplatforms=["linux_x86_64"]\n'
        path = write_pyproject(tmp_path, body + header + f"free-threaded={value}\n")
        initial = read_pyproject_config(path)

        # Same-precedence files must agree after shorthand normalization.
        (tmp_path / "nab.toml").write_text(
            (body + header + f"free-threaded=[{value}]\n").replace(
                "tool.nab.matrix", "matrix"
            ),
            encoding="utf-8",
        )
        combined = read_pyproject_config(path)
        assert combined.matrix == initial.matrix
        assert plan_targets(combined) == plan_targets(initial)

    def test_windows_arm64_and_linux_i686_are_known_ids(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            self._platforms_body('["windows_arm64", "linux_i686"]'),
        )
        matrix = read_pyproject_config(path).matrix
        assert matrix is not None
        assert matrix.platforms == (
            PlatformSpec("windows_arm64"),
            PlatformSpec("linux_i686"),
        )

    def test_linux_armv7l_is_a_known_matrix_id(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            self._platforms_body('["linux_armv7l"]'),
        )
        matrix = read_pyproject_config(path).matrix
        assert matrix is not None
        assert matrix.platforms == (PlatformSpec("linux_armv7l"),)

    @pytest.mark.parametrize(
        ("entry", "message"),
        [
            ('{ id = "windows_amd64", libc = "musl" }', "only linux platforms"),
            ('{ id = "windows_amd64", libc = "glibc" }', "only linux platforms"),
            ('{ id = "macos_arm64", runs-on-libc = "2.28" }', "only linux platforms"),
            (
                '{ id = "linux_x86_64", runs-on-macos = "14.0" }',
                "only macos platforms",
            ),
            ('{ id = "linux_x86_64", android-api-level = 24 }', "android-api-level"),
            (
                '{ id = "android_x86_64", android-api-level = true }',
                "android-api-level",
            ),
            ('{ id = "android_x86_64", android-api-level = 15 }', "android-api-level"),
            ('{ id = "macos_arm64", runs-on-macos = "10.15" }', "below 11.0"),
            ('{ id = "macos_x86_64", runs-on-macos = "10.3" }', "below 10.4"),
        ],
    )
    def test_platform_table_rejects_a_knob_the_platform_cannot_use(
        self, tmp_path: Path, entry: str, message: str
    ) -> None:
        """A knob the platform never reads still names the target, so it raises."""
        path = write_pyproject(tmp_path, self._platforms_body(f"[{entry}]"))
        with pytest.raises(ConfigError, match=message):
            read_pyproject_config(path)

    def test_platform_table_all_knobs(self, tmp_path: Path) -> None:
        """Every table key lands on the spec."""
        path = write_pyproject(
            tmp_path,
            self._platforms_body(
                '[{ id = "macos_arm64", runs-on-macos = "14.0",'
                ' platform-release = "23.1.0", platform-version = "Darwin 23" }]'
            ),
        )
        matrix = read_pyproject_config(path).matrix
        assert matrix is not None
        assert matrix.platforms == (
            PlatformSpec(
                "macos_arm64",
                runs_on_macos=(14, 0),
                platform_release="23.1.0",
                platform_version="Darwin 23",
            ),
        )

    def test_platform_table_defaults_match_bare_id(self, tmp_path: Path) -> None:
        """A table with only ``id`` is the bare-string form."""
        path = write_pyproject(
            tmp_path, self._platforms_body('[{ id = "linux_x86_64" }]')
        )
        matrix = read_pyproject_config(path).matrix
        assert matrix is not None
        assert matrix.platforms == (PlatformSpec("linux_x86_64"),)

    def test_platform_table_unknown_key(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            self._platforms_body('[{ id = "linux_x86_64", glibc = "2.28" }]'),
        )
        with pytest.raises(
            ConfigError, match=r"matrix.platforms\[0\] has unknown keys: \['glibc'\]"
        ):
            read_pyproject_config(path)

    def test_platform_table_missing_id(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, self._platforms_body('[{ libc = "musl" }]'))
        with pytest.raises(
            ConfigError, match=r"matrix.platforms\[0\] missing required key 'id'"
        ):
            read_pyproject_config(path)

    def test_platform_table_bad_libc(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            self._platforms_body('[{ id = "linux_x86_64", libc = "uclibc" }]'),
        )
        with pytest.raises(ConfigError, match="libc must be one of"):
            read_pyproject_config(path)

    def test_platform_table_id_must_be_a_string(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, self._platforms_body("[{ id = 3 }]"))
        with pytest.raises(
            ConfigError, match=r"matrix.platforms\[0\].id must be a string"
        ):
            read_pyproject_config(path)

    def test_platform_entry_must_be_string_or_table(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, self._platforms_body("[3]"))
        with pytest.raises(
            ConfigError, match=r"matrix.platforms\[0\] must be a platform id or a table"
        ):
            read_pyproject_config(path)

    def test_platforms_must_be_a_list(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, self._platforms_body('"linux_x86_64"'))
        with pytest.raises(ConfigError, match=r"matrix\.platforms must be a list"):
            read_pyproject_config(path)

    def test_platform_table_unknown_id_still_rejected(self, tmp_path: Path) -> None:
        """The table form does not bypass the known-platform-id check."""
        path = write_pyproject(
            tmp_path, self._platforms_body('[{ id = "linux_unknown" }]')
        )
        with pytest.raises(ConfigError, match="Unknown platform ids"):
            read_pyproject_config(path)

    @pytest.mark.parametrize("value", ["2", "2.28.1", "1!2.28", "2.28rc1", "garbage"])
    def test_platform_table_bad_runs_on_libc(self, tmp_path: Path, value: str) -> None:
        path = write_pyproject(
            tmp_path,
            self._platforms_body(
                f'[{{ id = "linux_x86_64", runs-on-libc = "{value}" }}]'
            ),
        )
        with pytest.raises(ConfigError, match="runs-on-libc must be"):
            read_pyproject_config(path)

    def test_platform_table_runs_on_libc_must_be_a_string(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            self._platforms_body('[{ id = "linux_x86_64", runs-on-libc = 2.28 }]'),
        )
        with pytest.raises(ConfigError, match="runs-on-libc must be a string"):
            read_pyproject_config(path)

    def test_platform_table_glibc_version_major_must_be_2(self, tmp_path: Path) -> None:
        """A glibc major other than 2 tags a platform no wheel is built for."""
        path = write_pyproject(
            tmp_path,
            self._platforms_body('[{ id = "linux_x86_64", runs-on-libc = "3.0" }]'),
        )
        with pytest.raises(ConfigError, match=r"glibc has only a 2.x series"):
            read_pyproject_config(path)

    def test_platform_table_musl_version_major_must_be_1(self, tmp_path: Path) -> None:
        """musl has only ever shipped 1.x, so a 2.x target is a typo."""
        path = write_pyproject(
            tmp_path,
            self._platforms_body(
                '[{ id = "linux_x86_64", libc = "musl", runs-on-libc = "2.0" }]'
            ),
        )
        with pytest.raises(ConfigError, match=r"musl has only a 1.x series"):
            read_pyproject_config(path)

    def test_same_id_under_two_libc_families_is_a_duplicate(
        self, tmp_path: Path
    ) -> None:
        """Both libc families of one id cannot share a lock.

        The two targets render the same PEP 508 marker (there is no libc
        marker variable), so the lockfile could not tell their pins apart.
        """
        path = write_pyproject(
            tmp_path,
            self._platforms_body(
                '["linux_x86_64", { id = "linux_x86_64", libc = "musl" }]'
            ),
        )
        with pytest.raises(ConfigError, match=r"matrix\.platforms has duplicate entry"):
            read_pyproject_config(path)

    def test_same_id_free_threaded_and_gil_is_a_duplicate(self, tmp_path: Path) -> None:
        """A free-threaded and a GIL target of one id cannot share a lock."""
        path = write_pyproject(
            tmp_path,
            self._platforms_body(
                '["linux_x86_64", { id = "linux_x86_64", free-threaded = true }]'
            ),
        )
        with pytest.raises(ConfigError, match=r"matrix\.platforms has duplicate entry"):
            read_pyproject_config(path)

    def test_table_repeating_a_bare_id_is_a_duplicate(self, tmp_path: Path) -> None:
        """A defaults-only table repeats the bare id."""
        path = write_pyproject(
            tmp_path,
            self._platforms_body('["linux_x86_64", { id = "linux_x86_64" }]'),
        )
        with pytest.raises(ConfigError, match=r"matrix\.platforms has duplicate entry"):
            read_pyproject_config(path)

    def test_free_threaded_platform(self, tmp_path: Path) -> None:
        """``free-threaded`` lands on the spec."""
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = "==3.13"\n'
            'platforms = [{ id = "linux_x86_64", free-threaded = true }]\n',
        )
        matrix = read_pyproject_config(path).matrix
        assert matrix is not None
        assert matrix.platforms == (PlatformSpec("linux_x86_64", free_threaded=True),)

    def test_free_threaded_must_be_a_boolean(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            self._platforms_body(
                '[{ id = "linux_x86_64", free-threaded = "yes" }]',
            ),
        )
        with pytest.raises(ConfigError, match="free-threaded must be a boolean"):
            read_pyproject_config(path)

    def test_free_threaded_rejects_python_below_3_13(self, tmp_path: Path) -> None:
        """3.12 has no free-threaded build, so its cp312t ABI matches nothing."""
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = ">=3.12,<3.14"\n'
            'platforms = [{ id = "linux_x86_64", free-threaded = true }]\n',
        )
        with pytest.raises(ConfigError, match=r"needs CPython 3\.13 or newer"):
            read_pyproject_config(path)

    def test_free_threaded_rejects_pypy(self, tmp_path: Path) -> None:
        """PyPy has no free-threaded build."""
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = "==3.13"\n'
            'platforms = [{ id = "linux_x86_64", free-threaded = true }]\n'
            'implementations = ["cpython", "pypy"]\n',
        )
        with pytest.raises(ConfigError, match="needs CPython, not"):
            read_pyproject_config(path)

    def test_invalid_python_order(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = ">=3.11"\n'
            'platforms = ["linux_x86_64"]\n'
            'python-order = "sideways"\n',
        )
        with pytest.raises(ConfigError, match="python-order must be 'asc' or 'desc'"):
            read_pyproject_config(path)

    @pytest.mark.parametrize(
        ("literal", "type_name"),
        [('["desc"]', "list"), ("[]", "list"), ("{}", "dict")],
    )
    def test_non_string_python_order(
        self, tmp_path: Path, literal: str, type_name: str
    ) -> None:
        """An unhashable value is rejected before the membership test."""
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = ">=3.11"\n'
            'platforms = ["linux_x86_64"]\n'
            f"python-order = {literal}\n",
        )
        with pytest.raises(
            ConfigError, match=f"matrix.python-order must be a string, got {type_name}"
        ):
            read_pyproject_config(path)

    def test_unknown_platform_rejected(self, tmp_path: Path) -> None:
        body = self._matrix_body()
        body = body.replace('["linux_x86_64", "macos_arm64"]', '["frobnicate"]')
        with pytest.raises(ConfigError, match="Unknown platform ids"):
            read_pyproject_config(write_pyproject(tmp_path, body))

    def test_duplicate_platforms_rejected(self, tmp_path: Path) -> None:
        body = self._matrix_body()
        body = body.replace(
            '["linux_x86_64", "macos_arm64"]', '["linux_x86_64", "linux_x86_64"]'
        )
        with pytest.raises(ConfigError, match="duplicate entry"):
            read_pyproject_config(write_pyproject(tmp_path, body))

    def test_empty_python_range_rejected(self, tmp_path: Path) -> None:
        body = self._matrix_body()
        body = body.replace('">=3.11,<3.14"', '"==3.99"')
        with pytest.raises(ConfigError, match="No known Python versions match"):
            read_pyproject_config(write_pyproject(tmp_path, body))

    def test_malformed_python_specifier_rejected(self, tmp_path: Path) -> None:
        body = self._matrix_body()
        body = body.replace('">=3.11,<3.14"', '"not a specifier"')
        with pytest.raises(ConfigError, match="must be a PEP 440 specifier"):
            read_pyproject_config(write_pyproject(tmp_path, body))

    def test_a_patch_python_axis_sends_a_pyproject_user_to_the_table(
        self, tmp_path: Path
    ) -> None:
        """The refusal names the table to write, not the file it read."""
        body = self._matrix_body().replace('">=3.11,<3.14"', '"==3.11.4"')
        path = write_pyproject(tmp_path, body)

        with pytest.raises(ConfigError) as caught:
            read_pyproject_config(path)

        message = str(caught.value)
        assert "Put patch versions in [tool.nab.matrix.python-patches]." in message
        assert f"in {path}" not in message

    def test_a_patch_python_axis_sends_a_nab_toml_user_to_its_own_table(
        self, tmp_path: Path
    ) -> None:
        """A nab.toml holds nab's keys at the top level, so the header drops the prefix.

        The header it names is then written into that file and accepted.
        """
        path = write_pyproject(tmp_path, '[project]\nname = "x"\nversion = "0"\n')
        nab_toml = tmp_path / "nab.toml"
        head = 'mode = "universal"\n[matrix]\nplatforms = ["linux_x86_64"]\n'
        nab_toml.write_text(head + 'python = ">=3.11.4,<3.13"\n', encoding="utf-8")

        with pytest.raises(ConfigError) as caught:
            read_pyproject_config(path, discover_workspace=False)

        message = str(caught.value)
        assert "Put patch versions in [matrix.python-patches]." in message
        assert "tool.nab" not in message

        repaired = head + (
            'python = ">=3.11,<3.13"\n[matrix.python-patches]\n"3.11" = "3.11.4"\n'
        )
        nab_toml.write_text(repaired, encoding="utf-8")

        config = read_pyproject_config(path, discover_workspace=False)
        assert config.matrix is not None
        assert config.matrix.python_patches == {"3.11": "3.11.4"}

    def test_python_patches_must_be_table(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = ">=3.11"\n'
            'platforms = ["linux_x86_64"]\n'
            'python-patches = "x"\n',
        )
        with pytest.raises(ConfigError, match="python-patches must be a table"):
            read_pyproject_config(path)

    def test_python_patches_entry_types(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = ">=3.11"\n'
            'platforms = ["linux_x86_64"]\n'
            "[tool.nab.matrix.python-patches]\n"
            '"3.11" = 1\n',
        )
        with pytest.raises(ConfigError, match="python-patches entries must be string"):
            read_pyproject_config(path)

    def test_python_patches_minor_mismatch_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = ">=3.11"\n'
            'platforms = ["linux_x86_64"]\n'
            "[tool.nab.matrix.python-patches]\n"
            '"3.11" = "3.12.1"\n',
        )
        with pytest.raises(ConfigError, match=r"not a patch release of '3\.11'"):
            read_pyproject_config(path)

    def test_python_patches_unparseable_version_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = ">=3.11"\n'
            'platforms = ["linux_x86_64"]\n'
            "[tool.nab.matrix.python-patches]\n"
            '"3.11" = "not-a-version"\n',
        )
        with pytest.raises(ConfigError, match="python-patches expects version"):
            read_pyproject_config(path)

    def test_python_patches_non_minor_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = ">=3.11"\n'
            'platforms = ["linux_x86_64"]\n'
            "[tool.nab.matrix.python-patches]\n"
            '"3.11.0" = "3.11.9"\n',
        )
        with pytest.raises(ConfigError, match="python_patches"):
            read_pyproject_config(path)
