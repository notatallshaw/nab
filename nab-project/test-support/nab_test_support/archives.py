"""Build archive fixtures from file and directory entries."""

from __future__ import annotations

import io
import tarfile
import warnings
import zipfile
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable


def build_tarball(members: Iterable[tuple[str, bytes | None]]) -> bytes:
    """Build a tar.gz from file bytes and directory entries marked with ``None``."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in members:
            info = tarfile.TarInfo(name=name)
            if data is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def build_zip(members: Iterable[tuple[str | zipfile.ZipInfo, bytes]]) -> bytes:
    """Build ZIP bytes preserving duplicate names and input order."""
    output = io.BytesIO()
    with warnings.catch_warnings(), zipfile.ZipFile(output, "w") as archive:
        warnings.simplefilter("ignore", UserWarning)
        for name, content in members:
            entry = name
            if isinstance(name, str) and "\\" in name:
                # ZipInfo normally rewrites Windows separators before writing.
                entry = zipfile.ZipInfo()
                entry.filename = entry.orig_filename = name
            archive.writestr(entry, content)
    return output.getvalue()
