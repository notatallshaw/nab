"""Extract source archives and identify the directory to build."""

from __future__ import annotations

__lazy_modules__ = ("io", "shutil", "stat", "zlib")

import io
import shutil
import stat
import zlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path
    from zipfile import ZipInfo

__all__ = ["extract_sdist_archive"]


def extract_sdist_archive(
    data: bytes, target_dir: Path, *, allow_zip: bool = True
) -> Path:
    """Extract a tarball or ZIP sdist and return its source root.

    Unreadable archives and escaping paths raise ``ValueError``.
    ZIP entries must be regular files or directories.
    Tarballs require the tar data filter (Python 3.10.12+ / 3.11.4+ / 3.12+).
    """
    import zipfile  # noqa: PLC0415 - optional archive reader

    if allow_zip and zipfile.is_zipfile(io.BytesIO(data)):
        return _extract_zip_sdist_archive(data, target_dir)

    return _extract_tar_sdist_archive(data, target_dir)


# CI also tests Python patch releases that lack the tar data filter.
def _extract_tar_sdist_archive(
    data: bytes, target_dir: Path
) -> Path:  # pragma: no cover (tar data filter)
    """Extract a tarball and return its source root.

    Use tarfile's data filter to reject escaping destinations and special files.
    Unreadable members, broken links and archives refused by the filter raise
    :class:`ValueError`. The same error reports a missing data filter on older
    Python patch releases.
    """
    # Deferred so importing this module does not load tarfile.
    import tarfile  # noqa: PLC0415

    if not hasattr(tarfile, "data_filter"):
        msg = (
            "extracting an sdist archive requires the tar data filter;"
            " upgrade to Python 3.10.12+ / 3.11.4+ / 3.12+"
        )
        raise ValueError(msg)

    target_dir = target_dir.resolve()
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            tar.extractall(target_dir, filter="data")
    except tarfile.FilterError as exc:
        msg = f"unsafe sdist member: {exc}"
        raise ValueError(msg) from exc
    except KeyError as exc:
        msg = f"broken link in sdist member: {exc}"
        raise ValueError(msg) from exc
    except (
        tarfile.TarError,
        OSError,
        EOFError,
        zlib.error,
        RecursionError,
        ValueError,
    ) as exc:
        # gzip raises BadGzipFile (an OSError) on a bad header, a bare EOFError on
        # a truncated stream, and zlib.error on a corrupt deflate block; none of
        # them is a TarError.  RecursionError comes from tarfile recursing once
        # per link to resolve a chain of link members, and tarfile converts header
        # text with int(), so a bad value arrives as ValueError.
        msg = f"unreadable sdist archive: {exc}"
        raise ValueError(msg) from exc

    return _source_root(target_dir)


def _extract_zip_sdist_archive(data: bytes, target_dir: Path) -> Path:
    """Extract regular ZIP entries after checking their destinations."""
    import zipfile  # noqa: PLC0415 - optional archive reader

    target_dir = target_dir.resolve()
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            # Validate every destination before writing the first archive member.
            destinations = [
                (_zip_member_destination(member, target_dir), member)
                for member in archive.infolist()
            ]

            for destination, member in destinations:
                if member.is_dir():
                    destination.mkdir(parents=True, exist_ok=True)
                    continue

                destination.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, destination.open("wb") as output:
                    shutil.copyfileobj(source, output)

                executable = (member.external_attr >> 16) & 0o111
                if executable:
                    destination.chmod(destination.stat().st_mode | executable)
    except (
        zipfile.BadZipFile,
        OSError,
        EOFError,
        zlib.error,
        RuntimeError,
    ) as exc:
        msg = f"unreadable sdist archive: {exc}"
        raise ValueError(msg) from exc

    return _source_root(target_dir)


def _source_root(target_dir: Path) -> Path:
    """Use a sole enclosing directory as the build root."""
    # Check disk entries because tarfile can normalize member names on extraction.
    entries = list(target_dir.iterdir())
    if len(entries) == 1 and entries[0].is_dir() and not entries[0].is_symlink():
        return entries[0]

    return target_dir


def _zip_member_destination(member: ZipInfo, target_dir: Path) -> Path:
    """Return a ZIP destination that needs no platform-specific sanitization."""
    name = member.orig_filename
    parts = name.split("/")
    kind = stat.S_IFMT(member.external_attr >> 16)
    destination = target_dir / name
    if (
        "\x00" in name
        or "\\" in name
        or name.startswith("/")
        or ".." in parts
        or any(character in name for character in ':<>|?*"')
        or any(part not in ("", ".") and part.endswith((".", " ")) for part in parts)
        or kind not in (0, stat.S_IFREG, stat.S_IFDIR)
        or not destination.resolve().is_relative_to(target_dir)
    ):
        msg = f"unsafe sdist member: {name!r}"
        raise ValueError(msg)

    return destination
