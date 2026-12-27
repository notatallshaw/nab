"""Build archive fixtures from file and directory entries."""

from __future__ import annotations

import gzip
import io
import stat
import tarfile
import warnings
import zipfile
import zlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable


def build_tarball(members: Iterable[tuple[str, bytes | None]]) -> bytes:
    """Build a tar.gz from file bytes and directory entries marked with ``None``."""
    buf = io.BytesIO()
    # Pin the timestamp and compression level. Python 3.15 changed the gzip default.
    with (
        gzip.GzipFile(
            fileobj=buf, mode="wb", mtime=0, compresslevel=zlib.Z_BEST_COMPRESSION
        ) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as tar,
    ):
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
        warnings.filterwarnings(
            "ignore", message="Duplicate name: ", category=UserWarning
        )
        for name, content in members:
            if isinstance(name, zipfile.ZipInfo):
                entry = name
            else:
                # Use the ZIP epoch and preserve backslashes even on Windows.
                entry = zipfile.ZipInfo()
                entry.filename = entry.orig_filename = name
                if name.endswith("/"):
                    # Match the Unix and DOS directory flags set by writestr.
                    entry.external_attr = (
                        (stat.S_IFDIR | 0o775) << 16
                    ) | stat.FILE_ATTRIBUTE_DIRECTORY
            archive.writestr(entry, content)
    return output.getvalue()
