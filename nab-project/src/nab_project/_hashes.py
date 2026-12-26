"""Stream downloaded files and build inputs without buffering whole artifacts."""

from __future__ import annotations

__lazy_modules__ = ("hashlib",)

import hashlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path
    from typing import IO


def stream_digest(stream: IO[bytes], algorithm: str) -> bytes:
    """Hash from the current position, leaving the open file with the caller."""
    digest = hashlib.new(algorithm)
    # Keep the 128 KiB read limit used for local wheels and source trees.
    while block := stream.read(128 * 1024):
        digest.update(block)

    return digest.digest()


def file_hexdigest(path: Path, algorithm: str) -> str:
    """Read the digest used by a lock, download or build cache."""
    with path.open("rb", buffering=0) as stream:
        return stream_digest(stream, algorithm).hex()
