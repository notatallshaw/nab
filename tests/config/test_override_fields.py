from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest

from nab.config.discovery import (
    SourceRoots,
)
from nab.config.errors import SourceConfigError
from nab.config.hooks import inspector_anchor
from nab.config.ladder import (
    SourceKind,
)
from nab.config.model import read_pyproject_config
from nab.config.registry import OPTIONS
from nab.config.report import (
    render_get,
    render_list,
)
from nab_provider.provider import (
    BuildPolicy,
    DistPolicy,
)

from .support import resolve_layers, write_project_with_settings, write_toml


class TestOverrideTables:
    """Per-package policy tables from layered configuration sources."""

    @pytest.mark.parametrize("filename", ["pyproject.toml", "nab.toml"])
    @pytest.mark.parametrize("key", ["packages", "package-rules"])
    def test_package_shape_repairs_parse(
        self, tmp_path: Path, filename: str, key: str
    ) -> None:
        project = write_project_with_settings(tmp_path)
        path = tmp_path / filename
        prefix = "tool.nab." if filename == "pyproject.toml" else ""
        project_metadata = project.read_text() if path == project else ""
        malformed_header = (
            f"[[{prefix}packages]]"
            if key == "packages"
            else f"[{prefix}package-rules.demo]"
        )

        write_toml(
            path, project_metadata + malformed_header + '\nbuild-policy = "never"\n'
        )

        with pytest.raises(SourceConfigError) as excinfo:
            read_pyproject_config(project, discover_workspace=False)

        # Require a table name to exclude the [...] match placeholder.
        headers = re.findall(r"\[\[?[a-z][^\]\n]+\]\]?", str(excinfo.value))
        assert len(headers) == 2
        for header in headers:
            repair = header.replace("<name>", "demo") + "\n"
            if header.startswith("[["):
                repair += 'match = ["demo"]\n'
            write_toml(path, project_metadata + repair + 'build-policy = "never"\n')

            (override,) = read_pyproject_config(
                project, discover_workspace=False
            ).package_overrides
            assert override.name == "demo"
            assert override.build_policy is BuildPolicy.NEVER

    def test_packages_from_pyproject(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path, '[tool.nab.packages.lxml]\ndist-policy = "sdist-only"\n'
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        value = eff["packages"].value
        assert [o.name for o in value] == ["lxml"]
        assert eff["packages"].origin.kind is SourceKind.PYPROJECT

    def test_packages_from_project_nab_toml(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(
            tmp_path / "nab.toml",
            '[packages.lxml]\ndist-policy = "sdist-only"\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert [o.name for o in eff["packages"].value] == ["lxml"]
        assert eff["packages"].origin.kind is SourceKind.PROJECT_TOML

    def test_packages_in_user_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(
            tmp_path / "usr" / "nab.toml",
            '[packages.lxml]\ndist-policy = "sdist-only"\n',
        )
        roots = SourceRoots(user_toml=user, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_nab_packages_env_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        write_project_with_settings(tmp_path)
        with caplog.at_level(logging.WARNING, logger="nab_project"):
            resolve_layers(
                SourceRoots(project_dir=tmp_path), environ={"NAB_PACKAGES": "x"}
            )
        assert "NAB_PACKAGES" in caplog.text
        assert "not env-settable" in caplog.text

    def test_packages_bad_shape_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path, '[[tool.nab.packages]]\nmatch = ["foo"]\n'
        )
        with pytest.raises(SourceConfigError, match="name-keyed table form"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_packages_intra_file_overlap_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            '[tool.nab.packages.foo]\ndist-policy = "sdist-only"\n'
            '[tool.nab.packages."Foo"]\nbuild-policy = "build-remote"\n'
            '[tool.nab.packages."FOO"]\ndist-policy = "wheel-only"\n',
        )
        with pytest.raises(SourceConfigError, match="overlapping versions"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_packages_cross_file_conflict(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path, '[tool.nab.packages.lxml]\ndist-policy = "sdist-only"\n'
        )
        write_toml(
            tmp_path / "nab.toml",
            '[packages.numpy]\ndist-policy = "wheel-only"\n',
        )
        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_packages_reordered_identical_across_files_ok(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            '[tool.nab.packages."demo <= 2"]\ndist-policy = "sdist-only"\n'
            '[tool.nab.packages."demo > 2"]\ndist-policy = "wheel-only"\n',
        )
        write_toml(
            tmp_path / "nab.toml",
            '[packages."demo > 2"]\ndist-policy = "wheel-only"\n'
            '[packages."demo <= 2"]\ndist-policy = "sdist-only"\n',
        )

        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert {
            str(override.requirement): override.dist_policy
            for override in eff["packages"].value
        } == {"demo<=2": DistPolicy.SDIST_ONLY, "demo>2": DistPolicy.WHEEL_ONLY}
        assert eff["packages"].origin.kind is SourceKind.PROJECT_TOML

    def test_packages_same_selectors_different_bodies_conflict(
        self, tmp_path: Path
    ) -> None:
        write_project_with_settings(
            tmp_path,
            '[tool.nab.packages.alpha]\ndependencies = ["beta"]\n'
            "[tool.nab.packages.beta]\ndependencies = []\n",
        )
        write_toml(
            tmp_path / "nab.toml",
            "[packages.beta]\ndependencies = []\n[packages.alpha]\ndependencies = []\n",
        )

        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    @pytest.mark.parametrize(
        ("key", "entries"),
        [
            pytest.param("constraints", ['"alpha<2"', '"beta<2"'], id="constraints"),
            pytest.param(
                "package-rules",
                [
                    '{ match = ["alpha"], dist-policy = "sdist-only" }',
                    '{ match = ["beta"], dist-policy = "wheel-only" }',
                ],
                id="package-rules",
            ),
        ],
    )
    def test_reordered_arrays_across_files_conflict(
        self, tmp_path: Path, key: str, entries: list[str]
    ) -> None:
        write_project_with_settings(tmp_path, f"{key} = [{', '.join(entries)}]\n")
        write_toml(tmp_path / "nab.toml", f"{key} = [{', '.join(reversed(entries))}]\n")

        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_packages_identical_across_files_ok(self, tmp_path: Path) -> None:
        # The higher-precedence file replaces the packages table before the
        # overlap check runs.
        write_project_with_settings(
            tmp_path, '[tool.nab.packages.lxml]\ndist-policy = "sdist-only"\n'
        )
        write_toml(
            tmp_path / "nab.toml",
            '[packages.lxml]\ndist-policy = "sdist-only"\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert [o.name for o in eff["packages"].value] == ["lxml"]
        assert eff["packages"].origin.kind is SourceKind.PROJECT_TOML

    def test_packages_disjoint_ranges_in_one_file_ok(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            '[tool.nab.packages."lxml <= 2"]\ndist-policy = "sdist-only"\n'
            '[tool.nab.packages."lxml > 2"]\ndist-policy = "wheel-only"\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert [o.name for o in eff["packages"].value] == ["lxml", "lxml"]

    def test_packages_index_route_no_declared_check(self, tmp_path: Path) -> None:
        # The route-names-a-declared-index cross-key check stays on the
        # resolve path, so the registry accepts a route to an index it
        # cannot see from the per-row hook.
        write_project_with_settings(
            tmp_path, '[tool.nab.packages.foo]\nindex = "internal"\n'
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        (override,) = eff["packages"].value
        assert override.index == "internal"

    def test_package_rules_from_pyproject(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            "[[tool.nab.package-rules]]\n"
            'match = ["lxml", "xmlsec"]\n'
            'dist-policy = "sdist-only"\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert sorted(o.name for o in eff["package-rules"].value) == ["lxml", "xmlsec"]
        assert eff["package-rules"].origin.kind is SourceKind.PYPROJECT

    def test_package_rules_from_project_nab_toml(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(
            tmp_path / "nab.toml",
            '[[package-rules]]\nmatch = ["lxml"]\ndist-policy = "sdist-only"\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert [o.name for o in eff["package-rules"].value] == ["lxml"]
        assert eff["package-rules"].origin.kind is SourceKind.PROJECT_TOML

    def test_package_rules_in_system_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        sys_toml = write_toml(
            tmp_path / "etc" / "nab.toml",
            '[[package-rules]]\nmatch = ["lxml"]\ndist-policy = "sdist-only"\n',
        )
        roots = SourceRoots(system_toml=sys_toml, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_nab_package_rules_env_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        write_project_with_settings(tmp_path)
        with caplog.at_level(logging.WARNING, logger="nab_project"):
            resolve_layers(
                SourceRoots(project_dir=tmp_path),
                environ={"NAB_PACKAGE_RULES": "x"},
            )
        assert "NAB_PACKAGE_RULES" in caplog.text
        assert "not env-settable" in caplog.text

    def test_package_rules_bad_shape_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'package-rules = ["x"]\n')
        with pytest.raises(SourceConfigError, match=r"package-rules\[0\] must be"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_package_rules_cross_file_conflict(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            '[[tool.nab.package-rules]]\nmatch = ["a"]\ndist-policy = "sdist-only"\n',
        )
        write_toml(
            tmp_path / "nab.toml",
            '[[package-rules]]\nmatch = ["b"]\ndist-policy = "wheel-only"\n',
        )
        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_package_rules_intra_file_overlap_keeps_message(
        self, tmp_path: Path
    ) -> None:
        write_project_with_settings(
            tmp_path,
            '[[tool.nab.package-rules]]\nmatch = ["a"]\ndist-policy = "sdist-only"\n'
            '[[tool.nab.package-rules]]\nmatch = ["a"]\ndist-policy = "wheel-only"\n',
        )
        with pytest.raises(SourceConfigError, match="overlapping versions"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_index_from_pyproject(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            '[[tool.nab.indexes]]\nname = "internal"\nurl = "https://i/simple/"\n'
            '[tool.nab.index.internal]\ndist-policy = "wheel-only"\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert set(eff["index"].value) == {"internal"}
        assert eff["index"].origin.kind is SourceKind.PYPROJECT

    def test_index_from_project_nab_toml(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(
            tmp_path / "nab.toml",
            '[index.internal]\ndist-policy = "wheel-only"\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert set(eff["index"].value) == {"internal"}
        assert eff["index"].origin.kind is SourceKind.PROJECT_TOML

    def test_index_in_user_nab_toml_errors(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        user = write_toml(
            tmp_path / "usr" / "nab.toml",
            '[index.pypi]\ndist-policy = "wheel-only"\n',
        )
        roots = SourceRoots(user_toml=user, project_dir=tmp_path)
        with pytest.raises(SourceConfigError, match="project-scope option"):
            resolve_layers(roots)

    def test_nab_index_env_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        write_project_with_settings(tmp_path)
        with caplog.at_level(logging.WARNING, logger="nab_project"):
            resolve_layers(
                SourceRoots(project_dir=tmp_path), environ={"NAB_INDEX": "x"}
            )
        assert "NAB_INDEX" in caplog.text
        assert "not env-settable" in caplog.text

    def test_index_bad_shape_keeps_message(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path, 'index = "pypi"\n')
        with pytest.raises(SourceConfigError, match="must be a table keyed by index"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_index_no_declared_check(self, tmp_path: Path) -> None:
        # The key-names-a-declared-index cross-key check stays on the
        # resolve path; the registry accepts an undeclared name here.
        write_project_with_settings(
            tmp_path, '[tool.nab.index.notdeclared]\ndist-policy = "wheel-only"\n'
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert set(eff["index"].value) == {"notdeclared"}

    def test_index_cross_file_conflict(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path, '[tool.nab.index.pypi]\ndist-policy = "wheel-only"\n'
        )
        write_toml(
            tmp_path / "nab.toml",
            '[index.pypi]\ndist-policy = "sdist-only"\n',
        )
        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_index_identical_across_files_ok(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path, '[tool.nab.index.pypi]\ndist-policy = "wheel-only"\n'
        )
        write_toml(
            tmp_path / "nab.toml",
            '[index.pypi]\ndist-policy = "wheel-only"\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert set(eff["index"].value) == {"pypi"}

    def test_index_disjoint_names_conflict(self, tmp_path: Path) -> None:
        # The table is one value, so each project file naming a different
        # index is a conflict.
        write_project_with_settings(
            tmp_path, '[tool.nab.index.pypi]\ndist-policy = "wheel-only"\n'
        )
        write_toml(
            tmp_path / "nab.toml",
            '[index.internal]\ndist-policy = "sdist-only"\n',
        )
        with pytest.raises(SourceConfigError, match="conflicting values"):
            resolve_layers(SourceRoots(project_dir=tmp_path))

    def test_index_assume_fresh_seconds_is_per_index(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        write_toml(
            tmp_path / "nab.toml",
            "[index.pypi]\nassume-fresh-seconds = 3600\n"
            "[index.internal]\nassume-fresh-seconds = 30\n",
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        overrides = eff["index"].value
        assert overrides["pypi"].assume_fresh_seconds == 3600
        assert overrides["internal"].assume_fresh_seconds == 30

    def test_index_identical_duration_across_files_ok(self, tmp_path: Path) -> None:
        # An identical relative P<n>D in an index override body across both
        # project files must not read as conflicting: the inspector pins one
        # ``now`` so both layers anchor the duration identically.
        write_project_with_settings(
            tmp_path,
            '[tool.nab.index.pypi]\nuploaded-prior-to = "P4D"\n',
        )
        write_toml(
            tmp_path / "nab.toml",
            '[index.pypi]\nuploaded-prior-to = "P4D"\n',
        )
        with inspector_anchor():
            eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert set(eff["index"].value) == {"pypi"}

    def test_packages_identical_duration_across_files_ok(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            '[tool.nab.packages.lxml]\nuploaded-prior-to = "P4D"\n',
        )
        write_toml(
            tmp_path / "nab.toml",
            '[packages.lxml]\nuploaded-prior-to = "P4D"\n',
        )
        with inspector_anchor():
            eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert {str(o.requirement) for o in eff["packages"].value} == {"lxml"}

    def test_override_defaults_empty(self, tmp_path: Path) -> None:
        write_project_with_settings(tmp_path)
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert eff["packages"].value == ()
        assert eff["package-rules"].value == ()
        assert eff["index"].value == {}

    def test_override_default_render(self) -> None:
        packages = next(s for s in OPTIONS if s.key == "packages")
        index = next(s for s in OPTIONS if s.key == "index")
        assert packages.render(()) == "<none>"
        assert index.render({}) == "<none>"

    def test_packages_render_lists_requirements(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path, '[tool.nab.packages."lxml <= 2"]\ndist-policy = "sdist-only"\n'
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        out = render_get(eff, "packages")
        assert "lxml" in out

    def test_index_render_lists_names(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            '[tool.nab.index.a]\ndist-policy = "wheel-only"\n'
            '[tool.nab.index.b]\ndist-policy = "sdist-only"\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        assert render_get(eff, "index").strip() == "a, b"

    def test_override_rows_shape(self) -> None:
        for key in ("packages", "package-rules", "index"):
            spec = next(s for s in OPTIONS if s.key == key)
            assert spec.cli_flag is None
            assert spec.cli_param is None

    def test_override_keys_visible_in_config(self, tmp_path: Path) -> None:
        write_project_with_settings(
            tmp_path,
            '[tool.nab.packages.lxml]\ndist-policy = "sdist-only"\n'
            "[[tool.nab.package-rules]]\n"
            'match = ["numpy"]\ndist-policy = "wheel-only"\n'
            '[tool.nab.index.pypi]\ndist-policy = "wheel-only"\n',
        )
        eff = resolve_layers(SourceRoots(project_dir=tmp_path))
        out = render_list(eff)
        for key in ("packages", "package-rules", "index"):
            assert key in out
