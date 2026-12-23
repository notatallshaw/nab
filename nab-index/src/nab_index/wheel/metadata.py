"""Select a wheel's METADATA member and read it from disk."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_index.errors",
    "nab_index.metadata",
    "nab_index.simple._filenames",
    "packaging.utils",
)

from typing import TYPE_CHECKING

from packaging.utils import canonicalize_name

from ..errors import UnsupportedWheelError
from ..metadata import requires_python_header
from ..simple._filenames import parse_wheel_filename

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

__all__ = ["read_wheel_metadata", "read_wheel_requires_python", "wheel_metadata_member"]


def _read_metadata(wheel_path: Path, expected: str) -> bytes | None:
    """Return the metadata bytes or None for an unreadable archive."""
    # Load zipfile only when a wheel needs to be opened.
    import zipfile  # noqa: PLC0415

    try:
        with zipfile.ZipFile(wheel_path) as archive:
            member = wheel_metadata_member(archive.namelist(), expected)
            return None if member is None else archive.read(member)
    except UnsupportedWheelError:
        raise
    except OSError as exc:
        # A corrupt bzip2 stream raises OSError without an errno.
        if exc.errno is not None:
            raise

        return None
    except Exception:  # noqa: BLE001 - untrusted archive bytes
        # Compression methods raise different exceptions, including zstd
        # exceptions that exist only on Python 3.14 and later.
        return None


def read_wheel_metadata(wheel_path: Path) -> str | None:
    """Return the wheel's UTF-8 METADATA, or None if it cannot be decoded.

    A missing member, an invalid filename, or corrupt archive data also
    returns None. A filesystem failure raises OSError. A foreign or
    ambiguous dist-info directory raises UnsupportedWheelError.
    """
    parsed = parse_wheel_filename(wheel_path.name)
    if parsed is None:
        return None

    raw = _read_metadata(wheel_path, parsed[0])
    if raw is None:
        return None

    return _decode_metadata(raw)


def _decode_metadata(raw: bytes) -> str | None:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def read_wheel_requires_python(
    wheel_path: Path,
    expected: str,
    *,
    on_metadata: Callable[[str], None] | None = None,
) -> str | None:
    """Read the Requires-Python header when scanning a flat wheelhouse.

    Skip the header for any unusable wheel so the other releases can still be
    listed. Only pass decodable UTF-8 metadata to the caller.
    """
    try:
        raw = _read_metadata(wheel_path, expected)
    except (OSError, UnsupportedWheelError):
        return None

    if raw is None:
        return None

    # The header follows BytesParser even if the full text is not valid UTF-8.
    requirement = requires_python_header(raw.decode("ascii", "surrogateescape"))

    if on_metadata is not None:
        text = _decode_metadata(raw)
        if text is not None:
            on_metadata(text)

    return requirement


def wheel_metadata_member(names: list[str], expected: str) -> str | None:
    """Return ``expected``'s own top-level ``*.dist-info/METADATA`` member.

    ``expected`` is the wheel's canonical name. Return None when no top-level
    dist-info directory holds a METADATA file.
    Raises :class:`UnsupportedWheelError` when the wheel carries several top-level
    ``.dist-info`` directories, or a single one whose name does not
    canonicalise to ``expected``.
    """
    info_dirs = sorted(
        {
            head
            for head, sep, _ in (name.partition("/") for name in names)
            if sep and head.endswith(".dist-info")
        }
    )
    if not info_dirs:
        return None

    if len(info_dirs) > 1:
        joined = ", ".join(info_dirs)
        msg = f"wheel for {expected!r} has multiple .dist-info directories: {joined}"
        raise UnsupportedWheelError(msg)

    info_dir = info_dirs[0]
    if _dist_info_name(info_dir) != expected:
        msg = (
            f"wheel for {expected!r} carries .dist-info directory {info_dir!r} "
            f"for a different distribution"
        )
        raise UnsupportedWheelError(msg)

    member = f"{info_dir}/METADATA"
    return member if member in names else None


def _dist_info_name(info_dir: str) -> str:
    """Return the canonical distribution name from a ``.dist-info`` dir name."""
    stem = info_dir.removesuffix(".dist-info")
    return canonicalize_name(stem.rsplit("-", 1)[0])
