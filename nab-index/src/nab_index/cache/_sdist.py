"""Read current and legacy cache records for sdist declaration files."""

from __future__ import annotations

__lazy_modules__ = ("nab_index._json_decode",)

from typing import TYPE_CHECKING

from .._json_decode import decode_json

if TYPE_CHECKING:
    from nab_provider.index.json_values import JsonValue


# A record is this magic, the two field lengths, a newline, then the fields.
# A change to that shape bumps both this and CACHE_VERSION_SDIST.
_SDIST_MAGIC = b"nabsdist1 "
# Length stored for a file the sdist does not ship. An empty file stores 0.
_SDIST_ABSENT = -1


def decode_json_sdist_record(raw: bytes) -> tuple[str | None, str | None]:
    """Read the two optional text files from an old JSON sdist cache entry."""
    doc = decode_json(raw)
    if not isinstance(doc, dict) or "pkg_info" not in doc or "pyproject" not in doc:
        msg = "sdist record missing fields"
        raise ValueError(msg)

    return (
        _json_sdist_text(doc["pkg_info"], "pkg_info"),
        _json_sdist_text(doc["pyproject"], "pyproject"),
    )


def _json_sdist_text(value: JsonValue, field: str) -> str | None:
    """Read cached file contents, or null if the archive did not contain the file."""
    if value is None or isinstance(value, str):
        return value

    msg = f"sdist record {field} must be text or null"
    raise ValueError(msg)


def _encode_sdist_field(text: str | None) -> tuple[bytes, int]:
    """Return one field's bytes and the length the header stores for it.

    ``surrogatepass`` keeps every ``str`` a caller can store round-tripping,
    including a lone surrogate with no UTF-8 form.
    """
    if text is None:
        return (b"", _SDIST_ABSENT)

    blob = text.encode("utf-8", "surrogatepass")
    return (blob, len(blob))


def encode_sdist_record(pkg_info: str | None, pyproject: str | None) -> bytes:
    """Encode the pair as a header of byte lengths followed by the two texts."""
    pkg_blob, pkg_len = _encode_sdist_field(pkg_info)
    pyproject_blob, pyproject_len = _encode_sdist_field(pyproject)
    header = f"{pkg_len} {pyproject_len}\n".encode("ascii")
    return b"".join([_SDIST_MAGIC, header, pkg_blob, pyproject_blob])


def _sdist_record_header(raw: bytes) -> tuple[int, int, int] | None:
    """Return the two field lengths and the body offset, or ``None``.

    A length of ``-1`` marks a file the sdist does not ship. Only records with
    the format marker and a complete header supply field lengths.
    """
    if not raw.startswith(_SDIST_MAGIC):
        return None

    header_end = raw.find(b"\n", len(_SDIST_MAGIC))
    if header_end < 0:
        return None

    try:
        pkg_len, pyproject_len = (
            int(field) for field in raw[len(_SDIST_MAGIC) : header_end].split(b" ")
        )
    except ValueError:
        return None
    if pkg_len < _SDIST_ABSENT or pyproject_len < _SDIST_ABSENT:
        return None

    return (pkg_len, pyproject_len, header_end + 1)


def decode_sdist_record(raw: bytes) -> tuple[str | None, str | None] | None:
    """Decode stored sdist-record bytes, or ``None`` when they are not a record.

    A truncated or overlong body is rejected by the total length, so a field
    is only ever decoded from the bytes the writer put in it.
    """
    header = _sdist_record_header(raw)
    if header is None:
        return None

    pkg_len, pyproject_len, pkg_start = header
    pyproject_start = pkg_start + max(pkg_len, 0)
    if len(raw) != pyproject_start + max(pyproject_len, 0):
        return None

    view = memoryview(raw)
    try:
        return (
            _decode_sdist_field(view, pkg_start, pkg_len),
            _decode_sdist_field(view, pyproject_start, pyproject_len),
        )
    except UnicodeDecodeError:
        return None


def _decode_sdist_field(view: memoryview, start: int, length: int) -> str | None:
    """Decode one record field, or ``None`` for a file the sdist does not ship.

    Decodes from a slice of the view, so the field is never copied out of the
    record first.
    """
    if length == _SDIST_ABSENT:
        return None

    return str(view[start : start + length], "utf-8", "surrogatepass")
