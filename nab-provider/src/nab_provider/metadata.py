"""Minimal METADATA parser.

Extracts only the fields needed for dependency resolution from PEP
566/643 METADATA files (RFC 822 format).  Lighter than
:class:`packaging.metadata.Metadata` (no general validation pass).
"""

from __future__ import annotations

__lazy_modules__ = (
    "contextlib",
    "logging",
    "nab_provider.requirements.pep508",
    "packaging.markers",
    "packaging.requirements",
    "packaging.specifiers",
    "packaging.utils",
    "packaging.version",
)

import logging
import re
from contextlib import suppress
from functools import lru_cache
from typing import TYPE_CHECKING

from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from nab_candidates.records import Record
from nab_index.artifacts import intern_version

from .requirements.pep508 import parse_requirement
from .value import FACTORY, FactoryDefault, factory_value

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "DEPENDENCY_FIELDS",
    "WheelMetadata",
    "intern_version",
    "metadata_deps_are_static",
    "metadata_header_block",
    "metadata_without_description",
    "parse_metadata",
    "static_project_from_table",
    "validate_specifier_versions",
]


# ``[project].dynamic`` keys that disqualify the static reader.
# When either appears the build backend may override the declared
# values, so PEP 621 does not guarantee the table is authoritative.
_DYNAMIC_FIELD_BLOCKERS = frozenset({"dependencies", "optional-dependencies"})


def static_project_from_table(
    data: Mapping[str, object],
) -> Mapping[str, object] | None:
    """Return ``data``'s ``[project]`` table when it can be trusted as static.

    Returns ``None`` when the ``[project]`` table is missing or
    malformed, or ``project.dynamic`` includes ``dependencies`` /
    ``optional-dependencies`` (in which case the static reader can
    not provide either).
    """
    project = data.get("project")
    if not isinstance(project, dict):
        return None
    dynamic_raw = project.get("dynamic")
    if isinstance(dynamic_raw, list):
        dynamic_set = {d for d in dynamic_raw if isinstance(d, str)}
        if _DYNAMIC_FIELD_BLOCKERS & dynamic_set:
            return None
    return project


def validate_specifier_versions(specifier_set: SpecifierSet) -> None:
    """Convert every clause's version, raising when one will not parse.

    A :class:`SpecifierSet` keeps its clause versions as strings and
    converts them only when something compares against it, so a digit run
    past CPython's int-from-string limit is accepted here and raises a
    bare ``ValueError`` from the comparison much later.  An arbitrary
    equality (``===``) literal need not be a PEP 440 version, so only a
    failure other than :class:`InvalidVersion` rejects one.
    """
    for clause in specifier_set:
        if clause.operator == "===":
            with suppress(InvalidVersion):
                Version(clause.version)
        else:
            Version(clause.version.removesuffix(".*"))


# PEP 643 dependency-affecting METADATA fields, lowercased.
# Intersect with WheelMetadata.dynamic to detect wheels whose dep
# declarations may change at build time.
DEPENDENCY_FIELDS = frozenset({"requires-dist", "provides-extra"})

# Metadata-Version 2.2 introduced PEP 643's Dynamic field. Earlier
# formats give no static-deps guarantee.
_MIN_STATIC_METADATA_VERSION = (2, 2)


def _check_metadata_version(value: str | None, name: str, version: str) -> None:
    """Reject newer major Core Metadata formats and warn about newer minor versions."""
    if value is None:
        return

    # Compare decimal components as text so even very long versions can be reported.
    major, _, tail = value.strip().partition(".")
    major = major.lstrip("0") or "0"
    if major.isascii() and major.isdecimal() and major not in {"0", "1", "2"}:
        msg = (
            f"{name} {version} declares Metadata-Version {value!r}. "
            "Nab supports Core Metadata through 2.6."
        )
        raise ValueError(msg)

    minor = tail.partition(".")[0].lstrip("0") or "0"
    if (
        major == "2"
        and minor.isascii()
        and minor.isdecimal()
        and minor not in {"0", "1", "2", "3", "4", "5", "6"}
    ):
        logging.getLogger(__name__).warning(
            "%s %s declares Metadata-Version %r. "
            "Nab supports Core Metadata through 2.6.",
            name,
            version,
            value,
        )


def metadata_deps_are_static(metadata: WheelMetadata) -> bool:
    """Return True when a distribution's dependency fields are final.

    :pep:`643` guarantees static dependencies for 2.x metadata from 2.2 onward
    when no dependency field is marked ``Dynamic``.
    """
    if metadata.metadata_version is None:
        return False
    try:
        major, minor = (int(p) for p in metadata.metadata_version.split(".")[:2])
    except ValueError:
        return False
    supported_major, first_static_minor = _MIN_STATIC_METADATA_VERSION
    if major != supported_major or minor < first_static_minor:
        return False
    return not (DEPENDENCY_FIELDS & metadata.dynamic)


# Bound the original text and its normalized representation equally.
_MARKER_CACHE_SIZE = 8192


@lru_cache(maxsize=_MARKER_CACHE_SIZE)
def _intern_marker(marker: Marker) -> Marker:
    """Share equivalent markers across quote styles and direct references.

    The provider keys its evaluation cache on marker identity.
    """
    return marker


@lru_cache(maxsize=_MARKER_CACHE_SIZE)
def _parse_marker(text: str) -> Marker:
    """Reuse the parse when several requirements carry the same marker text."""
    return _intern_marker(Marker(text))


def _parse_dependency(text: str) -> Requirement:
    """Keep direct URLs and invalid requirement diagnostics with the full parser."""
    requirement, separator, marker = text.partition(";")
    # A semicolon can be part of a direct URL.
    if separator and "@" not in requirement:
        try:
            req = parse_requirement(requirement)
            req.marker = _parse_marker(marker)
        except (ValueError, RecursionError):
            # Report errors against the original line, including the marker.
            return parse_requirement(text)
        return req

    req = parse_requirement(text)
    if req.marker is not None:
        req.marker = _intern_marker(req.marker)
    return req


@lru_cache(maxsize=16384)
def _requirement_template(text: str) -> tuple[Requirement, str]:
    """Parse recurring wheel dependencies once and keep the template private."""
    # The header reader retains folded line endings and their indentation.
    req = _parse_dependency(text.replace("\r", "").replace("\n", ""))
    validate_specifier_versions(req.specifier)
    return req, str(req.specifier)


def _read_requirement(text: str) -> Requirement:
    """Return a dependency whose extras and specifier clauses belong to this read."""
    template, specifiers = _requirement_template(text)

    # The parsed marker is read-only. Extras and specifier clauses are mutable.
    req = Requirement.__new__(Requirement)
    req.name = template.name
    req.url = template.url
    req.marker = template.marker
    req.extras = template.extras.copy()
    req.specifier = SpecifierSet(specifiers)
    return req


class WheelMetadata(Record):
    """Parsed fields from a wheel's METADATA file."""

    __match_args__ = (
        "name",
        "version",
        "requires_python",
        "requires_dist",
        "provides_extra",
        "metadata_version",
        "dynamic",
    )

    name: str
    version: Version
    requires_python: SpecifierSet | None
    requires_dist: list[Requirement]
    provides_extra: list[str]
    metadata_version: str | None
    dynamic: frozenset[str]

    def __init__(
        self,
        name: str,
        version: Version,
        requires_python: SpecifierSet | None = None,
        requires_dist: list[Requirement] | FactoryDefault = FACTORY,
        provides_extra: list[str] | FactoryDefault = FACTORY,
        metadata_version: str | None = None,
        dynamic: frozenset[str] | FactoryDefault = FACTORY,
    ) -> None:
        """Retain parsed metadata with independent dependency collections."""
        self.name = name
        self.version = version
        self.requires_python = requires_python
        self.requires_dist = factory_value(requires_dist, list)
        self.provides_extra = factory_value(provides_extra, list)
        self.metadata_version = metadata_version
        self.dynamic = factory_value(dynamic, frozenset)

    def normalized_extras(self) -> set[str]:
        """Normalize the current ``Provides-Extra`` names without changing the list."""
        return {canonicalize_name(extra) for extra in self.provides_extra}


# The header names parse_metadata reads, lowercased.
_READ_FIELDS = frozenset(
    {
        "dynamic",
        "metadata-version",
        "name",
        "provides-extra",
        "requires-dist",
        "requires-python",
        "version",
    }
)


def metadata_header_block(text: str) -> str:
    r"""Return ``text`` cut after the earlier of its first ``\n\n`` and ``\r\n\r\n``.

    RFC 822 closes the headers at the first blank line at the latest, so the
    prefix holds every field :func:`parse_metadata` reads and parses to the
    same :class:`WheelMetadata` as the whole document.  A document with
    neither sequence comes back whole.

    ``lf + 3`` bounds the second search: it is as far as a ``\r\n\r\n``
    starting before the ``\n\n`` hit can reach.
    """
    lf = text.find("\n\n")
    crlf = text.find("\r\n\r\n", 0, None if lf == -1 else lf + 3)
    if crlf != -1:
        return text[: crlf + 4]
    if lf != -1:
        return text[: lf + 2]
    return text


def _first(fields: Mapping[str, list[str]], name: str) -> str | None:
    """Return the first value of ``name``, or ``None`` when it is absent."""
    values = fields.get(name)
    return values[0] if values else None


def _is_field_name(raw: str) -> bool:
    """Report whether ``raw`` uses only the characters a field name may hold."""
    return raw.isascii() and raw.isprintable() and " " not in raw


# A line ending closes a header only when the line under it is not a fold, so
# splitting on these leaves every folded value whole inside one logical line.
_LOGICAL_LINE = re.compile(r"\n(?![ \t])")

# The same boundary for a document that also ends lines on a bare \r, as
# email's own reader does.
_LOGICAL_LINE_CR = re.compile(r"(?:\r\n|\r(?!\n)|\n)(?![ \t])")


def _logical_line_boundary(text: str) -> re.Pattern[str]:
    """Return the logical-line boundary pattern for ``text``."""
    # Unequal counts reveal a bare CR line ending.
    if "\r" in text and text.count("\r") != text.count("\r\n"):
        return _LOGICAL_LINE_CR
    return _LOGICAL_LINE


def _logical_lines(text: str) -> list[str]:
    r"""Split RFC 822 logical lines while retaining folded line endings."""
    return _logical_line_boundary(text).split(text)


def _description_start(text: str) -> int:
    """Return the index where a ``Description:`` line starts in ``text``, or -1."""
    if text.startswith("Description:"):
        return 0
    at = text.find("\nDescription:")
    return -1 if at < 0 else at + 1


def metadata_without_description(text: str) -> str:
    """Remove the first case-sensitive ``Description:`` field and its folds."""
    start = _description_start(text)
    if start < 0:
        return text

    boundary = _logical_line_boundary(text).search(text, start)
    end = len(text) if boundary is None else boundary.end()
    return text[:start] + text[end:]


def _read_header_fields(text: str) -> dict[str, list[str]]:
    """Map each name in ``_READ_FIELDS`` that ``text`` carries to its values.

    Reads ``text`` as RFC 822 headers. A line starting with whitespace continues
    the value above it and keeps its own line ending, and a value loses the
    whitespace in front of it and its trailing line ending. A ``From `` envelope
    line carries no field. The headers stop at the first line that is neither a
    continuation nor ``name:``. Repeats of a name stay in file order.

    A value that begins on its continuation line loses that fold's leading
    whitespace. Older ``email`` keeps it and newer ``email`` does not; taking the
    newer reading parses such a value the same way on every supported
    interpreter.
    """
    fields: dict[str, list[str]] = {}
    name = ""
    value = ""
    for line in _logical_lines(text):
        first = line[:1]
        # A fold can only open the first logical line, where no field is open.
        if first in {" ", "\t"}:
            continue

        if name:
            fields.setdefault(name, []).append(value)
            name = ""

        if first == "F" and line.startswith("From "):
            continue

        colon = line.find(":")
        if colon < 0:
            break

        raw_name = line[:colon]
        candidate = raw_name.lower()

        # The set lookup can precede the validity test: U+212A is the only
        # character _is_field_name rejects that lowercases into ASCII, and no
        # _READ_FIELDS name holds the "k" it becomes.
        if candidate in _READ_FIELDS:
            name = candidate
            value = line[colon + 1 :].lstrip(" \t\r\n").rstrip("\r\n")
        elif not _is_field_name(raw_name):
            break

    if name:
        fields.setdefault(name, []).append(value)
    return fields


def parse_metadata(data: str | bytes) -> WheelMetadata:
    """Parse a METADATA file and return the fields needed for resolution."""
    if isinstance(data, bytes):
        data = data.decode("utf-8")

    # Nothing here reads the long description.
    fields = _read_header_fields(metadata_header_block(data))

    name = (_first(fields, "name") or "").strip()
    if not name:
        err = "METADATA missing required Name field"
        raise ValueError(err)

    version_str = _first(fields, "version")
    if not version_str:
        err = "METADATA missing required Version field"
        raise ValueError(err)

    metadata_version = _first(fields, "metadata-version")
    _check_metadata_version(metadata_version, name, version_str)

    try:
        version = intern_version(version_str)
    except ValueError as exc:
        err = f"METADATA for {name} has invalid Version {version_str!r}: {exc}"
        raise ValueError(err) from exc

    requires_python_str = _first(fields, "requires-python")
    requires_python = None
    if requires_python_str:
        try:
            requires_python = SpecifierSet(requires_python_str)
            validate_specifier_versions(requires_python)
        except ValueError as exc:
            # A malformed Requires-Python is invalid metadata; raise rather
            # than silently drop the field.
            err = (
                f"METADATA for {name}=={version_str} has an invalid "
                f"Requires-Python: {requires_python_str!r}"
            )
            raise ValueError(err) from exc

    try:
        requires_dist = [_read_requirement(r) for r in fields.get("requires-dist", ())]
    except ValueError as exc:
        err = f"METADATA for {name}=={version_str} has an invalid Requires-Dist: {exc}"
        raise ValueError(err) from exc

    provides_extra = [e.strip() for e in fields.get("provides-extra", ())]

    # PEP 643 field names are case-insensitive, and RFC 822 makes surrounding
    # whitespace insignificant.
    dynamic = frozenset(d.strip().lower() for d in fields.get("dynamic", ()))

    return WheelMetadata(
        name=name,
        version=version,
        requires_python=requires_python,
        requires_dist=requires_dist,
        provides_extra=provides_extra,
        metadata_version=metadata_version,
        dynamic=dynamic,
    )
