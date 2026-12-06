"""Store native file filters beside the complete parsed Simple API page.

A record starts with a JSON line identifying the source and the scopes observed
during one resolve. The remaining bytes are an ordinary parsed listing shared
by the prefetch window and all saved filters. Each filter references its files
by position and retains its ordering, canonical versions and exclusion counts.
"""

from __future__ import annotations

import json
from contextlib import suppress
from functools import partial
from typing import TYPE_CHECKING, NamedTuple

import packaging

from nab_provider.metadata import intern_version
from nab_provider.store import (
    FileFilterCounts,
    FileFilterKey,
    FileFilterResult,
    ListingSnapshot,
)
from nab_provider.yanking import YankedListing

from .._json_decode import decode_json
from .._version import __version__
from . import _parsed_listing
from ._policy import CachePolicy, parse_body_digest

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from packaging.version import Version

    from nab_provider.records import DistFile

    from .._json_decode import JsonValue
    from .._listing import ListingDiagnostics
    from ._store import OnDiskCache

__all__ = ["PreparedListing", "PreparedListingCache"]

# Bump the version if a file filter changes its admission, ordering or counters.
_FORMAT = (1, __version__, _parsed_listing.FORMAT_VERSION, packaging.__version__)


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


def _list(value: JsonValue) -> list[JsonValue]:
    if not isinstance(value, list):
        msg = "expected a list"
        raise TypeError(msg)

    return value


def _text(value: JsonValue) -> str:
    if not isinstance(value, str):
        msg = "expected text"
        raise TypeError(msg)

    return value


def _count(value: JsonValue) -> int:
    if type(value) is not int or value < 0:
        msg = "expected a nonnegative count"
        raise TypeError(msg)

    return value


def _bool(value: JsonValue) -> bool:
    if type(value) is not bool:
        msg = "expected a boolean"
        raise TypeError(msg)

    return value


def _filter_key(value: JsonValue) -> FileFilterKey:
    fields = _list(value)
    # Earlier records could only be written without an upload cutoff.
    if len(fields) == len(FileFilterKey._fields) - 1:
        fields = [*fields, None]

    python, tags, dist, metadata, allow_zip, release, cutoff = fields
    return FileFilterKey(
        _text(python),
        _text(tags),
        _text(dist),
        _text(metadata),
        _bool(allow_zip),
        None if release is None else _text(release),
        None if cutoff is None else _text(cutoff),
    )


class _PageKey(NamedTuple):
    body_digest: str
    page_url: str | None
    parsed_digest: str
    prefetch_window: int


def _page_key(value: JsonValue) -> _PageKey:
    body, url, source, window = _list(value)
    body_digest = parse_body_digest(body)
    source_digest = parse_body_digest(source)
    if body_digest is None or source_digest is None:
        msg = "invalid source page digest"
        raise ValueError(msg)

    return _PageKey(
        body_digest, None if url is None else _text(url), source_digest, _count(window)
    )


class _DecodedViews(NamedTuple):
    filters: dict[FileFilterKey, FileFilterResult]
    withdrawn: frozenset[str]
    prefetch: list[DistFile]
    diagnostics: ListingDiagnostics


def _file_pairs(
    files: list[DistFile], aliases: JsonValue
) -> list[tuple[Version, DistFile]]:
    saved_aliases = _list(aliases)
    if not saved_aliases:
        return [(intern_version(file.version), file) for file in files]

    # A wheel named 1.0 can belong to a release pinned as 1. Restore the
    # version the provider chose before filtering wheels by tag.
    labels = [file.version for file in files]
    for alias in saved_aliases:
        position, label = _list(alias)
        slot = _count(position)
        text = _text(label)
        if intern_version(text) != intern_version(labels[slot]):
            msg = "different release in file alias"
            raise ValueError(msg)

        labels[slot] = text
    return [
        (intern_version(label), file) for label, file in zip(labels, files, strict=True)
    ]


def _unpack(saved: bytes, expected: _PageKey | None) -> _DecodedViews | None:
    header, pool = saved.split(b"\n", 1)
    stamp, origin, withdrawn, tail, aliases, views = _list(decode_json(header))
    if stamp != list(_FORMAT):
        return None

    key = _page_key(origin)
    if expected is not None and key != expected:
        return None

    policy = CachePolicy(0, 0, None, key.page_url, key.body_digest)
    decoded = _parsed_listing.decode_listing(pool, policy)
    if decoded is None:
        msg = "invalid file pool"
        raise ValueError(msg)

    files = decoded.files
    pairs = _file_pairs(files, aliases)

    filters = {}
    for item in _list(views):
        scope, slots, delta, rejected = _list(item)
        tag_counts = []
        for entry in _list(rejected):
            version_text, count = _list(entry)
            tag_counts.append((intern_version(_text(version_text)), _count(count)))
        filters[_filter_key(scope)] = FileFilterResult(
            tuple(pairs[_count(slot)] for slot in _list(slots)),
            FileFilterCounts(*(_count(n) for n in _list(delta))),
            tuple(tag_counts),
        )
    return _DecodedViews(
        filters,
        frozenset(_text(v) for v in _list(withdrawn)),
        [files[_count(i)] for i in _list(tail)],
        decoded.diagnostics,
    )


def corruption_reason(blob: bytes) -> str | None:
    """Check a stored filter record without requiring the page to remain fresh."""
    try:
        _unpack(blob, None)
    except (ValueError, IndexError, TypeError, OverflowError):
        return "invalid file filter record"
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
    header = (
        _FORMAT,
        key,
        sorted(page.snapshot.withdrawn_versions),
        prefetch,
        aliases,
        views,
    )
    pool = _parsed_listing.encode(
        records,
        key.body_digest,
        page.diagnostics.zip_sdists,
        page_url=key.page_url,
        all_yanked=page.diagnostics.all_yanked,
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
                decoded = _unpack(saved, key)
                if decoded is not None:
                    snapshot = ListingSnapshot(
                        partial(_complete, source, policy),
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
                lambda: files,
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
