"""Parse wheel and source distribution names for remote and local listings."""

from __future__ import annotations

__lazy_modules__ = ("packaging.utils", "packaging.version")

import re
from functools import lru_cache
from typing import TYPE_CHECKING

from packaging.utils import canonicalize_name
from packaging.version import Version

if TYPE_CHECKING:
    from packaging.utils import NormalizedName

__all__ = [
    "is_readable_filename",
    "parse_sdist_filename",
    "parse_wheel_filename",
    "zip_sdist_version",
]


# Mirrors packaging.utils._build_tag_regex: PEP 427 build numbers start with a digit.
_BUILD_TAG_RE = re.compile(r"(\d+)(.*)", re.ASCII)
# Match a nonempty PEP 427 name. \Z also excludes a trailing newline.
_WHEEL_NAME_RE = re.compile(r"^[\w._]+\Z", re.UNICODE)
# A wheel filename has 4 dashes, or 5 when it carries a build tag.
_WHEEL_DASHES = (4, 5)
_WHEEL_DASHES_WITH_BUILD = 5


@lru_cache(maxsize=65536)
def _canonical_version(version: str) -> str:
    """Return a cached canonical version string."""
    return str(Version(version))


@lru_cache(maxsize=65536)
def _intern_name(name: str) -> NormalizedName:
    """Return a cached canonical name."""
    return canonicalize_name(name)


def _tag_triple_is_parseable(tag_str: str) -> bool:
    """Whether ``parse_tag`` would expand this ``python-abi-platform`` triple.

    ``tag_str`` must carry exactly two dashes. Each field may be a PEP 425
    compressed set with no empty member, and an interpreter names an
    implementation and a version, so it is an identifier.
    """
    interpreters, abis, platforms = tag_str.split("-")
    if not all(part.isidentifier() for part in interpreters.split(".")):
        return False

    return all("" not in field.split(".") for field in (abis, platforms))


def parse_wheel_filename(filename: str) -> tuple[NormalizedName, str] | None:
    """Parse a wheel filename per PEP 427.

    Return the canonical name and version string, or ``None`` for an invalid
    filename, a version that exceeds CPython's integer conversion limit, or a
    filename with a NUL or invalid UTF-8. The version keeps trailing zeros, as
    :class:`packaging.version.Version` does.

    Check tag syntax without building a tag set. Keep filenames with a build
    tag number past the integer conversion limit. File ordering gives such a
    build tag the lowest priority.
    """
    if not filename.endswith(".whl") or "\x00" in filename:
        return None

    stem = filename[:-4]
    dashes = stem.count("-")
    if dashes not in _WHEEL_DASHES:
        return None

    parts = stem.split("-", dashes - 2)
    name_part = parts[0]
    if "__" in name_part or _WHEEL_NAME_RE.match(name_part) is None:
        return None

    try:
        # Encode only to reject a string with no UTF-8 form.
        filename.encode()
        version = _canonical_version(parts[1])
    except ValueError:
        # UnicodeEncodeError, InvalidVersion, or int() refusing a digit run
        # past CPython's limit.
        return None

    bad_build = (
        dashes == _WHEEL_DASHES_WITH_BUILD and _BUILD_TAG_RE.match(parts[2]) is None
    )

    # parts[-1] holds the tag triple and the two separators that
    # _tag_triple_is_parseable unpacks.
    if bad_build or not _tag_triple_is_parseable(parts[-1]):
        return None

    return (_intern_name(name_part), version)


def parse_sdist_filename(filename: str) -> tuple[NormalizedName, str] | None:
    """Parse a ``.tar.gz`` or ``.zip`` sdist filename to ``(canonical_name, version)``.

    Accepts what packaging's ``parse_sdist_filename`` accepts,
    except filenames holding a NUL or with no UTF-8 form. Returns ``None`` for
    everything else, including a version digit run past CPython's int-from-string
    limit, and never raises.

    Legacy filenames with embedded build tags (e.g. ``cffi-1.0.2-2.tar.gz``)
    parse to a surprising ``(name="cffi-1-0-2", version="2")``, so callers
    MUST drop files whose canonical name does not match the queried
    package.
    """
    if "\x00" in filename:
        return None
    if filename.endswith(".tar.gz"):
        stem = filename[: -len(".tar.gz")]
    elif filename.endswith(".zip"):
        stem = filename[: -len(".zip")]
    else:
        return None
    name_part, sep, version_part = stem.rpartition("-")
    if not sep or not name_part:
        return None

    try:
        # Encode only to reject a string with no UTF-8 form.
        filename.encode()
        version = _canonical_version(version_part)
    except ValueError:
        # UnicodeEncodeError, InvalidVersion, or int() refusing a digit run
        # past CPython's limit.
        return None

    return (_intern_name(name_part), version)


def zip_sdist_version(filename: str, canonical: str) -> str | None:
    """Return the version when ``filename`` is ``canonical``'s ``.zip`` sdist.

    ``canonical`` is the queried package's already-canonicalized name.

    Returns the canonical version string, and ``None`` for any other suffix,
    a stem carrying no version, a version that will not parse (including a
    digit run past CPython's int-from-string limit), and a file belonging to
    another project.  Never raises.
    """
    if not filename.endswith(".zip"):
        return None

    parsed = parse_sdist_filename(filename)
    if parsed is None:
        return None

    name, version = parsed
    return version if name == canonical else None


def is_readable_filename(filename: str) -> bool:
    """Whether ``filename`` names a wheel or a supported sdist format."""
    return (
        parse_wheel_filename(filename) is not None
        or parse_sdist_filename(filename) is not None
    )
