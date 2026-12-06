"""Channel-based async I/O coordinator for nab-project.

Mirrors uv's architecture: a sync resolver on the main thread sends
fetch requests through a queue to an async fetcher on a background
thread. An InMemoryIndex is shared state between both.

The cross-thread bridge is built from the standard library only:
the fetcher thread owns an ``asyncio.Queue`` and the sync side
schedules puts on the loop with ``call_soon_threadsafe``.
"""

from __future__ import annotations

__lazy_modules__ = (
    "asyncio",
    "nab_index.cache",
    "nab_index.cache.prepared_listing",
    "nab_index.cached_client",
    "nab_index.http.transport",
    "nab_index.lazy_wheel",
    "nab_index.local_index",
    "nab_index.multi_index",
    "nab_project._build.remote",
    "nab_project._sources",
    "nab_project.toml_io",
    "nab_provider.fetch_port",
    "nab_provider.metadata",
    "nab_provider.policy",
    "nab_provider.project_requirements",
    "nab_provider.records",
    "nab_provider.serialization",
    "nab_provider.store",
    "nab_resolver.diagnostics",
    "packaging.utils",
    "threading",
    "urllib.parse",
)

import asyncio
import logging
import threading
from collections import defaultdict
from functools import partial
from itertools import islice
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from packaging.utils import canonicalize_name

from nab_candidates.records import Record
from nab_index.cache import (
    CacheBackend,
    NullCache,
    OfflineError,
    OnDiskCache,
    invalidate_cache_reads,
)
from nab_index.cache.prepared_listing import PreparedListing, PreparedListingCache
from nab_index.cached_client import (
    CachedAsyncSimpleClient,
    ParsedCacheStats,
    SdistArchiveHold,
    read_fresh_listing,
)
from nab_index.http.transport import (
    IDENTITY_HEADERS,
    IdleClosableTransport,
    TunedHttpTransport,
    raise_unless_ok,
)
from nab_index.lazy_wheel import RangeCapabilityMemo
from nab_index.local_index import LocalIndexClient, is_file_url, parse_file_url
from nab_index.multi_index import MultiIndexClient
from nab_provider.errors import IndexAccessError
from nab_provider.fetch_port import PrefetchSettings
from nab_provider.metadata import static_project_from_table
from nab_provider.policy import BuildPolicy
from nab_provider.project_requirements import project_with_static_requires_python
from nab_provider.records import (
    DEFAULT_INDEX_NAME,
    DEFAULT_INDEX_URL,
    IndexConfig,
    RangeOutcome,
    SdistFile,
    WheelFile,
)
from nab_provider.serialization import SimpleSerialization
from nab_provider.store import (
    InMemoryIndex,
    metadata_pending_key,
    range_pending_key,
    sdist_artifact_key,
)
from nab_resolver.diagnostics import DiagnosticMessage, Suggestion

from . import _fetch_requests as fetch_requests
from ._build.remote import build_remote_sdist
from ._concurrency import validate_max_concurrency
from ._sources import materialize_source
from .toml_io import loads_if_valid

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from typing_extensions import Self

    from nab_index.cached_client import ListingResult
    from nab_provider.overrides import IndexOverride, PackageOverride

__all__ = [
    "DEFAULT_INDEX_NAME",
    "DEFAULT_INDEX_URL",
    "FetchCoordinator",
    "InMemoryIndex",
    "IndexRoute",
    "WarmSyncStats",
    "builds_remote_sdists",
    "index_cache_floors",
    "index_routes",
]


# How many fetches a resolve opens at once when its caller names no bound.
DEFAULT_MAX_CONCURRENCY = 50

# Maximum time shutdown waits for accepted requests and transport cleanup.
_COORDINATOR_JOIN_TIMEOUT_SECONDS = 10

# A warm listing whose parsed blob is smaller than this is declined to the
# async path instead of served inline: serving a small blob inline exposes
# main-thread selection work with no round trip to offset it, while a large
# blob's materialize dominates that overhead.
_WARM_SYNC_MIN_BLOB_BYTES = 64 * 1024

if TYPE_CHECKING:
    from pathlib import Path

    from nab_index.http.transport import AsyncHttpTransport
    from nab_provider.metadata import WheelMetadata
    from nab_provider.policy import SourceMaterialization, SourceRequest

    from .inputs import ResolveInputs

logger = logging.getLogger(__name__)


def _resolve_prefetch_settings(
    transport: AsyncHttpTransport, override: PrefetchSettings | None
) -> PrefetchSettings:
    """Snapshot backend recommendations below explicit operation settings."""
    backend = (
        transport.prefetch_settings
        if isinstance(transport, TunedHttpTransport)
        else PrefetchSettings()
    )
    metadata = backend.metadata_versions
    lookahead = backend.lookahead_versions
    root_metadata = backend.root_metadata_versions
    if override is not None:
        if override.metadata_versions is not None:
            metadata = override.metadata_versions
        if override.lookahead_versions is not None:
            lookahead = override.lookahead_versions
        if override.root_metadata_versions is not None:
            root_metadata = override.root_metadata_versions
    return PrefetchSettings(
        metadata_versions=metadata,
        lookahead_versions=lookahead,
        root_metadata_versions=root_metadata,
    )


def _done_event() -> threading.Event:
    """Return an already-set event, for a request answered without waiting."""
    event = threading.Event()
    event.set()
    return event


class IndexRoute(Record):
    """Per-package index routing rule (a strict pin to one index).

    ``name`` is the package name (canonicalised internally).  ``index``
    is the *name* of an :class:`IndexConfig` declared in the
    coordinator's ordered list.  Routing decides where to fetch a
    package's listing before any version is known, so a route carries no
    version scope and no marker; the override layer guarantees at most one
    route per package.
    """

    __slots__ = __match_args__ = ("name", "index")

    name: str
    index: str

    def __init__(self, name: str, index: str) -> None:
        """Bind a package name to its declared index."""
        self.name = name
        self.index = index


def _resolve_routes(routes: list[IndexRoute]) -> dict[str, str]:
    """Reduce routes to ``{canonical_name: index_name}``.

    At most one route exists per package (the override layer rejects two
    routes for one name at parse time), so this is a straight projection.
    """
    return {canonicalize_name(entry.name): entry.index for entry in routes}


def index_routes(inputs: ResolveInputs) -> list[IndexRoute]:
    """Project the routing package overrides into coordinator :class:`IndexRoute`s.

    Each per-package override that sets ``index`` contributes one route,
    keyed by its bare package name.  A routing entry always uses a
    bare-name requirement (parse-time guarantee), and the parse-time
    non-overlap check forbids two routes for one package, so the resulting
    route map has at most one entry per name.
    """
    return [
        IndexRoute(name=override.name, index=override.index)
        for override in inputs.package_overrides
        if override.index is not None
    ]


def index_cache_floors(inputs: ResolveInputs) -> dict[str, int]:
    """Project per-index cache-freshness floors, keyed by index name."""
    return {
        name: override.assume_fresh_seconds
        for name, override in inputs.index_overrides.items()
        if override.assume_fresh_seconds is not None
    }


def builds_remote_sdists(inputs: ResolveInputs | None) -> bool:
    """Whether ``inputs`` names ``build-remote`` anywhere.

    Coarser than :meth:`~nab_provider.provider.Provider.effective_build_policy`,
    which decides per version. Holding sdist archives is a whole-run decision,
    so an upper bound on what could reach a build is enough.
    """
    if inputs is None:
        return False
    if inputs.build_policy is BuildPolicy.BUILD_REMOTE:
        return True
    overrides: tuple[PackageOverride | IndexOverride, ...] = (
        *inputs.package_overrides,
        *inputs.index_overrides.values(),
    )
    return any(o.build_policy is BuildPolicy.BUILD_REMOTE for o in overrides)


class WarmSyncStats(Record):
    """Counters for the synchronous warm-hit listing path.

    A sync hit bumps ``listing_hits``; a decline bumps ``listing_declines`` and
    one reason sub-counter, then runs the async path. Written only from the main
    resolver thread, so the counters need no lock.
    """

    __match_args__ = (
        "listing_hits",
        "listing_declines",
        "declined_ineligible",
        "declined_no_policy",
        "declined_stale_online",
        "declined_no_blob",
        "declined_small_blob",
    )

    listing_hits: int
    listing_declines: int
    declined_ineligible: int
    declined_no_policy: int
    declined_stale_online: int
    # No blob, or one the read helper would not serve: a foreign build, a
    # non-binding digest, corruption, or a blob holding no records.
    declined_no_blob: int
    declined_small_blob: int

    def __init__(
        self,
        listing_hits: int = 0,
        listing_declines: int = 0,
        declined_ineligible: int = 0,
        declined_no_policy: int = 0,
        declined_stale_online: int = 0,
        declined_no_blob: int = 0,
        declined_small_blob: int = 0,
    ) -> None:
        """Initialize the outcomes of synchronous listing lookups."""
        self.listing_hits = listing_hits
        self.listing_declines = listing_declines
        self.declined_ineligible = declined_ineligible
        self.declined_no_policy = declined_no_policy
        self.declined_stale_online = declined_stale_online
        self.declined_no_blob = declined_no_blob
        self.declined_small_blob = declined_small_blob


# Queue items: single request, batch of requests, or None (shutdown).
_QueueItem = fetch_requests.FetchRequest | list[fetch_requests.FetchRequest] | None


def _disk_index_cache(cache_dir: Path, index: IndexConfig) -> OnDiskCache:
    """Use the same listing namespace for an index client and its file filters."""
    return OnDiskCache(cache_dir, index.url, serialization=index.serialization)


def _coordinator_cache(
    indexes: Sequence[IndexConfig],
    *,
    cache_backend: CacheBackend | None,
    cache_dir: Path | None,
) -> CacheBackend:
    """Validate an explicit backend or build the first index's cache."""
    if cache_backend is not None and len(indexes) > 1:
        report = DiagnosticMessage(
            "explicit cache_backend is incompatible with more than one index",
            suggestions=(
                Suggestion("pass cache_dir so each index gets its own cache."),
            ),
        )
        raise ValueError(report)

    if cache_backend is not None and any(
        idx.serialization is not SimpleSerialization.NEGOTIATE for idx in indexes
    ):
        report = DiagnosticMessage(
            ("explicit cache_backend is incompatible with a pinned serialization"),
            suggestions=(
                Suggestion(
                    "pass cache_dir so the pinned index gets a cache of its own."
                ),
            ),
        )
        raise ValueError(report)

    if cache_backend is not None:
        return cache_backend

    if cache_dir is not None:
        return _disk_index_cache(cache_dir, indexes[0])

    return NullCache()


def _metadata_prefetch_groups(
    files: Sequence[WheelFile | SdistFile],
    wanted: int,
    version_filter: Callable[[str], bool] | None = None,
) -> dict[str, list[WheelFile]]:
    """Group sidecar candidates within the requested version window."""
    newest: dict[str, list[WheelFile]] = {}
    if not wanted:
        return newest

    previous_version: str | None = None
    admitted = True
    for file in reversed(files):
        if not (isinstance(file, WheelFile) and file.has_metadata) or file.yanked:
            continue
        if version_filter is not None and file.version != previous_version:
            previous_version = file.version
            admitted = version_filter(file.version)
        if not admitted:
            continue

        group = newest.get(file.version)
        if group is None:
            if len(newest) == wanted:
                break
            group = []
            newest[file.version] = group
        group.append(file)
    return newest


def _listing_prefetch_window(
    files: Sequence[WheelFile | SdistFile], wanted: int
) -> list[WheelFile | SdistFile]:
    """Keep every sidecar choice that the requested prefetch window can visit."""
    groups = _metadata_prefetch_groups(files, wanted)
    # Restore listing order for the fetcher, which groups files in reverse.
    return [file for group in reversed(groups.values()) for file in reversed(group)]


class _RangePrefetch:
    """An origin's measured range support and the current target's mandatory wheels."""

    def __init__(self) -> None:
        self.confirmed = False
        self.wheels: dict[tuple[str, str, str], tuple[tuple[str, str], ...]] = {}


def _wheel_origin(url: str) -> tuple[str, str]:
    parsed = urlsplit(url)
    return parsed.scheme, parsed.netloc


def _resolve_indexes(indexes: list[IndexConfig] | None) -> list[IndexConfig]:
    if indexes is None:
        return [IndexConfig(DEFAULT_INDEX_NAME, DEFAULT_INDEX_URL)]

    if not indexes:
        msg = "indexes must contain at least one IndexConfig"
        raise ValueError(msg)

    names = [idx.name for idx in indexes]
    if len(names) != len(set(names)):
        duplicates = sorted({n for n in names if names.count(n) > 1})
        msg = f"duplicate index names: {duplicates}"
        raise ValueError(msg)

    return list(indexes)


class FetchCoordinator:
    """Bridges the sync provider and the async fetcher.

    Cross-thread communication uses an ``asyncio.Queue`` that lives
    in the fetcher thread's event loop. Sync callers schedule puts
    on the loop via ``loop.call_soon_threadsafe``. Batch submissions
    (lists) guarantee all items arrive together for concurrent
    processing.

    Use as a context manager:
        with FetchCoordinator(transport) as coordinator:
            ...
    """

    PREFETCH_METADATA_COUNT = 1

    def __init__(  # noqa: PLR0913 - the per-index knobs a coordinator wires up
        self,
        transport: AsyncHttpTransport,
        *,
        indexes: list[IndexConfig] | None = None,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        prefetch_settings: PrefetchSettings | None = None,
        cache_dir: Path | None = None,
        cache_backend: CacheBackend | None = None,
        offline: bool = False,
        start_on_demand: bool = False,
        cache_file_filters: bool = False,
        index_routes: list[IndexRoute] | None = None,
        index_cache_floors: Mapping[str, int] | None = None,
        on_fetch: Callable[[], None] | None = None,
        build_config: ResolveInputs | None = None,
        build_transport_factory: Callable[[], AsyncHttpTransport] | None = None,
        prepared_metadata: OnDiskCache | None = None,
        prepare_local_builds: bool = False,
    ) -> None:
        """Create a coordinator that wraps ``transport``.

        ``indexes`` is ordered and its names must be unique. It defaults to
        PyPI when omitted. ``max_concurrency`` must allow at least one fetch.

        ``index_routes`` pins package listings to named indexes.
        ``index_cache_floors`` maps index names to read-time freshness floors
        in seconds. Local ``file:`` indexes do not use a cache or floor.

        ``cache_dir`` builds a cache for each async index client. Without it,
        ``cache_backend`` supplies the single-index cache.

        If both are passed, ``cache_backend`` may serve synchronous warm hits
        while async fetches use ``cache_dir``. Pass only one.

        An explicit backend cannot partition several indexes or a pinned
        serialization.

        ``start_on_demand`` defers the worker for coherent disk-cache reads when
        the transport supports closing without an event loop. A miss starts it.

        ``build_config`` is the settings a :pep:`517` build runs under;
        a caller that resolves without building leaves it ``None``.
        """
        validate_max_concurrency(max_concurrency)

        self.indexes = _resolve_indexes(indexes)
        self._transport = transport
        self._max_concurrency = max_concurrency
        self.prefetch_settings = _resolve_prefetch_settings(
            transport, prefetch_settings
        )
        self._metadata_prefetch_filters: dict[str, Callable[[str], bool]] = {}
        self._metadata_prefetch_defer: Callable[[str], bool] | None = None
        self._metadata_prefetch_admit: Callable[[list[WheelFile]], bool] | None = None
        self._metadata_prefetch_selector: (
            Callable[[list[WheelFile]], WheelFile] | None
        ) = None
        self._offline = offline
        self._start_on_demand = start_on_demand

        self._cache = _coordinator_cache(
            self.indexes, cache_backend=cache_backend, cache_dir=cache_dir
        )

        self._cache_dir = cache_dir
        self._index_routes = list(index_routes or [])
        self._index_cache_floors = dict(index_cache_floors or {})

        self._build_config = build_config
        self._build_transport_factory = build_transport_factory
        self._prepared_metadata = prepared_metadata
        self._prepare_local_builds = prepare_local_builds
        self._holds_sdist_archives = builds_remote_sdists(build_config)
        self._sdist_archive_hold: SdistArchiveHold | None = None

        self._sync_listing_enabled, self._sync_metadata_enabled, self._file_filters = (
            self._cache_reads(cache_backend, cache_file_filters=cache_file_filters)
        )

        self._on_fetch = on_fetch
        self.index = InMemoryIndex()

        # Share range capability decisions and cache counters across index clients.
        self._range_memo = RangeCapabilityMemo()
        self._parsed_cache_stats = ParsedCacheStats()

        self._warm_sync_stats = WarmSyncStats()
        self._warm_sync_min_blob_bytes = _WARM_SYNC_MIN_BLOB_BYTES

        self._start_lock = threading.Lock()
        self._submission_lock = threading.Lock()
        self._range_prefetch: defaultdict[tuple[str, str], _RangePrefetch] = (
            defaultdict(_RangePrefetch)
        )
        # Requests are unhashable; retain the objects until their tasks finish.
        self._outstanding: dict[int, fetch_requests.FetchRequest] = {}
        self._stopping = False
        self._thread: threading.Thread | None = None
        self._idle_transport: IdleClosableTransport | None = None
        self._started = False
        self._crashed = False
        self._crash_error: BaseException | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._async_q: asyncio.Queue[_QueueItem] | None = None
        self._queue_ready = threading.Event()

    def _cache_reads(
        self, cache_backend: CacheBackend | None, *, cache_file_filters: bool
    ) -> tuple[bool, bool, dict[str, PreparedListingCache]]:
        """Select cache reads whose routing matches this coordinator's index."""
        # Inline listing reads require one unrouted remote index.
        sync_listings = (
            len(self.indexes) == 1
            and not self._index_routes
            and not is_file_url(self.indexes[0].url)
            and isinstance(self._cache, OnDiskCache)
        )
        sync_metadata = (
            sync_listings
            and type(self._cache) is OnDiskCache
            and not (cache_backend is not None and self._cache_dir is not None)
        )

        filters = {}
        if cache_file_filters and cache_backend is None and self._cache_dir is not None:
            for cfg in self.indexes:
                if not is_file_url(cfg.url):
                    disk = _disk_index_cache(self._cache_dir, cfg)
                    filters[cfg.name] = PreparedListingCache(
                        disk, self._prefetch_count, _listing_prefetch_window
                    )
        return sync_listings, sync_metadata, filters

    @property
    def offline(self) -> bool:
        """Whether this run may read the cache only, never the network."""
        return self._offline

    def __enter__(self) -> Self:
        """Start the worker, or defer it for supported coherent cache reads."""
        transport = self._transport

        if (
            self._start_on_demand
            and self._sync_metadata_enabled
            and not self._started
            and self._idle_transport is None
            and isinstance(transport, IdleClosableTransport)
        ):
            self._idle_transport = transport
            self._begin_run()
            self._parsed_cache_stats = ParsedCacheStats()
        else:
            self.start()

        return self

    def __exit__(self, *args: object) -> None:
        """Shut the fetcher thread down on context exit."""
        self.shutdown()
        if self._thread is None or not self._thread.is_alive():
            for filters in self._file_filters.values():
                filters.flush()

    @property
    def parsed_cache_stats(self) -> ParsedCacheStats:
        """Parsed-listing cache counters for this run, shared by every index client.

        Read after a run to confirm a warm resolve serves parsed blobs. The sink
        is rebuilt at the start of each fetcher loop, so the counts reflect the
        most recent run.
        """
        return self._parsed_cache_stats

    @property
    def warm_sync_stats(self) -> WarmSyncStats:
        """Synchronous warm-hit listing counters for this run."""
        return self._warm_sync_stats

    def start(self) -> None:
        """Start the fetcher, refusing a restart while its previous worker drains."""
        with self._start_lock:
            if self._started and not self._stopping:
                return
            if self._thread is not None and self._thread.is_alive():
                msg = "Fetcher thread is still shutting down"
                raise RuntimeError(msg)

            # On-demand startup retains cache hits already counted in this run.
            if self._idle_transport is None:
                self._begin_run()
            self._start_worker()

    def _begin_run(self) -> None:
        """Start fresh counters and leave any previous worker failure behind."""
        self._warm_sync_stats = WarmSyncStats()
        with self._submission_lock:
            self._range_prefetch.clear()
        self._crashed = False
        self._crash_error = None

    def _start_worker(self) -> None:
        """Start and await one worker while the caller holds the startup lock."""
        invalidate_cache_reads()
        self._started = True
        with self._submission_lock:
            # A previous bounded shutdown may have left a finished worker installed.
            self._loop = None
            self._async_q = None
            self._stopping = False
        self._queue_ready = threading.Event()
        self._thread = threading.Thread(
            target=self._run_loop,
            daemon=True,
            name="nab-fetcher",
        )

        try:
            self._thread.start()
        except BaseException:
            self._thread = None
            self._started = False
            raise

        # Worker startup failure also wakes this waiter.
        self._queue_ready.wait()

    def shutdown(self) -> None:
        """Signal shutdown and wait up to ten seconds for accepted work to finish."""
        with self._start_lock:
            idle = self._idle_transport
            self._idle_transport = None
            if idle is not None and not self._started:
                if idle.close_without_loop():
                    return

                # The idle transport may still need an event loop to close.
                self._start_worker()

            thread = self._thread
            if thread is None:
                return
            self._submit(None)

        thread.join(timeout=_COORDINATOR_JOIN_TIMEOUT_SECONDS)

        with self._start_lock:
            # A timed-out worker still owns its queue, loop and transport.
            if self._thread is thread and not thread.is_alive():
                self._thread = None
                self._started = False
                # A later start must wait for its own worker.
                self._loop = None
                self._async_q = None
                self._queue_ready.clear()

    def _submit(self, item: _QueueItem) -> None:
        """Schedule ``item`` on the fetcher loop's queue from any thread.

        Requests the loop cannot take are recorded as failures so their
        waiters unblock instead of hanging.
        """
        # Start a deferred worker before trying to queue the request.
        if item is not None and self._idle_transport is not None:
            try:
                self.start()
                self._check_alive()
            except BaseException:
                self._refuse(item)
                raise

        # Keep posting and waiter registration together: the worker can fail
        # before the event loop even runs its queued put_nowait callback.
        with self._submission_lock:
            failure = self._crash_error if self._crashed else None
            submitted = (item is None or failure is None) and self._enqueue(item)
            if item is None:
                self._stopping = True
                return

            requests = item if isinstance(item, list) else (item,)
            if submitted:
                for request in requests:
                    self._outstanding[id(request)] = request
                return

        if failure is None:
            self._refuse(item)
        else:
            self._fail_unfinished(requests, failure)

    def _enqueue(self, item: _QueueItem) -> bool:
        """Post to the current queue while holding the submission lock."""
        queue = self._async_q
        if queue is None:
            return False
        if threading.current_thread() is self._thread:
            # An accepted listing can enqueue a sidecar during shutdown.
            queue.put_nowait(item)
            return True
        return self._schedule(queue.put_nowait, item)

    def _post_to_loop(self, callback: Callable[..., object], *args: object) -> bool:
        """Post a listing tail, or let the caller run it inline after shutdown."""
        with self._submission_lock:
            return self._schedule(callback, *args)

    def _schedule(self, callback: Callable[..., object], *args: object) -> bool:
        """Queue a callback before the stop marker under the submission lock."""
        loop = self._loop
        if loop is None or self._stopping:
            return False
        try:
            loop.call_soon_threadsafe(callback, *args)
        except RuntimeError:
            return False  # A crashed worker may already have closed its loop.
        return True

    def _refuse(
        self, item: fetch_requests.FetchRequest | list[fetch_requests.FetchRequest]
    ) -> None:
        """Record a failure for each request in ``item``, unblocking waiters."""
        batch = item if isinstance(item, list) else [item]
        for req in batch:
            if isinstance(req, fetch_requests.RangeMetadata):
                # A refused range read leaves the sdist fallback available.
                self.index.store_range_absent(req.package, req.version, req.url)
            else:
                self._publish_error(
                    req, RuntimeError("Fetcher loop is not running, request refused")
                )

    def _record_crash(self, error: BaseException) -> None:
        """Stop accepting work and release callers whose result never arrived."""
        with self._submission_lock:
            self._crash_error = error
            self._crashed = True
            outstanding = self._outstanding
            self._outstanding = {}

        self._fail_unfinished(outstanding.values(), error)

    def _fail_unfinished(
        self,
        pending: Iterable[fetch_requests.FetchRequest],
        cause: BaseException,
    ) -> None:
        for request in pending:
            if request.waiter is None or not request.waiter.is_set():
                self._publish_error(
                    request, IndexAccessError(f"Fetcher thread crashed: {cause}")
                )

    def _publish_error(
        self, request: fetch_requests.FetchRequest, error: Exception
    ) -> None:
        """Store a hard failure before waking the request's own waiter."""
        if isinstance(request, fetch_requests.Listing):
            self.index.store_listing_error(request.package, error)
        else:
            self._record_versioned_failure(request, error, offline=False)

    def _check_alive(self) -> None:
        if not self._crashed:
            return
        msg = f"Fetcher thread crashed: {self._crash_error}"
        raise RuntimeError(msg)

    def _try_listing_sync(self, package: str) -> ListingResult | PreparedListing | None:
        """Read a fresh parsed listing on the caller's thread, or ``None``.

        ``read_fresh_listing`` never raises, so the caller's pending is
        never stranded. On a decline the policy is re-read to attribute a reason
        counter rather than threading it out of the pure helper.
        """
        stats = self._warm_sync_stats
        if not self._sync_listing_enabled:
            stats.declined_ineligible += 1
            return None

        filters = self._file_filters.get(self.indexes[0].name)
        parsed = (
            filters.read(package, offline=self._offline)
            if filters is not None
            else read_fresh_listing(self._cache, package, offline=self._offline)
        )
        if parsed is not None:
            return parsed
        policy = self._cache.get_simple_policy(package)
        if policy is None:
            stats.declined_no_policy += 1
        elif not (policy.is_fresh() or self._offline):
            stats.declined_stale_online += 1
        else:
            stats.declined_no_blob += 1
        return None

    def _overlap_gate_admits(self, package: str) -> bool:
        """Whether a warm listing may be served inline, or must go async.

        A parsed blob below ``_WARM_SYNC_MIN_BLOB_BYTES`` declines to the async
        path. A blob whose size cannot be stat'd, or a run where the sync path is
        disabled, is admitted and left to ``_try_listing_sync`` to classify.
        """
        if self._idle_transport is not None and not self._started:
            return True
        if not self._sync_listing_enabled:
            return True
        size = self._cache.get_simple_parsed_size(package)
        if size is None:
            return True
        return size >= self._warm_sync_min_blob_bytes

    def request_listing(
        self, package: str, *, speculative: bool = False
    ) -> threading.Event:
        """Request a listing fetch; return an event set when the result lands."""
        return self._request_listing(package, speculative=speculative)

    def prefetch_listing(
        self, package: str, version_filter: Callable[[str], bool]
    ) -> None:
        """Request a listing with a version bound for sidecar guesses."""
        self._request_listing(package, speculative=True, metadata_filter=version_filter)

    def _request_listing(
        self,
        package: str,
        *,
        speculative: bool,
        metadata_filter: Callable[[str], bool] | None = None,
    ) -> threading.Event:
        """Request a listing fetch; return an event set when the result lands.

        The single-flight pending is claimed first: an existing pending means
        another party owns fulfillment, so its event is joined and the cache is
        never probed. Only the pending's creator probes; a fresh parsed hit is
        served inline, and every other outcome declines to the async fetch, which
        owns every cache write and self-heal.

        Once the worker is running, ``speculative`` callers dispatch async to
        overlap their reads with resolver CPU. Before on-demand startup, all
        callers try the coherent cache inline.
        """
        self._check_alive()
        if self._idle_transport is not None and not self._started:
            speculative = False

        if self.index.listing_source(package) is not None:
            done = threading.Event()
            done.set()
            return done

        key = f"listing:{package}"
        event, existed = self.index.get_or_create_pending(key)
        if existed:
            return event

        # Only the pending request owner may fulfill a synchronous cache hit.
        if not speculative:
            if self._overlap_gate_admits(package):
                parsed = self._try_listing_sync(package)
                if parsed is not None:
                    records = (
                        parsed.prefetch
                        if isinstance(parsed, PreparedListing)
                        else parsed.files
                    )
                    # Publish the serving index before waking waiters.
                    self.index.store_listing_index(package, self.indexes[0].name)
                    self.index.store_listing(
                        package,
                        parsed.snapshot
                        if isinstance(parsed, PreparedListing)
                        else records,
                        zip_sdists=parsed.diagnostics.zip_sdists,
                        all_yanked=parsed.diagnostics.all_yanked,
                        has_yanked_files=bool(
                            getattr(records, "has_yanked_files", False)
                        ),
                    )
                    self._warm_sync_stats.listing_hits += 1
                    if not self._post_to_loop(
                        self._run_listing_tail, package, records, metadata_filter
                    ):
                        self._run_listing_tail(package, records, metadata_filter)
                    return event
            else:
                self._warm_sync_stats.declined_small_blob += 1
            self._warm_sync_stats.listing_declines += 1

        self._submit(
            fetch_requests.Listing(
                package=package, waiter=event, metadata_filter=metadata_filter
            )
        )
        return event

    def _try_metadata_sync(self, package: str, version: str, url: str) -> bool:
        """Fulfill a claimed metadata request from the owned immutable cache."""
        if not self._sync_metadata_enabled:
            return False

        text = self._cache.get_metadata(package, url)
        if text is None:
            return False

        self.index.store_metadata(package, version, text, metadata_url=url)
        return True

    def request_metadata(
        self,
        package: str,
        version: str,
        url: str,
        metadata_hash: tuple[str, str] | None = None,
    ) -> threading.Event:
        """Request the sidecar at ``url`` as the metadata for ``(package, version)``."""
        self._check_alive()
        if self.index.has_metadata(package, version, url):
            done = threading.Event()
            done.set()
            return done

        key = metadata_pending_key(package, version, url)
        event, existed = self.index.get_or_create_pending(key)
        if not existed and not self._try_metadata_sync(package, version, url):
            self._submit(
                fetch_requests.SidecarMetadata(
                    package=package,
                    version=version,
                    url=url,
                    metadata_hash=metadata_hash,
                    waiter=event,
                )
            )

        return event

    def _observe_range_read(self, url: str, outcome: RangeOutcome | None) -> None:
        origin = _wheel_origin(url)
        with self._submission_lock:
            self._range_prefetch[origin].confirmed = outcome is RangeOutcome.PARTIAL

    def prefetch_required_wheel(
        self, package: str, version: str, url: str, hashes: tuple[tuple[str, str], ...]
    ) -> None:
        """Remember a mandatory root wheel until demand demonstrates range support."""
        with self._submission_lock:
            self._range_prefetch[_wheel_origin(url)].wheels[(package, version, url)] = (
                hashes
            )

    def request_range_metadata(
        self,
        package: str,
        version: str,
        wheel_url: str,
        wheel_hashes: tuple[tuple[str, str], ...] = (),
    ) -> threading.Event:
        """Request a sidecar-less wheel's METADATA over an HTTP range read.

        This is rung 4: the ``range:`` pending key is per
        ``(package, version, wheel_url)``, so two provider threads asking for the
        same wheel enqueue a single read, while sibling sidecar-less wheels of
        one version (which a matrix picks per target and which can declare
        different dependencies) each get their own read, matching the sidecar
        path.  A warm cache hit is served inside the client, so there is no early
        cache check here.  ``wheel_hashes`` are the wheel's published digests; a
        full-body read is verified against them before its METADATA is used.
        """
        event = self._request_wheel_range(package, version, wheel_url, wheel_hashes)
        origin = _wheel_origin(wheel_url)
        with self._submission_lock:
            state = self._range_prefetch.get(origin)
            if state is None:
                return event

            waiting = state.wheels
            waiting.pop((package, version, wheel_url), None)
            if not state.confirmed:
                return event

            # Give demand the first slot and use spare capacity for mandatory roots.
            spare = max(0, self._max_concurrency - max(1, len(self._outstanding)))
            batch = [(key, waiting.pop(key)) for key in tuple(islice(waiting, spare))]

        for (name, release, url), hashes in batch:
            self._request_wheel_range(name, release, url, hashes)
        return event

    def _request_wheel_range(
        self,
        package: str,
        version: str,
        wheel_url: str,
        wheel_hashes: tuple[tuple[str, str], ...],
    ) -> threading.Event:
        """Share one in-flight or completed read of the exact wheel."""
        self._check_alive()
        key = range_pending_key(package, version, wheel_url)
        event, existed = self.index.get_or_create_pending(key)
        if not existed:
            self._submit(
                fetch_requests.RangeMetadata(
                    package=package,
                    version=version,
                    url=wheel_url,
                    hashes=wheel_hashes,
                    waiter=event,
                )
            )
        return event

    def request_sdist(
        self,
        package: str,
        version: str,
        url: str,
        sdist_hashes: tuple[tuple[str, str], ...] = (),
    ) -> threading.Event:
        """Request sdist PKG-INFO extraction.

        Uses a separate ``sdist:`` pending key so it can fire even
        when a prior wheel metadata fetch already cached ``None``
        for the same ``(package, version)`` slot. The fetcher verifies the
        downloaded archive against ``sdist_hashes`` before extraction.
        """
        self._check_alive()
        source_key = sdist_artifact_key(version, url)
        key = f"sdist:{package}:{source_key}"
        event, existed = self.index.get_or_create_pending(key)
        if not existed and not self._try_sdist_sync(package, source_key):
            self._submit(
                fetch_requests.SdistMetadata(
                    package=package,
                    version=version,
                    url=url,
                    hashes=sdist_hashes,
                    waiter=event,
                )
            )
        return event

    def _try_sdist_sync(self, package: str, source_key: str) -> bool:
        """Read a saved sdist record without starting a deferred worker."""
        if self._idle_transport is None or self._started:
            return False

        files = self._cache.get_sdist_files(package, source_key)
        if files is None:
            return False

        self._publish_sdist_files(package, source_key, *files)
        return True

    def request_sdist_archive(
        self,
        package: str,
        version: str,
        url: str,
        sdist_hashes: tuple[tuple[str, str], ...] = (),
    ) -> threading.Event:
        """Request the raw bytes of an sdist archive.

        Used by the :attr:`~nab_provider.policy.BuildPolicy.BUILD_REMOTE`
        path.  Stored under a separate pending key so it can run
        concurrently with a PKG-INFO fetch for the same version. The
        fetcher verifies the downloaded archive against ``sdist_hashes``
        before storing the bytes.
        """
        self._check_alive()
        key = f"sdist-archive:{package}:{sdist_artifact_key(version, url)}"
        event, existed = self.index.get_or_create_pending(key)
        if not existed:
            self._submit(
                fetch_requests.SdistArchive(
                    package=package,
                    version=version,
                    url=url,
                    hashes=sdist_hashes,
                    waiter=event,
                )
            )
        return event

    def request_direct_archive(
        self,
        package: str,
        version: str,
        url: str,
    ) -> threading.Event:
        """Request the bytes of an archive named by URL rather than by an index.

        Used by ``[[tool.nab.archive-sources]]``, whose URL is declared
        independently of every index, so the URL's own scheme decides how it is
        read.  The bytes land unverified in the same slot as
        :meth:`request_sdist_archive`; the caller checks the declared hashes.
        """
        self._check_alive()
        key = f"sdist-archive:{package}:{version}"
        event, existed = self.index.get_or_create_pending(key)
        if not existed:
            self._submit(
                fetch_requests.DirectArchive(
                    package=package,
                    version=version,
                    url=url,
                    waiter=event,
                )
            )
        return event

    @property
    def can_prepare_build_metadata(self) -> bool:
        """Only the standard online build transport can run in the worker."""
        return not self._offline and (
            self._prepare_local_builds or self._build_transport_factory is None
        )

    def materialize_source(self, request: SourceRequest) -> SourceMaterialization:
        """Return this source's result on the caller's thread.

        An archive source waits for work served by the fetcher thread.
        """
        self._check_alive()
        return materialize_source(
            self,
            request,
            self._build_config,
            transport_factory=self._build_transport_factory,
        )

    def build_sdist_metadata(
        self,
        package: str,
        version: str,
        url: str,
        sdist_hashes: tuple[tuple[str, str], ...],
        *,
        cache_built_metadata: bool = False,
    ) -> WheelMetadata:  # pragma: no cover (tar data filter)
        """Return the metadata produced by building the sdist at ``url``.

        Run inline, for the same reason as :meth:`materialize_source`: the
        build waits on :meth:`request_sdist_archive`, which the fetcher thread
        serves.
        """
        self._check_alive()
        cache = None
        if (
            cache_built_metadata
            and self._build_config is not None
            and self._cache_dir is not None
        ):
            serving_index = self.index.get_listing_index(package)
            for cfg in self.indexes:
                if cfg.name == serving_index and not is_file_url(cfg.url):
                    cache = OnDiskCache(self._cache_dir, cfg.url)
                    break

        return build_remote_sdist(
            self,
            package,
            version,
            url,
            sdist_hashes,
            self._build_config,
            transport_factory=self._build_transport_factory,
            metadata_cache=cache,
        )

    def request_metadata_batch(
        self, items: list[tuple[str, str, str, tuple[str, str] | None]]
    ) -> list[tuple[str, str, threading.Event]]:
        """Submit a batch of metadata requests as a single queue item.

        Each item is ``(package, version, url, metadata_hash)``.  All
        requests in the batch reach the fetcher together so they are
        processed concurrently.
        """
        self._check_alive()
        results: list[tuple[str, str, threading.Event]] = []
        batch: list[fetch_requests.FetchRequest] = []

        for package, version, url, metadata_hash in items:
            if self.index.has_metadata(package, version, url):
                results.append((package, version, _done_event()))
                continue

            key = metadata_pending_key(package, version, url)
            event, existed = self.index.get_or_create_pending(key)
            if not existed and not self._try_metadata_sync(package, version, url):
                batch.append(
                    fetch_requests.SidecarMetadata(
                        package=package,
                        version=version,
                        url=url,
                        metadata_hash=metadata_hash,
                        waiter=event,
                    )
                )

            results.append((package, version, event))

        if batch:
            self._submit(batch)

        return results

    def _run_loop(self) -> None:
        # A later run may replace the coordinator's readiness event.
        ready = self._queue_ready
        try:
            asyncio.run(self._async_fetcher())
        except BaseException as exc:
            self._record_crash(exc)
            logger.exception("Fetcher thread crashed")
            # A KeyboardInterrupt or a SystemExit still ends the thread.
            if not isinstance(exc, Exception):
                raise
        finally:
            ready.set()

    def _build_client(
        self,
    ) -> CachedAsyncSimpleClient | LocalIndexClient | MultiIndexClient:
        """Return the index client for this run.

        Single-index configurations return a plain
        :class:`CachedAsyncSimpleClient` (or a :class:`LocalIndexClient`
        for a ``file:`` URL).  Multi-index configurations wire up a
        :class:`MultiIndexClient` whose underlying clients share the
        coordinator's transport but get their own per-URL cache.
        """
        override_map = _resolve_routes(self._index_routes)
        if len(self.indexes) == 1 and not override_map:
            return self._build_index_client(self.indexes[0])
        clients_by_name: dict[str, CachedAsyncSimpleClient | LocalIndexClient] = {}
        for cfg in self.indexes:
            clients_by_name[cfg.name] = self._build_index_client(cfg)
        order = [cfg.name for cfg in self.indexes]
        return MultiIndexClient(
            clients_by_name,
            order,
            override_map,
        )

    def _build_index_client(
        self,
        cfg: IndexConfig,
    ) -> CachedAsyncSimpleClient | LocalIndexClient:
        """Build a single index client for ``cfg``.

        Either RFC 8089 form of a ``file:`` URL goes to
        :class:`LocalIndexClient` (no caching; the filesystem is the
        cache).  Everything else goes to :class:`CachedAsyncSimpleClient`
        with a per-URL :class:`OnDiskCache` when ``cache_dir`` is set.
        Any freshness floor registered for ``cfg.name`` is passed as
        ``min_fresh_seconds``.
        """
        if is_file_url(cfg.url):
            return LocalIndexClient(cfg.url)

        backend: CacheBackend
        if self._cache_dir is not None:
            backend = _disk_index_cache(self._cache_dir, cfg)
        else:
            backend = self._cache
        return CachedAsyncSimpleClient(
            self._transport,
            backend,
            cfg.url,
            offline=self._offline,
            range_memo=self._range_memo,
            prepared_metadata=self._prepared_metadata,
            serialization=cfg.serialization,
            min_fresh_seconds=self._index_cache_floors.get(cfg.name),
            parsed_stats=self._parsed_cache_stats,
            on_range_read=self._observe_range_read,
            sdist_archive_hold=self._sdist_archive_hold,
            owns_transport=False,
        )

    async def _async_fetcher(self) -> None:
        """Release the worker's resources when serving ends or startup fails."""
        try:
            await self._serve_requests()
        finally:
            if self._sdist_archive_hold is not None:
                self._sdist_archive_hold.clear()

            # Direct downloads can use the transport even with a local index.
            await self._transport.aclose()

    async def _serve_requests(self) -> None:
        """Build the index client and drain requests accepted by this worker."""
        # Fresh per-run memo, owned on this single loop thread, injected into
        # every client _build_client constructs below.
        self._range_memo = RangeCapabilityMemo()
        # Fresh per-run parsed-listing counters, injected the same way, so a
        # reused coordinator starts each run at zero.
        self._parsed_cache_stats = ParsedCacheStats()
        # Held archives are capped at the fetcher's in-flight width; a build
        # past that downloads its own archive.
        self._sdist_archive_hold = (
            SdistArchiveHold(self._max_concurrency)
            if self._holds_sdist_archives
            else None
        )

        queue: asyncio.Queue[_QueueItem] = asyncio.Queue()
        sem = asyncio.Semaphore(self._max_concurrency)
        tasks: set[asyncio.Task[None]] = set()

        try:
            client = self._build_client()
            self._loop = asyncio.get_running_loop()
            self._async_q = queue
        except BaseException as exc:
            # _loop and _async_q stay unset, so _submit refuses the request.
            self._record_crash(exc)
            raise
        finally:
            # start() waits on this event, so every path has to set it.
            self._queue_ready.set()

        try:
            stopping = False
            while True:
                if stopping and queue.empty():
                    if not tasks:
                        break
                    # Accepted listings can enqueue sidecars before they finish.
                    await asyncio.gather(*tasks, return_exceptions=True)
                    # Already-finished tasks may still have pending discard callbacks.
                    tasks.clear()
                    continue

                item = await queue.get()
                if item is None:
                    stopping = True
                else:
                    self._dispatch(item, client, sem, tasks)
        finally:
            await client.aclose()

    def _dispatch(
        self,
        item: fetch_requests.FetchRequest | list[fetch_requests.FetchRequest],
        client: CachedAsyncSimpleClient | LocalIndexClient | MultiIndexClient,
        sem: asyncio.Semaphore,
        tasks: set[asyncio.Task[None]],
    ) -> None:
        """Create async tasks for a single request or a batch."""
        batch = item if isinstance(item, list) else (item,)
        for request in batch:
            handler = self._handle(client, request, sem)
            try:
                task = asyncio.create_task(handler)
            except BaseException as exc:
                handler.close()
                if not isinstance(exc, Exception):
                    raise
                self._record_fetch_failure(client, request, exc)
                with self._submission_lock:
                    self._outstanding.pop(id(request), None)
                continue
            tasks.add(task)
            task.add_done_callback(partial(self._finish_fetch, tasks, request))

    def _finish_fetch(
        self,
        tasks: set[asyncio.Task[None]],
        request: fetch_requests.FetchRequest,
        task: asyncio.Task[None],
    ) -> None:
        """Retire the request and publish any failure that escaped its handler."""
        tasks.discard(task)
        with self._submission_lock:
            self._outstanding.pop(id(request), None)
        if request.waiter is not None and request.waiter.is_set():
            return
        if task.cancelled():
            error = IndexAccessError(
                f"{request.operation} fetch for {request.package} was cancelled"
            )
            self._publish_error(request, error)
        elif (failure := task.exception()) is not None:
            self._publish_error(
                request,
                IndexAccessError(
                    f"{request.operation} fetch for {request.package} failed: {failure}"
                ),
            )

    async def _handle(
        self,
        client: CachedAsyncSimpleClient | LocalIndexClient | MultiIndexClient,
        req: fetch_requests.FetchRequest,
        sem: asyncio.Semaphore,
    ) -> None:
        """Run one limited request and record fetch failures for its waiter."""
        async with sem:
            try:
                if isinstance(req, fetch_requests.Listing):
                    await self._fetch_listing(client, req)
                elif isinstance(req, fetch_requests.SidecarMetadata):
                    await self._fetch_metadata(client, req)
                elif isinstance(req, fetch_requests.SdistMetadata):
                    await self._fetch_sdist(client, req)
                elif isinstance(req, fetch_requests.SdistArchive):
                    await self._fetch_sdist_archive(client, req)
                elif isinstance(req, fetch_requests.RangeMetadata):
                    await self._fetch_range_metadata(client, req)
                else:
                    await self._fetch_direct_archive(req)
            except OfflineError as exc:
                # Offline with a cold cache is an expected miss.
                logger.debug("Fetch failed: %s %s: %s", req.operation, req.package, exc)
                self._record_fetch_failure(client, req, exc)
            except Exception as exc:  # noqa: BLE001 - failures must unblock the waiter
                logger.warning(
                    "Fetch failed: %s %s: %s", req.operation, req.package, exc
                )
                self._record_fetch_failure(client, req, exc)

    def _record_fetch_failure(
        self,
        client: CachedAsyncSimpleClient | LocalIndexClient | MultiIndexClient,
        req: fetch_requests.FetchRequest,
        exc: Exception,
    ) -> None:
        """Record a failed fetch so any waiter unblocks (else a deadlock).

        Offline with a cold cache is the one deliberate degradation: the
        artifact is recorded absent and the resolver works with what the cache
        holds. Any other failure is recorded as an error, because a file the
        listing advertised and the index then failed to serve is not the same as
        a file that does not exist.

        A listing that is already stored keeps it: the fetch succeeded, and the
        work that raised ran after the waiter woke, so recording an error would
        make the outcome depend on which thread reads the index first.
        """
        offline = isinstance(exc, OfflineError)

        if isinstance(req, fetch_requests.Listing):
            if offline:
                # Record the serving index before the empty listing fires the
                # pending event (see _fetch_listing).
                self._record_serving_index(client, req.package)
                self.index.store_listing(req.package, [], offline_miss=True)
            elif self.index.listing_source(req.package) is None:
                self.index.store_listing_error(req.package, exc)
            return

        self._record_versioned_failure(req, exc, offline=offline)

    def _record_versioned_failure(
        self, req: fetch_requests.VersionedRequest, exc: Exception, *, offline: bool
    ) -> None:
        """Record the failure of a version-scoped fetch, unblocking its waiter.

        Offline is the one deliberate degradation: the artifact is recorded
        absent so the resolver works with what the cache holds.  Any other
        failure is recorded as an error, because a file the listing advertised
        and the index then failed to serve is not one that does not exist.

        A declared archive is the exception: it is the package's only
        candidate, so there is nothing to degrade to and an offline miss is
        recorded as an error.

        A metadata rung marks the skip before it stores, so a waiter released
        by the store reads the mark and not a bare empty slot.
        """
        if offline and isinstance(
            req,
            (
                fetch_requests.SidecarMetadata,
                fetch_requests.RangeMetadata,
                fetch_requests.SdistMetadata,
            ),
        ):
            self.index.record_offline_metadata_miss(req.package, req.version, req.url)

        if isinstance(req, fetch_requests.SidecarMetadata):
            if offline:
                self.index.store_metadata(
                    req.package, req.version, None, metadata_url=req.url
                )
            else:
                self.index.store_metadata_error(req.package, req.version, exc, req.url)
        elif isinstance(req, fetch_requests.RangeMetadata):
            if offline:
                # A cold offline miss is a rung miss: fall through to the sdist.
                self.index.store_range_absent(req.package, req.version, req.url)
            else:
                # A malformed blob or an unserveable advertised wheel fails
                # the resolve; record the per-wheel error.
                self.index.store_range_error(req.package, req.version, req.url, exc)
        elif isinstance(req, fetch_requests.SdistMetadata):
            if offline:
                self.index.store_sdist_metadata(
                    req.package, sdist_artifact_key(req.version, req.url), None
                )
            else:
                self.index.store_sdist_metadata_error(
                    req.package, sdist_artifact_key(req.version, req.url), exc
                )
        elif offline and isinstance(req, fetch_requests.SdistArchive):
            self.index.store_sdist_archive(
                req.package, sdist_artifact_key(req.version, req.url), None
            )
        else:
            self.index.store_sdist_archive_error(
                req.package,
                sdist_artifact_key(req.version, req.url)
                if isinstance(req, fetch_requests.SdistArchive)
                else req.version,
                exc,
            )

    async def _fetch_listing(
        self,
        client: CachedAsyncSimpleClient | LocalIndexClient | MultiIndexClient,
        req: fetch_requests.Listing,
    ) -> None:
        if self._file_filters and isinstance(client, MultiIndexClient):
            files = await client.get_files(req.package, file_filters=self._file_filters)
        elif self._file_filters and isinstance(client, CachedAsyncSimpleClient):
            filters = self._file_filters.get(self.indexes[0].name)
            files = await client.get_files(req.package, file_filters=filters)
        else:
            files = await client.get_files(req.package)

        # Publish the serving index before waking a waiter that uses its policy.
        self._record_serving_index(client, req.package)
        self.index.store_listing(
            req.package,
            files.snapshot if isinstance(files, PreparedListing) else files,
            has_yanked_files=bool(getattr(files, "has_yanked_files", False)),
            unreadable_only=client.served_unreadable_only(req.package),
            unreachable_only=client.served_unreachable_only(req.package),
            no_usable_file=client.served_no_usable_file(req.package),
            all_yanked=client.served_all_yanked(req.package),
            zip_sdists=client.served_zip_sdists(req.package),
        )
        if isinstance(files, PreparedListing):
            self._run_listing_tail(req.package, files.prefetch, req.metadata_filter)
            return

        logger.debug("fetched listing: %s (%d files)", req.package, len(files))
        if self._on_fetch is not None:
            self._on_fetch()
        self._prefetch_metadata_after_listing(req.package, files, req.metadata_filter)

    def set_metadata_prefetch_filters(
        self, filters: Mapping[str, Callable[[str], bool]]
    ) -> None:
        """Snapshot version filters for speculative metadata, leaving demand alone."""
        self._metadata_prefetch_filters = dict(filters)
        # A new target supplies its own mandatory wheels for these origins.
        with self._submission_lock:
            for state in self._range_prefetch.values():
                state.wheels.clear()

    def set_metadata_prefetch_selector(
        self, selector: Callable[[list[WheelFile]], WheelFile]
    ) -> None:
        """Use provider wheel ranking within the existing speculative window."""
        self._metadata_prefetch_selector = selector

    def set_metadata_prefetch_deferral(
        self, defer: Callable[[str], bool] | None
    ) -> bool:
        """Keep explicit windows ahead of automatic provider deferral."""
        self._metadata_prefetch_defer = (
            defer if self.prefetch_settings.metadata_versions is None else None
        )
        return self._metadata_prefetch_defer is not None

    def set_metadata_prefetch_admission(
        self, admit: Callable[[list[WheelFile]], bool] | None
    ) -> None:
        """Apply automatic admission only within the default version window."""
        self._metadata_prefetch_admit = (
            admit if self.prefetch_settings.metadata_versions is None else None
        )

    @property
    def _prefetch_count(self) -> int:
        count = self.prefetch_settings.metadata_versions
        return self.PREFETCH_METADATA_COUNT if count is None else count

    def _prefetch_metadata_after_listing(
        self,
        package: str,
        files: Sequence[WheelFile | SdistFile],
        metadata_filter: Callable[[str], bool] | None = None,
    ) -> None:
        """Enqueue metadata for the newest candidates of a stored listing.

        Assumes a listing is oldest-first and keeps a version's files together,
        which nab does not enforce. An index that interleaves versions warms an
        older release, costing a request rather than a wrong resolve.

        Use the provider's ranking within each version's sidecar candidates.
        Without a selector, retain the listing's first sidecar wheel.

        The resolver thread filters these same records while this walk
        runs, so a wheel it releases mid-walk answers no metadata URL and
        is skipped (:func:`~nab_provider.records.release_wheel_payload`).
        """
        newest = _metadata_prefetch_groups(files, self._prefetch_count, metadata_filter)

        version_filter = self._metadata_prefetch_filters.get(package)
        # Keep one target's ranking for this listing's speculative requests.
        selector = self._metadata_prefetch_selector
        defer = self._metadata_prefetch_defer
        admit = self._metadata_prefetch_admit
        for wheels in reversed(newest.values()):
            # Ranking ties keep the listing's original wheel order.
            wheels.reverse()
            if version_filter is not None and not version_filter(wheels[0].version):
                continue
            if defer is not None and defer(wheels[0].version):
                continue
            if admit is not None and not admit(wheels):
                continue

            w = wheels[0] if selector is None else selector(wheels)

            # A release clears the URL first, so a URL read after the hash
            # means the release had not begun when the hash was read.
            metadata_hash = w.metadata_hash
            url = w.metadata_url
            if url is None:
                continue

            self.request_metadata(package, w.version, url, metadata_hash)

    def _run_listing_tail(
        self,
        package: str,
        records: Sequence[WheelFile | SdistFile],
        metadata_filter: Callable[[str], bool] | None = None,
    ) -> None:
        """Run the post-listing tail on the fetcher loop: tick then prefetch.

        Mirrors the tail of the async ``_fetch_listing``. A failure is swallowed
        rather than turned into a listing error: the pending has already fired,
        so the served listing must not be overwritten.
        """
        try:
            if self._on_fetch is not None:
                self._on_fetch()
            self._prefetch_metadata_after_listing(package, records, metadata_filter)
        except Exception as exc:  # noqa: BLE001
            logger.warning("listing prefetch tail failed: %s: %s", package, exc)

    def _record_serving_index(
        self,
        client: CachedAsyncSimpleClient | LocalIndexClient | MultiIndexClient,
        package: str,
    ) -> None:
        """Record the listing's index and whether a package rule selected it.

        If no index served the package, attribute its empty listing to the
        first configured index. A rule over a lone index excludes no alternatives.
        """
        if isinstance(client, MultiIndexClient):
            routed = client.route_for(package)
            name = routed if routed is not None else self.indexes[0].name
            pinned = len(self.indexes) > 1 and client.pinned_index(package) is not None
        else:
            name = self.indexes[0].name
            pinned = False
        self.index.store_listing_index(package, name, pinned=pinned)

    async def _fetch_metadata(
        self,
        client: CachedAsyncSimpleClient | LocalIndexClient | MultiIndexClient,
        req: fetch_requests.SidecarMetadata,
    ) -> None:
        text = await client.get_metadata_text(
            req.package, req.version, req.url, req.metadata_hash
        )
        self.index.store_metadata(req.package, req.version, text, metadata_url=req.url)
        logger.debug("fetched metadata: %s %s", req.package, req.version)

    async def _fetch_range_metadata(
        self,
        client: CachedAsyncSimpleClient | LocalIndexClient | MultiIndexClient,
        req: fetch_requests.RangeMetadata,
    ) -> None:
        """Recover a sidecar-less wheel's METADATA over an HTTP range read.

        A read that returns text stores it in the wheel's own slot; a read
        that returns none (ranges unsupported, no METADATA member) records the
        outcome and fires the waiter with no slot, so the provider steps to the
        sdist rung.  A malformed blob or an unserveable wheel URL raises out of
        the client and is caught by :meth:`_handle` as a fetch failure.
        """
        result = await client.get_range_metadata(
            req.package,
            req.version,
            req.url,
            canonicalize_name(req.package),
            req.hashes,
        )
        self.index.store_range_outcome(
            req.package, req.version, req.url, result.outcome
        )
        if result.text is None:
            self.index.store_range_absent(req.package, req.version, req.url)
        else:
            self.index.store_range_metadata(
                req.package, req.version, req.url, result.text
            )
        logger.debug(
            "range metadata: %s %s (%s)",
            req.package,
            req.version,
            result.outcome.value,
        )

    async def _fetch_sdist(
        self,
        client: CachedAsyncSimpleClient | LocalIndexClient | MultiIndexClient,
        req: fetch_requests.SdistMetadata,
    ) -> None:
        pkg_info, pyproject = await client.get_sdist_files(
            req.package, req.version, req.url, req.hashes
        )
        source_key = sdist_artifact_key(req.version, req.url)
        self._publish_sdist_files(req.package, source_key, pkg_info, pyproject)

    def _publish_sdist_files(
        self,
        package: str,
        source_key: str,
        pkg_info: str | None,
        pyproject: str | None,
    ) -> None:
        """Store the metadata pair before releasing its waiter."""
        # Store pyproject.toml first: store_sdist_metadata fires the
        # pending event, and a released waiter reads the pyproject slot
        # with no further synchronisation.
        if pyproject is not None:
            table = loads_if_valid(pyproject)
            self.index.store_sdist_pyproject(package, source_key, table)
            self._release_archive_if_metadata_is_static(package, source_key, table)
        self.index.store_sdist_metadata(package, source_key, pkg_info)

    def _release_archive_if_metadata_is_static(
        self, package: str, version: str, table: Mapping[str, Any] | None
    ) -> None:
        """Keep the archive if a build may supply dependencies or Requires-Python."""
        if self._sdist_archive_hold is None or table is None:
            return
        if (
            static_project_from_table(table) is not None
            and project_with_static_requires_python(table, package) is not None
        ):
            self._sdist_archive_hold.take(package, version)

    async def _fetch_sdist_archive(
        self,
        client: CachedAsyncSimpleClient | LocalIndexClient | MultiIndexClient,
        req: fetch_requests.SdistArchive,
    ) -> None:
        data = await client.get_sdist_archive(
            req.package, req.version, req.url, req.hashes
        )
        self.index.store_sdist_archive(
            req.package, sdist_artifact_key(req.version, req.url), data
        )

    async def _fetch_direct_archive(self, req: fetch_requests.DirectArchive) -> None:
        """Read an archive declared by URL, by that URL's own scheme."""
        if urlsplit(req.url).scheme == "file":
            data = parse_file_url(req.url).read_bytes()
        else:
            if self._offline:
                msg = f"archive fetch unavailable in offline mode ({req.url})"
                raise OfflineError(msg)
            response = await self._transport.get(req.url, headers=IDENTITY_HEADERS)
            raise_unless_ok(response, req.url)
            data = response.content

        self.index.store_sdist_archive(req.package, req.version, data)
