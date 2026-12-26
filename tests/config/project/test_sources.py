from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from nab.config.model import (
    read_pyproject_config,
)
from nab_project.fetch.indexes import index_cache_floors
from nab_provider.errors import ConfigError
from nab_provider.index.config import (
    DEFAULT_INDEX_NAME,
    IndexConfig,
    SimpleSerialization,
)
from nab_provider.provider import (
    BuildPolicy,
    DistPolicy,
)
from nab_provider.sources.model import LocalSource, VcsSource
from nab_provider.sources.vcs_admission import VcsPolicy

from ..support import write_pyproject


class TestIndexes:
    def test_round_trip(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.indexes]]\n"
            'name = "pypi"\n'
            'url = "https://pypi.org/simple/"\n'
            "[[tool.nab.indexes]]\n"
            'name = "torch"\n'
            'url = "https://download.pytorch.org/whl/cpu"\n',
        )
        idxs = read_pyproject_config(path).indexes
        assert [i.name for i in idxs] == ["pypi", "torch"]
        assert idxs[1].url == "https://download.pytorch.org/whl/cpu"

    def test_default_when_omitted(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab]\n")
        idxs = read_pyproject_config(path).indexes
        assert len(idxs) == 1
        assert idxs[0].name == DEFAULT_INDEX_NAME

    def test_must_be_array(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nindexes = "x"\n')
        with pytest.raises(ConfigError, match="indexes must be an array"):
            read_pyproject_config(path)

    def test_empty_array_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab]\nindexes = []\n")
        with pytest.raises(ConfigError, match="indexes must contain at least one"):
            read_pyproject_config(path)

    def test_entry_must_be_table(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nindexes = ["nope"]\n')
        with pytest.raises(ConfigError, match="indexes\\[0\\] must be a table"):
            read_pyproject_config(path)

    def test_missing_keys(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[[tool.nab.indexes]]\nname = "pypi"\n')
        with pytest.raises(ConfigError, match="missing required key 'url'"):
            read_pyproject_config(path)

    def test_wrong_field_types(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[[tool.nab.indexes]]\nname = 1\nurl = 2\n")
        with pytest.raises(ConfigError, match="name and url must be strings"):
            read_pyproject_config(path)

    def test_duplicate_names_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.indexes]]\n"
            'name = "x"\n'
            'url = "https://a/"\n'
            "[[tool.nab.indexes]]\n"
            'name = "x"\n'
            'url = "https://b/"\n',
        )
        with pytest.raises(ConfigError, match="duplicate index name"):
            read_pyproject_config(path)

    def test_name_is_a_label_not_a_package_name(self, tmp_path: Path) -> None:
        # Index names label repositories, so the package-name rule does not apply.
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.indexes]]\nname = "my index"\nurl = "https://a/"\n',
        )
        assert [i.name for i in read_pyproject_config(path).indexes] == ["my index"]

    def test_unknown_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.indexes]]\nname = "x"\nurl = "https://a/"\nbogus = 1\n',
        )
        with pytest.raises(
            ConfigError,
            match=re.escape("expected ['name', 'serialization', 'url']"),
        ):
            read_pyproject_config(path)


class TestIndexSerialization:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("negotiate", SimpleSerialization.NEGOTIATE),
            ("json", SimpleSerialization.JSON),
            ("html", SimpleSerialization.HTML),
        ],
    )
    def test_each_value_parses(
        self, tmp_path: Path, value: str, expected: SimpleSerialization
    ) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.indexes]]\n"
            'name = "x"\n'
            'url = "https://a/simple/"\n'
            f'serialization = "{value}"\n',
        )
        assert read_pyproject_config(path).indexes[0].serialization is expected

    def test_omitted_key_negotiates(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.indexes]]\nname = "x"\nurl = "https://a/simple/"\n',
        )
        idx = read_pyproject_config(path).indexes[0]
        assert idx.serialization is SimpleSerialization.NEGOTIATE

    def test_unknown_value_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.indexes]]\n"
            'name = "x"\n'
            'url = "https://a/simple/"\n'
            'serialization = "xml"\n',
        )
        with pytest.raises(
            ConfigError, match=r"indexes\[0\]\.serialization must be one of"
        ):
            read_pyproject_config(path)

    def test_non_string_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.indexes]]\n"
            'name = "x"\n'
            'url = "https://a/simple/"\n'
            "serialization = 1\n",
        )
        with pytest.raises(ConfigError, match="must be a string, got int"):
            read_pyproject_config(path)

    @pytest.mark.parametrize("url", ["file:/x", "file://localhost/x", "file:///x"])
    def test_rejected_on_a_file_index(self, tmp_path: Path, url: str) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.indexes]]\n"
            'name = "local"\n'
            f'url = "{url}"\n'
            'serialization = "html"\n',
        )
        with pytest.raises(
            ConfigError, match="not settable on a file:// index"
        ) as caught:
            read_pyproject_config(path)
        assert "index 'local'" in str(caught.value)

    def test_rejected_on_a_file_index_even_when_default(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.indexes]]\n"
            'name = "local"\n'
            'url = "file:///x"\n'
            'serialization = "negotiate"\n',
        )
        with pytest.raises(ConfigError, match="not settable on a file:// index"):
            read_pyproject_config(path)

    def test_accepted_on_an_unparseable_authority(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.indexes]]\n"
            'name = "bad"\n'
            'url = "https://[::1/simple/"\n'
            'serialization = "json"\n',
        )
        idx = read_pyproject_config(path).indexes[0]
        assert idx.serialization is SimpleSerialization.JSON

    def test_positional_construction_still_defaults(self) -> None:
        positional = IndexConfig("pypi", "https://pypi.org/simple/")
        keyword = IndexConfig(name="pypi", url="https://pypi.org/simple/")
        assert positional == keyword
        assert hash(positional) == hash(keyword)
        assert positional.serialization is SimpleSerialization.NEGOTIATE


class TestVcs:
    def test_full_round_trip(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab.vcs]\n"
            'policy = "allow"\n'
            'allowed-schemes = ["git+https"]\n'
            'allowed-repos = ["github.com/me/x"]\n'
            "require-pin = false\n",
        )
        vcs = read_pyproject_config(path).vcs
        assert vcs.policy is VcsPolicy.ALLOW
        assert vcs.allowed_schemes == frozenset({"git+https"})
        assert vcs.allowed_repos == ("github.com/me/x",)
        assert vcs.require_pin is False

    def test_default_declared(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab.vcs]\n")
        vcs = read_pyproject_config(path).vcs
        assert vcs.policy is VcsPolicy.DECLARED
        assert vcs.require_pin is True

    def test_must_be_table(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nvcs = "x"\n')
        with pytest.raises(ConfigError, match="vcs must be a table"):
            read_pyproject_config(path)

    def test_unknown_key(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab.vcs]\nbogus = "1"\n')
        with pytest.raises(ConfigError, match="vcs has unknown keys"):
            read_pyproject_config(path)

    def test_require_pin_must_be_bool(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab.vcs]\nrequire-pin = "yes"\n')
        with pytest.raises(ConfigError, match=r"vcs\.require-pin must be a boolean"):
            read_pyproject_config(path)

    def test_unknown_scheme_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.vcs]\npolicy = "allow"\nallowed-schemes = ["git+htps"]\n',
        )
        with pytest.raises(
            ConfigError,
            match=r"vcs.allowed-schemes has unknown entries: \['git\+htps'\]",
        ):
            read_pyproject_config(path)

    def test_unparseable_allowed_repo_rejected(self, tmp_path: Path) -> None:
        """A malformed entry fails the read even behind a well-formed one."""
        path = write_pyproject(
            tmp_path,
            "[tool.nab.vcs]\n"
            'policy = "allow"\n'
            'allowed-schemes = ["git+https"]\n'
            'allowed-repos = ["https://github.com/org/repo",'
            ' "https://[2001:db8::1:7999/org/repo"]\n',
        )
        with pytest.raises(
            ConfigError,
            match=r"vcs\.allowed-repos\[1\] does not parse as a repository URL",
        ):
            read_pyproject_config(path)

    def test_bracketed_ipv6_allowed_repo_accepted(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.vcs]\nallowed-repos = ["https://[2001:db8::1]:7999/org/repo"]\n',
        )
        vcs = read_pyproject_config(path).vcs
        assert vcs.allowed_repos == ("https://[2001:db8::1]:7999/org/repo",)


class TestLocalSources:
    def test_relative_path_resolved_against_pyproject(self, tmp_path: Path) -> None:
        sibling = tmp_path.parent / "my-fork"
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.local-sources]]\nname = "my-fork"\npath = "../my-fork"\n',
        )
        srcs = read_pyproject_config(path).local_sources
        assert srcs == (LocalSource(name="my-fork", path=str(sibling.resolve())),)

    def test_relative_path_base_is_symlink_dir(self, tmp_path: Path) -> None:
        # A relative local-sources path resolves against the symlink's own
        # directory, not the symlink target's directory.
        target_dir = tmp_path / "real"
        target_dir.mkdir()
        link_dir = tmp_path / "link_dir"
        link_dir.mkdir()
        real_pyproject = target_dir / "pyproject.toml"
        real_pyproject.write_text(
            '[[tool.nab.local-sources]]\nname = "foo"\npath = "./libs/foo"\n'
        )
        link_pyproject = link_dir / "pyproject.toml"
        link_pyproject.symlink_to(real_pyproject)
        srcs = read_pyproject_config(
            link_pyproject, discover_workspace=False
        ).local_sources
        assert srcs == (
            LocalSource(name="foo", path=str((link_dir / "libs" / "foo").resolve())),
        )

    def test_absolute_path_unchanged(self, tmp_path: Path) -> None:
        abs_dir = tmp_path / "abs-fork"
        abs_dir.mkdir()
        # POSIX form avoids ``\U`` escapes in the TOML on Windows.
        path = write_pyproject(
            tmp_path,
            f'[[tool.nab.local-sources]]\nname = "abs-fork"\n'
            f'path = "{abs_dir.as_posix()}"\n',
        )
        srcs = read_pyproject_config(path).local_sources
        assert srcs == (LocalSource(name="abs-fork", path=str(abs_dir.resolve())),)

    def test_must_be_array(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nlocal-sources = "x"\n')
        with pytest.raises(ConfigError, match="local-sources must be an array"):
            read_pyproject_config(path)

    def test_entry_must_be_table(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nlocal-sources = ["x"]\n')
        with pytest.raises(ConfigError, match="local-sources\\[0\\] must be a table"):
            read_pyproject_config(path)

    def test_missing_keys(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[[tool.nab.local-sources]]\nname = "x"\n')
        with pytest.raises(ConfigError, match="missing required key 'path'"):
            read_pyproject_config(path)

    def test_field_types(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, "[[tool.nab.local-sources]]\nname = 1\npath = 2\n"
        )
        with pytest.raises(ConfigError, match="name and path must be strings"):
            read_pyproject_config(path)

    def test_editable_defaults_false(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.local-sources]]\nname = "x"\npath = "../x"\n',
        )
        srcs = read_pyproject_config(path).local_sources
        assert srcs[0].editable is False

    def test_editable_parsed(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.local-sources]]\nname = "x"\npath = "../x"\neditable = true\n',
        )
        srcs = read_pyproject_config(path).local_sources
        assert srcs[0].editable is True

    def test_editable_must_be_bool(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.local-sources]]\nname = "x"\npath = "../x"\neditable = "y"\n',
        )
        with pytest.raises(ConfigError, match="editable must be a boolean"):
            read_pyproject_config(path)

    def test_subdirectory_defaults_none(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.local-sources]]\nname = "x"\npath = "../x"\n',
        )
        srcs = read_pyproject_config(path).local_sources
        assert srcs[0].subdirectory is None

    def test_subdirectory_parsed(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.local-sources]]\n"
            'name = "x"\npath = "../x"\nsubdirectory = "pkg/lib"\n',
        )
        srcs = read_pyproject_config(path).local_sources
        assert srcs[0].subdirectory == "pkg/lib"

    def test_subdirectory_must_be_string(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.local-sources]]\nname = "x"\npath = "../x"\nsubdirectory = 1\n',
        )
        with pytest.raises(ConfigError, match="subdirectory must be a string"):
            read_pyproject_config(path)

    def test_subdirectory_parent_escape_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.local-sources]]\n"
            'name = "x"\npath = "../x"\nsubdirectory = "../../../../etc"\n',
        )
        with pytest.raises(ConfigError, match="escapes the source tree"):
            read_pyproject_config(path)

    def test_subdirectory_absolute_escape_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.local-sources]]\n"
            'name = "x"\npath = "../x"\nsubdirectory = "/etc/secrets"\n',
        )
        with pytest.raises(ConfigError, match="escapes the source tree"):
            read_pyproject_config(path)

    @pytest.mark.parametrize(
        "subdirectory", ["../source-root/demo", r"..\source-root\demo"]
    )
    def test_subdirectory_source_root_named_parent_escape_rejected(
        self, tmp_path: Path, subdirectory: str
    ) -> None:
        path = write_pyproject(
            tmp_path,
            "[[tool.nab.local-sources]]\n"
            'name = "x"\npath = "../x"\n'
            f"subdirectory = '{subdirectory}'\n",
        )
        with pytest.raises(ConfigError, match="escapes the source tree"):
            read_pyproject_config(path)

    def test_path_through_a_symlink_loop_parses(self, tmp_path: Path) -> None:
        """A loop is a bad tree, not a bad config, so parsing accepts it."""
        (tmp_path / "loop").symlink_to("loop")
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.local-sources]]\nname = "x"\npath = "loop"\n',
        )
        srcs = read_pyproject_config(path).local_sources
        assert srcs[0].path == str(tmp_path.resolve() / "loop")

    def test_unknown_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.local-sources]]\nname = "x"\npath = "../x"\nbogus = 1\n',
        )
        with pytest.raises(ConfigError, match=r"local-sources\[0\] has unknown keys"):
            read_pyproject_config(path)

    def test_path_with_nul_rejected(self, tmp_path: Path) -> None:
        # An embedded NUL is valid TOML, so the parser hands it through.
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.local-sources]]\nname = "x"\npath = "../\\u0000x"\n',
        )
        with pytest.raises(ConfigError, match="is not a usable filesystem path"):
            read_pyproject_config(path)

    def test_duplicate_canonical_name_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.local-sources]]\nname = "Foo-Bar"\npath = "../a"\n'
            '[[tool.nab.local-sources]]\nname = "foo_bar"\npath = "../b"\n',
        )
        with pytest.raises(ConfigError, match="duplicate canonical name"):
            read_pyproject_config(path)

    @pytest.mark.parametrize(
        "name", ["", "my pkg", "mypkg ", " mypkg", "my!pkg", "my/pkg"]
    )
    def test_invalid_name_rejected(self, tmp_path: Path, name: str) -> None:
        path = write_pyproject(
            tmp_path,
            f'[[tool.nab.local-sources]]\nname = "{name}"\npath = "../a"\n',
        )
        with pytest.raises(ConfigError, match="is not a valid package name"):
            read_pyproject_config(path)

    def test_name_needing_canonicalisation_accepted(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.local-sources]]\nname = "My_Fork"\npath = "../a"\n',
        )
        (source,) = read_pyproject_config(path).local_sources
        assert source.name == "My_Fork"


@pytest.mark.parametrize(
    ("table", "declaration"),
    [
        ("local-sources", 'path="./pkg"'),
        ("vcs-sources", 'url="git+https://example.com/pkg.git@main"'),
        (
            "archive-sources",
            'url="https://example.com/pkg.tar.gz#sha256=' + "a" * 64 + '"',
        ),
    ],
)
def test_declared_source_metadata_cache_setting(
    tmp_path: Path, table: str, declaration: str
) -> None:
    setting = f'[[tool.nab.{table}]]\nname="pkg"\n{declaration}\ncache-built-metadata='
    path = write_pyproject(tmp_path, setting + "true\n")
    config = read_pyproject_config(path)
    [source] = (*config.local_sources, *config.vcs_sources, *config.archive_sources)
    assert source.cache_built_metadata

    path = write_pyproject(tmp_path, setting + '"yes"\n')
    with pytest.raises(ConfigError, match="cache-built-metadata must be a boolean"):
        read_pyproject_config(path)


class TestVcsSources:
    def test_round_trip(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.vcs]\npolicy = "allow"\n'
            "[[tool.nab.vcs-sources]]\n"
            'name = "my-fork"\n'
            'url = "git+https://github.com/me/x.git@abc"\n',
        )
        srcs = read_pyproject_config(path).vcs_sources
        assert srcs == (
            VcsSource(name="my-fork", url="git+https://github.com/me/x.git@abc"),
        )

    def test_declared_under_block_policy_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.vcs]\npolicy = "block"\n'
            '[[tool.nab.vcs-sources]]\nname = "pkg"\n'
            'url = "git+https://github.com/org/pkg.git@abc"\n',
        )
        with pytest.raises(
            ConfigError, match=r'\[tool\.nab\.vcs\]\.policy = "declared"'
        ):
            read_pyproject_config(path)

    def test_nab_toml_sources_under_block_named_at_top_level(
        self, tmp_path: Path
    ) -> None:
        """The error names top-level keys when nab.toml declares the sources."""
        path = write_pyproject(tmp_path, '[project]\nname = "x"\nversion = "0"\n')
        nab_toml = tmp_path / "nab.toml"
        sources = (
            '[[vcs-sources]]\nname = "pkg"\n'
            'url = "git+https://github.com/org/pkg.git@abc"\n'
        )
        nab_toml.write_text(sources + '[vcs]\npolicy = "block"\n', encoding="utf-8")

        with pytest.raises(ConfigError) as excinfo:
            read_pyproject_config(path, discover_workspace=False)

        message = str(excinfo.value)
        assert "[[vcs-sources]] is declared" in message
        assert '[vcs].policy = "declared"' in message
        assert "tool.nab" not in message

        nab_toml.write_text(sources + '[vcs]\npolicy = "allow"\n', encoding="utf-8")
        config = read_pyproject_config(path, discover_workspace=False)
        assert config.vcs_sources == (
            VcsSource(name="pkg", url="git+https://github.com/org/pkg.git@abc"),
        )

    def test_policy_named_in_the_file_that_set_it(self, tmp_path: Path) -> None:
        """The policy's source file owns the repair.

        Both project files sit at the same precedence rank, so writing the
        policy into nab.toml as well would conflict rather than override.
        """
        pyproject = '[project]\nname = "x"\nversion = "0"\n[tool.nab.vcs]\npolicy = '
        path = write_pyproject(tmp_path, pyproject + '"block"\n')
        (tmp_path / "nab.toml").write_text(
            '[[vcs-sources]]\nname = "pkg"\n'
            'url = "git+https://github.com/org/pkg.git@abc"\n',
            encoding="utf-8",
        )

        with pytest.raises(ConfigError) as excinfo:
            read_pyproject_config(path, discover_workspace=False)

        message = str(excinfo.value)
        assert "[[vcs-sources]] is declared" in message
        assert '[tool.nab.vcs].policy = "declared"' in message

        write_pyproject(tmp_path, pyproject + '"allow"\n')
        config = read_pyproject_config(path, discover_workspace=False)
        assert config.vcs.policy is VcsPolicy.ALLOW

    def test_must_be_array(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nvcs-sources = "x"\n')
        with pytest.raises(ConfigError, match="vcs-sources must be an array"):
            read_pyproject_config(path)

    def test_entry_must_be_table(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nvcs-sources = ["x"]\n')
        with pytest.raises(ConfigError, match="vcs-sources\\[0\\] must be a table"):
            read_pyproject_config(path)

    def test_missing_keys(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[[tool.nab.vcs-sources]]\nname = "x"\n')
        with pytest.raises(ConfigError, match="missing required key 'url'"):
            read_pyproject_config(path)

    def test_field_types(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, "[[tool.nab.vcs-sources]]\nname = 1\nurl = 2\n"
        )
        with pytest.raises(ConfigError, match="name and url must be strings"):
            read_pyproject_config(path)

    def test_unknown_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.vcs-sources]]\nname = "x"\nurl = "git+https://h/x@a"\nbogus = 1\n',
        )
        with pytest.raises(ConfigError, match=r"vcs-sources\[0\] has unknown keys"):
            read_pyproject_config(path)

    def test_duplicate_canonical_name_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.vcs-sources]]\nname = "Foo-Bar"\n'
            'url = "git+https://github.com/me/a.git@abc"\n'
            '[[tool.nab.vcs-sources]]\nname = "foo_bar"\n'
            'url = "git+https://github.com/me/b.git@def"\n',
        )
        with pytest.raises(ConfigError, match="duplicate canonical name"):
            read_pyproject_config(path)

    def test_invalid_name_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab.vcs]\npolicy = "allow"\n'
            '[[tool.nab.vcs-sources]]\nname = "my pkg"\n'
            'url = "git+https://github.com/me/x.git@abc"\n',
        )
        with pytest.raises(ConfigError, match="is not a valid package name"):
            read_pyproject_config(path)

    def test_canonical_name_collides_with_local_source(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.local-sources]]\nname = "Foo-Bar"\npath = "../a"\n'
            '[[tool.nab.vcs-sources]]\nname = "foo_bar"\n'
            'url = "git+https://github.com/me/b.git@abc"\n',
        )
        with pytest.raises(ConfigError, match="duplicate canonical name"):
            read_pyproject_config(path)

    def test_duplicate_name_message_names_no_table(self, tmp_path: Path) -> None:
        """The three key names read the same in both project files."""
        path = write_pyproject(tmp_path, '[project]\nname = "x"\nversion = "0"\n')
        (tmp_path / "nab.toml").write_text(
            '[[local-sources]]\nname = "Foo-Bar"\npath = "../a"\n'
            '[[vcs-sources]]\nname = "foo_bar"\n'
            'url = "git+https://github.com/me/b.git@abc"\n',
            encoding="utf-8",
        )

        with pytest.raises(ConfigError) as excinfo:
            read_pyproject_config(path, discover_workspace=False)

        message = str(excinfo.value)
        assert "local-sources/vcs-sources/archive-sources declare" in message
        assert "tool.nab" not in message


class TestArchiveSources:
    _URL = "https://ex.com/foo-1.0.tar.gz#sha256=" + "e" * 64

    def test_round_trip(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            f'[[tool.nab.archive-sources]]\nname = "foo"\nurl = "{self._URL}"\n',
        )
        (source,) = read_pyproject_config(path).archive_sources
        assert source.name == "foo"
        assert source.url == self._URL

    def test_invalid_name_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            f'[[tool.nab.archive-sources]]\nname = "my pkg"\nurl = "{self._URL}"\n',
        )
        with pytest.raises(ConfigError, match="is not a valid package name"):
            read_pyproject_config(path)

    def test_must_be_array(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\narchive-sources = "x"\n')
        with pytest.raises(ConfigError, match="archive-sources must be an array"):
            read_pyproject_config(path)

    def test_entry_must_be_table(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\narchive-sources = ["x"]\n')
        with pytest.raises(ConfigError, match=r"archive-sources\[0\] must be a table"):
            read_pyproject_config(path)

    def test_missing_keys(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[[tool.nab.archive-sources]]\nname = "x"\n')
        with pytest.raises(ConfigError, match="missing required key 'url'"):
            read_pyproject_config(path)

    def test_field_types(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, "[[tool.nab.archive-sources]]\nname = 1\nurl = 2\n"
        )
        with pytest.raises(ConfigError, match="name and url must be strings"):
            read_pyproject_config(path)

    def test_unknown_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            f'[[tool.nab.archive-sources]]\nname = "x"\nurl = "{self._URL}"\nbogus = 1\n',
        )
        with pytest.raises(ConfigError, match=r"archive-sources\[0\] has unknown keys"):
            read_pyproject_config(path)

    def test_no_hash_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.archive-sources]]\nname = "x"\n'
            'url = "https://ex.com/foo-1.0.tar.gz"\n',
        )
        with pytest.raises(ConfigError, match="has no hash"):
            read_pyproject_config(path)

    def test_empty_digest_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.archive-sources]]\nname = "x"\n'
            'url = "https://ex.com/foo-1.0.tar.gz#sha256="\n',
        )
        with pytest.raises(ConfigError, match="has no hash"):
            read_pyproject_config(path)

    def test_non_hex_digest_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.archive-sources]]\nname = "x"\n'
            'url = "https://ex.com/foo-1.0.tar.gz#sha256=not-a-digest"\n',
        )
        with pytest.raises(ConfigError, match="is not hexadecimal"):
            read_pyproject_config(path)

    def test_non_targz_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.archive-sources]]\nname = "x"\n'
            'url = "https://ex.com/foo-1.0.whl#sha256=' + "e" * 64 + '"\n',
        )
        with pytest.raises(ConfigError, match=r"not a \.tar\.gz archive"):
            read_pyproject_config(path)

    def test_malformed_fragment_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.archive-sources]]\nname = "x"\n'
            'url = "https://ex.com/foo-1.0.tar.gz#egg=foo"\n',
        )
        with pytest.raises(ConfigError, match="unknown archive URL fragment"):
            read_pyproject_config(path)

    @pytest.mark.parametrize(
        "url",
        [
            "https://[::1/foo-1.0.tar.gz",
            "https://ex.com]/foo-1.0.tar.gz",
            "https://exa\N{ACCOUNT OF}mple.com/foo-1.0.tar.gz",
        ],
    )
    def test_malformed_authority_rejected(self, tmp_path: Path, url: str) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.archive-sources]]\nname = "x"\n'
            f'url = "{url}#sha256=' + "e" * 64 + '"\n',
        )
        with pytest.raises(
            ConfigError, match=r"archive-sources\[0\] url .* does not parse"
        ):
            read_pyproject_config(path)

    def test_bracketed_ipv6_authority_accepted(self, tmp_path: Path) -> None:
        url = "https://[2001:db8::1]/foo-1.0.tar.gz#sha256=" + "e" * 64
        path = write_pyproject(
            tmp_path,
            f'[[tool.nab.archive-sources]]\nname = "x"\nurl = "{url}"\n',
        )
        (source,) = read_pyproject_config(path).archive_sources
        assert source.url == url

    def test_duplicate_collides_with_vcs_source(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[[tool.nab.vcs-sources]]\nname = "Foo-Bar"\n'
            'url = "git+https://github.com/me/b.git@abc"\n'
            f'[[tool.nab.archive-sources]]\nname = "foo_bar"\nurl = "{self._URL}"\n',
        )
        with pytest.raises(ConfigError, match="duplicate canonical name"):
            read_pyproject_config(path)


class TestIndexOverrides:
    """``[tool.nab.index.<name>]`` parses into a name-keyed policy map."""

    def _two_indexes(self) -> str:
        return (
            "[[tool.nab.indexes]]\n"
            'name = "pypi"\n'
            'url = "https://pypi.org/simple/"\n'
            "[[tool.nab.indexes]]\n"
            'name = "internal"\n'
            'url = "https://pkgs.example.com/simple/"\n'
        )

    @pytest.mark.parametrize("enabled", [False, True])
    def test_allow_zip_sdists_keeps_false(self, tmp_path: Path, enabled: bool) -> None:
        path = write_pyproject(
            tmp_path,
            f"[tool.nab.index.pypi]\nallow-zip-sdists = {str(enabled).lower()}\n",
        )
        override = read_pyproject_config(path).index_overrides["pypi"]

        assert override.allow_zip_sdists is enabled

    @pytest.mark.parametrize("value", ['"yes"', "1", "[]"])
    def test_allow_zip_sdists_rejects_non_boolean(
        self, tmp_path: Path, value: str
    ) -> None:
        path = write_pyproject(
            tmp_path, f"[tool.nab.index.pypi]\nallow-zip-sdists = {value}\n"
        )
        with pytest.raises(ConfigError, match="allow-zip-sdists must be a boolean"):
            read_pyproject_config(path)

    def test_dist_policy(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            self._two_indexes()
            + '[tool.nab.index.internal]\ndist-policy = "wheel-only"\n',
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert config.index_overrides["internal"].dist_policy is DistPolicy.WHEEL_ONLY

    def test_inline_form(self, tmp_path: Path) -> None:
        # The inline map form parses to the same dict as the header form.
        path = write_pyproject(
            tmp_path,
            self._two_indexes()
            + '[tool.nab.index]\ninternal = { dist-policy = "wheel-only" }\n',
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert config.index_overrides["internal"].dist_policy is DistPolicy.WHEEL_ONLY

    def test_full_body(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            self._two_indexes() + "[tool.nab.index.internal]\n"
            'build-policy = "build-remote"\n'
            'uploaded-prior-to = "2026-05-01T00:00:00Z"\n'
            'dist-policy = { policy = "sdist-only", trust-unverified-deps = true }\n',
        )
        override = read_pyproject_config(
            path, discover_workspace=False
        ).index_overrides["internal"]
        assert override.build_policy is BuildPolicy.BUILD_REMOTE
        assert override.uploaded_prior_to == datetime(2026, 5, 1, tzinfo=timezone.utc)
        assert override.dist_policy is DistPolicy.SDIST_ONLY
        assert override.dist_trust_unverified_deps is True

    def test_uploaded_prior_to_false_disables(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            self._two_indexes()
            + "[tool.nab.index.internal]\nuploaded-prior-to = false\n",
        )
        override = read_pyproject_config(
            path, discover_workspace=False
        ).index_overrides["internal"]
        assert override.uploaded_prior_to is None
        assert override.uploaded_prior_to_disabled is True

    def test_unknown_index_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab.index.nope]\ndist-policy = "wheel-only"\n'
        )
        with pytest.raises(ConfigError, match="names undeclared index"):
            read_pyproject_config(path, discover_workspace=False)

    def test_must_be_table(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nindex = "x"\n')
        with pytest.raises(ConfigError, match="must be a table keyed by index name"):
            read_pyproject_config(path, discover_workspace=False)

    def test_body_must_be_table(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, self._two_indexes() + "[tool.nab.index]\ninternal = 1\n"
        )
        with pytest.raises(ConfigError, match=r"index\.internal must be a table"):
            read_pyproject_config(path, discover_workspace=False)

    def test_no_routing_key(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            self._two_indexes() + '[tool.nab.index.internal]\nindex = "pypi"\n',
        )
        with pytest.raises(ConfigError, match="unknown override key"):
            read_pyproject_config(path, discover_workspace=False)

    def test_must_set_a_body(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, self._two_indexes() + "[tool.nab.index.internal]\n"
        )
        with pytest.raises(ConfigError, match="sets no policy"):
            read_pyproject_config(path, discover_workspace=False)

    def test_deferred_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            self._two_indexes() + '[tool.nab.index.internal]\nmarker = "x"\n',
        )
        with pytest.raises(ConfigError, match="are not supported"):
            read_pyproject_config(path, discover_workspace=False)

    def test_metadata_key_rejected_without_flat_advice(self, tmp_path: Path) -> None:
        # The flat body keys are rejected here too, so the nested ``metadata``
        # table drops the package surface's flat-body hint.
        path = write_pyproject(
            tmp_path,
            self._two_indexes()
            + '[tool.nab.index.internal]\nmetadata = { requires-python = ">=3.6" }\n',
        )
        with pytest.raises(ConfigError, match="are not supported") as excinfo:
            read_pyproject_config(path, discover_workspace=False)
        assert "flat body keys" not in str(excinfo.value)

    def test_assume_fresh_seconds(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            self._two_indexes()
            + "[tool.nab.index.internal]\nassume-fresh-seconds = 3600\n",
        )
        override = read_pyproject_config(
            path, discover_workspace=False
        ).index_overrides["internal"]
        assert override.assume_fresh_seconds == 3600

    @pytest.mark.parametrize("enabled", [True, False])
    def test_cache_built_metadata(self, tmp_path: Path, *, enabled: bool) -> None:
        path = write_pyproject(
            tmp_path,
            self._two_indexes()
            + f"[tool.nab.index.internal]\ncache-built-metadata = {str(enabled).lower()}\n",
        )

        cfg = read_pyproject_config(path, discover_workspace=False)
        assert cfg.index_overrides["internal"].cache_built_metadata is enabled

    def test_assume_fresh_seconds_zero_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            self._two_indexes()
            + "[tool.nab.index.internal]\nassume-fresh-seconds = 0\n",
        )
        with pytest.raises(ConfigError, match=r"index\.internal\.assume-fresh-seconds"):
            read_pyproject_config(path, discover_workspace=False)

    def test_assume_fresh_seconds_negative_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            self._two_indexes()
            + "[tool.nab.index.internal]\nassume-fresh-seconds = -5\n",
        )
        with pytest.raises(ConfigError, match=r"index\.internal\.assume-fresh-seconds"):
            read_pyproject_config(path, discover_workspace=False)

    def test_assume_fresh_seconds_string_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            self._two_indexes()
            + '[tool.nab.index.internal]\nassume-fresh-seconds = "soon"\n',
        )
        with pytest.raises(ConfigError, match=r"index\.internal\.assume-fresh-seconds"):
            read_pyproject_config(path, discover_workspace=False)

    def test_assume_fresh_seconds_float_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            self._two_indexes()
            + "[tool.nab.index.internal]\nassume-fresh-seconds = 3.5\n",
        )
        with pytest.raises(ConfigError, match=r"index\.internal\.assume-fresh-seconds"):
            read_pyproject_config(path, discover_workspace=False)

    def test_assume_fresh_seconds_boolean_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            self._two_indexes()
            + "[tool.nab.index.internal]\nassume-fresh-seconds = true\n",
        )
        with pytest.raises(ConfigError, match=r"index\.internal\.assume-fresh-seconds"):
            read_pyproject_config(path, discover_workspace=False)

    def test_assume_fresh_seconds_rejected_on_package_surface(
        self, tmp_path: Path
    ) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab.packages.numpy]\nassume-fresh-seconds = 60\n",
        )
        with pytest.raises(ConfigError, match="unknown override key"):
            read_pyproject_config(path, discover_workspace=False)


class TestIndexCacheFloorsProjection:
    def _two_indexes(self) -> str:
        return (
            "[[tool.nab.indexes]]\n"
            'name = "pypi"\n'
            'url = "https://pypi.org/simple/"\n'
            "[[tool.nab.indexes]]\n"
            'name = "internal"\n'
            'url = "https://pkgs.example.com/simple/"\n'
        )

    def test_projects_only_setters(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            self._two_indexes()
            + "[tool.nab.index.internal]\nassume-fresh-seconds = 120\n"
            + '[tool.nab.index.pypi]\ndist-policy = "wheel-only"\n',
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert index_cache_floors(config.resolve_inputs()) == {"internal": 120}

    def test_empty_when_none_set(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            self._two_indexes() + '[tool.nab.index.pypi]\ndist-policy = "wheel-only"\n',
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert index_cache_floors(config.resolve_inputs()) == {}
