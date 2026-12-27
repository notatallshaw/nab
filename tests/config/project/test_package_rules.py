from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
from packaging.version import Version

from nab.config.model import (
    read_pyproject_config,
)
from nab_project.fetch.indexes import index_routes
from nab_provider.errors import ConfigError
from nab_provider.provider import (
    BuildPolicy,
    DistPolicy,
)

from ..support import write_pyproject


class TestPackageSugar:
    """``[tool.nab.packages.<name>]`` parses into per-package overrides."""

    def test_absent_is_empty(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab]\n")
        config = read_pyproject_config(path)
        assert config.package_overrides == ()
        assert config.index_overrides == {}

    @pytest.mark.parametrize("enabled", [False, True])
    @pytest.mark.parametrize(
        "selector",
        [
            '[tool.nab.packages."foo < 2"]',
            '[[tool.nab.package-rules]]\nmatch = ["foo < 2"]',
        ],
    )
    def test_allow_zip_sdists_keeps_false_and_version_scope(
        self, tmp_path: Path, enabled: bool, selector: str
    ) -> None:
        path = write_pyproject(
            tmp_path,
            f"{selector}\nallow-zip-sdists = {str(enabled).lower()}\n",
        )
        (override,) = read_pyproject_config(path).package_overrides

        assert override.allow_zip_sdists is enabled
        assert Version("1") in override.version_range
        assert Version("2") not in override.version_range

    def test_overlapping_allow_zip_sdists_is_an_error(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages."foo < 2"]\nallow-zip-sdists = true\n'
            '[[tool.nab.package-rules]]\nmatch = ["foo >= 1"]\n'
            "allow-zip-sdists = false\n",
        )
        with pytest.raises(ConfigError, match=r"allow-zip-sdists.*overlap"):
            read_pyproject_config(path)

    @pytest.mark.parametrize("value", ['"yes"', "1", "[]"])
    def test_allow_zip_sdists_rejects_non_boolean(
        self, tmp_path: Path, value: str
    ) -> None:
        path = write_pyproject(
            tmp_path, f"[tool.nab.packages.foo]\nallow-zip-sdists = {value}\n"
        )
        with pytest.raises(ConfigError, match="allow-zip-sdists must be a boolean"):
            read_pyproject_config(path)

    def test_dist_policy_string(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab.packages.lxml]\ndist-policy = "sdist-only"\n'
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert override.name == "lxml"
        assert override.dist_policy is DistPolicy.SDIST_ONLY

    def test_name_canonicalised(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab.packages.Pkg_Foo]\ndist-policy = "sdist-only"\n'
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert override.name == "pkg-foo"

    def test_version_specifier_in_quoted_key_scopes_the_entry(
        self, tmp_path: Path
    ) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab.packages."lxml <= 2"]\ndist-policy = "sdist-only"\n'
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert override.name == "lxml"
        assert str(override.requirement.specifier) == "<=2"
        assert Version("1.0") in override.version_range
        assert Version("3.0") not in override.version_range

    def test_dist_policy_table_with_trust(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab.packages.lxml]\n"
            'dist-policy = { policy = "sdist-only", trust-unverified-deps = true }\n',
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert override.dist_policy is DistPolicy.SDIST_ONLY
        assert override.dist_trust_unverified_deps is True

    def test_dist_policy_table_without_trust(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages.lxml]\ndist-policy = { policy = "sdist-only" }\n',
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert override.dist_policy is DistPolicy.SDIST_ONLY
        assert override.dist_trust_unverified_deps is None

    def test_build_policy_and_uploaded_prior_to(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab.packages.foo]\n"
            'build-policy = "build-remote"\n'
            'uploaded-prior-to = "2026-05-01T00:00:00Z"\n',
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert override.build_policy is BuildPolicy.BUILD_REMOTE
        assert override.uploaded_prior_to == datetime(2026, 5, 1, tzinfo=timezone.utc)

    def test_uploaded_prior_to_false_disables(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'uploaded-prior-to = "2026-05-01T00:00:00Z"\n'
            "[tool.nab.packages.foo]\n"
            "uploaded-prior-to = false\n",
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert config.uploaded_prior_to == datetime(2026, 5, 1, tzinfo=timezone.utc)
        (override,) = config.package_overrides
        assert override.uploaded_prior_to is None
        assert override.uploaded_prior_to_disabled is True

    def test_uploaded_prior_to_true_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, "[tool.nab.packages.foo]\nuploaded-prior-to = true\n"
        )
        with pytest.raises(ConfigError, match="``true`` is not a valid value"):
            read_pyproject_config(path, discover_workspace=False)

    def test_uploaded_prior_to_invalid_value(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab.packages.foo]\nuploaded-prior-to = "not-a-date"\n'
        )
        with pytest.raises(
            ConfigError, match=r"packages.'foo'\.uploaded-prior-to must be an ISO 8601"
        ):
            read_pyproject_config(path, discover_workspace=False)

    def test_routing_index(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.indexes]]\n"
            'name = "pypi"\n'
            'url = "https://pypi.org/simple/"\n'
            "[[tool.nab.indexes]]\n"
            'name = "internal"\n'
            'url = "https://pkgs.example.com/simple/"\n'
            '[tool.nab.packages.acme-core]\nindex = "internal"\n',
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert index_routes(config.resolve_inputs()) == {"acme-core": "internal"}

    def test_routing_with_version_specifier_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.indexes]]\n"
            'name = "pypi"\n'
            'url = "https://pypi.org/simple/"\n'
            "[[tool.nab.indexes]]\n"
            'name = "internal"\n'
            'url = "https://pkgs.example.com/simple/"\n'
            '[tool.nab.packages."foo <= 2"]\nindex = "internal"\n',
        )
        with pytest.raises(ConfigError, match="bare-name requirements"):
            read_pyproject_config(path, discover_workspace=False)

    def test_routing_unknown_index_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab.packages.foo]\nindex = "nope"\n')
        with pytest.raises(
            ConfigError, match=r"packages\.'foo'\.index routes to undeclared index"
        ):
            read_pyproject_config(path, discover_workspace=False)

    def test_routing_unknown_index_via_package_rules_names_that_surface(
        self, tmp_path: Path
    ) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.package-rules]]\nmatch = ["foo"]\nindex = "nope"\n',
        )
        with pytest.raises(
            ConfigError,
            match=r"package-rules\[0\]\.index routes to undeclared index",
        ):
            read_pyproject_config(path, discover_workspace=False)

    def test_index_must_be_string(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab.packages.foo]\nindex = 1\n")
        with pytest.raises(ConfigError, match="index must be a string"):
            read_pyproject_config(path, discover_workspace=False)

    def test_strict_true_is_accepted(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.indexes]]\n"
            'name = "pypi"\n'
            'url = "https://pypi.org/simple/"\n'
            '[tool.nab.packages.foo]\nindex = "pypi"\nstrict = true\n',
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert override.index == "pypi"

    def test_strict_false_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.indexes]]\n"
            'name = "pypi"\n'
            'url = "https://pypi.org/simple/"\n'
            '[tool.nab.packages.foo]\nindex = "pypi"\nstrict = false\n',
        )
        with pytest.raises(ConfigError, match="strict = false"):
            read_pyproject_config(path, discover_workspace=False)

    def test_strict_without_index_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages.foo]\ndist-policy = "sdist-only"\nstrict = true\n',
        )
        with pytest.raises(ConfigError, match="only meaningful alongside"):
            read_pyproject_config(path, discover_workspace=False)

    def test_strict_must_be_bool(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.indexes]]\n"
            'name = "pypi"\n'
            'url = "https://pypi.org/simple/"\n'
            '[tool.nab.packages.foo]\nindex = "pypi"\nstrict = "x"\n',
        )
        with pytest.raises(ConfigError, match="strict must be a boolean"):
            read_pyproject_config(path, discover_workspace=False)

    def test_dist_policy_must_be_string_or_table(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab.packages.foo]\ndist-policy = 1\n")
        with pytest.raises(ConfigError, match="must be a policy string or a table"):
            read_pyproject_config(path, discover_workspace=False)

    def test_dist_policy_table_unknown_key(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab.packages.foo]\n"
            'dist-policy = { policy = "sdist-only", bogus = 1 }\n',
        )
        with pytest.raises(ConfigError, match="has unknown key"):
            read_pyproject_config(path, discover_workspace=False)

    def test_dist_policy_table_missing_policy(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab.packages.foo]\ndist-policy = { trust-unverified-deps = true }\n",
        )
        with pytest.raises(ConfigError, match="table must set 'policy'"):
            read_pyproject_config(path, discover_workspace=False)

    def test_dist_policy_table_trust_must_be_bool(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab.packages.foo]\n"
            'dist-policy = { policy = "sdist-only", trust-unverified-deps = 1 }\n',
        )
        with pytest.raises(
            ConfigError, match="trust-unverified-deps must be a boolean"
        ):
            read_pyproject_config(path, discover_workspace=False)

    def test_must_set_a_body(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab.packages.foo]\n")
        with pytest.raises(ConfigError, match="sets no policy"):
            read_pyproject_config(path, discover_workspace=False)

    def test_body_must_be_table(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab.packages]\nfoo = 1\n")
        with pytest.raises(ConfigError, match="'foo' must be a table"):
            read_pyproject_config(path, discover_workspace=False)

    def test_unknown_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab.packages.foo]\nbogus = 1\n")
        with pytest.raises(ConfigError, match="unknown override key"):
            read_pyproject_config(path, discover_workspace=False)

    def test_deferred_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab.packages.foo]\nresolution = "lowest"\n'
        )
        with pytest.raises(ConfigError, match="are not supported") as excinfo:
            read_pyproject_config(path, discover_workspace=False)
        # A non-metadata deferred key carries no flat-body advice.
        assert "flat body keys" not in str(excinfo.value)

    def test_metadata_key_advises_flat_body(self, tmp_path: Path) -> None:
        # The nested ``metadata`` table is rejected with a hint pointing at
        # the flat body keys the package surface accepts.
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages.foo]\nmetadata = { requires-python = ">=3.6" }\n',
        )
        with pytest.raises(ConfigError, match="flat body keys") as excinfo:
            read_pyproject_config(path, discover_workspace=False)
        assert "are not supported" in str(excinfo.value)

    def test_marker_in_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab.packages.\"foo ; sys_platform == 'linux'\"]\n"
            'dist-policy = "sdist-only"\n',
        )
        with pytest.raises(ConfigError, match="extras, markers, and URLs"):
            read_pyproject_config(path, discover_workspace=False)

    def test_extra_in_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab.packages."foo[bar]"]\ndist-policy = "sdist-only"\n'
        )
        with pytest.raises(ConfigError, match="extras, markers, and URLs"):
            read_pyproject_config(path, discover_workspace=False)

    def test_url_in_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages."foo @ https://example.com/foo.whl"]\n'
            'dist-policy = "sdist-only"\n',
        )
        with pytest.raises(ConfigError, match="extras, markers, and URLs"):
            read_pyproject_config(path, discover_workspace=False)

    def test_glob_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab.packages."acme-*"]\ndist-policy = "sdist-only"\n'
        )
        with pytest.raises(ConfigError, match="not a valid PEP 508 requirement"):
            read_pyproject_config(path, discover_workspace=False)

    def test_non_routing_entry_skipped_in_routes(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab.packages.foo]\ndist-policy = "sdist-only"\n'
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert index_routes(config.resolve_inputs()) == {}

    def test_uppercase_name_and_specifier_in_one_key(self, tmp_path: Path) -> None:
        # The key is Requirement()-parsed before only its .name is
        # canonicalised, so casing and the specifier both survive.
        path = write_pyproject(
            tmp_path, '[tool.nab.packages."Pkg_Foo <= 2"]\ndist-policy = "sdist-only"\n'
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert override.name == "pkg-foo"
        assert str(override.requirement.specifier) == "<=2"
        assert Version("1.0") in override.version_range
        assert Version("3.0") not in override.version_range

    def test_as_array_rejected(self, tmp_path: Path) -> None:
        # The plural ``packages`` key is the sugar table; an array there is
        # almost certainly a mistyped ``[[tool.nab.package-rules]]``.
        path = write_pyproject(tmp_path, '[[tool.nab.packages]]\nmatch = ["foo"]\n')
        with pytest.raises(ConfigError, match="name-keyed table form") as excinfo:
            read_pyproject_config(path, discover_workspace=False)
        message = str(excinfo.value)
        assert "[[tool.nab.package-rules]]" in message
        assert "match" in message

    def test_must_be_table(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\npackages = "x"\n')
        with pytest.raises(ConfigError, match="must be a table keyed by package name"):
            read_pyproject_config(path, discover_workspace=False)


class TestPackageRules:
    """``[[tool.nab.package-rules]]`` applies one body across several requirements."""

    def test_match_several_packages(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.package-rules]]\n"
            'match = ["lxml", "xmlsec"]\n'
            'dist-policy = "sdist-only"\n',
        )
        first, second = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert first.name == "lxml"
        assert second.name == "xmlsec"
        assert first.dist_policy is DistPolicy.SDIST_ONLY
        assert second.dist_policy is DistPolicy.SDIST_ONLY

    def test_a_rule_is_not_the_name_keyed_table(self, tmp_path: Path) -> None:
        """A rule is an array element, so it declares no ``packages.<name>`` table.

        The diagnostic remedy reads this to decide whether writing that
        table would collide with one the file already has.
        """
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.package-rules]]\n"
            'match = ["lxml"]\n'
            'dist-policy = "sdist-only"\n'
            "[tool.nab.packages.xmlsec]\n"
            'dist-policy = "sdist-only"\n',
        )
        table, rule = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert table.name == "xmlsec"
        assert table.name_keyed is True
        assert rule.name == "lxml"
        assert rule.name_keyed is False

    def test_routing_many_packages_to_one_index(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.indexes]]\n"
            'name = "pypi"\n'
            'url = "https://pypi.org/simple/"\n'
            "[[tool.nab.indexes]]\n"
            'name = "internal"\n'
            'url = "https://pkgs.example.com/simple/"\n'
            "[[tool.nab.package-rules]]\n"
            'match = ["acme-core", "acme-utils"]\n'
            'index = "internal"\n',
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert index_routes(config.resolve_inputs()) == {
            "acme-core": "internal",
            "acme-utils": "internal",
        }

    def test_routing_with_version_specifier_rejected(self, tmp_path: Path) -> None:
        # The rule form shares the bare-name routing guard with the table
        # form: a match entry carrying a specifier together with index is
        # rejected.
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.indexes]]\n"
            'name = "pypi"\n'
            'url = "https://pypi.org/simple/"\n'
            "[[tool.nab.indexes]]\n"
            'name = "internal"\n'
            'url = "https://pkgs.example.com/simple/"\n'
            "[[tool.nab.package-rules]]\n"
            'match = ["foo <= 2"]\n'
            'index = "internal"\n',
        )
        with pytest.raises(ConfigError, match="bare-name requirements"):
            read_pyproject_config(path, discover_workspace=False)

    def test_version_specifier_scopes_the_entry(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.package-rules]]\nmatch = ["lxml <= 2"]\ndist-policy = "sdist-only"\n',
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert str(override.requirement.specifier) == "<=2"

    def test_must_carry_match(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[[tool.nab.package-rules]]\ndist-policy = "sdist-only"\n'
        )
        with pytest.raises(ConfigError, match="must carry a 'match' selector"):
            read_pyproject_config(path, discover_workspace=False)

    def test_match_must_be_list(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.package-rules]]\nmatch = "lxml"\ndist-policy = "sdist-only"\n',
        )
        with pytest.raises(ConfigError, match="match must be a list of strings"):
            read_pyproject_config(path, discover_workspace=False)

    def test_must_set_a_body(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[[tool.nab.package-rules]]\nmatch = ["foo"]\n'
        )
        with pytest.raises(ConfigError, match="sets no policy"):
            read_pyproject_config(path, discover_workspace=False)

    def test_unknown_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[[tool.nab.package-rules]]\nmatch = ["foo"]\nbogus = 1\n'
        )
        with pytest.raises(ConfigError, match="unknown override key"):
            read_pyproject_config(path, discover_workspace=False)

    def test_deferred_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[[tool.nab.package-rules]]\nmatch = ["foo"]\nmarker = "x"\n'
        )
        with pytest.raises(ConfigError, match="are not supported"):
            read_pyproject_config(path, discover_workspace=False)

    def test_match_with_marker_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.package-rules]]\n"
            "match = [\"foo ; sys_platform == 'linux'\"]\n"
            'dist-policy = "sdist-only"\n',
        )
        with pytest.raises(ConfigError, match="extras, markers, and URLs"):
            read_pyproject_config(path, discover_workspace=False)

    def test_as_table_rejected(self, tmp_path: Path) -> None:
        # ``package-rules`` is the array form; a name-keyed table belongs in
        # ``[tool.nab.packages.<name>]``.
        path = write_pyproject(
            tmp_path, '[tool.nab.package-rules.foo]\ndist-policy = "sdist-only"\n'
        )
        with pytest.raises(ConfigError, match="must be an array of tables") as excinfo:
            read_pyproject_config(path, discover_workspace=False)
        assert "[tool.nab.packages.<name>]" in str(excinfo.value)

    def test_entry_must_be_table(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\npackage-rules = ["x"]\n')
        with pytest.raises(ConfigError, match=r"package-rules\[0\] must be a table"):
            read_pyproject_config(path, discover_workspace=False)

    def test_intra_rule_duplicate_package_conflicts(self, tmp_path: Path) -> None:
        # Two match entries that canonicalise to one package and set the same
        # field overlap (full range): a conflict, not a silent dedup.
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.package-rules]]\nmatch = ["foo", "Foo"]\ndist-policy = "sdist-only"\n',
        )
        with pytest.raises(ConfigError, match="overlapping versions"):
            read_pyproject_config(path, discover_workspace=False)


class TestPackageOverrideConflicts:
    """The combined per-package overrides must not conflict on one field."""

    def test_overlapping_ranges_for_one_field_rejected(self, tmp_path: Path) -> None:
        # ``lxml <= 2`` and ``lxml >= 1`` overlap on [1, 2]; setting the
        # same field for both is a parse-time conflict (no precedence).
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages."lxml <= 2"]\n'
            'dist-policy = "sdist-only"\n'
            '[tool.nab.packages."lxml >= 1"]\n'
            'dist-policy = "wheel-only"\n',
        )
        with pytest.raises(ConfigError, match="overlapping versions"):
            read_pyproject_config(path, discover_workspace=False)

    def test_disjoint_ranges_for_one_field_ok(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages."lxml <= 2"]\n'
            'dist-policy = "sdist-only"\n'
            '[tool.nab.packages."lxml >= 3"]\n'
            'dist-policy = "wheel-only"\n',
        )
        low, high = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert low.dist_policy is DistPolicy.SDIST_ONLY
        assert high.dist_policy is DistPolicy.WHEEL_ONLY

    def test_overlap_check_is_per_field(self, tmp_path: Path) -> None:
        # Overlapping ranges that set DIFFERENT fields are fine; the
        # non-overlap rule is per (package, field).
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages."lxml <= 2"]\n'
            'dist-policy = "sdist-only"\n'
            '[tool.nab.packages."lxml >= 1"]\n'
            'build-policy = "build-remote"\n',
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert len(config.package_overrides) == 2

    def test_single_entry_with_global_default_is_not_a_conflict(
        self, tmp_path: Path
    ) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'dist-policy = "wheel-or-sdist"\n'
            '[tool.nab.packages.lxml]\ndist-policy = "sdist-only"\n',
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert override.dist_policy is DistPolicy.SDIST_ONLY

    def test_bare_name_overlaps_a_scoped_entry(self, tmp_path: Path) -> None:
        # A bare name is the full range, so it overlaps any scoped range
        # for the same package and field.
        path = write_pyproject(
            tmp_path,
            "[tool.nab.packages.lxml]\n"
            'dist-policy = "sdist-only"\n'
            '[tool.nab.packages."lxml >= 3"]\n'
            'dist-policy = "wheel-only"\n',
        )
        with pytest.raises(ConfigError, match="overlapping versions"):
            read_pyproject_config(path, discover_workspace=False)

    def test_two_routes_for_one_package_rejected(self, tmp_path: Path) -> None:
        # One route from each surface for the same package always overlaps.
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.indexes]]\n"
            'name = "pypi"\n'
            'url = "https://pypi.org/simple/"\n'
            "[[tool.nab.indexes]]\n"
            'name = "internal"\n'
            'url = "https://pkgs.example.com/simple/"\n'
            '[tool.nab.packages.foo]\nindex = "pypi"\n'
            "[[tool.nab.package-rules]]\n"
            'match = ["foo"]\nindex = "internal"\n',
        )
        with pytest.raises(ConfigError, match="overlapping versions"):
            read_pyproject_config(path, discover_workspace=False)

    def test_sugar_and_rule_conflict_on_one_field(self, tmp_path: Path) -> None:
        # Both surfaces expand into one list before the conflict check.
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages.foo]\ndist-policy = "sdist-only"\n'
            "[[tool.nab.package-rules]]\n"
            'match = ["foo"]\ndist-policy = "wheel-only"\n',
        )
        with pytest.raises(ConfigError, match="overlapping versions"):
            read_pyproject_config(path, discover_workspace=False)

    def test_sugar_and_rule_union_distinct_packages(self, tmp_path: Path) -> None:
        # Distinct packages from both surfaces survive as the union, in
        # declared order, each keeping its own body.
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages.foo]\ndist-policy = "sdist-only"\n'
            "[[tool.nab.package-rules]]\n"
            'match = ["bar"]\nbuild-policy = "build-remote"\n',
        )
        foo, bar = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert foo.name == "foo"
        assert foo.dist_policy is DistPolicy.SDIST_ONLY
        assert foo.build_policy is None
        assert bar.name == "bar"
        assert bar.build_policy is BuildPolicy.BUILD_REMOTE
        assert bar.dist_policy is None

    @pytest.mark.parametrize(
        "body",
        [
            'build-policy = "build-remote"',
            'uploaded-prior-to = "2026-05-01T00:00:00Z"',
            "uploaded-prior-to = false",
        ],
    )
    def test_overlapping_same_field_rejected_per_field(
        self, tmp_path: Path, body: str
    ) -> None:
        path = write_pyproject(
            tmp_path,
            f'[tool.nab.packages."foo <= 2"]\n{body}\n'
            f'[tool.nab.packages."foo >= 1"]\n{body}\n',
        )
        with pytest.raises(ConfigError, match="overlapping versions"):
            read_pyproject_config(path, discover_workspace=False)

    def test_uploaded_prior_to_cutoff_vs_disable_overlap_rejected(
        self, tmp_path: Path
    ) -> None:
        # A datetime cutoff and a ``false`` disable are two forms of the one
        # uploaded-prior-to field, so overlapping ranges still conflict (and
        # across surfaces too).
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages."foo <= 2"]\n'
            'uploaded-prior-to = "2026-05-01T00:00:00Z"\n'
            "[[tool.nab.package-rules]]\n"
            'match = ["foo >= 1"]\nuploaded-prior-to = false\n',
        )
        with pytest.raises(ConfigError, match="overlapping versions"):
            read_pyproject_config(path, discover_workspace=False)

    def test_overlapping_different_fields_do_not_conflict(self, tmp_path: Path) -> None:
        # uploaded-prior-to (disabled) and build-policy are different fields,
        # so overlapping ranges are fine.
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages."foo <= 2"]\nuploaded-prior-to = false\n'
            '[tool.nab.packages."foo >= 1"]\nbuild-policy = "build-remote"\n',
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert len(config.package_overrides) == 2


class TestPackageOverrideDependencies:
    """The ``dependencies`` metadata override replaces a package's deps."""

    def test_parses_a_list_of_requirements(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab.packages.chumpy]\n"
            'dependencies = ["numpy>=1.8.1", "six>=1.11.0 ; python_version < \'3\'"]\n',
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert override.name == "chumpy"
        assert override.dependencies is not None
        rendered = [str(r) for r in override.dependencies]
        assert rendered == ["numpy>=1.8.1", 'six>=1.11.0; python_version < "3"']

    def test_empty_list_stored_as_empty_tuple(self, tmp_path: Path) -> None:
        # An empty list means replace with zero dependencies. It differs from
        # an absent key and satisfies the body check.
        path = write_pyproject(
            tmp_path, "[tool.nab.packages.broken]\ndependencies = []\n"
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert override.dependencies == ()
        assert override.dist_policy is None

    def test_only_dependencies_is_a_valid_body(self, tmp_path: Path) -> None:
        # A body carrying only ``dependencies`` is not rejected as empty.
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages.foo]\ndependencies = ["bar"]\n',
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert [str(r) for r in override.dependencies or ()] == ["bar"]

    def test_bad_pep508_string_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages.foo]\ndependencies = ["not a valid == req =="]\n',
        )
        with pytest.raises(ConfigError, match="not a valid PEP 508"):
            read_pyproject_config(path, discover_workspace=False)

    def test_non_list_value_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab.packages.foo]\ndependencies = "bar"\n'
        )
        with pytest.raises(ConfigError, match="must be a list of PEP 508"):
            read_pyproject_config(path, discover_workspace=False)

    def test_non_string_item_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, "[tool.nab.packages.foo]\ndependencies = [1]\n"
        )
        with pytest.raises(ConfigError, match=r"dependencies\[0\] must be a string"):
            read_pyproject_config(path, discover_workspace=False)

    def test_via_package_rules(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.package-rules]]\n"
            'match = ["some-pkg <= 2.0"]\n'
            'dependencies = ["requests>=2"]\n',
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert override.name == "some-pkg"
        assert [str(r) for r in override.dependencies or ()] == ["requests>=2"]

    def test_overlapping_dependencies_entries_rejected(self, tmp_path: Path) -> None:
        # Two entries both setting ``dependencies`` over non-disjoint ranges
        # is a parse error: which list wins for a version in the overlap is
        # ambiguous.
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages."foo <= 2"]\ndependencies = ["a"]\n'
            '[tool.nab.packages."foo >= 1"]\ndependencies = ["b"]\n',
        )
        with pytest.raises(ConfigError, match="overlapping versions"):
            read_pyproject_config(path, discover_workspace=False)

    def test_disjoint_dependencies_entries_ok(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages."foo <= 2"]\ndependencies = ["a"]\n'
            '[tool.nab.packages."foo >= 3"]\ndependencies = ["b"]\n',
        )
        low, high = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert [str(r) for r in low.dependencies or ()] == ["a"]
        assert [str(r) for r in high.dependencies or ()] == ["b"]

    def test_empty_and_populated_overlap_still_rejected(self, tmp_path: Path) -> None:
        # An empty list counts as set, so it overlaps a populated entry.
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages."foo <= 2"]\ndependencies = []\n'
            '[tool.nab.packages."foo >= 1"]\ndependencies = ["b"]\n',
        )
        with pytest.raises(ConfigError, match="overlapping versions"):
            read_pyproject_config(path, discover_workspace=False)

    def test_dependencies_and_dist_policy_co_set(self, tmp_path: Path) -> None:
        # Distinct fields, so both may sit on one entry with no conflict.
        path = write_pyproject(
            tmp_path,
            "[tool.nab.packages.foo]\n"
            'dist-policy = "sdist-only"\n'
            'dependencies = ["bar>=1"]\n',
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert override.dist_policy is DistPolicy.SDIST_ONLY
        assert [str(r) for r in override.dependencies or ()] == ["bar>=1"]

    def test_dependencies_key_rejected_on_index_surface(self, tmp_path: Path) -> None:
        # Metadata fields live only on the per-package surface; the index
        # body's own unknown-key check rejects ``dependencies``.
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.indexes]]\n"
            'name = "internal"\n'
            'url = "https://pkgs.example.com/simple/"\n'
            '[tool.nab.index.internal]\ndependencies = ["bar"]\n',
        )
        with pytest.raises(ConfigError):
            read_pyproject_config(path, discover_workspace=False)


class TestPackageOverrideRequiresPython:
    """The ``requires-python`` metadata override replaces the Python spec."""

    def test_parses_a_specifier(self, tmp_path: Path) -> None:
        # A body carrying only ``requires-python`` is a valid (non-empty)
        # body, and the specifier stores raw like the top-level field.
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages.flask]\nrequires-python = ">=3.6"\n',
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert override.requires_python == ">=3.6"
        assert override.dependencies is None

    def test_absent_key_is_none(self, tmp_path: Path) -> None:
        # An absent requires-python parses to None, like the sibling fields.
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages.flask]\ndist-policy = "wheel-only"\n',
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert override.requires_python is None

    def test_bare_version_rejected_names_the_entry(self, tmp_path: Path) -> None:
        # A bare "3.13" is not a specifier: the rejection names the entry
        # selector and reuses the top-level "Did you mean" suggestion.
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages.flask]\nrequires-python = "3.13"\n',
        )
        with pytest.raises(
            ConfigError,
            match=r"packages\.'flask'\.requires-python must be.*Did you mean",
        ):
            read_pyproject_config(path, discover_workspace=False)

    def test_non_string_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab.packages.flask]\nrequires-python = 3\n",
        )
        with pytest.raises(ConfigError, match="must be a string"):
            read_pyproject_config(path, discover_workspace=False)

    def test_overlapping_entries_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages."foo <= 2"]\nrequires-python = ">=3.6"\n'
            '[tool.nab.packages."foo >= 1"]\nrequires-python = ">=3.7"\n',
        )
        with pytest.raises(ConfigError, match="overlapping versions"):
            read_pyproject_config(path, discover_workspace=False)


class TestPackageOverrideProvidesExtra:
    """The ``provides-extra`` metadata override replaces the declared extras."""

    def test_parses_and_normalises(self, tmp_path: Path) -> None:
        # PEP 685 normalises equivalent extra names.
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages.flask]\nprovides-extra = ["Dot_Env", "async"]\n',
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert override.provides_extra == ("dot-env", "async")

    def test_empty_list_stored_as_empty_tuple(self, tmp_path: Path) -> None:
        # A present empty list declares no extras. It differs from an absent
        # key and satisfies the body check.
        path = write_pyproject(
            tmp_path, "[tool.nab.packages.flask]\nprovides-extra = []\n"
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert override.provides_extra == ()

    def test_non_list_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab.packages.flask]\nprovides-extra = "x"\n'
        )
        with pytest.raises(ConfigError, match="must be a list of extra names"):
            read_pyproject_config(path, discover_workspace=False)

    def test_non_string_item_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, "[tool.nab.packages.flask]\nprovides-extra = [1]\n"
        )
        with pytest.raises(ConfigError, match=r"provides-extra\[0\] must be a string"):
            read_pyproject_config(path, discover_workspace=False)

    @pytest.mark.parametrize("name", ["", "dot env", "-dotenv"])
    def test_invalid_extra_name_rejected(self, tmp_path: Path, name: str) -> None:
        path = write_pyproject(
            tmp_path, f'[tool.nab.packages.flask]\nprovides-extra = ["async", "{name}"]'
        )
        with pytest.raises(ConfigError, match=r"provides-extra\[1\].*valid extra name"):
            read_pyproject_config(path, discover_workspace=False)

    def test_overlapping_entries_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages."foo <= 2"]\nprovides-extra = ["a"]\n'
            '[tool.nab.packages."foo >= 1"]\nprovides-extra = ["b"]\n',
        )
        with pytest.raises(ConfigError, match="overlapping versions"):
            read_pyproject_config(path, discover_workspace=False)


class TestPackageMetadataBundle:
    """All three metadata fields sit together on one entry (uv parity)."""

    def test_full_bundle_parses(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab.packages.flask]\n"
            'dependencies = ["werkzeug>=0.14", "click>=5.1 ; extra == \'dotenv\'"]\n'
            'requires-python = ">=3.6"\n'
            'provides-extra = ["dotenv"]\n',
        )
        (override,) = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert [str(r) for r in override.dependencies or ()] == [
            "werkzeug>=0.14",
            'click>=5.1; extra == "dotenv"',
        ]
        assert override.requires_python == ">=3.6"
        assert override.provides_extra == ("dotenv",)

    def test_distinct_fields_do_not_overlap(self, tmp_path: Path) -> None:
        # Different metadata fields over overlapping ranges are legal: the
        # overlap check is per field, so deps on one range and
        # requires-python on another (overlapping) range coexist.
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages."foo <= 2"]\ndependencies = ["a"]\n'
            '[tool.nab.packages."foo >= 1"]\nrequires-python = ">=3.7"\n',
        )
        low, high = read_pyproject_config(
            path, discover_workspace=False
        ).package_overrides
        assert [str(r) for r in low.dependencies or ()] == ["a"]
        assert high.requires_python == ">=3.7"


@pytest.mark.parametrize("key", ["assume-consistent-metadata", "cache-built-metadata"])
class TestScopedMetadataBooleans:
    """The metadata options follow the global and scoped configuration rules."""

    @pytest.mark.parametrize("enabled", [True, False])
    def test_global_value_reaches_resolve_inputs(
        self, tmp_path: Path, key: str, enabled: bool
    ) -> None:
        path = write_pyproject(
            tmp_path,
            f"[tool.nab]\n{key} = {str(enabled).lower()}\n",
        )

        config = read_pyproject_config(path)

        assert getattr(config, key.replace("-", "_")) is enabled
        assert getattr(config.resolve_inputs(), key.replace("-", "_")) is enabled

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
        self, tmp_path: Path, key: str, surface: str, enabled: bool
    ) -> None:
        path = write_pyproject(
            tmp_path,
            surface + f"{key} = {str(enabled).lower()}\n",
        )

        config = read_pyproject_config(path)
        overrides = (
            tuple(config.index_overrides.values())
            if config.index_overrides
            else config.package_overrides
        )

        assert len(overrides) == 1
        assert getattr(overrides[0], key.replace("-", "_")) is enabled
        assert getattr(config, key.replace("-", "_")) is False

    @pytest.mark.parametrize(
        "surface",
        [
            "[tool.nab]\n",
            "[tool.nab.packages.widget]\n",
            '[[tool.nab.package-rules]]\nmatch = ["widget"]\n',
            "[tool.nab.index.pypi]\n",
        ],
    )
    def test_non_boolean_is_rejected(
        self, tmp_path: Path, key: str, surface: str
    ) -> None:
        path = write_pyproject(tmp_path, surface + f"{key} = 1\n")

        with pytest.raises(ConfigError, match=rf"{key}.*boolean"):
            read_pyproject_config(path)

    @pytest.mark.parametrize("right", ["true", "false"])
    def test_overlapping_assertions_are_rejected(
        self, tmp_path: Path, key: str, right: str
    ) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages."widget < 3"]\n'
            f"{key} = true\n"
            '[[tool.nab.package-rules]]\nmatch = ["widget >= 2"]\n'
            f"{key} = {right}\n",
        )

        with pytest.raises(ConfigError, match=rf"{key}.*overlapping versions"):
            read_pyproject_config(path)

    def test_disjoint_assertions_are_preserved(self, tmp_path: Path, key: str) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.packages."widget < 2"]\n'
            f"{key} = true\n"
            '[[tool.nab.package-rules]]\nmatch = ["widget >= 2"]\n'
            f"{key} = false\n",
        )

        overrides = read_pyproject_config(path).package_overrides

        assert [str(entry.requirement) for entry in overrides] == [
            "widget<2",
            "widget>=2",
        ]
        assert [getattr(entry, key.replace("-", "_")) for entry in overrides] == [
            True,
            False,
        ]
