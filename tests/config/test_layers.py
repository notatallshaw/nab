from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

import pytest

from nab._cli.definition.model import Scope
from nab.config import registry
from nab.config.discovery import (
    SourceRoots,
    discover_layers,
)
from nab.config.errors import SourceConfigError
from nab.config.ladder import (
    Layer,
    Origin,
    RejectedLayer,
    Settings,
    SourceKind,
    build_cli_layer,
    build_cli_overrides,
)
from nab.config.registry import OPTIONS
from nab.config.report import (
    docs_url,
    orphan_rejections,
    project_cli_override_notice,
    project_cli_override_records,
    render_explain,
    render_get,
    render_list,
)
from nab_provider.provider import (
    DecisionOrder,
    ResolutionStrategy,
)

from .support import (
    matrix_table,
    resolve_layers,
    resolve_with_rejections,
    table_params,
    write_project_with_settings,
    write_toml,
)


class TestDefaults:
    def test_all_defaults(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["resolution"].value is ResolutionStrategy.HIGHEST
        assert eff["offline"].value is False
        assert eff["cache-dir"].value is None
        for ev in eff.values():
            assert ev.origin.kind is SourceKind.DEFAULT
            assert ev.origin.scope == "default"


class TestResolutionLadder:
    def test_pyproject_sets_resolution(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'resolution = "lowest"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["resolution"].value is ResolutionStrategy.LOWEST
        assert eff["resolution"].origin.kind is SourceKind.PYPROJECT

    def test_project_nab_toml_sets_resolution(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(tmp_path / "nab.toml", 'resolution = "lowest-direct"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["resolution"].value is ResolutionStrategy.LOWEST_DIRECT
        assert eff["resolution"].origin.kind is SourceKind.PROJECT_TOML

    def test_cli_project_resolution_wins(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'resolution = "lowest"\n')
        eff = resolve_layers(
            SourceRoots(project_dir=tmp_path), cli={"resolution": "highest"}
        )
        assert eff["resolution"].value is ResolutionStrategy.HIGHEST
        assert eff["resolution"].origin.kind is SourceKind.CLI

    def test_resolution_in_user_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(
            tmp_path / "usr" / "nab" / "nab.toml", 'resolution = "lowest"\n'
        )
        roots = SourceRoots(user_toml=user, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_resolution_in_system_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        sys_toml = write_toml(tmp_path / "etc" / "nab.toml", 'resolution = "lowest"\n')
        roots = SourceRoots(system_toml=sys_toml, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="cannot be set in a system"):
            resolve_layers(roots)

    def test_nab_resolution_env_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        write_project_with_settings(tmp_path)
        with caplog.at_level(logging.WARNING, logger="nab_project"):
            eff = resolve_layers(
                SourceRoots(project_dir=tmp_path),
                environ={"NAB_RESOLUTION": "lowest"},
            )
        assert eff["resolution"].value is ResolutionStrategy.HIGHEST
        assert "NAB_RESOLUTION" in caplog.text
        assert "not env-settable" in caplog.text

    def test_bad_resolution_value_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'resolution = "sideways"\n')
        with pytest.raises(SourceConfigError, match="must be one of"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_resolution_non_string_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, "resolution = 3\n")
        with pytest.raises(SourceConfigError, match="must be a string"):
            resolve_layers(SourceRoots(project_dir=tmp_path))


class TestDecisionOrderLadder:
    def test_default_is_stable(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))

        assert eff["decision-order"].value is DecisionOrder.STABLE
        assert eff["decision-order"].origin.kind is SourceKind.DEFAULT

    def test_pyproject_sets_decision_order(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'decision-order = "arrival"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))

        assert eff["decision-order"].value is DecisionOrder.ARRIVAL
        assert eff["decision-order"].origin.kind is SourceKind.PYPROJECT

    def test_project_nab_toml_sets_decision_order(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(tmp_path / "nab.toml", 'decision-order = "arrival"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))

        assert eff["decision-order"].value is DecisionOrder.ARRIVAL
        assert eff["decision-order"].origin.kind is SourceKind.PROJECT_TOML

    def test_cli_project_decision_order_wins(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'decision-order = "stable"\n')
        eff = resolve_layers(
            SourceRoots(project_dir=tmp_path), cli={"decision-order": "arrival"}
        )
        assert eff["decision-order"].value is DecisionOrder.ARRIVAL
        assert eff["decision-order"].origin.kind is SourceKind.CLI

    def test_decision_order_in_user_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(
            tmp_path / "usr" / "nab" / "nab.toml", 'decision-order = "stable"\n'
        )
        roots = SourceRoots(user_toml=user, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_bad_decision_order_value_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'decision-order = "whenever"\n')
        with pytest.raises(SourceConfigError, match="must be one of"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_decision_order_non_string_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, "decision-order = 3\n")
        with pytest.raises(SourceConfigError, match="must be a string"):
            resolve_layers(SourceRoots(project_dir=tmp_path))


class TestOfflineLadder:
    def test_system_then_user_then_project(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        sys_toml = write_toml(tmp_path / "etc" / "nab.toml", "offline = true\n")
        user = write_toml(tmp_path / "usr" / "nab" / "nab.toml", "offline = false\n")
        roots = SourceRoots(system_toml=sys_toml, user_toml=user, project_dir=tmp_path)
        eff = resolve_layers(roots)
        # user shadows system
        assert eff["offline"].value is False
        assert eff["offline"].origin.kind is SourceKind.USER_TOML

    def test_project_nab_toml_sets_offline(self, tmp_path: Path) -> None:
        # offline is USER-scope but the project-dir nab.toml accepts both
        # scopes, so a USER key there is allowed.
        write_project_with_settings(tmp_path)
        write_toml(tmp_path / "nab.toml", "offline = true\n")
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["offline"].value is True
        assert eff["offline"].origin.kind is SourceKind.PROJECT_TOML

    def test_env_overrides_toml(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(tmp_path / "usr" / "nab" / "nab.toml", "offline = false\n")
        eff = resolve_layers(
            SourceRoots(user_toml=user, project_dir=tmp_path),
            environ={"NAB_OFFLINE": "1"},
        )
        assert eff["offline"].value is True
        assert eff["offline"].origin.kind is SourceKind.ENV

    def test_cli_overrides_env(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(
            SourceRoots(project_dir=tmp_path),
            environ={"NAB_OFFLINE": "true"},
            cli={"offline": False},
        )
        assert eff["offline"].value is False
        assert eff["offline"].origin.kind is SourceKind.CLI

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [("1", True), ("0", False), ("true", True), ("FALSE", False)],
    )
    def test_env_bool_forms(self, tmp_path: Path, raw: str, expected: bool) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(
            SourceRoots(project_dir=tmp_path), environ={"NAB_OFFLINE": raw}
        )
        assert eff["offline"].value is expected

    def test_env_bad_bool_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        with pytest.raises(SourceConfigError, match="1/0/true/false"):
            resolve_layers(
                SourceRoots(project_dir=tmp_path),
                environ={"NAB_OFFLINE": "maybe"},
            )

    def test_unknown_nab_env_var_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # A typo'd NAB_* var (e.g. NAB_OFLINE) warns and is ignored.
        write_project_with_settings(tmp_path)
        with caplog.at_level(logging.WARNING, logger="nab_project"):
            eff = resolve_layers(
                SourceRoots(project_dir=tmp_path),
                environ={"NAB_OFLINE": "true"},
            )
        assert eff["offline"].value is False
        assert "NAB_OFLINE" in caplog.text
        assert "ignored" in caplog.text

    def test_offline_in_pyproject_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, "offline = true\n")
        with pytest.raises(SourceConfigError, match="project-scope only"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_offline_non_bool_in_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(tmp_path / "usr" / "nab" / "nab.toml", 'offline = "yes"\n')
        with pytest.raises(SourceConfigError, match="1/0/true/false"):
            resolve_layers(SourceRoots(user_toml=user, project_dir=tmp_path))

    def test_offline_wrong_type_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(tmp_path / "usr" / "nab" / "nab.toml", "offline = 3\n")
        with pytest.raises(SourceConfigError, match="must be a boolean"):
            resolve_layers(SourceRoots(user_toml=user, project_dir=tmp_path))


class TestCacheDirLadder:
    def test_user_nab_toml_sets_cache_dir(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(
            tmp_path / "usr" / "nab" / "nab.toml", 'cache-dir = "/c/user"\n'
        )
        eff = resolve_layers(SourceRoots(user_toml=user, project_dir=tmp_path))
        assert eff["cache-dir"].value == Path("/c/user")
        assert eff["cache-dir"].origin.kind is SourceKind.USER_TOML

    def test_env_then_cli(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(
            SourceRoots(project_dir=tmp_path),
            environ={"NAB_CACHE_DIR": "/c/env"},
            cli={"cache-dir": Path("/c/cli")},
        )
        assert eff["cache-dir"].value == Path("/c/cli")
        assert eff["cache-dir"].origin.kind is SourceKind.CLI

    def test_env_sets_cache_dir(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(
            SourceRoots(project_dir=tmp_path),
            environ={"NAB_CACHE_DIR": "/c/env"},
        )
        assert eff["cache-dir"].value == Path("/c/env")
        assert eff["cache-dir"].origin.kind is SourceKind.ENV

    def test_cache_dir_in_pyproject_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'cache-dir = "/x"\n')
        with pytest.raises(SourceConfigError, match="project-scope only"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_cache_dir_non_string_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(tmp_path / "usr" / "nab" / "nab.toml", "cache-dir = 3\n")
        with pytest.raises(SourceConfigError, match="must be a string path"):
            resolve_layers(SourceRoots(user_toml=user, project_dir=tmp_path))

    def test_empty_env_cache_dir_errors(self, tmp_path: Path) -> None:
        # An exported-but-blank NAB_CACHE_DIR resolves Path("") to the cwd;
        # reject it instead of silently caching into ".".
        write_project_with_settings(tmp_path)
        with pytest.raises(SourceConfigError, match="must be a non-empty path"):
            resolve_layers(
                SourceRoots(project_dir=tmp_path),
                environ={"NAB_CACHE_DIR": ""},
            )

    def test_cache_dir_with_nul_errors(self, tmp_path: Path) -> None:
        # An embedded NUL is valid TOML, so the parser hands it through.
        write_project_with_settings(tmp_path)
        user = write_toml(
            tmp_path / "usr" / "nab" / "nab.toml", 'cache-dir = "/c/\\u0000x"\n'
        )
        with pytest.raises(SourceConfigError, match="is not a usable filesystem path"):
            resolve_layers(SourceRoots(user_toml=user, project_dir=tmp_path))


class TestHttpBackendLadder:
    def test_default(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["http-backend"].value == "urllib3"
        assert eff["http-backend"].origin.kind is SourceKind.DEFAULT

    def test_user_nab_toml_then_env_then_cli(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(tmp_path / "usr" / "nab.toml", 'http-backend = "httpx"\n')
        eff = resolve_layers(SourceRoots(user_toml=user, project_dir=tmp_path))
        assert eff["http-backend"].value == "httpx"
        assert eff["http-backend"].origin.kind is SourceKind.USER_TOML
        eff = resolve_layers(
            SourceRoots(user_toml=user, project_dir=tmp_path),
            environ={"NAB_HTTP_BACKEND": "urllib3"},
        )
        assert eff["http-backend"].value == "urllib3"
        assert eff["http-backend"].origin.kind is SourceKind.ENV
        eff = resolve_layers(
            SourceRoots(user_toml=user, project_dir=tmp_path),
            environ={"NAB_HTTP_BACKEND": "urllib3"},
            cli={"http-backend": "httpx"},
        )
        assert eff["http-backend"].value == "httpx"
        assert eff["http-backend"].origin.kind is SourceKind.CLI

    def test_unknown_value_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(tmp_path / "usr" / "nab.toml", 'http-backend = "curl"\n')
        with pytest.raises(SourceConfigError, match="must be one of"):
            resolve_layers(SourceRoots(user_toml=user, project_dir=tmp_path))

    def test_non_string_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(tmp_path / "usr" / "nab.toml", "http-backend = 3\n")
        with pytest.raises(SourceConfigError, match="must be a string"):
            resolve_layers(SourceRoots(user_toml=user, project_dir=tmp_path))

    def test_in_pyproject_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'http-backend = "httpx"\n')
        with pytest.raises(SourceConfigError, match="project-scope only"):
            resolve_layers(SourceRoots(project_dir=tmp_path))


class TestMaxConcurrencyLadder:
    def test_default(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["max-concurrency"].value == 8
        assert eff["max-concurrency"].origin.kind is SourceKind.DEFAULT

    def test_toml_int_then_env_string_then_cli(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(tmp_path / "usr" / "nab.toml", "max-concurrency = 4\n")
        eff = resolve_layers(SourceRoots(user_toml=user, project_dir=tmp_path))
        assert eff["max-concurrency"].value == 4
        eff = resolve_layers(
            SourceRoots(user_toml=user, project_dir=tmp_path),
            environ={"NAB_MAX_CONCURRENCY": "2"},
        )
        assert eff["max-concurrency"].value == 2
        assert eff["max-concurrency"].origin.kind is SourceKind.ENV
        eff = resolve_layers(
            SourceRoots(user_toml=user, project_dir=tmp_path),
            environ={"NAB_MAX_CONCURRENCY": "2"},
            cli={"max-concurrency": 16},
        )
        assert eff["max-concurrency"].value == 16
        assert eff["max-concurrency"].origin.kind is SourceKind.CLI

    def test_bool_rejected(self, tmp_path: Path) -> None:
        # bool is an int subclass; a TOML ``true`` must not read as 1.
        write_project_with_settings(tmp_path)
        user = write_toml(tmp_path / "usr" / "nab.toml", "max-concurrency = true\n")
        with pytest.raises(SourceConfigError, match="must be an integer"):
            resolve_layers(SourceRoots(user_toml=user, project_dir=tmp_path))

    def test_non_numeric_string_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        with pytest.raises(SourceConfigError, match="must be an integer"):
            resolve_layers(
                SourceRoots(project_dir=tmp_path),
                environ={"NAB_MAX_CONCURRENCY": "lots"},
            )

    def test_non_int_type_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(tmp_path / "usr" / "nab.toml", "max-concurrency = 1.5\n")
        with pytest.raises(SourceConfigError, match="must be an integer"):
            resolve_layers(SourceRoots(user_toml=user, project_dir=tmp_path))

    def test_below_one_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(tmp_path / "usr" / "nab.toml", "max-concurrency = 0\n")
        with pytest.raises(SourceConfigError, match="must be at least 1"):
            resolve_layers(SourceRoots(user_toml=user, project_dir=tmp_path))


class TestProjectFileScalarConflict:
    """Same PROJECT key, conflicting values in both files, is an error."""

    def test_conflicting_values_error(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'resolution = "highest"\n')
        write_toml(tmp_path / "nab.toml", 'resolution = "lowest"\n')
        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_identical_values_ok(self, tmp_path: Path) -> None:
        # Co-presence with the same value is fine; the project-dir nab.toml
        # is reported as the winner (it sorts last on the tie).
        write_project_with_settings(tmp_path, 'resolution = "lowest"\n')
        write_toml(tmp_path / "nab.toml", 'resolution = "lowest"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["resolution"].value is ResolutionStrategy.LOWEST
        assert eff["resolution"].origin.kind is SourceKind.PROJECT_TOML
        stack_kinds = [origin.kind for origin, _ in eff["resolution"].stack]
        assert stack_kinds == [SourceKind.PYPROJECT, SourceKind.PROJECT_TOML]

    def test_different_keys_merge(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'resolution = "lowest"\n')
        write_toml(tmp_path / "nab.toml", "offline = true\n")
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["resolution"].value is ResolutionStrategy.LOWEST
        assert eff["offline"].value is True

    def test_only_pyproject_no_conflict(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'resolution = "lowest"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["resolution"].origin.kind is SourceKind.PYPROJECT


@pytest.mark.parametrize(
    ("table", "field"), [("plans.ci", "dependencies"), ("input-sources.shared", "path")]
)
@pytest.mark.parametrize(("first", "second"), [("1", "true"), ("true", "1")])
def test_named_tables_in_both_project_files_compare_toml_types(
    tmp_path: Path, table: str, field: str, first: str, second: str
) -> None:
    write_toml(tmp_path / "pyproject.toml", f"[tool.nab.{table}]\n{field}={first}\n")
    write_toml(tmp_path / "nab.toml", f"[{table}]\n{field}={second}\n")
    with pytest.raises(SourceConfigError, match="conflicting values"):
        resolve_layers(SourceRoots(project_dir=tmp_path))


class TestPyprojectRoot:
    """The pyproject layer reads the named file, not a fixed name."""

    def test_custom_pyproject_name_is_read(self, tmp_path: Path) -> None:
        custom = write_toml(
            tmp_path / "app.toml",
            '[project]\nname = "x"\n[tool.nab]\nresolution = "lowest"\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path, pyproject=custom))
        assert eff["resolution"].value is ResolutionStrategy.LOWEST
        assert eff["resolution"].origin.kind is SourceKind.PYPROJECT

    def test_default_pyproject_name_used_when_unset(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'resolution = "lowest"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["resolution"].value is ResolutionStrategy.LOWEST


class TestRejectedCollection:
    def test_include_rejected_captures_gate_casualty(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'resolution = "lowest"\n')
        user = write_toml(
            tmp_path / "usr" / "nab" / "nab.toml", 'resolution = "highest"\n'
        )
        eff = resolve_layers(
            SourceRoots(user_toml=user, project_dir=tmp_path),
            collect_rejected=True,
        )
        rejected = eff["resolution"].rejected
        assert len(rejected) == 1
        assert rejected[0].origin.kind is SourceKind.USER_TOML
        assert "project-scope" in rejected[0].reason

    def test_include_rejected_captures_renamed_env(self, tmp_path: Path) -> None:
        # A real run raises on NAB_RESOLUTION; collecting records it under
        # the resolution key instead, so explain --include-rejected lists it.
        write_project_with_settings(tmp_path, 'resolution = "lowest"\n')
        eff = resolve_layers(
            SourceRoots(project_dir=tmp_path),
            environ={"NAB_RESOLUTION": "highest"},
            collect_rejected=True,
        )
        rejected = eff["resolution"].rejected
        assert len(rejected) == 1
        assert rejected[0].origin.kind is SourceKind.ENV
        assert rejected[0].origin.label == "NAB_RESOLUTION"
        assert "not env-settable" in rejected[0].reason

    def test_include_rejected_captures_unknown_env(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff, rejected = resolve_with_rejections(
            SourceRoots(project_dir=tmp_path),
            environ={"NAB_OFLINE": "1"},
            collect_rejected=True,
        )
        # The unknown var does not crash; it is recorded as an orphan
        # (its key names no option) so render_list can surface it.
        assert eff["offline"].value is False
        orphans = orphan_rejections(rejected)
        assert len(orphans) == 1
        assert orphans[0].origin.label == "NAB_OFLINE"

    def test_include_rejected_captures_unknown_toml_key(self, tmp_path: Path) -> None:
        # An unknown standalone nab.toml key crashes a real run but, when a
        # rejections sink is supplied (explain --include-rejected), is
        # recorded as an orphan instead of crashing the inspector.
        write_project_with_settings(tmp_path)
        user = write_toml(tmp_path / "usr" / "nab" / "nab.toml", "typoo = 1\n")
        eff, rejected = resolve_with_rejections(
            SourceRoots(user_toml=user, project_dir=tmp_path),
            collect_rejected=True,
        )
        assert eff["offline"].value is False
        orphans = orphan_rejections(rejected)
        assert len(orphans) == 1
        assert orphans[0].key == "typoo"
        assert orphans[0].origin.kind is SourceKind.USER_TOML


class TestTomlSources:
    def test_unknown_key_in_nab_toml_errors(self, tmp_path: Path) -> None:
        # A standalone nab.toml has no other parser, so a typo'd top-level
        # key must fail here rather than be silently dropped.
        path = write_toml(tmp_path / "nab.toml", 'resolutionn = "lowest"\n')
        with pytest.raises(SourceConfigError, match=r"resolutionn.*not a valid"):
            discover_layers(SourceRoots(user_toml=path))

    def test_unknown_key_in_pyproject_errors(self, tmp_path: Path) -> None:
        # A typo'd [tool.nab] key is rejected by the loader too, so the
        # inspector reports it rather than silently dropping it (the resolve
        # path rejects it earlier, in read_pyproject_config).
        path = write_toml(
            tmp_path / "pyproject.toml",
            '[tool.nab]\nresolutionn = "lowest"\n',
        )
        with pytest.raises(SourceConfigError, match=r"resolutionn.*not a valid"):
            discover_layers(SourceRoots(project_dir=path.parent, pyproject=path))

    def test_unknown_key_in_pyproject_recorded_when_collecting(
        self, tmp_path: Path
    ) -> None:
        # With a rejections sink (explain/list --include-rejected) the typo
        # is recorded and the valid keys still parse.
        path = write_toml(
            tmp_path / "pyproject.toml",
            '[tool.nab]\nresolutionn = "lowest"\nresolution = "lowest"\n',
        )
        rejections: list[RejectedLayer] = []
        [layer] = discover_layers(
            SourceRoots(project_dir=path.parent, pyproject=path), rejections=rejections
        )
        assert layer.values == {"resolution": ResolutionStrategy.LOWEST}
        assert [r.key for r in rejections] == ["resolutionn"]

    def test_malformed_toml_errors(self, tmp_path: Path) -> None:
        path = write_toml(tmp_path / "nab.toml", "offline = \n")
        with pytest.raises(SourceConfigError, match="not valid TOML"):
            discover_layers(SourceRoots(user_toml=path))

    def test_non_utf8_nab_toml_errors(self, tmp_path: Path) -> None:
        # TOML is UTF-8, so a latin-1 byte makes the file invalid TOML.
        path = tmp_path / "nab.toml"
        path.write_bytes(b'cache-dir = "\xe9"\n')
        with pytest.raises(SourceConfigError, match="not valid TOML"):
            discover_layers(SourceRoots(user_toml=path))

    def test_non_utf8_pyproject_errors(self, tmp_path: Path) -> None:
        path = tmp_path / "pyproject.toml"
        path.write_bytes(b'[project]\ndescription = "\xe9"\n')
        with pytest.raises(SourceConfigError, match="not valid TOML"):
            discover_layers(SourceRoots(project_dir=path.parent, pyproject=path))

    def test_oversized_integer_pyproject_errors(
        self, tmp_path: Path, oversized_integer: str
    ) -> None:
        # The literal sits in a table nab never reads, and still fails the parse.
        path = write_toml(
            tmp_path / "pyproject.toml",
            f"[tool.other]\ncount = {oversized_integer}\n",
        )
        with pytest.raises(SourceConfigError, match="not valid TOML"):
            discover_layers(SourceRoots(project_dir=path.parent, pyproject=path))

    def test_pyproject_without_tool_nab_is_empty(self, tmp_path: Path) -> None:
        path = write_toml(tmp_path / "pyproject.toml", '[project]\nname = "x"\n')
        [layer] = discover_layers(SourceRoots(project_dir=path.parent, pyproject=path))
        assert layer.values == {}

    def test_pyproject_tool_not_table(self, tmp_path: Path) -> None:
        path = write_toml(tmp_path / "pyproject.toml", "tool = 3\n")
        [layer] = discover_layers(SourceRoots(project_dir=path.parent, pyproject=path))
        assert layer.values == {}

    def test_pyproject_tool_nab_not_table(self, tmp_path: Path) -> None:
        path = write_toml(tmp_path / "pyproject.toml", "[tool]\nnab = 3\n")
        with pytest.raises(SourceConfigError, match="must be a table, got int"):
            discover_layers(SourceRoots(project_dir=path.parent, pyproject=path))


class TestDiscoverAndMissing:
    def test_discovery_ignores_other_tools_settings(self, tmp_path: Path) -> None:
        pyproject = write_toml(
            tmp_path / "pyproject.toml",
            '[project]\nname = "demo"\nversion = "1"\n'
            '\n[[tool.uv.index]]\nurl = "https://uv.example/simple/"\n'
            '\n[[tool.poetry.source]]\nname = "example"\n'
            'url = "https://poetry.example/simple/"\n',
        )
        write_toml(tmp_path / "uv.toml", "offline = true\n")
        pip_config = write_toml(tmp_path / "pip.conf", "[global]\nno-index = true\n")

        effective = resolve_layers(
            SourceRoots(project_dir=tmp_path, pyproject=pyproject),
            environ={
                "PIP_CONFIG_FILE": str(pip_config),
                "PIP_INDEX_URL": "https://pip.example/simple/",
                "UV_OFFLINE": "true",
            },
        )

        assert effective["indexes"].origin.kind is SourceKind.DEFAULT
        assert effective["offline"].value is False

    def test_missing_files_skipped(self, tmp_path: Path) -> None:
        roots = SourceRoots(
            system_toml=tmp_path / "nope-sys.toml",
            user_toml=tmp_path / "nope-user.toml",
            project_dir=tmp_path / "nope-dir",
        )
        layers = discover_layers(roots)
        assert layers == []

    def test_none_roots_skipped(self, tmp_path: Path) -> None:
        eff = resolve_layers(SourceRoots())
        assert eff["offline"].value is False

    def test_directory_named_config_errors(self, tmp_path: Path) -> None:
        # A nab.toml that exists as a directory (an accidental `mkdir`)
        # must crash naming it, not be silently dropped by an is_file()
        # filter.
        write_project_with_settings(tmp_path)
        (tmp_path / "nab.toml").mkdir()
        with pytest.raises(SourceConfigError, match="not a regular file"):
            discover_layers(SourceRoots(project_dir=tmp_path))

    def test_unsearchable_parent_reports_the_errno(
        self,
        tmp_path: Path,
        deny_access: Callable[[Path], AbstractContextManager[None]],
    ) -> None:
        # An unsearchable parent directory lands EACCES on the presence
        # check's stat.  The source is present, so it must reach the read
        # and be named there, neither skipped as absent nor escaping as a
        # raw PermissionError.
        pyproject = write_project_with_settings(tmp_path)
        with (
            deny_access(pyproject),
            pytest.raises(SourceConfigError, match=r"cannot read .*Permission denied"),
        ):
            discover_layers(SourceRoots(project_dir=tmp_path))

    def test_read_pyproject_false_keeps_project_nab_toml(self, tmp_path: Path) -> None:
        write_toml(tmp_path / "pyproject.toml", "[project\n")
        write_toml(tmp_path / "nab.toml", 'resolution = "lowest"\n')
        layers = discover_layers(
            SourceRoots(project_dir=tmp_path), read_pyproject=False
        )
        assert [layer.origin.kind for layer in layers] == [SourceKind.PROJECT_TOML]
        assert layers[0].values["resolution"] is ResolutionStrategy.LOWEST


class TestCliLayerPreconditions:
    """``build_cli_layer`` only ever carries rows a command line can set."""

    def test_a_table_key_never_reaches_the_cli_layer_parse(self) -> None:
        """The fold parses the merged table, so the layer only carries it."""
        table = matrix_table(
            project_matrix_python="==3.11",
            project_matrix_platforms=("linux_x86_64",),
        )

        layer = build_cli_layer({"matrix": table})

        assert layer.raw["matrix"] is table
        assert dict(layer.values) == {}

    def test_file_only_key_is_refused(self) -> None:
        spec = next(s for s in OPTIONS if s.key == "vcs")
        assert spec.commands == ()

        with pytest.raises(ValueError, match="takes no command line"):
            build_cli_layer({"vcs": {"policy": "allow"}})

    def test_cli_settable_key_is_parsed(self) -> None:
        layer = build_cli_layer({"resolution": "lowest"})

        assert layer.values["resolution"] is ResolutionStrategy.LOWEST


class TestRenderers:
    def test_render_list(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'resolution = "lowest"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        out = render_list(eff)
        assert "resolution" in out
        assert "lowest" in out
        assert "offline" in out
        assert "cache-dir" in out
        assert "<computed>" in out  # cache-dir default render

    def test_renderers_label_pyproject_as_project(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'resolution = "lowest"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))

        row = next(
            line
            for line in render_list(eff).splitlines()
            if line.startswith("resolution")
        )
        assert row.split()[2] == "project"

        winner = next(
            line
            for line in render_explain(eff, "resolution").splitlines()
            if line.startswith(">")
        )
        assert winner.split()[1] == "project"

    def test_render_list_surfaces_orphan_rejection(self, tmp_path: Path) -> None:
        # An unknown NAB_* var attaches to no option, so it is unreachable
        # from explain; render_list surfaces it in a trailing section.
        write_project_with_settings(tmp_path)
        eff, rejected = resolve_with_rejections(
            SourceRoots(project_dir=tmp_path),
            environ={"NAB_OFLINE": "1"},
            collect_rejected=True,
        )
        out = render_list(eff, rejected=rejected)
        assert "rejected:" in out
        assert "NAB_OFLINE" in out

    def test_render_list_surfaces_known_key_gate_rejection(
        self, tmp_path: Path
    ) -> None:
        # A PROJECT key set in a user nab.toml attaches to its option, so
        # both explain and list can name it.
        write_project_with_settings(tmp_path)
        user_toml = tmp_path / "user.toml"
        user_toml.write_text('resolution = "lowest"\n', encoding="utf-8")
        eff, rejected = resolve_with_rejections(
            SourceRoots(project_dir=tmp_path, user_toml=user_toml),
            collect_rejected=True,
        )
        out = render_list(eff, rejected=rejected)
        assert "rejected:" in out
        assert "resolution" in out
        assert str(user_toml) in out

    def test_render_list_no_rejected_section_when_clean(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        out = render_list(eff)
        assert "rejected:" not in out

    def test_render_get(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert render_get(eff, "offline") == "false\n"

    def test_render_get_true(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path), cli={"offline": True})
        assert render_get(eff, "offline") == "true\n"

    def test_render_get_cache_dir_set(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        cache_dir = Path("/c/cli")
        eff = resolve_layers(
            SourceRoots(project_dir=tmp_path), cli={"cache-dir": cache_dir}
        )
        assert render_get(eff, "cache-dir") == f"{cache_dir}\n"

    def test_render_get_unknown_key(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        with pytest.raises(SourceConfigError, match="unknown config key"):
            render_get(eff, "bogus")

    def test_render_explain_winner_and_shadowed(self, tmp_path: Path) -> None:
        # A scalar shadow across two precedence levels (pyproject then a
        # CLI override) shows winner/shadowed.
        write_project_with_settings(tmp_path, 'resolution = "lowest"\n')
        eff = resolve_layers(
            SourceRoots(project_dir=tmp_path), cli={"resolution": "highest"}
        )
        out = render_explain(eff, "resolution")
        lines = out.splitlines()
        assert lines[0].startswith("resolution (project,")
        assert any(line.startswith(">") and "winner" in line for line in lines)
        assert any("shadowed" in line for line in lines)

    def test_every_row_explains_with_its_own_help_and_page(
        self, tmp_path: Path
    ) -> None:
        """The help and page lines come off the row asked for, not a constant."""
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))

        for row in OPTIONS:
            key = row.name
            help_line, docs_line = render_explain(eff, key).splitlines()[1:3]

            assert help_line == f"  {row.help}", key
            assert docs_line == f"  see {docs_url(row)}", key

    def test_render_explain_default_only(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        out = render_explain(eff, "cache-dir")
        assert "builtin-default" in out
        assert "> " in out

    def test_render_explain_unknown_key(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        with pytest.raises(SourceConfigError, match="unknown config key"):
            render_explain(eff, "bogus")

    def test_render_explain_include_rejected(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'resolution = "lowest"\n')
        user = write_toml(
            tmp_path / "usr" / "nab" / "nab.toml", 'resolution = "highest"\n'
        )
        eff = resolve_layers(
            SourceRoots(user_toml=user, project_dir=tmp_path),
            collect_rejected=True,
        )
        out = render_explain(eff, "resolution", include_rejected=True)
        assert "rejected" in out
        assert "project-scope" in out

    def test_render_explain_emits_every_status(self, tmp_path: Path) -> None:
        # One source per status: the user file is rejected (project-scope
        # key), the pyproject binding is shadowed, the CLI wins, and a
        # narrowed matrix marks the file table it was laid over.
        write_project_with_settings(
            tmp_path,
            'resolution = "lowest"\nmode = "universal"\n'
            '[tool.nab.matrix]\npython = ">=3.11,<3.14"\n'
            'platforms = ["linux_x86_64", "macos_arm64"]\n',
        )
        user = write_toml(tmp_path / "usr" / "nab.toml", 'resolution = "highest"\n')

        eff = resolve_layers(
            SourceRoots(user_toml=user, project_dir=tmp_path),
            cli={
                "resolution": "highest",
                "matrix": matrix_table(project_matrix_platforms=("macos_arm64",)),
            },
            collect_rejected=True,
        )
        printed = render_explain(
            eff, "resolution", include_rejected=True
        ) + render_explain(eff, "matrix")

        for status in ("winner", "shadowed", "rejected", "merged"):
            assert status in printed, status


class TestReproducibilityNotice:
    """Build notice text for CLI PROJECT overrides."""

    def test_notice_lists_cli_project_overrides(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(
            SourceRoots(project_dir=tmp_path), cli={"resolution": "lowest"}
        )
        notice = project_cli_override_notice(eff)
        assert notice is not None
        assert "does not derive from the committed" in notice
        assert "--project-resolution -> lowest" in notice

    def test_notice_inspection_wording(self, tmp_path: Path) -> None:
        # produces_lock=False (the nab config inspector) makes no lock claim.
        write_project_with_settings(tmp_path)
        eff = resolve_layers(
            SourceRoots(project_dir=tmp_path), cli={"resolution": "lowest"}
        )
        notice = project_cli_override_notice(eff, produces_lock=False)
        assert notice is not None
        assert "the lock they produce" not in notice
        assert "reflect that override" in notice
        assert "--project-resolution -> lowest" in notice

    def test_no_notice_without_cli_project_override(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'resolution = "lowest"\n')
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert project_cli_override_notice(eff) is None

    def test_records_lists_cli_project_override_pairs(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(
            SourceRoots(project_dir=tmp_path), cli={"resolution": "lowest"}
        )
        assert project_cli_override_records(eff) == (
            ("--project-resolution", "lowest"),
        )

    def test_records_empty_without_cli_project_override(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path), cli={"offline": True})
        assert project_cli_override_records(eff) == ()

    def test_user_cli_override_does_not_trigger_notice(self, tmp_path: Path) -> None:
        # offline is a USER option; setting it on the CLI never changes the
        # resolved set, so it is not a reproducibility hazard.
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path), cli={"offline": True})
        assert project_cli_override_notice(eff) is None

    def test_build_cli_overrides_keyed_by_registry(self, tmp_path: Path) -> None:
        # build_cli_overrides maps cli_param locals to registry keys, drops
        # the unset scalars (None) and the unset arrays (empty tuple), and
        # keeps a non-empty array.
        overrides = build_cli_overrides(
            {
                "project_resolution": "lowest",
                "plan": None,
                "offline": None,
                "cache_dir": Path("/c"),
                "http_backend": None,
                "lock_policy": None,
                "format": None,
                "cache": None,
                "groups": (),
                "all_groups": None,
                "extras": (),
                "all_extras": None,
                "workspace_discovery": None,
                "build_requirements": None,
                "no_emit_workspace": None,
                "max_concurrency": 16,
                "project_mode": None,
                "project_requires_python": None,
                "project_uploaded_prior_to": None,
                "project_dist_policy": "sdist-only",
                "project_metadata_policy": "prefer-wheel",
                "project_assume_universal_deps": None,
                "project_assume_consistent_metadata": None,
                "project_cache_built_metadata": None,
                "project_allow_zip_sdists": None,
                "project_build_policy": None,
                "project_build_requires_depth": None,
                "project_decision_order": None,
                "project_base_group": None,
                "project_build_group": None,
                "project_constraint": (),
                "project_default_group": ("dev",),
                **table_params(),
            },
            flags={},
        )

        assert overrides == {
            "resolution": "lowest",
            "cache-dir": Path("/c"),
            "max-concurrency": 16,
            "dist-policy": "sdist-only",
            "metadata-policy": "prefer-wheel",
            "default-groups": ("dev",),
        }


class TestRegistryShape:
    """The registry invariants used by the conformance checks."""

    def test_named_options_return_their_own_entries(self, tmp_path: Path) -> None:
        effective = resolve_layers(
            SourceRoots(project_dir=tmp_path),
            cli={"format": "uv", "max-concurrency": 3},
        )
        settings = Settings(effective)

        for option in OPTIONS:
            name = option.name.replace("-", "_").upper()
            assert settings[getattr(registry, name)] is effective[option.name]

        assert settings[registry.FORMAT].value == "uv"
        assert settings[registry.MAX_CONCURRENCY].value == 3
        assert settings[registry.DEFAULT_GROUPS].value == ()

    def test_misplaced_entry_cannot_supply_a_different_option(
        self, tmp_path: Path
    ) -> None:
        effective = resolve_layers(SourceRoots(project_dir=tmp_path))
        settings = Settings({"offline": effective["max-concurrency"]})

        with pytest.raises(ValueError, match="offline"):
            _ = settings[registry.OFFLINE]

    def test_keys_unique(self) -> None:
        keys = [spec.key for spec in OPTIONS]
        assert len(keys) == len(set(keys))

    def test_project_options_have_no_env_var(self) -> None:
        for spec in OPTIONS:
            if spec.scope is Scope.PROJECT:
                assert spec.env_var is None

    def test_user_options_have_env_var(self) -> None:
        for spec in OPTIONS:
            if spec.scope is Scope.USER:
                assert spec.env_var is not None

    def test_user_run_knobs_registered(self) -> None:
        by_key = {spec.key: spec for spec in OPTIONS}
        for key, env in (
            ("http-backend", "NAB_HTTP_BACKEND"),
            ("max-concurrency", "NAB_MAX_CONCURRENCY"),
        ):
            assert by_key[key].scope is Scope.USER
            assert by_key[key].env_var == env

    def test_origin_scope_for_every_kind(self) -> None:
        # PYPROJECT reports "project": it shares the project precedence level.
        assert {kind: Origin(kind, "x").scope for kind in SourceKind} == {
            SourceKind.DEFAULT: "default",
            SourceKind.SYSTEM_TOML: "system",
            SourceKind.USER_TOML: "user",
            SourceKind.PYPROJECT: "project",
            SourceKind.SCRIPT: "project",
            SourceKind.PROJECT_TOML: "project",
            SourceKind.LOCK_PLAN: "plan",
            SourceKind.ENV: "env",
            SourceKind.CLI: "cli",
        }

    def test_layer_dataclass_roundtrip(self) -> None:
        layer = Layer(Origin(SourceKind.CLI, "cli"), {"offline": True})
        assert layer.values["offline"] is True

    def test_allowed_in_toml_project(self) -> None:
        spec = next(s for s in OPTIONS if s.key == "resolution")
        assert spec.allowed_in_toml(SourceKind.PYPROJECT)
        assert spec.allowed_in_toml(SourceKind.PROJECT_TOML)
        assert not spec.allowed_in_toml(SourceKind.USER_TOML)

    def test_allowed_in_toml_user(self) -> None:
        spec = next(s for s in OPTIONS if s.key == "offline")
        assert not spec.allowed_in_toml(SourceKind.PYPROJECT)
        assert spec.allowed_in_toml(SourceKind.USER_TOML)
        assert spec.allowed_in_toml(SourceKind.SYSTEM_TOML)
        assert spec.allowed_in_toml(SourceKind.PROJECT_TOML)
