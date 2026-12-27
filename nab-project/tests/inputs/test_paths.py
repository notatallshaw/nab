"""Tests for the presence classifier (:mod:`nab_project.paths`)."""

from __future__ import annotations

import errno
import os
import re
import stat
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Literal
from unittest.mock import patch

import pytest

from nab_project import paths
from nab_project.paths import PathState, path_state, realpath, resolve_path


class TestPathState:
    def test_regular_file(self, tmp_path: Path) -> None:
        path = tmp_path / "pyproject.toml"
        path.write_text("")
        assert path_state(path) is PathState.FILE
        assert path_state(path).should_read

    def test_directory(self, tmp_path: Path) -> None:
        assert path_state(tmp_path) is PathState.DIRECTORY
        assert not path_state(tmp_path).should_read

    def test_missing(self, tmp_path: Path) -> None:
        path = tmp_path / "missing.toml"
        assert path_state(path) is PathState.ABSENT
        assert not path_state(path).should_read

    def test_component_is_not_a_directory(self, tmp_path: Path) -> None:
        # ENOTDIR: a file part-way along the path leaves nothing at the end.
        blocker = tmp_path / "file"
        blocker.write_text("")
        assert path_state(blocker / "pyproject.toml") is PathState.ABSENT

    def test_name_the_os_cannot_carry(self, tmp_path: Path) -> None:
        # An embedded NUL fails the stat with ValueError, not an errno.
        assert path_state(tmp_path / "pyproject\x00.toml") is PathState.ABSENT

    def test_neither_file_nor_directory(
        self, tmp_path: Path, as_fifo: Callable[[Path], AbstractContextManager[None]]
    ) -> None:
        path = tmp_path / "fifo"
        path.touch()

        with as_fifo(path):
            state = path_state(path)

            encoded = os.stat(path=os.fsencode(path))  # noqa: PTH116 - Path rejects bytes.
            assert stat.S_ISFIFO(encoded.st_mode)
            for read_stat in (os.stat, Path.stat):
                assert stat.S_ISFIFO(read_stat(path).st_mode)
                assert stat.S_ISDIR(read_stat(tmp_path).st_mode)

        assert state is PathState.OTHER
        assert not state.should_read
        assert path_state(path) is PathState.FILE

    def test_stat_denied(
        self,
        tmp_path: Path,
        deny_access: Callable[[Path], AbstractContextManager[None]],
    ) -> None:
        # An unsearchable parent makes stat fail. Let the reader report the error.
        path = tmp_path / "pyproject.toml"

        with deny_access(path):
            state = path_state(path)

        assert state is PathState.UNREADABLE
        assert state.should_read


class TestDenyAccessFixture:
    """The shared ``deny_access`` fixture, exercised through ``path_state``."""

    def test_denies_stat_bound_into_pathlib_at_import(
        self,
        tmp_path: Path,
        deny_access: Callable[[Path], AbstractContextManager[None]],
    ) -> None:
        path = tmp_path / "pyproject.toml"
        path.write_text("")

        # Python 3.10's pathlib stats through an os.stat bound at import.
        # Rebuilding that binding puts every interpreter on the 3.10 route.
        bound_at_import = os.stat

        def stat_through_binding(
            self: Path, *, follow_symlinks: bool = True
        ) -> os.stat_result:
            return bound_at_import(self, follow_symlinks=follow_symlinks)

        with patch.object(Path, "stat", stat_through_binding), deny_access(path):
            state = path_state(path)

        assert state is PathState.UNREADABLE


@pytest.mark.parametrize("mode", ["wb", "ab", "xb"])
def test_capped_writes_leave_a_partial_file_and_reset_for_each_handle(
    tmp_path: Path,
    cap_writes: Callable[[int], AbstractContextManager[None]],
    mode: Literal["wb", "ab", "xb"],
) -> None:
    path = tmp_path / "partial"
    with cap_writes(3):
        with path.open(mode) as stream:
            written = stream.write(b"ab")
            assert written == 2

            with pytest.raises(
                OSError, match=re.escape(os.strerror(errno.ENOSPC))
            ) as caught:
                stream.write(b"cd")

        assert caught.value.errno == errno.ENOSPC
        assert path.read_bytes() == b"abc"

        # Text writes spend one unit per character, even for multibyte UTF-8.
        path.write_text("thé", encoding="utf-8")
        assert path.read_text(encoding="utf-8") == "thé"

    path.write_bytes(b"restored")
    assert path.read_bytes() == b"restored"


class TestRealpath:
    def test_follows_links(self, tmp_path: Path) -> None:
        base = tmp_path.resolve()
        (base / "real").mkdir()
        (base / "link").symlink_to("real", target_is_directory=True)
        assert realpath(base / "link") == base / "real"

    def test_symlink_loop_is_left_unresolved(self, tmp_path: Path) -> None:
        base = tmp_path.resolve()
        (base / "loop").symlink_to("loop")
        assert realpath(base / "loop") == base / "loop"


class TestResolvePath:
    def test_normalises_against_base(self, tmp_path: Path) -> None:
        base = tmp_path.resolve()
        (base / "pkg").mkdir()
        assert resolve_path(base / "pkg", "../lib") == base / "lib"

    def test_nul_in_name(self, tmp_path: Path) -> None:
        assert resolve_path(tmp_path, "pk\x00g") is None

    def test_unencodable_name(self, tmp_path: Path) -> None:
        # A lone surrogate only fails the encode on POSIX, so ``realpath``
        # is mocked to reach the branch on every platform.
        broken = UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed")
        with patch.object(paths, "realpath", side_effect=broken):
            assert resolve_path(tmp_path, "pkg") is None
