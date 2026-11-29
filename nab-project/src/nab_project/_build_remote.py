"""BUILD_REMOTE path: fetch, extract, and build a remote sdist.

The provider picks the sdist and checks what the build declared;
:func:`build_remote_sdist` does the rest, ending at a :pep:`517` backend run
over a tree in scratch space.

Reached only through
:meth:`~nab_provider.fetch_port.FetchPort.build_sdist_metadata`.
"""

from __future__ import annotations

__lazy_modules__ = (
    "functools",
    "nab_index.client",
    "nab_project._build.cache",
    "nab_provider.errors",
    "nab_provider.records",
    "nab_provider.store",
    "nab_resolver.diagnostics",
    "packaging.version",
    "pathlib",
    "tempfile",
)

import tempfile
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from packaging.version import Version

from nab_index.client import extract_sdist_archive, verify_sdist_hash
from nab_provider.errors import UnsupportedSdistError
from nab_provider.records import select_artifact_hash
from nab_provider.store import sdist_artifact_key
from nab_resolver.diagnostics import error_message

from ._build.cache import BuildMetadataEntry

if TYPE_CHECKING:
    from collections.abc import Callable

    from nab_index.cache import OnDiskCache
    from nab_index.transport import AsyncHttpTransport
    from nab_provider.fetch_port import FetchPort
    from nab_provider.metadata import WheelMetadata

    from .inputs import ResolveInputs


def build_remote_sdist(
    port: FetchPort,
    package: str,
    version: str,
    url: str,
    sdist_hashes: tuple[tuple[str, str], ...],
    build_config: ResolveInputs | None,
    *,
    transport_factory: Callable[[], AsyncHttpTransport] | None = None,
    metadata_cache: OnDiskCache | None = None,
) -> WheelMetadata:
    """Download the sdist at ``url``, extract it, and build it.

    The archive slot is keyed by package, version and URL. An integrity failure
    recorded by the fetch propagates; other build failures raise
    :class:`~nab_provider.errors.UnsupportedSdistError`.
    """
    # Imported in-function so tests can patch the module attribute, and to keep
    # ``_build.runner`` (and the ``build`` package behind it) off the import
    # path of a resolve that never invokes a backend.
    from . import build_backend
    from .build_backend import BuildBackendError

    extract = build_backend.extract_metadata
    archive_hash = select_artifact_hash(sdist_hashes)
    if metadata_cache is not None and archive_hash is not None:
        entry = BuildMetadataEntry(
            metadata_cache,
            package,
            (url, version, archive_hash),
            version=Version(version),
        )
        cached = entry.read()
        if cached is not None:
            return cached

        extract = partial(build_backend.extract_metadata, on_metadata=entry.store)

    event = port.request_sdist_archive(package, version, url, sdist_hashes)
    event.wait()

    source_key = sdist_artifact_key(version, url)
    integrity_error = port.index.get_sdist_archive_error(package, source_key)
    if integrity_error is not None:
        raise integrity_error

    data = port.index.get_sdist_archive(package, source_key)
    if data is None:
        msg = (
            f"{package}=={version} build-remote requested but sdist archive"
            f" fetch from {url} failed"
        )
        raise UnsupportedSdistError(msg)

    if metadata_cache is not None and archive_hash is not None:
        # A coordinator can already hold archive bytes for this URL.
        verify_sdist_hash(data, archive_hash)

    try:
        scratch = tempfile.TemporaryDirectory(
            prefix="nab-build-remote-", ignore_cleanup_errors=True
        )
    except OSError as exc:
        msg = (
            f"{package}=={version} build-remote could not create a temporary"
            f" build directory: {exc}"
        )
        raise UnsupportedSdistError(msg) from exc

    with scratch as td:
        try:
            source_dir = extract_sdist_archive(data, Path(td))
        except ValueError as exc:
            msg = f"{package}=={version} sdist archive could not be extracted: {exc}"
            raise UnsupportedSdistError(msg) from exc

        try:
            return extract(
                source_dir,
                config=build_config,
                transport_factory=transport_factory,
                offline=port.offline,
            )
        except BuildBackendError as exc:
            report = error_message(exc).prefixed(
                f"{package}=={version} build-remote backend failed: "
            )
            raise UnsupportedSdistError(report) from exc
