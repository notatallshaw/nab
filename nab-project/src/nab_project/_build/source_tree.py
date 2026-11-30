"""Fingerprint the declared directory before reusing local backend metadata."""

from __future__ import annotations

__lazy_modules__ = ("hashlib", "operator", "stat")

import hashlib
import os
import stat
from operator import attrgetter
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


_READ_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)


def _file_state(info: os.stat_result) -> tuple[int, int, int, int, int]:
    """Keep fields that agree between path and descriptor stats."""
    return (
        info.st_dev,
        info.st_ino,
        stat.S_IFMT(info.st_mode),
        info.st_size,
        info.st_mtime_ns,
    )


def _file_hash(path: Path, info: os.stat_result) -> bytes:
    """Hash the regular file observed by the directory scan."""
    digest = hashlib.sha256()
    with open(path, "rb", opener=_open_source) as stream:
        # A disappearing entry or one replaced by a symlink or special file
        # must send the caller through the ordinary backend.
        before = os.fstat(stream.fileno())
        state = _file_state(before)
        if state != _file_state(info):
            msg = "source file changed during the scan"
            raise OSError(msg)

        while block := stream.read(128 * 1024):
            digest.update(block)
        # On Windows, lstat and fstat can report different permission bits
        # and ctime for the same file. Compare ctime on the open descriptor.
        after = os.fstat(stream.fileno())
        if _file_state(after) != state or after.st_ctime_ns != before.st_ctime_ns:
            msg = "source file changed during reading"
            raise OSError(msg)
    return digest.digest()


def _open_source(path: str, flags: int) -> int:
    return os.open(path, flags | _READ_FLAGS)


def _external_git_state(root: Path) -> bool:
    """Find checkouts whose Git data lies outside the declared directory."""
    git_dir = root / ".git"
    if git_dir.is_symlink():
        return True
    if git_dir.is_dir():
        return False
    if git_dir.exists():
        return True

    # A package in a monorepo can declare the repository root and select
    # its own subdirectory. With only the subdirectory, the data is outside.
    markers = (parent / ".git" for parent in root.parents)
    return any(marker.is_file() or (marker / "HEAD").is_file() for marker in markers)


def source_tree_digest(root: Path) -> str | None:
    """Hash entry names, modes, file contents and symlink targets."""
    digest = hashlib.sha256()
    remaining = [root]
    try:
        if _external_git_state(root):
            return None

        while remaining:
            directory = remaining.pop()
            with os.scandir(directory) as entries:
                for entry in sorted(entries, key=attrgetter("name")):
                    path = directory / entry.name
                    info = path.lstat()
                    mode = info.st_mode
                    name = os.fsencode(path.relative_to(root))
                    digest.update(len(name).to_bytes(8, "big"))
                    digest.update(name)
                    digest.update(mode.to_bytes(4, "big"))

                    if stat.S_ISREG(mode):
                        digest.update(_file_hash(path, info))
                    elif stat.S_ISLNK(mode):
                        target = os.fsencode(os.readlink(path))  # noqa: PTH115 - retain the exact link text
                        digest.update(len(target).to_bytes(8, "big"))
                        digest.update(target)
                    elif stat.S_ISDIR(mode) and not (
                        getattr(info, "st_file_attributes", 0)
                        & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    ):
                        remaining.append(path)
                    else:
                        return None
    except OSError:
        return None

    return digest.hexdigest()
