"""Write a file by staging it beside the destination and renaming over it.

Shared by the on-disk cache and the lockfile emitters. A write that fails
partway leaves any existing file untouched.
"""

from __future__ import annotations

__lazy_modules__ = (
    "base64",
    "errno",
    "stat",
    "sys",
)

import contextlib
import errno
import os
import stat
import sys
import threading
from base64 import urlsafe_b64encode
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable
    from pathlib import Path


__all__ = [
    "atomic_write",
    "atomic_write_chunks",
    "atomic_write_text",
    "create_staging_file",
    "default_file_mode",
]

_umask_lock = threading.Lock()

# Six bytes encode to eight filename characters without padding.
_TEMP_NAME_BYTES = 6
# Use Python 3.15 tempfile's bounded retry budget.
_TEMP_NAME_ATTEMPTS = 20

# These descriptor flags are not available on every supported OS.
_STAGING_OPEN_FLAGS = (
    os.O_RDWR
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_BINARY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
)


def default_file_mode() -> int:
    """Return the mode ``open`` would have given a new file.

    The umask can only be read by setting it, so set a restrictive one and
    put it straight back, under a lock because the cache writes from the
    fetch threads.
    """
    with _umask_lock:
        umask = os.umask(0o077)
        os.umask(umask)
    return 0o666 & ~umask


def create_staging_file(path: Path) -> tuple[int, Path]:
    """Create a private file beside the destination.

    The caller closes the descriptor and removes or renames the file.
    """
    directory = path.parent.absolute()
    # A short name fits even when the destination uses the entire filename limit.
    # Give it a different first character so staging never creates the destination.
    prefix = "" if path.name.startswith(".") else "."
    for attempt in range(_TEMP_NAME_ATTEMPTS):
        token = urlsafe_b64encode(os.urandom(_TEMP_NAME_BYTES)).decode("ascii")
        temporary = directory / f"{prefix}{token}.tmp"
        sys.audit("tempfile.mkstemp", os.fspath(temporary))

        try:
            fd = os.open(temporary, _STAGING_OPEN_FLAGS, 0o600)
        except FileExistsError:
            continue
        except PermissionError:
            if (
                sys.platform == "win32"
                and directory.is_dir()
                and attempt + 1 < _TEMP_NAME_ATTEMPTS
            ):
                continue
            raise
        return fd, temporary

    raise FileExistsError(errno.EEXIST, "No usable temporary file name found")


@contextmanager
def _staged(
    path: Path, *, before_replace: Callable[[], None] | None = None
) -> Generator[int, None, None]:
    """Own a staging descriptor beside ``path``; close it before replacement.

    Cleanup OSErrors do not replace the original failure.
    """
    fd, tmp_path = create_staging_file(path)
    try:
        try:
            yield fd
        except BaseException:
            # Preserve the writer's failure if closing the descriptor also fails.
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        else:
            # A failed close may already have released its number; never retry.
            os.close(fd)

        # The rename carries the staging file's mode across.
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            mode = default_file_mode()
        except OSError:
            # Python versions differ in which metadata errors exists() suppresses.
            if path.exists():
                raise
            mode = default_file_mode()
        tmp_path.chmod(mode)

        if before_replace is not None:
            before_replace()

        # Path.replace would route around os.replace on Python 3.10
        # (pathlib captures it at import time), defeating monkeypatches.
        os.replace(tmp_path, path)  # noqa: PTH105
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def atomic_write(path: Path, data: bytes) -> None:
    """Replace ``path`` with ``data``."""
    atomic_write_chunks(path, (data,))


def atomic_write_chunks(
    path: Path, chunks: Iterable[bytes], *, sync: bool = True
) -> None:
    """Replace a file from chunks, synchronizing its data by default."""
    with _staged(path) as fd, os.fdopen(fd, "wb", closefd=False) as f:
        for chunk in chunks:
            f.write(chunk)

        # close() only reaches the page cache, where a full disk can still
        # surface at writeback, after the rename has replaced the file.
        f.flush()
        if sync:
            os.fsync(f.fileno())


def atomic_write_text(
    path: Path, text: str, *, before_replace: Callable[[], None] | None = None
) -> None:
    """Replace ``path`` with ``text``, encoded as UTF-8."""
    with (
        _staged(path, before_replace=before_replace) as fd,
        os.fdopen(fd, "w", encoding="utf-8", closefd=False) as f,
    ):
        f.write(text)

        f.flush()
        os.fsync(f.fileno())
