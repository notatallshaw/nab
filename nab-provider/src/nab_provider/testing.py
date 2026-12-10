"""Test a provider with package listings and metadata supplied in memory.

:func:`make_coordinator` builds a :class:`FakeFetchPort` that answers the
provider's fetch requests using an :class:`~nab_provider.index.store.InMemoryIndex`.
Preloaded listings are available immediately. Use ``pending_listings`` to
publish a listing when the provider waits for it.

Tests can supply handlers to read a wheel, prepare a declared source or build
sdist metadata. Use :meth:`FakeFetchPort.override` to replace an individual
request and :meth:`FakeFetchPort.calls_to` to inspect its calls.
"""

from __future__ import annotations

__lazy_modules__ = (
    "nab_provider.errors",
    "nab_provider.fetch_port",
    "nab_provider.index.config",
    "nab_provider.index.files",
    "nab_provider.index.store",
    "nab_provider.overrides",
    "nab_provider.requirements.pep508",
    "packaging.utils",
)

import threading
from typing import TYPE_CHECKING, Any, TypedDict, TypeVar

from packaging.utils import canonicalize_name

from ._compat import override
from .errors import IndexAccessError
from .fetch_port import PrefetchSettings
from .index.config import DEFAULT_INDEX_NAME, DEFAULT_INDEX_URL, IndexConfig
from .index.files import SdistFile, WheelFile
from .index.store import InMemoryIndex, sdist_artifact_key
from .overrides import PackageOverride
from .requirements.pep508 import parse_requirement

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from datetime import datetime
    from pathlib import Path

    from packaging.requirements import Requirement
    from typing_extensions import Unpack

    from .fetch_port import RangeMetadataResult
    from .metadata import WheelMetadata
    from .policy import BuildPolicy, DistPolicy, MetadataPolicy
    from .sources.model import SourceMaterialization, SourceRequest

__all__ = [
    "REQUESTS",
    "FakeFetchPort",
    "make_coordinator",
    "make_metadata",
    "make_sdist",
    "make_wheel",
    "pkg_override",
]

_UNSERVED = "Pass the {handler} argument to make_coordinator or override {name!r}."

_HandlerResult = TypeVar("_HandlerResult")

REQUESTS = (
    "request_listing",
    "request_metadata",
    "request_metadata_batch",
    "request_range_metadata",
    "request_sdist",
    "request_sdist_archive",
    "request_direct_archive",
    "materialize_source",
    "build_sdist_metadata",
)
"""Request names that :meth:`FakeFetchPort.calls_to`
and :meth:`FakeFetchPort.override` accept."""


def _done_event() -> threading.Event:
    """Return an already-set :class:`threading.Event`."""
    ev = threading.Event()
    ev.set()
    return ev


def _filename_stem(package: str, version: str) -> str:
    """Use the normalized distribution name in wheel and sdist filenames."""
    distribution = canonicalize_name(package).replace("-", "_")
    return f"{distribution}-{version}"


def make_wheel(  # noqa: PLR0913 - tests vary the record's independent fields
    version: str = "1.0",
    *,
    package: str = "pkg",
    tag: str = "py3-none-any",
    url: str | None = None,
    requires_python: str | None = None,
    has_metadata: bool = True,
    upload_time: str | None = None,
    local_path: Path | None = None,
    hashes: tuple[tuple[str, str], ...] = (),
    metadata_hash: tuple[str, str] | None = None,
    size: int | None = None,
) -> WheelFile:
    """Build an independent wheel record; derive its filename and default URL."""
    filename = f"{_filename_stem(package, version)}-{tag}.whl"
    return WheelFile(
        filename=filename,
        url=f"https://example.com/{filename}" if url is None else url,
        version=version,
        requires_python=requires_python,
        has_metadata=has_metadata,
        upload_time=upload_time,
        local_path=local_path,
        hashes=hashes,
        metadata_hash=metadata_hash,
        size=size,
    )


def make_sdist(
    version: str = "1.0",
    *,
    package: str = "pkg",
    url: str | None = None,
    requires_python: str | None = None,
    upload_time: str | None = None,
    local_path: Path | None = None,
    hashes: tuple[tuple[str, str], ...] = (),
    size: int | None = None,
) -> SdistFile:
    """Build an independent gzip-tar sdist record with a default index URL."""
    filename = f"{_filename_stem(package, version)}.tar.gz"
    return SdistFile(
        filename=filename,
        url=f"https://example.com/{filename}" if url is None else url,
        version=version,
        requires_python=requires_python,
        upload_time=upload_time,
        local_path=local_path,
        hashes=hashes,
        size=size,
    )


def make_metadata(
    name: str,
    version: str,
    *requires: str,
    requires_python: str | None = None,
    provides_extra: Sequence[str] = (),
    metadata_version: str = "2.1",
) -> str:
    """Build Core Metadata headers without interpreting dependency text."""
    lines = [
        f"Metadata-Version: {metadata_version}",
        f"Name: {name}",
        f"Version: {version}",
    ]
    if requires_python is not None:
        lines.append(f"Requires-Python: {requires_python}")
    lines.extend(f"Provides-Extra: {extra}" for extra in provides_extra)
    lines.extend(f"Requires-Dist: {requirement}" for requirement in requires)
    return "\n".join(lines) + "\n"


class _ListingEvent(threading.Event):
    """Publish a configured listing when the provider waits for its request."""

    def __init__(
        self, index: InMemoryIndex, package: str, files: Sequence[WheelFile | SdistFile]
    ) -> None:
        super().__init__()
        self._index = index
        self._package = package
        self._files = files

    @override
    def wait(self, timeout: float | None = None) -> bool:
        self._index.store_listing(self._package, self._files)
        self._index.store_listing_index(self._package, DEFAULT_INDEX_NAME)
        self.set()
        return super().wait(timeout)


class _OverrideBody(TypedDict, total=False):
    """The body of a :class:`~nab_provider.overrides.PackageOverride`."""

    dist_policy: DistPolicy | None
    metadata_policy: MetadataPolicy | None
    dist_trust_unverified_deps: bool | None
    assume_universal_deps: bool | None
    assume_consistent_metadata: bool | None
    build_policy: BuildPolicy | None
    allow_zip_sdists: bool | None
    uploaded_prior_to: datetime | None
    uploaded_prior_to_disabled: bool
    index: str | None
    dependencies: tuple[Requirement, ...] | None
    requires_python: str | None
    provides_extra: tuple[str, ...] | None
    name_keyed: bool
    source_label: str


def pkg_override(req_str: str, **body: Unpack[_OverrideBody]) -> PackageOverride:
    """Build a :class:`~nab_provider.overrides.PackageOverride` from a requirement."""
    requirement = parse_requirement(req_str)
    return PackageOverride(
        requirement=requirement,
        name=canonicalize_name(requirement.name),
        version_range=requirement.specifier.to_range(),
        **body,
    )


def _pre_populate_index(
    index: InMemoryIndex,
    listings_map: Mapping[str, Sequence[WheelFile | SdistFile]],
) -> None:
    """Load ``listings_map`` into ``index``."""
    for pkg_name, pkg_wheels in listings_map.items():
        index.store_listing(pkg_name, pkg_wheels)
        # A fetched listing always records the index that served it.
        index.store_listing_index(pkg_name, DEFAULT_INDEX_NAME)


def _resolve_listings(
    wheels: Sequence[WheelFile | SdistFile] | None,
    package: str,
    listings: Mapping[str, Sequence[WheelFile | SdistFile]] | None,
) -> Mapping[str, Sequence[WheelFile | SdistFile]]:
    """Pick the listings map: explicit ``listings`` wins over ``wheels``."""
    if listings is not None:
        return listings
    if wheels is not None:
        return {package: wheels}
    empty: dict[str, Sequence[WheelFile | SdistFile]] = {}
    return empty


def _make_metadata_resolver(
    *,
    metadata_text: str | None,
    metadata_by_version: Mapping[str, str | None] | None,
    metadata_by_url: Mapping[str, str | None] | None,
    auto_metadata: bool,
) -> Callable[[str, str, str], str | None]:
    """Return a callable that picks metadata text for one sidecar."""

    def _resolve(pkg: str, ver: str, url: str) -> str | None:
        if metadata_by_url is not None:
            return metadata_by_url.get(url)
        if metadata_by_version is not None:
            return metadata_by_version.get(ver)
        if metadata_text is not None:
            return metadata_text
        if auto_metadata:
            return make_metadata(pkg, ver) + "\n"
        return None

    return _resolve


def _make_sdist_server(
    index: InMemoryIndex,
    *,
    sdist_pkg_info: str | None,
    sdist_pkg_info_by_version: Mapping[str, str | None] | None,
    sdist_pyproject: Mapping[str, object] | None,
) -> Callable[[str, str, str], None]:
    """Return the callable that writes an sdist fetch's result into ``index``."""

    def _serve(pkg: str, ver: str, source_key: str) -> None:
        pkg_info = (
            sdist_pkg_info
            if sdist_pkg_info_by_version is None
            else sdist_pkg_info_by_version.get(ver)
        )

        # Always store: ``None`` records an sdist with no readable PKG-INFO.
        index.store_sdist_metadata(pkg, source_key, pkg_info)
        if sdist_pyproject is not None:
            index.store_sdist_pyproject(pkg, source_key, sdist_pyproject)

    return _serve


def _make_range_server(
    index: InMemoryIndex,
    *,
    range_result: RangeMetadataResult | None,
    range_error: BaseException | None,
    range_by_url: Mapping[str, RangeMetadataResult] | None,
) -> Callable[[str, str, str], None]:
    """Return the callable that writes a range read's result into ``index``."""

    def _serve(pkg: str, ver: str, url: str) -> None:
        if range_error is not None:
            index.store_range_error(pkg, ver, url, range_error)
            return
        result = range_by_url.get(url) if range_by_url is not None else range_result
        if result is None:
            return
        index.store_range_outcome(pkg, ver, url, result.outcome)
        if result.text is None:
            index.store_range_absent(pkg, ver, url)
        else:
            index.store_range_metadata(pkg, ver, url, result.text)

    return _serve


def _make_archive_server(
    index: InMemoryIndex,
    *,
    sdist_archive: bytes | None,
    sdist_archive_error: BaseException | None,
) -> Callable[[str, str], None]:
    """Return the callable that writes an archive fetch's result into ``index``."""

    def _serve(pkg: str, ver: str) -> None:
        if sdist_archive_error is not None:
            index.store_sdist_archive_error(pkg, ver, sdist_archive_error)
        elif sdist_archive is not None:
            index.store_sdist_archive(pkg, ver, sdist_archive)

    return _serve


class FakeFetchPort:
    """In-memory implementation of :class:`~nab_provider.fetch_port.FetchPort`.

    Use :func:`make_coordinator` to choose which listings and metadata it serves.
    """

    def __init__(  # noqa: PLR0913 - one keyword per handler make_coordinator builds
        self,
        index: InMemoryIndex,
        *,
        serve_metadata: Callable[[str, str, str], str | None],
        serve_sdist: Callable[[str, str, str], None],
        serve_range: Callable[[str, str, str], None],
        serve_archive: Callable[[str, str], None],
        build_config: object = None,
        offline: bool = False,
        materialize: Callable[..., SourceMaterialization] | None = None,
        build_sdist: Callable[..., WheelMetadata] | None = None,
        read_wheel: Callable[[Path], str | None] | None = None,
        pending_listings: Mapping[str, Sequence[WheelFile | SdistFile]] | None = None,
    ) -> None:
        """Use the supplied handlers to answer fetch requests for ``index``."""
        self.index = index
        # The resolution engine reads the configured indexes from its coordinator.
        self.indexes = [IndexConfig(DEFAULT_INDEX_NAME, DEFAULT_INDEX_URL)]
        self.offline = offline
        self.build_config = build_config
        self.prefetch_settings = PrefetchSettings()

        self._serve_metadata = serve_metadata
        self._serve_sdist = serve_sdist
        self._serve_range = serve_range
        self._serve_archive = serve_archive
        self._materialize = materialize
        self._build_sdist = build_sdist
        self._read_wheel = read_wheel
        self._pending_listings = dict(pending_listings or {})

        self._calls: dict[str, list[tuple[object, ...]]] = {n: [] for n in REQUESTS}
        self._overrides: dict[str, Callable[..., Any]] = {}

    @property
    def can_prepare_build_metadata(self) -> bool:
        """Build metadata is prepared on request through this port's handler."""
        return False

    def calls_to(self, name: str) -> list[tuple[object, ...]]:
        """Return the arguments of each call to request ``name``, oldest first."""
        return list(self._calls[self._checked(name)])

    def override(self, name: str, handler: Callable[..., Any]) -> None:
        """Replace request ``name``'s behaviour; calls are still recorded."""
        self._overrides[self._checked(name)] = handler

    def reset(self) -> None:
        """Forget every recorded call, keeping the overrides in place."""
        for calls in self._calls.values():
            calls.clear()

    def _checked(self, name: str) -> str:
        """Check that ``name`` identifies a fetch request."""
        if name not in self._calls:
            msg = f"{name!r} is not a fetch request; expected one of {REQUESTS}"
            raise KeyError(msg)
        return name

    def _handle(
        self,
        name: str,
        args: tuple[object, ...],
        default: Callable[..., _HandlerResult],
    ) -> _HandlerResult:
        """Record the call to ``name``, then run its override or ``default``."""
        self._calls[name].append(args)
        handler: Callable[..., _HandlerResult] = self._overrides.get(name, default)
        return handler(*args)

    def request_listing(
        self, package: str, *, speculative: bool = False
    ) -> threading.Event:
        """Return a ready event, or publish a pending listing when waited on."""
        return self._handle("request_listing", (package, speculative), self._listing)

    def request_metadata(
        self,
        package: str,
        version: str,
        url: str,
        metadata_hash: tuple[str, str] | None = None,
    ) -> threading.Event:
        """Write the sidecar text configured for ``url`` and return a set event."""
        return self._handle(
            "request_metadata", (package, version, url, metadata_hash), self._metadata
        )

    def request_metadata_batch(
        self, items: list[tuple[str, str, str, tuple[str, str] | None]]
    ) -> list[tuple[str, str, threading.Event]]:
        """Serve every item in ``items`` as :meth:`request_metadata` does."""
        return self._handle("request_metadata_batch", (items,), self._metadata_batch)

    def request_range_metadata(
        self,
        package: str,
        version: str,
        wheel_url: str,
        wheel_hashes: tuple[tuple[str, str], ...] = (),
    ) -> threading.Event:
        """Write the configured range read for ``wheel_url`` and return a set event."""
        return self._handle(
            "request_range_metadata",
            (package, version, wheel_url, wheel_hashes),
            self._range_metadata,
        )

    def request_sdist(
        self,
        package: str,
        version: str,
        url: str,
        sdist_hashes: tuple[tuple[str, str], ...] = (),
    ) -> threading.Event:
        """Write the configured sdist PKG-INFO and return a set event."""
        return self._handle(
            "request_sdist", (package, version, url, sdist_hashes), self._sdist
        )

    def request_sdist_archive(
        self,
        package: str,
        version: str,
        url: str,
        sdist_hashes: tuple[tuple[str, str], ...] = (),
    ) -> threading.Event:
        """Write the configured archive bytes and return a set event."""
        return self._handle(
            "request_sdist_archive",
            (package, version, url, sdist_hashes),
            self._archive,
        )

    def request_direct_archive(
        self, package: str, version: str, url: str
    ) -> threading.Event:
        """Write the configured archive bytes and return a set event.

        A declared archive is keyed by its digest, so ``version`` is that
        digest rather than a release version.
        """
        return self._handle(
            "request_direct_archive", (package, version, url), self._direct_archive
        )

    def materialize_source(self, request: SourceRequest) -> SourceMaterialization:
        """Materialise the declared source through the host's handler."""
        return self._handle("materialize_source", (request,), self._materialize_source)

    def build_sdist_metadata(
        self,
        package: str,
        version: str,
        url: str,
        sdist_hashes: tuple[tuple[str, str], ...],
        *,
        cache_built_metadata: bool = False,
    ) -> WheelMetadata:
        """Build the sdist through the host's handler without a disk cache."""
        del cache_built_metadata
        return self._handle(
            "build_sdist_metadata",
            (package, version, url, sdist_hashes),
            self._built_metadata,
        )

    def _listing(self, package: str, _speculative: bool) -> threading.Event:  # noqa: FBT001 - _handle calls this positionally
        """Serve a pre-loaded listing or defer its arrival until the caller waits."""
        if package in self._pending_listings:
            return _ListingEvent(self.index, package, self._pending_listings[package])
        return _done_event()

    def _fetch_metadata(self, package: str, version: str, url: str) -> None:
        """Write one metadata slot, as the fetcher's metadata handler does."""
        # The fetcher skips a sidecar the index already answers for.
        if self.index.has_metadata(package, version, url):
            return

        # A wheel served off disk is asked for at its own URL, so read it there.
        wheel = self._served_wheel(package, url)
        try:
            text = (
                self._read_wheel(wheel)
                if wheel is not None and self._read_wheel is not None
                else self._serve_metadata(package, version, url)
            )
        except IndexAccessError as exc:
            self.index.store_metadata_error(package, version, exc, url)
            return

        # Storing ``None`` still marks the slot fetched.
        self.index.store_metadata(package, version, text, metadata_url=url)

    def _served_wheel(self, package: str, url: str) -> Path | None:
        """Return the on-disk wheel this listing serves at ``url``, if any."""
        for dist in self.index.get_listing(package) or ():
            if dist.url == url:
                return dist.local_path
        return None

    def _metadata(
        self,
        package: str,
        version: str,
        url: str,
        metadata_hash: tuple[str, str] | None,
    ) -> threading.Event:
        """Serve one sidecar request."""
        del metadata_hash
        self._fetch_metadata(package, version, url)
        return _done_event()

    def _metadata_batch(
        self, items: list[tuple[str, str, str, tuple[str, str] | None]]
    ) -> list[tuple[str, str, threading.Event]]:
        """Serve a batch of sidecar requests, one result per item."""
        results: list[tuple[str, str, threading.Event]] = []
        for package, version, url, _hash in items:
            self._fetch_metadata(package, version, url)
            results.append((package, version, _done_event()))
        return results

    def _range_metadata(
        self,
        package: str,
        version: str,
        wheel_url: str,
        wheel_hashes: tuple[tuple[str, str], ...],
    ) -> threading.Event:
        """Serve one range read."""
        del wheel_hashes
        self._serve_range(package, version, wheel_url)
        return _done_event()

    def _sdist(
        self,
        package: str,
        version: str,
        url: str,
        sdist_hashes: tuple[tuple[str, str], ...],
    ) -> threading.Event:
        """Serve one sdist PKG-INFO request."""
        del sdist_hashes
        self._serve_sdist(package, version, sdist_artifact_key(version, url))
        return _done_event()

    def _archive(
        self,
        package: str,
        version: str,
        url: str,
        sdist_hashes: tuple[tuple[str, str], ...],
    ) -> threading.Event:
        """Serve one sdist-archive request."""
        del sdist_hashes
        self._serve_archive(package, sdist_artifact_key(version, url))
        return _done_event()

    def _direct_archive(self, package: str, version: str, url: str) -> threading.Event:
        """Serve one declared-archive request."""
        del url
        self._serve_archive(package, version)
        return _done_event()

    def _materialize_source(self, request: SourceRequest) -> SourceMaterialization:
        """Materialise one declared source, as the coordinator does."""
        if self._materialize is None:
            raise NotImplementedError(
                _UNSERVED.format(handler="materialize", name="materialize_source")
            )
        return self._materialize(self, request, self.build_config)

    def _built_metadata(
        self, package: str, version: str, url: str, hashes: tuple[tuple[str, str], ...]
    ) -> WheelMetadata:
        """Build one sdist, as the coordinator does."""
        if self._build_sdist is None:
            raise NotImplementedError(
                _UNSERVED.format(handler="build_sdist", name="build_sdist_metadata")
            )
        return self._build_sdist(self, package, version, url, hashes, self.build_config)


def make_coordinator(  # noqa: PLR0913 - one keyword per index slot a test pre-loads
    wheels: Sequence[WheelFile | SdistFile] | None = None,
    *,
    package: str = "pkg",
    listings: Mapping[str, Sequence[WheelFile | SdistFile]] | None = None,
    metadata_text: str | None = None,
    metadata_by_version: Mapping[str, str | None] | None = None,
    metadata_by_url: Mapping[str, str | None] | None = None,
    auto_metadata: bool = False,
    sdist_pkg_info: str | None = None,
    sdist_pkg_info_by_version: Mapping[str, str | None] | None = None,
    sdist_pyproject: Mapping[str, object] | None = None,
    range_result: RangeMetadataResult | None = None,
    range_error: BaseException | None = None,
    range_by_url: Mapping[str, RangeMetadataResult] | None = None,
    sdist_archive: bytes | None = None,
    sdist_archive_error: BaseException | None = None,
    build_config: object = None,
    offline: bool = False,
    materialize: Callable[..., SourceMaterialization] | None = None,
    build_sdist: Callable[..., WheelMetadata] | None = None,
    read_wheel: Callable[[Path], str | None] | None = None,
    pending_listings: Mapping[str, Sequence[WheelFile | SdistFile]] | None = None,
) -> FakeFetchPort:
    """Build a :class:`FakeFetchPort` backed by an :class:`InMemoryIndex`.

    Listing setup (one of):

    * ``wheels`` + ``package``: pre-load ``wheels`` under ``package``.
      ``None`` skips listing setup.
    * ``listings``: pre-load each ``(package, wheels)`` pair.  Overrides
      ``wheels``/``package``.
    * ``pending_listings``: publish listings when their request events are waited on.

    What each request then serves:

    * ``request_listing`` returns a set event for pre-loaded listings.
      Pending listings arrive when the caller waits on their unset events.
    * ``request_metadata`` and ``request_metadata_batch`` write METADATA under
      the requested sidecar URL, from the first of ``metadata_by_url``,
      ``metadata_by_version``, ``metadata_text`` and ``auto_metadata`` (a
      generated minimal one) that is set.  ``None`` lands there when none is
      set or the mapping has no entry, like a sidecar that was not served.
    * ``request_sdist`` writes ``sdist_pkg_info``, or the matching
      ``sdist_pkg_info_by_version`` entry, plus a parsed ``sdist_pyproject``
      when one is passed.
    * ``request_range_metadata`` records the recovered METADATA (an absent read
      when its text is ``None``), or lands ``range_error`` as a per-wheel
      metadata error.  ``range_by_url`` picks a result per wheel URL;
      ``range_result`` answers every URL.  With neither it writes nothing.
    * ``request_sdist_archive`` and ``request_direct_archive`` write
      ``sdist_archive_error``, or ``sdist_archive`` as the fetched bytes.  With
      neither they write nothing, leaving whatever the test stored.
    * ``materialize_source`` and ``build_sdist_metadata`` run
      ``materialize`` and ``build_sdist`` under ``build_config``, and raise
      :class:`NotImplementedError` without them.  ``read_wheel`` opens a wheel
      the listing serves off disk; without it the metadata keywords answer
      that request too.

    ``offline`` simulates a run with ``--offline``.
    """
    index = InMemoryIndex()

    _pre_populate_index(index, _resolve_listings(wheels, package, listings))

    return FakeFetchPort(
        index,
        serve_metadata=_make_metadata_resolver(
            metadata_text=metadata_text,
            metadata_by_version=metadata_by_version,
            metadata_by_url=metadata_by_url,
            auto_metadata=auto_metadata,
        ),
        serve_sdist=_make_sdist_server(
            index,
            sdist_pkg_info=sdist_pkg_info,
            sdist_pkg_info_by_version=sdist_pkg_info_by_version,
            sdist_pyproject=sdist_pyproject,
        ),
        serve_range=_make_range_server(
            index,
            range_result=range_result,
            range_error=range_error,
            range_by_url=range_by_url,
        ),
        serve_archive=_make_archive_server(
            index,
            sdist_archive=sdist_archive,
            sdist_archive_error=sdist_archive_error,
        ),
        build_config=build_config,
        offline=offline,
        materialize=materialize,
        build_sdist=build_sdist,
        read_wheel=read_wheel,
        pending_listings=pending_listings,
    )
