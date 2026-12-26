"""Tests for the workspace discovery helpers."""

from __future__ import annotations

import errno
import logging
import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from packaging.requirements import Requirement

from nab_candidates.records import replace_record
from nab_project import toml_io
from nab_project.inputs import ResolveInputs
from nab_project.project_input.plan import (
    complete_project_requirements,
    plan_project_inputs,
)
from nab_project.project_input.workspace import (
    WorkspaceConfig,
    WorkspaceDiscoveryError,
    discover_workspace_root,
    merge_workspace_local_sources,
    read_workspace_config,
    read_workspace_members,
    workspace_document,
    workspace_local_sources,
)
from nab_provider.sources.model import LocalSource
from nab_provider.targets.model import ResolveTarget


def test_workspace_uses_supplied_member_names_and_reads_other_members(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    _write(root / "lib/pyproject.toml", '[project]\nname = "lib"\n')
    documents = {root / "app/pyproject.toml": {"project": {"name": "app"}}}

    sources = workspace_local_sources(
        ["app", "lib"], root_dir=root, declared_in="workspace", documents=documents
    )

    assert [source.name for source in sources] == ["app", "lib"]


def test_workspace_config_preserves_literal_members_when_copied() -> None:
    members = ("packages/*", "../shared", ".", "pkg_foo")
    config = WorkspaceConfig(members)

    assert config.members == members
    assert replace_record(config) == config
    assert replace_record(config, members=("other",)).members == ("other",)


def _write(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _deny_open(target: Path) -> AbstractContextManager[Any]:
    """Patch ``Path.open`` to refuse ``target`` and pass everything else through."""
    real = Path.open

    def opener(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == target:
            raise PermissionError(errno.EACCES, "Permission denied", str(target))
        return real(self, *args, **kwargs)

    return patch.object(Path, "open", opener)


class TestDiscoverWorkspaceRoot:
    def test_already_checked_member_can_use_a_workspace_beside_it(
        self, tmp_path: Path
    ) -> None:
        member = _write(tmp_path / "pyproject.toml", "[tool.nab.workspace]\n")
        sibling = _write(tmp_path / "nab.toml", "[workspace]\n")

        assert discover_workspace_root(member, include_member=False) == sibling

    def test_walks_up_to_root_with_workspace_table(self, tmp_path: Path) -> None:
        root = tmp_path / "ws"
        _write(
            root / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\nmembers = []\n",
        )
        member = _write(
            root / "pkg" / "pyproject.toml",
            '[project]\nname = "pkg"\nversion = "0"\n',
        )
        assert discover_workspace_root(member) == (root / "pyproject.toml")

    def test_returns_input_when_input_is_workspace_root(self, tmp_path: Path) -> None:
        root_pyproject = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\nmembers = []\n",
        )
        assert discover_workspace_root(root_pyproject) == root_pyproject

    def test_returns_none_when_no_ancestor_has_workspace_table(
        self, tmp_path: Path
    ) -> None:
        # A standalone pyproject with no workspace ancestor.
        member = _write(
            tmp_path / "pkg" / "pyproject.toml",
            '[project]\nname = "pkg"\nversion = "0"\n',
        )
        assert discover_workspace_root(member) is None

    def test_skips_unparsable_intermediate_pyprojects(self, tmp_path: Path) -> None:
        # A malformed sibling pyproject between member and root must not
        # block discovery.
        _write(
            tmp_path / "ws" / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\nmembers = []\n",
        )
        _write(
            tmp_path / "ws" / "broken" / "pyproject.toml",
            "this is not valid TOML [[[",
        )
        member = _write(
            tmp_path / "ws" / "broken" / "pkg" / "pyproject.toml",
            '[project]\nname = "pkg"\nversion = "0"\n',
        )
        assert discover_workspace_root(member) == (tmp_path / "ws" / "pyproject.toml")

    def test_skips_non_utf8_intermediate_pyprojects(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "ws" / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\nmembers = []\n",
        )
        broken = tmp_path / "ws" / "broken" / "pyproject.toml"
        broken.parent.mkdir(parents=True)
        broken.write_bytes(b'[project]\nname = "\xe9"\n')
        member = _write(
            tmp_path / "ws" / "broken" / "pkg" / "pyproject.toml",
            '[project]\nname = "pkg"\nversion = "0"\n',
        )
        assert discover_workspace_root(member) == (tmp_path / "ws" / "pyproject.toml")

    def test_skips_oversized_integer_intermediate_pyprojects(
        self, tmp_path: Path, oversized_integer: str
    ) -> None:
        _write(
            tmp_path / "ws" / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\nmembers = []\n",
        )
        _write(
            tmp_path / "ws" / "broken" / "pyproject.toml",
            f"[tool.other]\ncount = {oversized_integer}\n",
        )
        member = _write(
            tmp_path / "ws" / "broken" / "pkg" / "pyproject.toml",
            '[project]\nname = "pkg"\nversion = "0"\n',
        )
        assert discover_workspace_root(member) == (tmp_path / "ws" / "pyproject.toml")

    def test_walks_past_pyproject_without_workspace_table(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "outer" / "pyproject.toml",
            '[project]\nname = "outer"\nversion = "0"\n'
            "[tool.nab.workspace]\nmembers = []\n",
        )
        # Intermediate pyproject without [tool.nab.workspace]: walk
        # continues past it to the outer root.
        _write(
            tmp_path / "outer" / "inner" / "pyproject.toml",
            '[project]\nname = "inner"\nversion = "0"\n',
        )
        member = _write(
            tmp_path / "outer" / "inner" / "pkg" / "pyproject.toml",
            '[project]\nname = "pkg"\nversion = "0"\n',
        )
        assert discover_workspace_root(member) == (
            tmp_path / "outer" / "pyproject.toml"
        )

    def test_walks_past_non_table_tool(self, tmp_path: Path) -> None:
        # A non-table top-level ``tool`` must be skipped, not crash the walk.
        _write(
            tmp_path / "outer" / "pyproject.toml",
            '[project]\nname = "outer"\nversion = "0"\n'
            "[tool.nab.workspace]\nmembers = []\n",
        )
        _write(tmp_path / "outer" / "inner" / "pyproject.toml", 'tool = "oops"\n')
        member = _write(
            tmp_path / "outer" / "inner" / "pkg" / "pyproject.toml",
            '[project]\nname = "pkg"\nversion = "0"\n',
        )
        assert discover_workspace_root(member) == (
            tmp_path / "outer" / "pyproject.toml"
        )

    def test_walks_up_to_root_declaring_workspace_in_nab_toml(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "ws"
        _write(
            root / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n',
        )
        _write(root / "nab.toml", '[workspace]\nmembers = ["pkg"]\n')
        member = _write(
            root / "pkg" / "pyproject.toml",
            '[project]\nname = "pkg"\nversion = "0"\n',
        )
        assert discover_workspace_root(member) == (root / "nab.toml")

    def test_root_pyproject_workspace_wins_over_sibling_nab_toml(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "ws"
        _write(
            root / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\nmembers = []\n",
        )
        _write(root / "nab.toml", '[workspace]\nmembers = ["pkg"]\n')
        member = _write(
            root / "pkg" / "pyproject.toml",
            '[project]\nname = "pkg"\nversion = "0"\n',
        )
        assert discover_workspace_root(member) == (root / "pyproject.toml")

    def test_project_file_symlink_uses_the_workspace_containing_the_link(
        self, tmp_path: Path
    ) -> None:
        app_root = _write(
            tmp_path / "application" / "pyproject.toml",
            '[tool.nab.workspace]\nmembers=["member"]\n',
        )
        template = _write(
            tmp_path / "templates" / "shared.toml",
            '[project]\nname="member"\nversion="1"\n',
        )
        _write(tmp_path / "templates" / "nab.toml", "[workspace]\nmembers=[]\n")

        member = app_root.parent / "member" / "pyproject.toml"
        member.parent.mkdir()
        member.symlink_to(template)

        assert discover_workspace_root(member) == app_root.resolve()

    def test_symlink_loop_below_the_root_still_finds_it(self, tmp_path: Path) -> None:
        """The walk starts inside the loop, so it still reaches the root above."""
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\nmembers = []\n",
        )
        (tmp_path / "loop").symlink_to("loop")
        member = tmp_path / "loop" / "pyproject.toml"
        assert discover_workspace_root(member) == root.resolve()

    def test_walks_past_non_table_tool_nab(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "outer" / "pyproject.toml",
            '[project]\nname = "outer"\nversion = "0"\n'
            "[tool.nab.workspace]\nmembers = []\n",
        )
        _write(
            tmp_path / "outer" / "inner" / "pyproject.toml",
            '[tool]\nnab = "oops"\n',
        )
        member = _write(
            tmp_path / "outer" / "inner" / "pkg" / "pyproject.toml",
            '[project]\nname = "pkg"\nversion = "0"\n',
        )
        assert discover_workspace_root(member) == (
            tmp_path / "outer" / "pyproject.toml"
        )


class TestReadWorkspaceMembers:
    def test_literal_members_become_local_sources(self, tmp_path: Path) -> None:
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["a", "sub/b"]\n',
        )
        _write(
            tmp_path / "a" / "pyproject.toml",
            '[project]\nname = "alpha"\nversion = "0"\n',
        )
        _write(
            tmp_path / "sub" / "b" / "pyproject.toml",
            '[project]\nname = "beta"\nversion = "0"\n',
        )
        sources = read_workspace_members(root)
        assert sources == (
            LocalSource(
                name="alpha",
                path=str(tmp_path / "a"),
                editable=True,
                workspace_member_path="a",
            ),
            LocalSource(
                name="beta",
                path=str(tmp_path / "sub" / "b"),
                editable=True,
                workspace_member_path="sub/b",
            ),
        )

    def test_nab_toml_root_members_become_local_sources(self, tmp_path: Path) -> None:
        root = _write(tmp_path / "nab.toml", '[workspace]\nmembers = ["a"]\n')
        _write(
            tmp_path / "a" / "pyproject.toml",
            '[project]\nname = "alpha"\nversion = "0"\n',
        )
        assert read_workspace_members(root) == (
            LocalSource(
                name="alpha",
                path=str(tmp_path / "a"),
                editable=True,
                workspace_member_path="a",
            ),
        )

    def test_nab_toml_root_non_list_members_raises(self, tmp_path: Path) -> None:
        root = _write(tmp_path / "nab.toml", '[workspace]\nmembers = "not-a-list"\n')
        with pytest.raises(
            WorkspaceDiscoveryError, match=re.escape("[workspace].members must be")
        ):
            read_workspace_members(root)

    def test_members_default_to_editable(self, tmp_path: Path) -> None:
        # Workspace members install editably by default, matching uv.
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["a"]\n',
        )
        _write(
            tmp_path / "a" / "pyproject.toml",
            '[project]\nname = "alpha"\nversion = "0"\n',
        )
        (source,) = read_workspace_members(root)
        assert source.editable is True

    def test_dot_member_resolves_to_root_directory(self, tmp_path: Path) -> None:
        # ``.`` as a member entry points at the workspace root itself.
        # This is airflow's pattern.
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "apache-airflow"\nversion = "3.3.0"\n'
            "[tool.nab.workspace]\n"
            'members = [".", "core"]\n',
        )
        _write(
            tmp_path / "core" / "pyproject.toml",
            '[project]\nname = "apache-airflow-core"\nversion = "0"\n',
        )
        sources = read_workspace_members(root)
        assert sources == (
            LocalSource(
                name="apache-airflow",
                path=str(tmp_path),
                editable=True,
                workspace_member_path=".",
            ),
            LocalSource(
                name="apache-airflow-core",
                path=str(tmp_path / "core"),
                editable=True,
                workspace_member_path="core",
            ),
        )

    def test_glob_in_members_raises(self, tmp_path: Path) -> None:
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["providers/*"]\n',
        )
        with pytest.raises(WorkspaceDiscoveryError, match="globs in"):
            read_workspace_members(root)

    def test_question_mark_glob_in_members_raises(self, tmp_path: Path) -> None:
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["pkg-?"]\n',
        )
        with pytest.raises(WorkspaceDiscoveryError, match="globs in"):
            read_workspace_members(root)

    def test_bracket_glob_in_members_raises(self, tmp_path: Path) -> None:
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["pkg-[ab]"]\n',
        )
        with pytest.raises(WorkspaceDiscoveryError, match="globs in"):
            read_workspace_members(root)

    def test_member_with_nul_raises(self, tmp_path: Path) -> None:
        # An embedded NUL is valid TOML, so the parser hands it through.
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["pk\\u0000g"]\n',
        )
        with pytest.raises(
            WorkspaceDiscoveryError, match="is not a usable filesystem path"
        ):
            read_workspace_members(root)

    def test_member_through_a_symlink_loop_raises(self, tmp_path: Path) -> None:
        """A loop below a member is reported against the member's path.

        Whether the loop stats as unreadable or as absent varies by
        platform, so only the path is asserted.
        """
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["loop"]\n',
        )
        (tmp_path / "loop").symlink_to("loop")
        member_pyproject = tmp_path.resolve() / "loop" / "pyproject.toml"
        with pytest.raises(
            WorkspaceDiscoveryError, match=re.escape(str(member_pyproject))
        ):
            read_workspace_members(root)

    def test_member_without_pyproject_raises(self, tmp_path: Path) -> None:
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["missing"]\n',
        )
        (tmp_path / "missing").mkdir()
        with pytest.raises(WorkspaceDiscoveryError, match=r"has no pyproject\.toml"):
            read_workspace_members(root)

    def test_member_pyproject_directory_raises(self, tmp_path: Path) -> None:
        """A member pyproject that is a directory is there, so do not call it missing.

        An accidental ``mkdir pkg/pyproject.toml`` reported as absent sends the
        user looking for the wrong problem.
        """
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["pkg"]\n',
        )
        (tmp_path / "pkg" / "pyproject.toml").mkdir(parents=True)
        with pytest.raises(
            WorkspaceDiscoveryError, match="exists but is not a regular file"
        ):
            read_workspace_members(root)

    def test_member_without_project_name_raises(self, tmp_path: Path) -> None:
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["pkg"]\n',
        )
        _write(
            tmp_path / "pkg" / "pyproject.toml",
            "[build-system]\nrequires = []\n",
        )
        with pytest.raises(WorkspaceDiscoveryError, match=r"\[project\]\.name"):
            read_workspace_members(root)

    def test_member_non_table_project_raises(self, tmp_path: Path) -> None:
        # ``project = "x"`` (a scalar) is a common slip for ``[project]``;
        # it must raise a clean WorkspaceDiscoveryError, not AttributeError.
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["pkg"]\n',
        )
        _write(
            tmp_path / "pkg" / "pyproject.toml",
            'project = "broken"\n',
        )
        with pytest.raises(
            WorkspaceDiscoveryError, match=r"\[project\] must be a table"
        ):
            read_workspace_members(root)

    def test_member_malformed_toml_raises(self, tmp_path: Path) -> None:
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["pkg"]\n',
        )
        member = _write(
            tmp_path / "pkg" / "pyproject.toml",
            "name = 'pkg-b\n",
        )
        with pytest.raises(
            WorkspaceDiscoveryError,
            match=rf"{re.escape(str(member))} is not valid TOML",
        ):
            read_workspace_members(root)

    def test_member_oversized_integer_raises(
        self, tmp_path: Path, oversized_integer: str
    ) -> None:
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["pkg"]\n',
        )
        member = _write(
            tmp_path / "pkg" / "pyproject.toml",
            f"[tool.other]\ncount = {oversized_integer}\n",
        )
        with pytest.raises(
            WorkspaceDiscoveryError,
            match=rf"{re.escape(str(member))} is not valid TOML",
        ):
            read_workspace_members(root)

    def test_root_malformed_toml_raises(self, tmp_path: Path) -> None:
        root = _write(
            tmp_path / "pyproject.toml",
            "name = 'ws\n",
        )
        with pytest.raises(
            WorkspaceDiscoveryError, match=rf"{re.escape(str(root))} is not valid TOML"
        ):
            read_workspace_members(root)

    def test_member_non_utf8_raises(self, tmp_path: Path) -> None:
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["pkg"]\n',
        )
        member = tmp_path / "pkg" / "pyproject.toml"
        member.parent.mkdir(parents=True)
        member.write_bytes(b'[project]\nname = "pkg"\ndescription = "\xe9"\n')
        with pytest.raises(
            WorkspaceDiscoveryError,
            match=rf"{re.escape(str(member))} is not valid TOML",
        ):
            read_workspace_members(root)

    def test_member_unreadable_raises(self, tmp_path: Path) -> None:
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["pkg"]\n',
        )
        member = _write(
            tmp_path / "pkg" / "pyproject.toml",
            '[project]\nname = "pkg"\nversion = "0"\n',
        )
        with (
            _deny_open(member),
            pytest.raises(
                WorkspaceDiscoveryError,
                match=rf"cannot read {re.escape(str(member))}.*Permission denied",
            ),
        ):
            read_workspace_members(root)

    def test_member_in_unsearchable_directory_raises(
        self,
        tmp_path: Path,
        deny_access: Callable[[Path], AbstractContextManager[None]],
    ) -> None:
        # EACCES on the presence check's stat must not escape raw, and the
        # member is there, so it is not the has-no-pyproject.toml error.
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["pkg"]\n',
        )
        member = _write(
            tmp_path / "pkg" / "pyproject.toml",
            '[project]\nname = "pkg"\nversion = "0"\n',
        )
        with (
            deny_access(member),
            pytest.raises(
                WorkspaceDiscoveryError,
                match=rf"cannot read {re.escape(str(member))}.*Permission denied",
            ),
        ):
            read_workspace_members(root)

    def test_member_with_invalid_name_raises(self, tmp_path: Path) -> None:
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["pkg"]\n',
        )
        member = _write(
            tmp_path / "pkg" / "pyproject.toml",
            '[project]\nname = "my pkg"\nversion = "0"\n',
        )
        with pytest.raises(
            WorkspaceDiscoveryError,
            match=rf"{re.escape(str(member))}.*is not a valid package name",
        ):
            read_workspace_members(root)

    def test_duplicate_canonical_name_raises(self, tmp_path: Path) -> None:
        # ``A`` and ``a`` canonicalise to the same name.
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["one", "two"]\n',
        )
        _write(
            tmp_path / "one" / "pyproject.toml",
            '[project]\nname = "Pkg-Foo"\nversion = "0"\n',
        )
        _write(
            tmp_path / "two" / "pyproject.toml",
            '[project]\nname = "pkg_foo"\nversion = "0"\n',
        )
        with pytest.raises(WorkspaceDiscoveryError, match="duplicate canonical name"):
            read_workspace_members(root)

    def test_non_list_members_raises(self, tmp_path: Path) -> None:
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = "not-a-list"\n',
        )
        with pytest.raises(WorkspaceDiscoveryError, match="must be a list"):
            read_workspace_members(root)

    def test_workspace_value_not_table_raises(self, tmp_path: Path) -> None:
        # ``tool.nab.workspace = "string"`` parses as a non-table value.
        # ``discover_workspace_root`` only checks key presence; the
        # type check lives in ``read_workspace_members``.
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab]\n"
            'workspace = "not-a-table"\n',
        )
        with pytest.raises(WorkspaceDiscoveryError, match="must be a table"):
            read_workspace_members(root)

    def test_non_string_non_table_entry_raises(self, tmp_path: Path) -> None:
        root = _write(
            tmp_path / "pyproject.toml",
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            "members = [123]\n",
        )
        with pytest.raises(WorkspaceDiscoveryError, match=r"members\[0\]"):
            read_workspace_members(root)


class TestMergeWorkspaceLocalSources:
    def test_explicit_only(self) -> None:
        explicit = (LocalSource("a", "/a"), LocalSource("b", "/b"))
        out = merge_workspace_local_sources(explicit, ())
        assert out == explicit

    def test_discovered_only(self) -> None:
        discovered = (LocalSource("a", "/a"), LocalSource("b", "/b"))
        out = merge_workspace_local_sources((), discovered)
        assert out == discovered

    def test_explicit_wins_over_workspace_member(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        explicit = (LocalSource("foo", "/explicit/foo"),)
        discovered = (
            LocalSource("foo", "/workspace/foo"),
            LocalSource("bar", "/workspace/bar"),
        )
        with caplog.at_level(
            logging.INFO, logger="nab_project.project_input.workspace"
        ):
            out = merge_workspace_local_sources(explicit, discovered)
        assert out == (
            LocalSource("foo", "/explicit/foo"),
            LocalSource("bar", "/workspace/bar"),
        )
        assert any("shadowed by explicit" in r.message for r in caplog.records)

    def test_collision_uses_canonical_name(self) -> None:
        explicit = (LocalSource("Pkg-Foo", "/explicit"),)
        discovered = (LocalSource("pkg_foo", "/workspace"),)
        out = merge_workspace_local_sources(explicit, discovered)
        # The explicit entry survives; the canonically-equal discovered
        # entry is shadowed.
        assert out == explicit


def test_workspace_runtime_requirements_keep_markers_and_build_bounds(
    tmp_path: Path,
) -> None:
    project = _write(
        tmp_path / "pyproject.toml",
        """[project]
name="sql"
version="1"
dependencies=["google>=2; python_version >= '3'", "plain"]
[project.optional-dependencies]
integration=["google[api]==2"]
[dependency-groups]
base=["google<1"]
dev=[{include-group="base"}]
[build-system]
requires=["google==99"]
build-backend="unused"
""",
    )
    document = toml_io.load_path(project)
    inputs = ResolveInputs(
        local_sources=(LocalSource("google", str(tmp_path / "google"), editable=True),),
        workspace_version_overrides=frozenset({"google"}),
    )
    targets = [ResolveTarget.for_host()]

    plan = plan_project_inputs(
        project, inputs, targets, groups=("dev",), extras=("integration",)
    )
    assert {str(r) for r in plan.forks[0].requirements} == {
        'google; python_version >= "3"',
        "plain",
        "google",
        "google[api]",
    }
    complete = complete_project_requirements(
        project,
        document,
        inputs,
        targets,
        groups=("dev",),
        extras=("integration",),
        dependencies=True,
        build_requirements=True,
    )
    assert Requirement("google==99") in complete
    assert Requirement("google[api]") in complete
    assert document == toml_io.load_path(project)


def test_workspace_document_preserves_unselected_inputs() -> None:
    names = frozenset({"demo"})
    doc = {
        "project": {
            "dependencies": 5,
            "optional-dependencies": {"unused": ["not valid @@@", "demo>=2"]},
        },
        "dependency-groups": {"dev": [{"include-group": "unused"}]},
    }
    result = workspace_document(doc, names)
    assert result["project"]["dependencies"] == 5
    assert result["project"]["optional-dependencies"]["unused"] == [
        "not valid @@@",
        "demo",
    ]
    assert result["dependency-groups"] == doc["dependency-groups"]
    assert workspace_document({"project": {}}, names) == {"project": {}}
    assert workspace_document({}, names) == {}


@pytest.mark.parametrize(
    ("entry", "field"),
    [
        pytest.param(
            '{path="b", ignore-version-bounds="true"}',
            "ignore-version-bounds",
            id="non-bool",
        ),
        pytest.param(
            '{path="b", ignore-version-bound=true}',
            "ignore-version-bound",
            id="unknown-key",
        ),
        pytest.param("{ignore-version-bounds=true}", "path", id="missing-path"),
        pytest.param("{path=7}", "path", id="non-string-path"),
    ],
)
def test_inherited_workspace_rejects_invalid_member_options(
    tmp_path: Path, entry: str, field: str
) -> None:
    root = _write(tmp_path / "nab.toml", f'[workspace]\nmembers=["a", {entry}]\n')
    with pytest.raises(WorkspaceDiscoveryError, match=rf"members\[1\].*{field}"):
        read_workspace_members(root)


def test_inherited_workspace_rejects_a_top_level_version_exception(
    tmp_path: Path,
) -> None:
    root = _write(
        tmp_path / "nab.toml",
        '[workspace]\nmembers=["a"]\nignore-version-bounds=["alpha"]\n',
    )
    with pytest.raises(WorkspaceDiscoveryError, match="ignore-version-bounds"):
        read_workspace_members(root)


def test_discovered_version_exceptions_follow_the_member_paths(tmp_path: Path) -> None:
    _write(
        tmp_path / "a" / "pyproject.toml",
        '[project]\nname="Alpha_Lib"\nversion="1"\n',
    )
    _write(
        tmp_path / "b" / "pyproject.toml",
        '[project]\nname="beta"\nversion="1"\n',
    )
    root = _write(
        tmp_path / "nab.toml",
        '[workspace]\nmembers=[{path="a", ignore-version-bounds=true}, {path="b"}]\n',
    )

    sources = read_workspace_members(root)
    assert [source.workspace_version_overrides for source in sources] == [
        frozenset({"alpha-lib"}),
        frozenset({"alpha-lib"}),
    ]

    workspace = read_workspace_config(root)
    shadowed = workspace_local_sources(
        workspace.members,
        root_dir=tmp_path,
        declared_in=str(root),
        strict_names=frozenset({"alpha-lib"}),
    )
    assert all(source.workspace_version_overrides is None for source in shadowed)
