"""Exercise descriptor ownership with a real audit hook in a child process."""

from __future__ import annotations

import errno
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from nab_index import atomic

if TYPE_CHECKING:
    from collections.abc import Callable

WRITERS: dict[str, Callable[[Path], None]] = {
    "binary": lambda path: atomic.atomic_write(path, b"new"),
    "text": lambda path: atomic.atomic_write_text(path, "new"),
    "chunks": lambda path: atomic.atomic_write_chunks(path, (b"n", b"ew"), sync=False),
}


def reject_stream(kind: str, module_path: Path, target: Path) -> None:
    """Refuse the borrowed stream and verify that staging closes its descriptor."""
    assert Path(atomic.__file__).resolve() == module_path.resolve()
    target.write_bytes(b"old")
    refused: list[int] = []

    def audit(event: str, arguments: tuple[object, ...]) -> None:
        if event == "open" and isinstance(arguments[0], int):
            refused.append(arguments[0])
            msg = "stream construction refused"
            raise PermissionError(errno.EACCES, msg)

    sys.addaudithook(audit)
    try:
        WRITERS[kind](target)
    except PermissionError as error:
        if error.errno != errno.EACCES:
            raise
    else:
        msg = "The stream audit boundary was not reached"
        raise AssertionError(msg)

    [descriptor] = refused
    try:
        os.fstat(descriptor)
    except OSError as error:
        if error.errno != errno.EBADF:
            raise
    else:
        os.close(descriptor)
        msg = "The staging descriptor was still open"
        raise AssertionError(msg)

    assert target.read_bytes() == b"old"
    assert list(target.parent.iterdir()) == [target]


if __name__ == "__main__":
    reject_stream(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]))
