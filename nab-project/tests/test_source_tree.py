"""Source fingerprint behavior for links and changing files."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from nab_project._build.source_tree import source_tree_digest


def test_source_tree_hashes_command_scripts(tmp_path: Path) -> None:
    script = tmp_path / "helper.cmd"
    script.write_text("echo one", encoding="utf-8")

    original = source_tree_digest(tmp_path)
    assert original is not None
    assert source_tree_digest(tmp_path) == original

    script.write_text("echo two", encoding="utf-8")
    updated = source_tree_digest(tmp_path)
    assert updated is not None
    assert updated != original


def test_source_tree_tracks_the_link_but_keeps_external_contents_outside(
    tmp_path: Path,
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    target = tmp_path / "metadata"
    target.write_text("version 1", encoding="utf-8")
    link = tree / "metadata"
    link.symlink_to(target)

    original = source_tree_digest(tree)
    assert original is not None
    target.write_text("version 2", encoding="utf-8")
    assert source_tree_digest(tree) == original

    other = tmp_path / "other"
    other.write_text("version 2", encoding="utf-8")
    link.unlink()
    link.symlink_to(other)
    assert source_tree_digest(tree) != original


@pytest.mark.parametrize("change_at", [1, 2], ids=["before-read", "during-read"])
def test_source_tree_declines_a_changing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change_at: int
) -> None:
    source = tmp_path / "metadata"
    source.write_text("1", encoding="utf-8")
    fstat = os.fstat
    calls = 0

    def change_file(fd: int) -> os.stat_result:
        nonlocal calls
        calls += 1
        if calls == change_at:
            source.write_text("changed", encoding="utf-8")
        return fstat(fd)

    monkeypatch.setattr(os, "fstat", change_file)
    assert source_tree_digest(tmp_path) is None
    assert calls == change_at


def test_source_tree_declines_git_directory_symlink(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    external_git = tmp_path / "git"
    external_git.mkdir()
    (source / ".git").symlink_to(external_git, target_is_directory=True)

    assert source_tree_digest(source) is None


def test_source_tree_declines_an_unsupported_file_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "backend.sock"
    source.touch()
    lstat = Path.lstat

    # Report a socket at the filesystem boundary on platforms without AF_UNIX.
    def socket_stat(path: Path) -> os.stat_result:
        info = lstat(path)
        if path == source:
            return os.stat_result((stat.S_IFSOCK, *info[1:]))
        return info

    monkeypatch.setattr(Path, "lstat", socket_stat)
    assert source_tree_digest(tmp_path) is None
