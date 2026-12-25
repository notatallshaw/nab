"""Store native file filters beside the complete parsed Simple API page.

A record starts with a JSON line identifying the source and the scopes observed
during one resolve. Filters and prefetch share positions in one file list.
Dense selections refer to the checked source page. Sparse selections carry
their own smaller file pool to avoid decoding rejected files.
"""

from __future__ import annotations

import json
from contextlib import suppress
from functools import partial
from typing import TYPE_CHECKING, NamedTuple

import packaging

from .._json_decode import decode_json, json_array, json_bool, json_text
from .._version import __version__
from ..artifacts import intern_version
from ..simple.snapshot import (
    FileFilterCounts,
    FileFilterKey,
    FileFilterResult,
    ListingSnapshot,
)
from ..simple.yanked import YankedListing
from . import _parsed_listing
from ._policy import CachePolicy, parse_body_digest

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from packaging.version import Version

    from ..simple.files import DistFile
    from ..simple.json_values import JsonValue
    from ..simple.listing import ListingDiagnostics
    from ._store import OnDiskCache

__all__ = ["PreparedListing", "PreparedListingCache"]

# Bump the version if a file filter changes its admission, ordering or counters.
_FORMAT = (2, __version__, _parsed_listing.FORMAT_VERSION, packaging.__version__)


class PreparedListing(NamedTuple):
    """A complete page snapshot, its speculative file window and its report."""

    snapshot: ListingSnapshot
    prefetch: list[DistFile]
    diagnostics: ListingDiagnostics


def _complete(blob: bytes, policy: CachePolicy) -> list[DistFile]:
    listing = _parsed_listing.decode_listing(blob, policy)
    if listing is None:
        msg = "Saved file filters reference an invalid parsed listing"
        raise ValueError(msg)

    return listing.files


def _count(value: JsonValue) -> int:
    if type(value) is not int or value < 0:
        msg = "expected a nonnegative count"
        raise TypeError(msg)

    return value


def _filter_key(value: JsonValue) -> FileFilterKey:
    fields = json_array(value)
    python, tags, dist, metadata, allow_zip, release, cutoff = fields
    return FileFilterKey(
        json_text(python),
        json_text(tags),
        json_text(dist),
        json_text(metadata),
        json_bool(allow_zip),
        None if release is None else json_text(release),
        None if cutoff is None else json_text(cutoff),
    )


class _PageKey(NamedTuple):
    body_digest: str
    page_url: str | None
    parsed_digest: str
    prefetch_window: int


def _page_key(value: JsonValue) -> _PageKey:
    body, url, source, window = json_array(value)
    body_digest = parse_body_digest(body)
    source_digest = parse_body_digest(source)
    if body_digest is None or source_digest is None:
        msg = "invalid source page digest"
        raise ValueError(msg)

    return _PageKey(
        body_digest,
        None if url is None else json_text(url),
        source_digest,
        _count(window),
    )


class _DecodedViews(NamedTuple):
    filters: dict[FileFilterKey, FileFilterResult]
    withdrawn: frozenset[str]
    prefetch: list[DistFile]
    diagnostics: ListingDiagnostics
    complete: list[DistFile] | None


def _file_pairs(
    files: list[DistFile], aliases: JsonValue
) -> list[tuple[Version, DistFile]]:
    saved_aliases = json_array(aliases)
    if not saved_aliases:
        return [(intern_version(file.version), file) for file in files]

    # A wheel named 1.0 can belong to a release pinned as 1. Restore the
    # version the provider chose before filtering wheels by tag.
    labels = [file.version for file in files]
    for alias in saved_aliases:
        position, label = json_array(alias)
        slot = _count(position)
        text = json_text(label)
        if intern_version(text) != intern_version(labels[slot]):
            msg = "different release in file alias"
            raise ValueError(msg)

        labels[slot] = text
    return [
        (intern_version(label), file) for label, file in zip(labels, files, strict=True)
    ]


def _check_slots(slots: JsonValue, size: int) -> None:
    """Verify source references without opening another file during cache verify."""
    for slot in json_array(slots):
        if _count(slot) >= size:
            msg = "invalid source position"
            raise ValueError(msg)


def _decode_filters(
    views: JsonValue, pairs: list[tuple[Version, DistFile]] | None, size: int
) -> dict[FileFilterKey, FileFilterResult]:
    """Restore filters from a file pool or just check references to an absent pool."""
    filters = {}
    previous_slots: tuple[int, ...] = ()
    rows: tuple[tuple[Version, DistFile], ...] = ()
    for item in json_array(views):
        scope, slots, delta, rejected = json_array(item)
        tag_counts = []
        for entry in json_array(rejected):
            version_text, count = json_array(entry)
            tag_counts.append((intern_version(json_text(version_text)), _count(count)))

        filter_key = _filter_key(scope)
        counts = FileFilterCounts(*(_count(n) for n in json_array(delta)))
        if pairs is None:
            _check_slots(slots, size)
        else:
            # Adjacent targets often admit the same files. Validate positions
            # before comparing them because a JSON boolean can equal an integer.
            positions = tuple(map(_count, json_array(slots)))
            if positions != previous_slots:
                rows = tuple(map(pairs.__getitem__, positions))
                previous_slots = positions

            filters[filter_key] = FileFilterResult(rows, counts, tuple(tag_counts))

    return filters


def _unpack(
    saved: bytes, expected: _PageKey | None, source: bytes | None
) -> _DecodedViews | None:
    header, pool = saved.split(b"\n", 1)
    stamp, origin, withdrawn, tail, aliases, views = json_array(decode_json(header))
    if stamp != list(_FORMAT):
        return None

    key = _page_key(origin)
    if expected is not None and key != expected:
        return None

    # A decimal row count in place of a pool refers to the checked source.
    shared = pool.isdigit()
    size = int(pool) if shared else 0
    decoded = None
    files: list[DistFile] = []
    if shared and json_array(aliases):
        msg = "unexpected source aliases"
        raise ValueError(msg)

    payload = source if shared else pool
    if payload is None:
        _check_slots(tail, size)
    else:
        policy = CachePolicy(0, 0, None, key.page_url, key.body_digest)
        decoded = _parsed_listing.decode_listing(payload, policy)
        if decoded is None or (shared and len(decoded.files) != size):
            msg = "invalid file pool"
            raise ValueError(msg)

        files = decoded.files

    pairs = _file_pairs(files, aliases)

    filters = _decode_filters(views, None if decoded is None else pairs, size)
    versions = frozenset(json_text(v) for v in json_array(withdrawn))
    if decoded is None:
        return None

    return _DecodedViews(
        filters,
        versions,
        [files[_count(i)] for i in json_array(tail)],
        decoded.diagnostics,
        files if shared else None,
    )


def corruption_reason(blob: bytes) -> str | None:
    """Check a stored filter record without requiring the page to remain fresh."""
    try:
        _unpack(blob, None, None)
    except (ValueError, IndexError, TypeError, OverflowError):
        return "invalid file filter record"
    return None


def _source_positions(
    full: list[DistFile], records: list[DistFile]
) -> list[int] | None:
    """Reuse the full page when decoding it adds at most 5% more rows."""
    if len(full) - len(records) > len(records) // 20:
        return None

    # A retained selection can still reference a separately decoded pool.
    positions = {id(file): i for i, file in enumerate(full)}
    try:
        return [positions[id(file)] for file in records]
    except KeyError:
        return None


def _pack(page: PreparedListing, key: _PageKey) -> bytes:
    # Share a release's artifact across all targets that admit it.
    records: list[DistFile] = []
    slots: dict[tuple[int, str], int] = {}
    aliases: list[tuple[int, str]] = []

    def slot(file: DistFile, version: str) -> int:
        record_key = (id(file), version)
        found = slots.get(record_key)
        if found is None:
            found = slots[record_key] = len(records)
            records.append(file)
            if version != file.version:
                aliases.append((found, version))
        return found

    prefetch = [slot(file, file.version) for file in page.prefetch]
    views = []
    for scope, result in page.snapshot.filters_for_storage().items():
        rows = [slot(file, str(v)) for v, file in result.files]
        rejected = [(str(v), n) for v, n in result.tag_exclusions]
        views.append((scope, rows, result.counters, rejected))

    full = page.snapshot.loaded_files()
    order = None if aliases or full is None else _source_positions(full, records)
    if full is None or order is None:
        pool = _parsed_listing.encode(
            records,
            key.body_digest,
            page_url=key.page_url,
            all_yanked=page.diagnostics.all_yanked,
        )
    else:
        pool = str(len(full)).encode()
        prefetch = [order[i] for i in prefetch]
        for _, rows, _, _ in views:
            rows[:] = [order[i] for i in rows]

    header = (
        _FORMAT,
        key,
        sorted(page.snapshot.withdrawn_versions),
        prefetch,
        aliases,
        views,
    )
    return json.dumps(header, separators=(",", ":")).encode() + b"\n" + pool


class PreparedListingCache:
    """Hold file filters from the current resolve and replace stale disk entries."""

    def __init__(
        self,
        cache: OnDiskCache,
        wanted: int,
        prefetch: Callable[[Sequence[DistFile], int], list[DistFile]],
    ) -> None:
        """Bind the cache to the fetch window used by this operation."""
        self._cache = cache
        self._wanted = wanted
        self._prefetch = prefetch
        self._pages: dict[str, tuple[PreparedListing, _PageKey]] = {}

    def read(self, package: str, *, offline: bool) -> PreparedListing | None:
        """Read a fresh or offline page, capturing new native views on a miss."""
        policy = self._cache.get_simple_policy(package)
        if policy is None or not (offline or policy.is_fresh()):
            return None

        return self.read_confirmed(package, policy)

    def read_confirmed(
        self, package: str, policy: CachePolicy
    ) -> PreparedListing | None:
        """Read the parsed page and filters bound to this response URL and digest."""
        if policy.body_digest is None:
            return None

        checked = self._cache.get_parsed_source(package)
        if checked is None:
            return None

        source, source_digest = checked
        key = _PageKey(policy.body_digest, policy.page_url, source_digest, self._wanted)
        saved = self._cache.get_file_filters(package)
        page = None
        if saved is not None:
            with suppress(ValueError, IndexError, TypeError, OverflowError):
                decoded = _unpack(saved, key, source)
                if decoded is not None:
                    full = decoded.complete
                    snapshot = ListingSnapshot(
                        partial(_complete, source, policy) if full is None else full,
                        withdrawn_versions=decoded.withdrawn,
                        filters=decoded.filters,
                    )
                    page = PreparedListing(
                        snapshot, decoded.prefetch, decoded.diagnostics
                    )
        if page is None:
            listing = _parsed_listing.decode_listing(source, policy)
            if listing is None or not listing.files:
                return None

            files = listing.files
            snapshot = ListingSnapshot(
                files,
                withdrawn_versions=(
                    frozenset(files.withdrawn_versions)
                    if isinstance(files, YankedListing)
                    else frozenset()
                ),
            )
            page = PreparedListing(
                snapshot, self._prefetch(files, self._wanted), listing.diagnostics
            )

        self._pages[package] = (page, key)
        return page

    def flush(self) -> None:
        """Publish filters bound to the same checked source snapshot."""
        for package, (page, key) in self._pages.items():
            if page.snapshot.changed:
                self._cache.put_file_filters(package, _pack(page, key))
        self._pages.clear()
