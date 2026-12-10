"""Verify source archives and read their PKG-INFO and pyproject.toml."""

from __future__ import annotations

__lazy_modules__ = ("hashlib", "io", "nab_provider.errors", "stat", "zlib")

import hashlib
import io
import stat
import zlib

from nab_provider.errors import SdistHashMismatchError

__all__ = ["read_sdist_metadata", "verify_sdist_hash"]


def verify_sdist_hash(content: bytes, sdist_hash: tuple[str, str]) -> None:
    """Raise :class:`SdistHashMismatchError` if ``content`` fails the hash."""
    algo, expected = sdist_hash
    actual = hashlib.new(algo, content).hexdigest()
    if actual != expected:
        msg = f"sdist {algo} mismatch: expected {expected}, got {actual}"
        raise SdistHashMismatchError(msg)


def read_sdist_metadata(data: bytes) -> tuple[str | None, str | None] | None:
    """Read PKG-INFO and pyproject.toml from the same sdist root.

    Return ``None`` for an unreadable archive and ``(None, None)`` when a readable
    archive has no unambiguous PKG-INFO. The cache stores that second result.
    A change to root selection requires a new sdist cache version.
    """
    # Deferred so importing this module does not load tarfile.
    import tarfile  # noqa: PLC0415
    import zipfile  # noqa: PLC0415 - optional archive reader

    try:
        if zipfile.is_zipfile(io.BytesIO(data)):
            return _read_zip_sdist_files(data)
        return _read_tar_sdist_files(data)
    except (
        tarfile.TarError,
        zipfile.BadZipFile,
        OSError,
        # tarfile converts archive-controlled header text with int(), and a
        # member's bad UTF-8 fails decode(); both surface as ValueError.
        ValueError,
        KeyError,
        EOFError,
        zlib.error,
        # Includes RecursionError when tarfile follows a cycle of links.
        RuntimeError,
    ):
        return None


def _read_tar_sdist_files(data: bytes) -> tuple[str | None, str | None]:
    # Deferred so importing this module does not load tarfile.
    import tarfile  # noqa: PLC0415

    pkg_infos: dict[str, str] = {}
    pyprojects: dict[str, str] = {}

    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar:
            depth, top_dir, basename = _sdist_member_top_level(member.name)
            if depth != 1:
                continue

            target = (
                pkg_infos
                if basename == "PKG-INFO"
                else pyprojects
                if basename == "pyproject.toml"
                else None
            )
            if target is None or top_dir in target:
                continue

            extracted = tar.extractfile(member)
            if extracted is not None:
                target[top_dir] = extracted.read().decode("utf-8")

    return _select_sdist_root(pkg_infos, pyprojects)


def _read_zip_sdist_files(data: bytes) -> tuple[str | None, str | None]:
    """Read the metadata pair from one ZIP root, retaining the first duplicate."""
    import zipfile  # noqa: PLC0415 - optional archive reader

    pkg_infos: dict[str, str] = {}
    pyprojects: dict[str, str] = {}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for member in archive.infolist():
            depth, top_dir, basename = _sdist_member_top_level(member.filename)
            if (
                depth != 1
                or member.is_dir()
                or stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG)
            ):
                continue

            target = (
                pkg_infos
                if basename == "PKG-INFO"
                else pyprojects
                if basename == "pyproject.toml"
                else None
            )
            if target is not None and top_dir not in target:
                target[top_dir] = archive.read(member).decode("utf-8")

    return _select_sdist_root(pkg_infos, pyprojects)


def _select_sdist_root(
    pkg_infos: dict[str, str], pyprojects: dict[str, str]
) -> tuple[str | None, str | None]:
    """Pick PKG-INFO and pyproject.toml from one ``<name>-<version>/`` root.

    PKG-INFO identifies the root. Read pyproject.toml only when it shares that
    directory. If several top-level directories contain PKG-INFO, the root is
    ambiguous and both values are missing.
    """
    if len(pkg_infos) != 1:
        return (None, None)

    root, pkg_info = next(iter(pkg_infos.items()))
    return (pkg_info, pyprojects.get(root))


def _sdist_member_top_level(name: str) -> tuple[int, str, str]:
    """Return ``(depth, top_dir, basename)`` for a tar member.

    Strips a single leading ``./``.  Depth 0 means the file sits at the
    archive root; depth 1 means it sits directly under a top-level
    directory, whose name is ``top_dir`` (empty at depth 0).  Anything
    deeper is reported as-is so callers can ignore it.
    """
    stripped = name.removeprefix("./")
    if not stripped or stripped.startswith("/"):
        return (-1, "", "")

    parts = stripped.split("/")
    top_dir = parts[0] if len(parts) > 1 else ""
    return (len(parts) - 1, top_dir, parts[-1])
