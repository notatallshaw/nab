"""File records shared by the index reader and resolver."""

# ruff: noqa: SLF001 - Construction and deferred parsing share this module's slots.

from __future__ import annotations

__lazy_modules__ = (
    "nab_index.simple.hashes",
    "sys",
    "urllib.parse",
)

import sys
from typing import TYPE_CHECKING, overload
from urllib.parse import urlsplit, urlunsplit

from .._compat import override
from .._records import HashableRecord
from .hashes import parse_hash_table, sidecar_hash

if TYPE_CHECKING:
    from pathlib import Path

    from .json_values import JsonObject, JsonValue

    _StoredHashTable = str | tuple[str, JsonValue] | JsonObject
    _FileHashes = tuple[tuple[str, str], ...]
    _HashesForRehydration = _FileHashes | JsonObject | str
    _SidecarForRehydration = tuple[str, str] | JsonObject | str | None

__all__ = [
    "DistFile",
    "SdistFile",
    "WheelFile",
    "defer_hashes",
    "defer_sidecar_hash",
    "rehydrated_sdist",
    "rehydrated_wheel",
    "release_wheel_payload",
    "with_requires_python",
]


def _compact_table(
    table: JsonObject, *, intern_algorithm: bool = False
) -> _StoredHashTable:
    """Return the form of ``table`` a record holds until something reads it.

    An index almost always publishes one sha256 digest, and that is held as the
    digest alone. Any other one-entry table with a string name is held as an
    ``(algo, digest)`` pair. Rehydrated rows already share their algorithm names.
    Intern names on the paths that hold tables from independent records.
    """
    if len(table) == 1:
        # Looking sha256 up directly skips building the items view.
        sha256 = table.get("sha256")
        if type(sha256) is str:
            return sha256

        ((algo, digest),) = table.items()
        if type(algo) is str:
            return (sys.intern(algo) if intern_algorithm else algo, digest)
    return table


@overload
def _expand_table(held: _StoredHashTable) -> JsonObject: ...


@overload
def _expand_table(held: None) -> None: ...


def _expand_table(held: _StoredHashTable | None) -> JsonObject | None:
    """Return ``held`` as the index served it, undoing :func:`_compact_table`."""
    if isinstance(held, str):
        return {"sha256": held}
    if isinstance(held, tuple):
        algo, digest = held

        return {algo: digest}

    return held


def _compact_rehydration_cell(raw: JsonObject) -> JsonObject | str:
    """Keep a raw SHA256 table in the form the rehydration factories accept."""
    if len(raw) == 1:
        digest = raw.get("sha256")
        if type(digest) is str:
            return digest
    return raw


class _DeferredIntegrity:
    """Parses a record's ``hashes`` table the first time something reads it.

    A deferred record has nothing in the parsed slot and the index's own table
    beside it, so a listing pays the integrity parse only for the files a
    resolve reads.  ``__getattr__`` runs only once ordinary lookup has failed,
    so a record whose slot holds a parsed value reads it straight out.

    A read leaves the raw table in place.  The fetching and the resolving
    thread hold the same records, so both may run the parse at once, and both
    then store the same value.
    """

    __slots__ = ("_raw_hashes",)

    _raw_hashes: _StoredHashTable | None
    hashes: _FileHashes

    def __getattr__(self, name: str) -> object:
        if name != "hashes":
            raise AttributeError(name)

        value = parse_hash_table(_expand_table(self._raw_hashes))
        setattr(self, name, value)
        return value

    def raw_hashes(self) -> JsonObject | None:
        """Return the ``hashes`` table this record was built from, else ``None``."""
        try:
            return _expand_table(self._raw_hashes)
        except AttributeError:
            return None

    def hashes_for_rehydration(self) -> _HashesForRehydration:
        """Return hashes as a parsed value or an unparsed rehydration cell."""
        record_type = type(self)
        if record_type is not WheelFile and record_type is not SdistFile:
            # Custom records retain the raw-reader override contract.
            raw = self.raw_hashes()
            return self.hashes if raw is None else _compact_rehydration_cell(raw)

        try:
            held = self._raw_hashes
        except AttributeError:
            return self.hashes

        if held is None:
            return self.hashes
        if type(held) is str:
            return held

        return _compact_rehydration_cell(_expand_table(held))


def defer_hashes(record: WheelFile | SdistFile, table: JsonValue) -> None:
    """Hold ``table`` unparsed, so ``record.hashes`` parses it on first read.

    Only a PEP 691 table has pairs to defer; any other value leaves
    ``record.hashes`` as the caller built it.
    """
    if not isinstance(table, dict):
        return

    del record.hashes
    record._raw_hashes = _compact_table(table, intern_algorithm=True)


def defer_sidecar_hash(wheel: WheelFile, table: JsonValue) -> None:
    """Hold ``table`` unparsed, so ``wheel.metadata_hash`` parses it on first read.

    PEP 714's bare ``true`` promises a sidecar without publishing a digest, so
    only a table defers.
    """
    if not isinstance(table, dict):
        return

    del wheel.metadata_hash
    wheel._raw_metadata = _compact_table(table, intern_algorithm=True)


class WheelFile(_DeferredIntegrity, HashableRecord):
    """Wheel file record returned by the Simple-API client.

    ``hashes`` is a tuple of ``(algorithm, hex_digest)`` pairs in the
    order PEP 691 declared them (tuple form keeps the record
    hashable).  ``has_metadata`` says whether the index advertised a
    PEP 658/714 sidecar.

    ``local_path`` is set for a wheel served from a local index, so a
    caller need not reverse the ``file:`` URL, which is lossy across
    platforms.

    ``metadata_hash`` is the published ``(algorithm, hex_digest)`` for
    the PEP 658/714 sidecar, or ``None`` when the index advertised the
    sidecar without a hash.

    A record built from a listing holds the index's own tables and parses
    ``hashes`` and ``metadata_hash`` on first read (:func:`defer_hashes`,
    :func:`rehydrated_wheel`).
    """

    __match_args__ = (
        "filename",
        "url",
        "version",
        "requires_python",
        "has_metadata",
        "upload_time",
        "hashes",
        "size",
        "local_path",
        "metadata_hash",
    )

    __slots__ = (*__match_args__, "_metadata_url", "_raw_metadata")

    # Older pickles can contain the derived URL alone.
    _metadata_url: tuple[str, str] | str | None
    _raw_metadata: _StoredHashTable | None
    filename: str
    url: str
    version: str
    requires_python: str | None
    has_metadata: bool
    upload_time: str | None
    hashes: _FileHashes
    size: int | None
    local_path: Path | None
    metadata_hash: tuple[str, str] | None

    yanked: bool | str = False

    def __init__(  # noqa: PLR0913 - One argument per record field.
        self,
        filename: str,
        *,
        url: str,
        version: str,
        requires_python: str | None,
        has_metadata: bool,
        upload_time: str | None,
        hashes: _FileHashes = (),
        size: int | None = None,
        local_path: Path | None = None,
        metadata_hash: tuple[str, str] | None = None,
    ) -> None:
        """Retain the distribution fields in their slots."""
        self.filename = filename
        self.url = url
        self.version = version
        self.requires_python = requires_python
        self.has_metadata = has_metadata
        self.upload_time = upload_time
        self.hashes = hashes
        self.size = size
        self.local_path = local_path
        self.metadata_hash = metadata_hash

    @override
    def __getattr__(self, name: str) -> object:
        """Parse deferred integrity hashes on first access."""
        if name != "metadata_hash":
            return super().__getattr__(name)

        value = sidecar_hash(_expand_table(self._raw_metadata))
        setattr(self, name, value)
        return value

    def raw_sidecar(self) -> JsonObject | None:
        """Return the sidecar value this wheel was built from, else ``None``."""
        try:
            return _expand_table(self._raw_metadata)
        except AttributeError:
            return None

    def sidecar_for_rehydration(self) -> _SidecarForRehydration:
        """Return a parsed sidecar hash or its unparsed rehydration cell."""
        if type(self) is not WheelFile:
            # Custom records retain the raw-reader override contract.
            raw = self.raw_sidecar()
            return self.metadata_hash if raw is None else _compact_rehydration_cell(raw)

        try:
            held = self._raw_metadata
        except AttributeError:
            return self.metadata_hash

        if held is None:
            return self.metadata_hash
        if type(held) is str:
            return held

        return _compact_rehydration_cell(_expand_table(held))

    @property
    def metadata_url(self) -> str | None:
        """Return the PEP 658/714 metadata URL, or None when unsupported.

        The suffix goes on the path, so a PEP 503 hash fragment is dropped.
        An empty URL answers ``None``: no listing entry carries one, so it
        marks a record :func:`release_wheel_payload` has reached.
        """
        url = self.url
        if not self.has_metadata or not url:
            return None

        try:
            cached = self._metadata_url
        except AttributeError:
            cached = None
        if isinstance(cached, tuple) and cached[0] is url:
            return cached[1]

        parts = urlsplit(url)
        sidecar = urlunsplit(parts._replace(path=parts.path + ".metadata", fragment=""))
        self._metadata_url = (url, sidecar)
        return sidecar


def release_wheel_payload(wheel: WheelFile) -> None:
    """Drop what only an installable wheel still reads.

    A wheel the target's tags refuse is never fetched, verified or written
    to a lock, so its URL, integrity tables and sidecar declaration have no
    reader left.  The record stays in the listing for the version tallies
    and the diagnosis walk.  Only the raw tables go, so a record that
    parsed its hashes at construction keeps them.

    The URL is cleared first so a concurrent reader can order itself
    against the release: an empty URL makes :attr:`WheelFile.metadata_url`
    answer ``None``, so a reader that takes a hash and then a URL that is
    still there took the hash before the release began.
    """
    wheel.url = ""
    wheel.has_metadata = False
    wheel._metadata_url = None

    # A deferred slot holding ``None`` reads back as one holding nothing.
    wheel._raw_hashes = None
    wheel._raw_metadata = None


def rehydrated_wheel(  # noqa: PLR0913, PLR0917 - the record's fields, in its own order
    filename: str,
    url: str,
    version: str,
    requires_python: str | None,
    has_metadata: bool,  # noqa: FBT001 - Serialized record field, not a behavior flag.
    upload_time: str | None,
    hashes: _HashesForRehydration,
    size: int | None,
    metadata_hash: _SidecarForRehydration,
) -> WheelFile:
    """Return a wheel from decoded remote listing fields.

    ``hashes`` and ``metadata_hash`` each take either a parsed value or the
    index's own table. A string represents a raw ``{"sha256": digest}`` table.
    Both raw forms are parsed on the field's first read.
    Deferring a field means leaving its slot unwritten, which
    ``__init__`` cannot do, so this writes the slots directly.

    ``local_path`` is ``None``: remote listings carry none.
    """
    wheel = WheelFile.__new__(WheelFile)
    wheel.filename = filename
    wheel.url = url
    wheel.version = version
    wheel.requires_python = requires_python
    wheel.has_metadata = has_metadata
    wheel.upload_time = upload_time
    wheel.size = size
    wheel.local_path = None

    if isinstance(hashes, str):
        wheel._raw_hashes = hashes
    elif isinstance(hashes, dict):
        wheel._raw_hashes = _compact_table(hashes)
    else:
        wheel.hashes = hashes

    if isinstance(metadata_hash, str):
        wheel._raw_metadata = metadata_hash
    elif isinstance(metadata_hash, dict):
        wheel._raw_metadata = _compact_table(metadata_hash)
    else:
        wheel.metadata_hash = metadata_hash

    return wheel


class SdistFile(_DeferredIntegrity, HashableRecord):
    """A source distribution from the Simple API.

    See :class:`WheelFile` for the meaning of ``hashes``, ``size`` and
    ``local_path``.
    """

    __slots__ = __match_args__ = (
        "filename",
        "url",
        "version",
        "requires_python",
        "upload_time",
        "hashes",
        "size",
        "local_path",
    )

    filename: str
    url: str
    version: str
    requires_python: str | None
    upload_time: str | None
    hashes: _FileHashes
    size: int | None
    local_path: Path | None

    yanked: bool | str = False

    def __init__(
        self,
        filename: str,
        url: str,
        version: str,
        requires_python: str | None,
        upload_time: str | None,
        hashes: _FileHashes = (),
        size: int | None = None,
        local_path: Path | None = None,
    ) -> None:
        """Retain the distribution fields in their slots."""
        self.filename = filename
        self.url = url
        self.version = version
        self.requires_python = requires_python
        self.upload_time = upload_time
        self.hashes = hashes
        self.size = size
        self.local_path = local_path


def rehydrated_sdist(
    filename: str,
    url: str,
    version: str,
    requires_python: str | None,
    upload_time: str | None,
    hashes: _HashesForRehydration,
    size: int | None,
) -> SdistFile:
    """Return a source distribution rebuilt from a cached listing row.

    See :func:`rehydrated_wheel`; a source distribution has only ``hashes``
    to defer.
    """
    sdist = SdistFile.__new__(SdistFile)
    sdist.filename = filename
    sdist.url = url
    sdist.version = version
    sdist.requires_python = requires_python
    sdist.upload_time = upload_time
    sdist.size = size
    sdist.local_path = None

    if isinstance(hashes, str):
        sdist._raw_hashes = hashes
    elif isinstance(hashes, dict):
        sdist._raw_hashes = _compact_table(hashes)
    else:
        sdist.hashes = hashes

    return sdist


# Either distribution shape a listing can offer for one version.
DistFile = WheelFile | SdistFile


def with_requires_python(file: DistFile, requires_python: str | None) -> DistFile:
    """Copy a distribution file with the supplied Python requirement."""
    fields = {name: getattr(file, name) for name in file.record_fields()}
    fields["requires_python"] = requires_python
    return type(file)(**fields)
