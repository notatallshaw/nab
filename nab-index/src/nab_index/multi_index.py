"""Routing across an ordered list of named indexes for nab-index.

Each index in the list is named and addressable; the order alone is
semantically significant (no "primary vs extras" split).  Per package,
the router walks the list left-to-right and stops at the first index
whose listing for the package is non-empty (presence-based first-index,
matching uv's ``--index-strategy first-index``).  An index that raises
:class:`~nab_index.cache.OfflineError` (offline mode, cold cache) is
skipped so later indexes are still consulted.  If no index then serves
a listing, that error is re-raised, since an empty result would read as
an absent package.

Per-package overrides route a package to a *named* index regardless
of order; when an override matches, *only* that index is consulted
(strict pin), matching uv's ``[tool.uv.sources]`` semantics.  The
index is chosen before any version is known, so a route carries no
version scope and no marker.
"""

from __future__ import annotations

__lazy_modules__ = (
    "asyncio",
    "nab_index.cache",
    "nab_index.cached_client",
    "nab_provider.records",
    "packaging.utils",
    "threading",
)

import asyncio
import threading
from typing import TYPE_CHECKING, Protocol, overload

from packaging.utils import canonicalize_name as _normalise_name

from nab_provider.records import IndexConfig

from .cache import OfflineError
from .cached_client import CachedAsyncSimpleClient

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from packaging.utils import NormalizedName
    from typing_extensions import Self

    from .cache.prepared_listing import PreparedListing, PreparedListingCache
    from .client import SdistFile, WheelFile
    from .lazy_wheel import RangeMetadataResult

__all__ = [
    "IndexClient",
    "IndexConfig",
    "MultiIndexClient",
]


class IndexClient(Protocol):
    """Structural protocol satisfied by Simple-API clients.

    The concrete implementations are
    :class:`~nab_index.cached_client.CachedAsyncSimpleClient` and
    :class:`~nab_index.local_index.LocalIndexClient`; tests can also
    supply a duck-typed stand-in.
    """

    async def get_files(self, package: str) -> list[WheelFile | SdistFile]:
        """Return the listing for ``package``."""
        ...

    def served_unreadable_only(self, package: str) -> bool:
        """Whether a listing for ``package`` held only files nab cannot read."""
        ...

    def served_unreachable_only(self, package: str) -> bool:
        """Whether a listing for ``package`` held only links nab cannot reach."""
        ...

    def served_no_usable_file(self, package: str) -> bool:
        """Whether a listing for ``package`` named files and nab kept none."""
        ...

    def served_all_yanked(self, package: str) -> bool:
        """Whether a listing for ``package`` held files and yanked every one."""
        ...

    def served_zip_sdists(self, package: str) -> frozenset[str]:
        """Versions ``package`` was served as a ``.zip`` sdist."""
        ...

    async def get_metadata_text(
        self,
        package: str,
        version: str,
        metadata_url: str,
        metadata_hash: tuple[str, str] | None = None,
    ) -> str | None:
        """Return the metadata text for a wheel, or ``None`` if unreadable."""
        ...

    async def get_sdist_files(
        self,
        package: str,
        version: str,
        sdist_url: str,
        sdist_hashes: tuple[tuple[str, str], ...] = (),
    ) -> tuple[str | None, str | None]:
        """Return ``(pkg_info_text, pyproject_text)`` for the sdist."""
        ...

    async def get_sdist_archive(
        self,
        package: str,
        version: str,
        sdist_url: str,
        sdist_hashes: tuple[tuple[str, str], ...] = (),
    ) -> bytes:
        """Return the raw sdist archive bytes."""
        ...

    async def get_range_metadata(
        self,
        package: str,
        version: str,
        wheel_url: str,
        canonical_name: NormalizedName,
        wheel_hashes: tuple[tuple[str, str], ...] = (),
    ) -> RangeMetadataResult:
        """Recover a sidecar-less wheel's METADATA by HTTP range reads."""
        ...

    async def aclose(self) -> None:
        """Close any underlying transport."""
        ...


class MultiIndexClient:
    """Routes Simple API calls across an ordered list of named indexes.

    ``clients_by_name`` maps each index name to its client (HTTPS via
    :class:`CachedAsyncSimpleClient` or ``file://`` via
    :class:`LocalIndexClient`).  ``order`` is the ordered list of
    index names; the router walks it left-to-right when no override
    applies.  ``override_map`` is keyed by canonical (PEP 503)
    package name and maps to the chosen index name.

    All client instances are owned by the router and closed by
    :meth:`aclose`.  When the same client appears multiple times in
    ``clients_by_name`` (e.g. an alias), :meth:`aclose` closes it
    once.
    """

    def __init__(
        self,
        clients_by_name: Mapping[str, IndexClient],
        order: Sequence[str],
        override_map: Mapping[str, str],
    ) -> None:
        """Wire the router.  See module docstring for routing rules."""
        if not order:
            msg = "order must contain at least one index name"
            raise ValueError(msg)

        missing_order = [n for n in order if n not in clients_by_name]
        if missing_order:
            msg = f"order references unknown index names: {missing_order}"
            raise ValueError(msg)

        bad_overrides = [
            (pkg, idx)
            for pkg, idx in override_map.items()
            if idx not in clients_by_name
        ]
        if bad_overrides:
            msg = f"override targets unknown index names: {bad_overrides}"
            raise ValueError(msg)

        self._clients = dict(clients_by_name)
        self._order = list(order)
        self._override_map = {
            _normalise_name(name): index_name
            for name, index_name in override_map.items()
        }
        self._route_cache: dict[str, str] = {}
        self._route_lock = threading.Lock()

    async def aclose(self) -> None:
        """Close every owned client exactly once."""
        seen: set[int] = set()
        unique: list[IndexClient] = []
        for client in self._clients.values():
            if id(client) in seen:
                continue
            seen.add(id(client))
            unique.append(client)
        await asyncio.gather(
            *(c.aclose() for c in unique),
            return_exceptions=True,
        )

    async def __aenter__(self) -> Self:
        """Return self."""
        return self

    async def __aexit__(self, *args: object) -> None:
        """Close all clients on exit."""
        await self.aclose()

    def pinned_index(self, package: str) -> str | None:
        """Return the index a routing override pins ``package`` to, or ``None``.

        A pin is a strict route: a pinned package skips the walk over the
        configured order, so the index named here is the only one asked.
        """
        return self._override_map.get(_normalise_name(package))

    @overload
    async def get_files(
        self, package: str, *, file_filters: None = None
    ) -> list[WheelFile | SdistFile]: ...

    @overload
    async def get_files(
        self, package: str, *, file_filters: Mapping[str, PreparedListingCache]
    ) -> list[WheelFile | SdistFile] | PreparedListing: ...

    async def get_files(
        self,
        package: str,
        *,
        file_filters: Mapping[str, PreparedListingCache] | None = None,
    ) -> list[WheelFile | SdistFile] | PreparedListing:
        """Return the chosen index's listing and record its route for later fetches.

        A remote index can use its own saved file filters. Routing still uses
        the presence of files on the original page, before target filtering.
        If every index misses and one was unavailable offline, its error propagates.
        """
        override = self.pinned_index(package)
        if override is not None:
            files = await self._read_index_files(override, package, file_filters)
            self._record_route(package, override)
            return files

        cached = self._cached_route_name(package)
        if cached is not None:
            return await self._read_index_files(cached, package, file_filters)

        skipped_offline: OfflineError | None = None
        for index_name in self._order:
            try:
                files = await self._read_index_files(index_name, package, file_filters)
            except OfflineError as exc:
                skipped_offline = exc
                continue
            if files:
                self._record_route(package, index_name)
                return files

        if skipped_offline is not None:
            # A cold index can still supply the package on a later lookup.
            raise skipped_offline

        # No index served the package. A later lookup must check them all again.
        return []

    async def _read_index_files(
        self,
        index_name: str,
        package: str,
        file_filters: Mapping[str, PreparedListingCache] | None,
    ) -> list[WheelFile | SdistFile] | PreparedListing:
        client = self._clients[index_name]
        filters = file_filters.get(index_name) if file_filters is not None else None
        if filters is not None and isinstance(client, CachedAsyncSimpleClient):
            return await client.get_files(package, file_filters=filters)

        return await client.get_files(package)

    def served_unreadable_only(self, package: str) -> bool:
        """Whether an index listed the package only in unreadable formats.

        An empty result has no serving index, so check each client's listing.
        """
        return any(
            client.served_unreadable_only(package) for client in self._clients.values()
        )

    def served_unreachable_only(self, package: str) -> bool:
        """Whether an index listed only links Nab could not reach."""
        return any(
            client.served_unreachable_only(package) for client in self._clients.values()
        )

    def served_no_usable_file(self, package: str) -> bool:
        """Whether an index listed files for the package but Nab kept none."""
        return any(
            client.served_no_usable_file(package) for client in self._clients.values()
        )

    def served_all_yanked(self, package: str) -> bool:
        """Whether an index listed the package with every release yanked."""
        return any(
            client.served_all_yanked(package) for client in self._clients.values()
        )

    def served_zip_sdists(self, package: str) -> frozenset[str]:
        """Return the package's ZIP sdist versions reported by any index."""
        return frozenset(
            version
            for client in self._clients.values()
            for version in client.served_zip_sdists(package)
        )

    async def get_metadata_text(
        self,
        package: str,
        version: str,
        metadata_url: str,
        metadata_hash: tuple[str, str] | None = None,
    ) -> str | None:
        """Forward to the routed client; presupposes ``get_files`` was called."""
        return await self._client_for(package).get_metadata_text(
            package, version, metadata_url, metadata_hash
        )

    async def get_sdist_files(
        self,
        package: str,
        version: str,
        sdist_url: str,
        sdist_hashes: tuple[tuple[str, str], ...] = (),
    ) -> tuple[str | None, str | None]:
        """Forward to the routed client; presupposes ``get_files`` was called."""
        return await self._client_for(package).get_sdist_files(
            package, version, sdist_url, sdist_hashes
        )

    async def get_sdist_archive(
        self,
        package: str,
        version: str,
        sdist_url: str,
        sdist_hashes: tuple[tuple[str, str], ...] = (),
    ) -> bytes:
        """Forward to the routed client; presupposes ``get_files`` was called."""
        return await self._client_for(package).get_sdist_archive(
            package, version, sdist_url, sdist_hashes
        )

    async def get_range_metadata(
        self,
        package: str,
        version: str,
        wheel_url: str,
        canonical_name: NormalizedName,
        wheel_hashes: tuple[tuple[str, str], ...] = (),
    ) -> RangeMetadataResult:
        """Forward to the routed client; presupposes ``get_files`` was called."""
        return await self._client_for(package).get_range_metadata(
            package, version, wheel_url, canonical_name, wheel_hashes
        )

    def _client_for(self, package: str) -> IndexClient:
        cached = self._cached_route_name(package)
        if cached is not None:
            return self._clients[cached]
        return self._clients[self._order[0]]

    def _cached_route_name(self, package: str) -> str | None:
        canonical = _normalise_name(package)
        with self._route_lock:
            return self._route_cache.get(canonical)

    def route_for(self, package: str) -> str | None:
        """Return the pinned or serving index, or ``None`` if none was selected."""
        return self._cached_route_name(package)

    def _record_route(self, package: str, index_name: str) -> None:
        canonical = _normalise_name(package)
        with self._route_lock:
            self._route_cache[canonical] = index_name
