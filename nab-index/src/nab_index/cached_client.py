"""Disk-cached PyPI Simple API client.

Drives an :class:`~nab_index.http.transport.AsyncHttpTransport` and consults a
:class:`~nab_index.cache.CacheBackend` before any HTTP call. Honors a small
subset of RFC 9111: fresh entries are served directly, stale entries are
revalidated with ``If-None-Match``, a listing the origin marks ``no-cache`` or
``no-store`` gets no freshness window of its own, and PEP 658 metadata + sdist
PKG-INFO are treated as immutable (cached forever; never revalidated).
"""

from __future__ import annotations

__lazy_modules__ = (
    "asyncio",
    "datetime",
    "hashlib",
    "nab_index._json_decode",
    "nab_index._simple_media",
    "nab_index.archive.sdist",
    "nab_index.cache",
    "nab_index.cache._parsed_listing",
    "nab_index.cache.prepared_listing",
    "nab_index.http.transport",
    "nab_index.lazy_wheel",
    "nab_index.urls",
    "nab_provider.records",
    "nab_provider.store",
    "packaging.utils",
    "time",
)

import asyncio
import hashlib
import logging
import re
import threading
import time
from datetime import timezone
from typing import TYPE_CHECKING, ParamSpec, overload

from packaging.utils import canonicalize_name

from nab_candidates.records import Record
from nab_provider.errors import MalformedSimpleResponseError, MetadataHashMismatchError
from nab_provider.records import ACCEPTED_HASH_ALGORITHMS, select_artifact_hash
from nab_provider.serialization import SimpleSerialization
from nab_provider.store import sdist_artifact_key
from nab_provider.value import replace

from ._json_decode import decode_json
from ._listing import ListingDiagnostics, ListingReports, ListingResult
from ._simple_media import simple_accept_header
from .archive.sdist import read_sdist_metadata, verify_sdist_hash
from .cache import (
    CacheBackend,
    CachePolicy,
    OfflineError,
    OnDiskCache,
    is_sendable_etag,
)
from .cache._parsed_listing import (
    ParsedListing,
    decode_listing,
)
from .cache._parsed_listing import (
    corruption_reason as _parsed_corruption,
)
from .cache._parsed_listing import (
    encode as _encode_parsed,
)
from .cache.prepared_listing import PreparedListing, PreparedListingCache
from .client import (
    _HTTP_NOT_FOUND,
    DEFAULT_INDEX,
    SdistFile,
    WheelFile,
    _header,
    _listing_body,
    _parse_files,
    holds_named_files,
    holds_only_yanked,
    holds_unreachable_link,
    holds_unreadable_format,
    malformed_listing_error,
    zip_sdist_versions,
)
from .http.transport import IDENTITY_HEADERS, raise_unless_ok
from .lazy_wheel import (
    RangeCapabilityMemo,
    RangeMetadataResult,
    RangeOutcome,
    read_wheel_metadata_over_range,
)
from .urls import url_for_diagnostic

if TYPE_CHECKING:
    from collections.abc import Callable

    from packaging.utils import NormalizedName
    from typing_extensions import Self

    from ._json_decode import JsonValue
    from .http.transport import AsyncHttpTransport, HttpResponse

__all__ = [
    "CachedAsyncSimpleClient",
    "ListingResult",
    "ParsedCacheStats",
    "SdistArchiveHold",
    "read_fresh_listing",
    "read_fresh_parsed_listing",
]

logger = logging.getLogger(__name__)
_MAX_POLICY_WRITES = 4
_CacheWriteArgs = ParamSpec("_CacheWriteArgs")


class ParsedCacheStats(Record):
    """Mutable counters for parsed-listing cache outcomes on the fetcher thread.

    One instance is shared across every per-index client in a run and read once
    after it, so a benchmark can confirm a warm resolve serves parsed blobs
    rather than reparsing.

    Every consult of ``get_files`` that reaches the blob bumps exactly one
    counter, on a cached read and on a revalidation alike: ``hit`` when a
    present blob binds the policy's body and is served without reading the raw
    body; ``miss`` when no blob was present; ``rebuild`` when a blob was
    present but was not served (a stale digest, a different build, corruption,
    or no records in it).

    ``rebuild`` says the blob did not answer, not that one was written: on a
    304 the fallback reparses the raw body and leaves the blob in place.
    """

    __slots__ = __match_args__ = ("hit", "miss", "rebuild")

    hit: int
    miss: int
    rebuild: int

    def __init__(self, hit: int = 0, miss: int = 0, rebuild: int = 0) -> None:
        """Initialize the listing-cache outcome counters."""
        self.hit = hit
        self.miss = miss
        self.rebuild = rebuild


_DEFAULT_MAX_AGE = 600
_HTTP_NOT_MODIFIED = 304
_AGE_RE = re.compile(r"\A\s*(\d+)\s*\Z")
_SECONDS_CEILING = 2**31
_SECONDS_CEILING_DIGITS = len(str(_SECONDS_CEILING))
_DEFAULT_HELD_ARCHIVES = 50


def _parse_seconds(digits: str) -> int:
    """Return a ``delta-seconds`` digit run as an int.

    RFC 9110 5.6.7 allows leading zeros, sets no length limit on the run, and
    caps a value too large to represent at 2**31. ``int`` refuses a string past
    4300 digits, so the padding is stripped before the run is measured.
    """
    trimmed = digits.lstrip("0")

    if len(trimmed) > _SECONDS_CEILING_DIGITS:
        return _SECONDS_CEILING
    return min(int(trimmed or "0"), _SECONDS_CEILING)


def _cache_control_lifetime(cache_control: str | None) -> int | None:
    """Return the explicit freshness lifetime, including required revalidation."""
    if cache_control is None:
        return None

    if '"' in cache_control:
        # Only quoted fields need urllib.request to distinguish commas inside a value.
        from urllib.request import parse_http_list  # noqa: PLC0415

        directives = parse_http_list(cache_control)
    else:
        directives = cache_control.split(",")

    max_age = None
    for directive in directives:
        name, _, value = directive.partition("=")
        name = name.strip().lower()
        if name in {"no-cache", "no-store"}:
            return 0
        if name != "max-age" or max_age is not None:
            continue

        value = value.strip()
        if value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        if not (value.isascii() and value.isdecimal()):
            return 0
        max_age = _parse_seconds(value)

    return max_age


def _parse_age(age: str | None) -> int:
    """Return the seconds a response spent in caches before nab received it.

    An absent header, or one that is not a bare run of digits, reads as 0.
    """
    if age is None:
        return 0
    match = _AGE_RE.match(age)
    if match is None:
        return 0
    return _parse_seconds(match.group(1))


def _freshness_start(response: HttpResponse) -> int:
    """Return when ``response`` opened its freshness window.

    A shared cache reports as Age how long ago the origin generated the
    representation, so a relayed response arrives that far into its window.
    Only the Age term of RFC 9111 4.2.3 is applied; the apparent age computed
    from the Date header is not.
    """
    return int(time.time()) - _parse_age(_header(response, "age"))


def _http_date_seconds(value: str | None) -> int | None:
    """Return an HTTP-date as Unix seconds, or ``None`` if it is not a date.

    RFC 9110 5.6.7 writes every HTTP-date in GMT, so the zone-less obsolete
    asctime form reads as GMT rather than as local time. A year, day, hour or
    zone offset too large for a C int raises :class:`OverflowError` rather than
    :class:`ValueError`; neither is a date.
    """
    if value is None:
        return None

    # Deferred so importing this module does not load the email package.
    from email.utils import parsedate_to_datetime  # noqa: PLC0415

    try:
        parsed = parsedate_to_datetime(value)
    except (ValueError, OverflowError):
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _expires_lifetime(expires: str, date: str | None) -> int:
    """Return the freshness lifetime an Expires field grants.

    RFC 9111 5.3: an Expires that is not an HTTP-date, ``0`` included, means
    already expired. Date is the point the expiry is measured from; a response
    that omits it is measured from its arrival.
    """
    expires_at = _http_date_seconds(expires)
    if expires_at is None:
        return 0

    generated_at = _http_date_seconds(date)
    if generated_at is None:
        generated_at = int(time.time())

    return min(max(expires_at - generated_at, 0), _SECONDS_CEILING)


def _states_freshness(response: HttpResponse) -> bool:
    """Whether ``response`` carries a freshness field of its own."""
    return (
        _header(response, "cache-control") is not None
        or _header(response, "expires") is not None
    )


def _freshness_lifetime(response: HttpResponse) -> int:
    """Return how long ``response`` may be served without revalidation.

    RFC 9111 4.2.1 for a private cache: an explicit ``max-age``, else Expires
    measured from Date, else the heuristic default. 4.2.2 reserves that default
    for a response stating no expiry at all, and a response barred from
    unvalidated reuse gets no window whatever else it states.
    """
    lifetime = _cache_control_lifetime(_header(response, "cache-control"))
    if lifetime is not None:
        return lifetime

    expires = _header(response, "expires")
    if expires is None:
        return _DEFAULT_MAX_AGE
    return _expires_lifetime(expires, _header(response, "date"))


def read_fresh_parsed_listing(
    cache: CacheBackend, package: str, *, offline: bool
) -> ParsedListing | None:
    """Return the cached file records and ZIP versions, when available."""
    result = read_fresh_listing(cache, package, offline=offline)
    if result is None:
        return None
    return ParsedListing(result.files, result.diagnostics.zip_sdists)


def read_fresh_listing(
    cache: CacheBackend, package: str, *, offline: bool
) -> ListingResult | None:
    """Read a fresh (or offline) parsed listing for ``package``, or ``None``.

    The write-free subset of :meth:`CachedAsyncSimpleClient.get_files`' fresh-hit
    branch: same policy, same ``is_fresh() or offline`` test, same blob, same
    parsed record decoder. A hit returns the same records, ZIP
    releases and withdrawal report as an asynchronous lookup. Every
    other case (no policy, stale-online, no blob, a non-binding digest, a
    corrupt blob, a blob holding no records) declines to ``None`` and, unlike
    ``get_files``, never reads the raw body, revalidates, rebuilds, writes, or
    logs. It never raises, so a caller's pending is never stranded.

    A blob that rehydrates to no records declines for the same reason
    :meth:`CachedAsyncSimpleClient._parsed_hit` does: an empty listing also has
    to say whether the page offered only formats nab does not read, and only the
    raw body answers that.
    """
    policy = cache.get_simple_policy(package)
    if policy is None:
        return None
    if not (policy.is_fresh() or offline):
        return None
    blob = cache.get_simple_parsed(package)
    if blob is None:
        return None
    parsed = decode_listing(blob, policy)
    if parsed is None or not parsed.files:
        return None
    return parsed


class SdistArchiveHold:
    """Archive bytes read for a PKG-INFO, kept for a build of the same version.

    A version taken down the ``BUILD_REMOTE`` path reads its sdist twice, once
    for the PKG-INFO the metadata ladder reads and again for the whole archive
    the backend builds. Holding what the first read downloaded lets the second
    take those bytes rather than the URL.

    At most ``max_entries`` archives are held, the oldest evicted first, so a
    resolve whose sdists are read but never built has a ceiling rather than a
    growing hold. A build whose archive was evicted, or never held, downloads
    it.

    Touched only on the fetcher loop's single thread, so its state needs no
    lock.
    """

    def __init__(self, max_entries: int = _DEFAULT_HELD_ARCHIVES) -> None:
        """Create a hold with room for ``max_entries`` archives."""
        if max_entries < 0:
            msg = f"max_entries must be nonnegative, got {max_entries}"
            raise ValueError(msg)

        self._held: dict[tuple[str, str], bytes] = {}
        self._max_entries = max_entries

    def put(self, package: str, version: str, data: bytes) -> None:
        """Hold ``data`` as the archive of ``package==version``."""
        self._held[(package, version)] = data
        while len(self._held) > self._max_entries:
            del self._held[next(iter(self._held))]

    def take(self, package: str, version: str) -> bytes | None:
        """Release and return the archive held for ``package==version``."""
        return self._held.pop((package, version), None)

    def clear(self) -> None:
        """Drop every archive still held."""
        self._held.clear()


def _reusable_metadata_hash(
    metadata_hash: tuple[str, str] | None,
) -> tuple[str, str] | None:
    """Return an advertised digest only when its algorithm admits sidecar reuse."""
    if type(metadata_hash) is not tuple:
        return None

    algorithm, digest = metadata_hash
    # Custom equality cannot establish that two advertised digests match.
    if (
        type(algorithm) is not str
        or type(digest) is not str
        or algorithm not in ACCEPTED_HASH_ALGORITHMS
    ):
        return None

    return metadata_hash


class _VersionSidecars:
    """Verified sidecars for one package version, owned by the client lifetime."""

    __slots__ = ("texts", "version")

    def __init__(self, version: str) -> None:
        self.version = version
        self.texts: dict[tuple[str, str], str] = {}


def _verify_metadata_hash(content: bytes, metadata_hash: tuple[str, str]) -> None:
    """Raise :class:`MetadataHashMismatchError` if the sidecar fails the hash."""
    algorithm, expected = metadata_hash
    actual = hashlib.new(algorithm, content).hexdigest()
    if actual != expected:
        msg = f"metadata {algorithm} mismatch: expected {expected}, got {actual}"
        raise MetadataHashMismatchError(msg)


def _read_prepared_metadata(
    cache: OnDiskCache, package: str, url: str, digest: tuple[str, str]
) -> str | None:
    """Reuse prepared bytes only when the current listing authenticates them."""
    text = cache.get_metadata(package, url)
    if text is None:
        return None

    try:
        _verify_metadata_hash(text.encode("utf-8"), digest)
    except MetadataHashMismatchError:
        return None
    return text


class CachedAsyncSimpleClient(ListingReports):
    """Async PyPI Simple API client with on-disk caching.

    Distinct from :class:`AsyncSimpleClient`: the interface mirrors what
    :class:`FetchCoordinator` actually needs rather than the Simple API.
    """

    def __init__(  # noqa: PLR0913 - the index's settings plus the run's shared state
        self,
        transport: AsyncHttpTransport,
        cache: CacheBackend,
        index_url: str = DEFAULT_INDEX,
        *,
        offline: bool = False,
        prepared_metadata: OnDiskCache | None = None,
        range_memo: RangeCapabilityMemo | None = None,
        serialization: SimpleSerialization = SimpleSerialization.NEGOTIATE,
        min_fresh_seconds: int | None = None,
        parsed_stats: ParsedCacheStats | None = None,
        on_range_read: Callable[[str, RangeOutcome | None], None] | None = None,
        sdist_archive_hold: SdistArchiveHold | None = None,
        owns_transport: bool = True,
    ) -> None:
        """Create a cached client wrapping ``transport``.

        Set ``owns_transport=False`` when the caller closes a shared transport.

        ``range_memo`` is the per-run range-capability memo shared across the
        indexes' clients; the coordinator owns the shared instance and injects
        it. A fresh memo is built when none is passed, so a stand-alone client
        still learns each host's range behaviour within its own lifetime.

        ``serialization`` pins which Simple-API serialization this index is
        asked for and read as.

        ``min_fresh_seconds`` is a read-time freshness floor for this index's
        Simple listing. A stale positive listing or negative sentinel within
        the floor is served without revalidation; it only extends freshness and
        rewrites nothing on disk.

        ``parsed_stats`` is the per-run parsed-listing cache sink, shared the
        same way so hit/miss/rebuild counts total across every index client. A
        private sink is created when none is passed, so a stand-alone client
        still counts its own outcomes.

        ``on_range_read`` receives the outcome of an actual wheel request, or
        ``None`` if it failed. A disk cache hit does not call it.

        ``sdist_archive_hold`` is the run's :class:`SdistArchiveHold`; ``None``
        holds nothing, which is what a resolve that never builds a remote sdist
        wants.
        """
        super().__init__()
        self._transport = transport
        self._owns_transport = owns_transport
        self._cache = cache
        self._prepared_metadata = prepared_metadata
        self._index_url = index_url.rstrip("/") + "/"
        self._display_index_url = url_for_diagnostic(self._index_url)
        self._offline = offline
        self._serialization = serialization
        self._range_memo = (
            range_memo if range_memo is not None else RangeCapabilityMemo()
        )
        self._on_range_read = on_range_read
        self._min_fresh_seconds = min_fresh_seconds
        self._parsed_stats = (
            parsed_stats if parsed_stats is not None else ParsedCacheStats()
        )
        self._parsed_store_failed = False
        self._parsed_store_lock = threading.Lock()
        self._sdist_archive_hold = sdist_archive_hold
        self._cache_writes: set[asyncio.Task[None]] = set()

        # Replace old versions so backtracking cannot accumulate sidecar histories.
        self._verified_sidecars: dict[str, _VersionSidecars] = {}
        self._metadata_pending: dict[
            tuple[str, str, tuple[str, str]], asyncio.Future[str | None]
        ] = {}
        self._closed = False

    async def aclose(self) -> None:
        """Wait for cache writes, then close the transport if this client owns it."""
        self._closed = True
        if self._cache_writes:
            await asyncio.gather(*self._cache_writes, return_exceptions=True)

        for pending in self._metadata_pending.values():
            pending.cancel()
        self._metadata_pending.clear()
        self._verified_sidecars.clear()
        if self._owns_transport:
            await self._transport.aclose()

    async def __aenter__(self) -> Self:
        """Enter the async context manager."""
        return self

    async def __aexit__(self, *args: object) -> None:
        """Exit the async context manager and close the transport."""
        await self.aclose()

    @overload
    async def get_files(
        self, package: str, *, file_filters: None = None
    ) -> list[WheelFile | SdistFile]: ...

    @overload
    async def get_files(
        self, package: str, *, file_filters: PreparedListingCache
    ) -> list[WheelFile | SdistFile] | PreparedListing: ...

    async def get_files(
        self, package: str, *, file_filters: PreparedListingCache | None = None
    ) -> list[WheelFile | SdistFile] | PreparedListing:
        """Return parsed Simple API file list for ``package``.

        A fresh, offline, or floor-covered positive entry serves its parsed blob.
        If that blob is absent, incompatible, or corrupt, the raw body rebuilds it.
        A stale online entry is conditionally revalidated. A caller supplying
        file filters can reuse a prepared page while fresh or after a 304.

        A negative sentinel is checked only after a positive miss. It answers
        empty when fresh, offline, or covered by the read-time floor; otherwise
        the name is fetched again. A 404 writes a new sentinel.

        Corrupt positive JSON is fetched again online and raises
        :class:`OfflineError` offline. A cold offline cache also raises that
        error.
        """
        canonical = canonicalize_name(package)
        listing = await self._read_listing(package, file_filters)
        if isinstance(listing, PreparedListing):
            self._diagnostics[canonical] = listing.diagnostics
            return listing

        return self._publish_listing(canonical, listing)

    async def _read_listing(
        self, package: str, file_filters: PreparedListingCache | None
    ) -> ListingResult | PreparedListing:
        """Read the records and their diagnostics from the same response."""
        policy = self._cache.get_simple_policy(package)
        corrupt_positive = False
        if policy is not None:
            serve_cached = (
                policy.is_fresh()
                or self._offline
                or self._floor_keeps_fresh(policy, package, "listing")
            )
            if not serve_cached:
                return await self._revalidate_simple(package, policy, file_filters)

            hit = self._cached_listing(package, policy, file_filters)
            if hit is not None:
                return hit

            cached = self._cache.get_simple(package)
            if cached is not None:
                body, policy = cached
                data = self._decode_cached_listing(body, package)
                if data is not None:
                    listing = self._parse_body(data, package, page_url=policy.page_url)
                    self._rebuild_parsed(package, body, policy, listing)
                    return listing
                corrupt_positive = True

        if not corrupt_positive:
            negative = self._cache.get_negative(package)
            if negative is not None and (
                negative.is_fresh()
                or self._offline
                or self._floor_keeps_fresh(negative, package, "absent-name sentinel")
            ):
                return ListingResult([])

        if self._offline:
            msg = f"No cached listing for {package} (offline mode)"
            raise OfflineError(msg)
        return await self._fetch_simple(package)

    def _floor_keeps_fresh(self, policy: CachePolicy, package: str, kind: str) -> bool:
        """Whether the read-time freshness floor still covers a stale entry.

        Consulted only after the stored policy has said stale and offline is
        false.
        """
        if self._min_fresh_seconds is None:
            return False
        age = int(time.time()) - policy.fetched_at
        if not 0 <= age < self._min_fresh_seconds:
            return False
        logger.debug(
            "assume-fresh-seconds=%d: %s for %r from %s kept fresh at age %ds "
            "(server freshness %ds); skipping revalidation",
            self._min_fresh_seconds,
            kind,
            package,
            self._display_index_url,
            age,
            policy.max_age,
        )
        return True

    def _cached_listing(
        self,
        package: str,
        policy: CachePolicy,
        file_filters: PreparedListingCache | None,
    ) -> ListingResult | PreparedListing | None:
        """Read a prepared page when requested, then try the ordinary parsed records."""
        if file_filters is not None:
            prepared = file_filters.read_confirmed(package, policy)
            if prepared is not None:
                self._parsed_stats.hit += 1
                return prepared

        return self._parsed_hit(package, policy)

    def _parsed_hit(self, package: str, policy: CachePolicy) -> ListingResult | None:
        """Rehydrate the parsed blob for ``package``, or ``None`` on any miss.

        Returns the records only when a present blob decodes to at least one
        record and its header binds ``policy``'s body. An absent blob, a
        build/digest mismatch, or a corrupt blob all return ``None``, leaving
        the caller to answer from the raw body or the index; genuine corruption
        (garbage/truncated bytes) is logged at WARNING, while a build/digest
        mismatch is silent.

        A blob that rehydrates to no records also declines. An empty listing
        carries a second fact the blob does not hold: whether the page offered
        only formats nab does not read, which decides between the "no such
        package" and the "nothing nab reads" report. Only the raw body answers
        that, and an empty listing is small enough to reparse.

        A served blob also restores the ZIP releases and withdrawal report.

        A served blob counts a ``hit``, an absent one a ``miss``, and a
        present-but-not-served one a ``rebuild``.
        """
        blob = self._cache.get_simple_parsed(package)
        if blob is None:
            self._parsed_stats.miss += 1
            return None
        parsed = decode_listing(blob, policy)
        if parsed is not None and parsed.files:
            self._parsed_stats.hit += 1
            return parsed
        self._parsed_stats.rebuild += 1
        if parsed is not None:
            return None
        reason = _parsed_corruption(blob)
        if reason is not None:
            logger.warning(
                "Corrupt parsed-listing cache blob for %r from %s: %s; ignoring it",
                package,
                self._display_index_url,
                reason,
            )
        return None

    def _store_parsed(
        self,
        package: str,
        digest: str | None,
        listing: ListingResult,
        *,
        page_url: str | None = None,
    ) -> None:
        """Write the parsed blob for this listing, when there is one worth writing.

        ``digest`` is ``None`` when the body write did not land, so no blob ever
        claims to describe a body the store does not hold. A listing with no
        records is skipped too: :meth:`_parsed_hit` declines a blob holding
        none, so writing one would rebuild and rewrite it on every later read
        without ever serving it.

        The blob also carries the ZIP releases and withdrawal report from the page.

        A refused write is dropped: the blob only accelerates a read the raw
        body already answers. Only the first refusal warns.
        """
        if digest is None or not listing.files:
            return

        blob = _encode_parsed(
            listing.files,
            digest,
            listing.diagnostics.zip_sdists,
            page_url=page_url,
            all_yanked=listing.diagnostics.all_yanked,
        )
        try:
            self._cache.put_simple_parsed(package, blob)
        except OSError as exc:
            # Concurrent disk writers share the one-time failure report.
            with self._parsed_store_lock:
                if self._parsed_store_failed:
                    return
                self._parsed_store_failed = True

            logger.warning(
                "cannot store parsed listings for %s: %s", self._display_index_url, exc
            )

    def _rebuild_parsed(
        self,
        package: str,
        body: bytes,
        policy: CachePolicy,
        listing: ListingResult,
    ) -> None:
        """Write a parsed blob for the listing bound to the on-disk ``body``.

        An older policy carries no ``body_digest``; the blob would never bind,
        so the digest is computed here and stamped into the refreshed policy so
        the next read hits. A policy that already carries a digest reuses it,
        sparing the body a rehash.
        """
        # Nothing to store, so skip the rehash and the policy write too.
        if not listing.files:
            return

        digest = policy.body_digest
        if digest is None:
            digest = hashlib.sha256(body).hexdigest()
            self._cache.refresh_simple_policy(
                package, replace(policy, body_digest=digest)
            )
        self._store_parsed(package, digest, listing, page_url=policy.page_url)

    def _negative_policy(self, response: HttpResponse) -> CachePolicy:
        """Freshness policy for a name-level 404, clamped to the 600s cap."""
        max_age = min(_freshness_lifetime(response), _DEFAULT_MAX_AGE)
        return CachePolicy(
            fetched_at=_freshness_start(response), max_age=max_age, etag=None
        )

    def _decode_cached_listing(self, body: bytes, package: str) -> JsonValue:
        """Return the parsed JSON of a cached Simple body, or ``None``.

        A body that will not decode as JSON is logged and treated as a miss.
        A body that decodes but is the wrong shape is not caught here: only
        the path that serves the body parses it, and :func:`_parse_files`
        raises there, the same as on the wire path.
        """
        try:
            return decode_json(body)
        except ValueError as exc:
            logger.warning(
                "Corrupt cached Simple-API body for %r from %s: %s; "
                "treating as a miss and re-fetching",
                package,
                self._display_index_url,
                exc,
            )
            return None

    def _parse_listing(self, body: bytes, package: str, page_url: str) -> ListingResult:
        """Parse a Simple-API listing body served from ``page_url``.

        A body that will not decode raises the same
        :class:`MalformedSimpleResponseError` as a valid-JSON body of the
        wrong shape, not a raw decode error.
        """
        try:
            data = decode_json(body)
        except ValueError as exc:
            raise malformed_listing_error(
                self._index_url, package, f"body is {exc}"
            ) from exc
        return self._parse_body(data, package, page_url=page_url)

    def _parse_body(
        self, data: JsonValue, package: str, *, page_url: str | None = None
    ) -> ListingResult:
        """Parse a decoded listing body, recording what nab could not read in it.

        ``page_url`` is the URL the body was served from, which its relative
        entries resolve against.
        """
        files = _parse_files(data, self._index_url, package, page_url=page_url)
        zip_sdists = zip_sdist_versions(data, package)
        if files:
            # An ordinary retained file rules out a fully withdrawn page.
            all_yanked = bool(files[0].yanked) and holds_only_yanked(data)
            return ListingResult(
                files, ListingDiagnostics(all_yanked=all_yanked, zip_sdists=zip_sdists)
            )

        diagnostics = ListingDiagnostics(
            unreadable_only=holds_unreadable_format(data),
            unreachable_only=holds_unreachable_link(
                data, self._index_url, package, page_url=page_url
            ),
            all_yanked=holds_only_yanked(data),
            no_usable_file=holds_named_files(data),
            zip_sdists=zip_sdists,
        )
        return ListingResult(files, diagnostics)

    def _unmodified_records(
        self,
        package: str,
        policy: CachePolicy,
        file_filters: PreparedListingCache | None,
    ) -> ListingResult | PreparedListing | None:
        """Read saved filters, parsed records or the raw page confirmed by a 304."""
        hit = self._cached_listing(package, policy, file_filters)
        if hit is not None:
            return hit

        cached = self._cache.get_simple(package)
        if cached is None:
            return None

        # Another request can replace the page while the validator is in flight.
        body, stored = cached
        if (
            stored.body_digest != policy.body_digest
            or stored.page_url != policy.page_url
        ):
            return None

        data = self._decode_cached_listing(body, package)
        if data is None:
            return None
        return self._parse_body(data, package, page_url=policy.page_url)

    async def _revalidate_simple(
        self,
        package: str,
        policy: CachePolicy,
        file_filters: PreparedListingCache | None,
    ) -> ListingResult | PreparedListing:
        """Revalidate a stale cached listing and return the records to serve.

        A 304 confirms the cached page. A 200 with the same bytes can also
        reuse its records. A changed page is parsed again.
        """
        url = f"{self._index_url}{canonicalize_name(package)}/"
        headers = {"Accept": simple_accept_header(self._serialization)}

        # Older cache entries may have an ETag without the page that supplied it.
        if (
            policy.page_url is not None
            and policy.etag is not None
            and is_sendable_etag(policy.etag)
        ):
            headers["If-None-Match"] = policy.etag

        response = await self._transport.get(url, headers=headers)
        if response.status_code == _HTTP_NOT_MODIFIED:
            if response.url != policy.page_url or "If-None-Match" not in headers:
                # Only a validator for this page confirms the cached listing.
                return await self._fetch_simple(package)

            # A 304 stating no freshness of its own keeps the stored max-age.
            refreshed_policy = CachePolicy(
                fetched_at=_freshness_start(response),
                max_age=(
                    _freshness_lifetime(response)
                    if _states_freshness(response)
                    else policy.max_age
                ),
                etag=_header(response, "etag") or policy.etag,
                page_url=response.url,
                body_digest=policy.body_digest,
            )

            # Find the records before refreshing the policy, so a body that
            # will not parse keeps its stale window.
            unmodified = self._unmodified_records(
                package, refreshed_policy, file_filters
            )
            if unmodified is None:
                # The 304 confirmed a body the cache can no longer read.
                return await self._fetch_simple(package)

            await self._refresh_simple_policy(package, refreshed_policy)
            return unmodified

        if response.status_code == _HTTP_NOT_FOUND:
            self._cache.put_negative(package, self._negative_policy(response))
            return ListingResult([])

        raise_unless_ok(response, url)
        new_body = _listing_body(
            response, self._index_url, package, self._serialization
        )

        new_policy = CachePolicy(
            fetched_at=_freshness_start(response),
            max_age=_freshness_lifetime(response),
            etag=_header(response, "etag"),
            page_url=response.url,
        )
        if (
            policy.body_digest is not None
            and hashlib.sha256(new_body).hexdigest() == policy.body_digest
        ):
            # A 200 must still repair missing or corrupt cached representations.
            cached = self._cache.get_simple(package)
            if cached is not None and cached[1].body_digest == policy.body_digest:
                confirmed = replace(new_policy, body_digest=policy.body_digest)
                reused = self._cached_listing(package, confirmed, file_filters)
                if reused is not None:
                    await self._refresh_simple_policy(package, confirmed)
                    return reused

        # Parse before caching so a bad body never poisons the cache.
        listing = self._parse_listing(new_body, package, response.url)
        digest = self._cache.put_simple(package, new_body, new_policy)
        self._store_parsed(package, digest, listing, page_url=new_policy.page_url)
        return listing

    async def _refresh_simple_policy(self, package: str, policy: CachePolicy) -> None:
        """Persist a revalidation policy with at most four background writes."""
        if len(self._cache_writes) >= _MAX_POLICY_WRITES:
            self._cache.refresh_simple_policy(package, policy)
            return

        await self._write_cache(self._cache.refresh_simple_policy, package, policy)

    async def _write_cache(
        self,
        operation: Callable[_CacheWriteArgs, None],
        *args: _CacheWriteArgs.args,
        **kwargs: _CacheWriteArgs.kwargs,
    ) -> None:
        """Own a disk write until completion, including after caller cancellation."""
        # Custom backends keep their thread contract; close admits no new workers.
        if type(self._cache) is not OnDiskCache or self._closed:
            operation(*args, **kwargs)
            return

        task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
        self._cache_writes.add(task)
        task.add_done_callback(self._cache_write_done)
        await asyncio.shield(task)

    def _cache_write_done(self, task: asyncio.Task[None]) -> None:
        """Release the task and observe failures after a cancelled wait."""
        self._cache_writes.discard(task)
        if not task.cancelled():
            task.exception()

    async def _fetch_simple(self, package: str) -> ListingResult:
        url = f"{self._index_url}{canonicalize_name(package)}/"
        accept = simple_accept_header(self._serialization)
        response = await self._transport.get(url, headers={"Accept": accept})
        if response.status_code == _HTTP_NOT_FOUND:
            self._cache.put_negative(package, self._negative_policy(response))
            return ListingResult([])
        raise_unless_ok(response, url)
        body = _listing_body(response, self._index_url, package, self._serialization)

        # Parse before caching so a bad body never poisons the cache.
        listing = self._parse_listing(body, package, response.url)

        policy = CachePolicy(
            fetched_at=_freshness_start(response),
            max_age=_freshness_lifetime(response),
            etag=_header(response, "etag"),
            page_url=response.url,
        )
        await self._write_cache(self._store_listing, package, body, policy, listing)
        return listing

    def _store_listing(
        self,
        package: str,
        body: bytes,
        policy: CachePolicy,
        listing: ListingResult,
    ) -> None:
        """Store the body before its parsed records and negative-entry removal."""
        digest = self._cache.put_simple(package, body, policy)
        self._store_parsed(package, digest, listing, page_url=policy.page_url)
        self._cache.drop_negative(package)

    async def get_metadata_text(
        self,
        package: str,
        version: str,
        metadata_url: str,
        metadata_hash: tuple[str, str] | None = None,
    ) -> str:
        """Return the PEP 658 metadata text published at ``metadata_url``.

        ``version`` names the coordinate being resolved; the cache entry
        stands for the sidecar at the URL.

        Treated as immutable: cached forever, never revalidated.  A
        cache hit is returned without re-checking, since it was
        verified before being stored.  Cache miss + offline raises
        :class:`OfflineError`.  When ``metadata_hash`` is given, the
        fetched bytes are verified against it and a mismatch raises
        :class:`MetadataHashMismatchError` before anything is cached.

        Metadata is decoded from the hash-verified bytes as utf-8 rather
        than the transport's ``.text``, which a backend may decode under
        the response Content-Type charset. This keeps the parsed text
        tied to the bytes the hash covers.  A body that is not valid utf-8
        raises :class:`MalformedSimpleResponseError` (an :class:`HttpError`
        subclass) rather than a raw :class:`UnicodeDecodeError`.
        """
        cached = self._cache.get_metadata(package, metadata_url)
        if cached is not None:
            return cached

        if self._offline:
            msg = f"No cached metadata for {package}=={version} (offline mode)"
            raise OfflineError(msg)

        reusable_hash = _reusable_metadata_hash(metadata_hash)
        if self._prepared_metadata is not None and reusable_hash is not None:
            staged = _read_prepared_metadata(
                self._prepared_metadata, package, metadata_url, reusable_hash
            )
            if staged is not None:
                await self._write_cache(
                    self._cache.put_metadata, package, metadata_url, staged
                )
                return staged

        # Share only metadata verified for the same package version.
        if reusable_hash is not None and not self._closed:
            shared = self._verified_sidecars.get(package)
            if shared is not None and shared.version == version:
                text = shared.texts.get(reusable_hash)
                if text is not None:
                    await self._write_cache(
                        self._cache.put_metadata, package, metadata_url, text
                    )
                    return text

            return await self._shared_metadata_text(
                package, version, metadata_url, reusable_hash
            )

        return await self._fetch_metadata_text(
            package, version, metadata_url, metadata_hash
        )

    async def _shared_metadata_text(
        self,
        package: str,
        version: str,
        metadata_url: str,
        metadata_hash: tuple[str, str],
    ) -> str:
        """Share verified content while keeping failed requests local to their URL."""
        key = package, version, metadata_hash
        pending = self._metadata_pending.get(key)
        if pending is not None:
            # Cancelling one waiter must leave the other readers' work intact.
            text = await asyncio.shield(pending)
            if text is not None:
                await self._write_cache(
                    self._cache.put_metadata, package, metadata_url, text
                )
                return text
            return await self._fetch_metadata_text(
                package, version, metadata_url, metadata_hash
            )

        completion: asyncio.Future[str | None] = (
            asyncio.get_running_loop().create_future()
        )
        self._metadata_pending[key] = completion
        result: str | None = None
        try:
            result = await self._fetch_metadata_text(
                package, version, metadata_url, metadata_hash
            )
            return result
        finally:
            if self._metadata_pending.get(key) is completion:
                del self._metadata_pending[key]
            if not completion.done():
                completion.set_result(result)

    async def _fetch_metadata_text(
        self,
        package: str,
        version: str,
        metadata_url: str,
        metadata_hash: tuple[str, str] | None,
    ) -> str:
        """Verify a downloaded sidecar before publishing either form of reuse."""
        response = await self._transport.get(metadata_url)
        raise_unless_ok(response, metadata_url)
        content = response.content
        if metadata_hash is not None:
            _verify_metadata_hash(content, metadata_hash)

        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            msg = (
                f"{metadata_url} served a malformed PEP 658 metadata sidecar "
                f"for {package}=={version}: body is not valid UTF-8"
            )
            raise MalformedSimpleResponseError(msg) from exc

        await self._write_cache(self._cache.put_metadata, package, metadata_url, text)

        reusable_hash = _reusable_metadata_hash(metadata_hash)
        if reusable_hash is not None and not self._closed:
            current = self._verified_sidecars.get(package)
            if current is None or current.version != version:
                current = _VersionSidecars(version)
                self._verified_sidecars[package] = current
            current.texts[reusable_hash] = text

        return text

    async def get_range_metadata(
        self,
        package: str,
        version: str,
        wheel_url: str,
        canonical_name: NormalizedName,
        wheel_hashes: tuple[tuple[str, str], ...] = (),
    ) -> RangeMetadataResult:
        """Recover a sidecar-less wheel's METADATA by HTTP range reads.

        The recovered text is cached under the same immutable ``metadata-v2``
        store the PEP 658 sidecar uses, keyed by the wheel URL. A cache hit is
        returned without any transport call, so a warm or previously-warmed
        offline resolve never re-ranges. A cold miss in offline mode raises
        :class:`OfflineError`; otherwise the reader drives the transport with
        the shared range-capability memo. Only a successful read is cached; an
        ``UNSUPPORTED`` or ``MISSING`` result writes nothing so the caller can
        step to the sdist rung.

        When ``wheel_hashes`` carries an acceptable published digest, a
        full-body acquisition is verified against it before its METADATA is
        read, mirroring the sdist path. A mismatch raises
        :class:`WheelHashMismatchError` and nothing is cached.
        """
        cached = self._cache.get_metadata(package, wheel_url)
        if cached is not None:
            return RangeMetadataResult(cached, RangeOutcome.PARTIAL)

        if self._offline:
            msg = f"No cached range metadata for {package}=={version} (offline mode)"
            raise OfflineError(msg)

        outcome = None
        try:
            result = await read_wheel_metadata_over_range(
                self._transport,
                wheel_url,
                canonical_name,
                self._range_memo,
                wheel_hash=select_artifact_hash(wheel_hashes),
            )
            outcome = result.outcome
        finally:
            # A cached result says nothing about the origin's current range support.
            if self._on_range_read is not None:
                self._on_range_read(wheel_url, outcome)
        if result.text is not None:
            await self._write_cache(
                self._cache.put_metadata, package, wheel_url, result.text
            )
        return result

    async def get_sdist_files(
        self,
        package: str,
        version: str,
        sdist_url: str,
        sdist_hashes: tuple[tuple[str, str], ...] = (),
    ) -> tuple[str | None, str | None]:
        """Return ``(pkg_info, pyproject_toml)`` for an sdist, caching both.

        Cache miss + offline raises :class:`OfflineError`.  Either
        element may be ``None`` if the corresponding file is absent
        from the archive (or the archive cannot be parsed).  Both are
        treated as immutable: cached forever, never revalidated.  An
        archive that was read is cached even when neither file came out
        of it; one that could not be read is not, so a later run can try
        again.

        When ``sdist_hashes`` carries an acceptable published digest, the
        downloaded archive is verified against it before extraction. A
        mismatch raises :class:`SdistHashMismatchError` and nothing is
        cached.

        A downloaded archive is handed to the client's
        :class:`SdistArchiveHold`, when it has one, for a build of the same
        version to take.
        """
        source_key = sdist_artifact_key(version, sdist_url)
        cached = self._cache.get_sdist_files(package, source_key)
        if cached is not None:
            return cached

        # Legacy keys contain the caller's unnormalized version.
        legacy_key = (
            "artifact-" + hashlib.sha256(f"{version}\0{sdist_url}".encode()).hexdigest()
        )
        if legacy_key != source_key:
            cached = self._cache.get_sdist_files(package, legacy_key)
            if cached is not None:
                self._cache.put_sdist_files(package, source_key, *cached)
                return cached

        if self._offline:
            msg = f"No cached sdist PKG-INFO for {package}=={version} (offline mode)"
            raise OfflineError(msg)

        response = await self._transport.get(sdist_url, headers=IDENTITY_HEADERS)
        raise_unless_ok(response, sdist_url)
        selected = select_artifact_hash(sdist_hashes)
        if selected is not None:
            verify_sdist_hash(response.content, selected)
        files = read_sdist_metadata(response.content)

        if self._sdist_archive_hold is not None:
            self._sdist_archive_hold.put(package, source_key, response.content)

        if files is None:
            return (None, None)

        self._cache.put_sdist_files(package, source_key, *files)
        return files

    async def get_sdist_archive(
        self,
        package: str,
        version: str,
        sdist_url: str,
        sdist_hashes: tuple[tuple[str, str], ...] = (),
    ) -> bytes:
        """Return the raw bytes of an sdist archive.

        Used by the ``BUILD_REMOTE`` path when a real backend invocation
        is required.  A :class:`SdistArchiveHold` answers when this version's
        PKG-INFO read already downloaded the archive.  No on-disk caching is
        performed: archives are large, builds are rare, and the in-memory
        index already deduplicates within a single resolve.  Offline mode
        raises :class:`OfflineError` because there is no slot to read from.

        When ``sdist_hashes`` carries an acceptable published digest, the
        archive is verified before its bytes are returned, whether it was
        downloaded here or held. A mismatch raises
        :class:`SdistHashMismatchError`.
        """
        content = self._held_archive(package, sdist_artifact_key(version, sdist_url))
        if content is None:
            if self._offline:
                msg = f"sdist archive fetch unavailable in offline mode ({sdist_url})"
                raise OfflineError(msg)
            response = await self._transport.get(sdist_url, headers=IDENTITY_HEADERS)
            raise_unless_ok(response, sdist_url)
            content = response.content

        selected = select_artifact_hash(sdist_hashes)
        if selected is not None:
            verify_sdist_hash(content, selected)
        return content

    def _held_archive(self, package: str, version: str) -> bytes | None:
        """Take this version's archive out of the hold, when there is one."""
        if self._sdist_archive_hold is None:
            return None
        return self._sdist_archive_hold.take(package, version)
