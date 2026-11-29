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
    "json",
    "nab_index.client",
    "nab_provider.errors",
    "nab_provider.records",
    "nab_provider.store",
    "nab_resolver.diagnostics",
    "packaging.utils",
    "packaging.version",
    "pathlib",
    "sysconfig",
    "tempfile",
)

import json
import sys
import sysconfig
import tempfile
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from packaging.utils import canonicalize_name
from packaging.version import Version

from nab_index.client import extract_sdist_archive, verify_sdist_hash
from nab_provider.errors import UnsupportedSdistError
from nab_provider.records import select_artifact_hash
from nab_provider.store import sdist_artifact_key
from nab_resolver.diagnostics import error_message

if TYPE_CHECKING:
    from collections.abc import Callable

    from nab_index.cache import OnDiskCache
    from nab_index.transport import AsyncHttpTransport
    from nab_provider.fetch_port import FetchPort
    from nab_provider.metadata import WheelMetadata

    from .inputs import ResolveInputs


class _BuildMetadataEntry(NamedTuple):
    cache: OnDiskCache
    package: str
    version: Version
    key: str

    def read(self) -> WheelMetadata | None:
        """Read the same backend fields as a fresh build."""
        text = self.cache.get_built_metadata(self.package, self.key)
        if text is None:
            return None

        # Import the PEP 517 frontend only when reading backend output.
        from ._build.runner import parse_backend_metadata

        return parse_backend_metadata(text, Path("METADATA"))

    def store(self, metadata: WheelMetadata, text: str) -> None:
        """Keep the original marker syntax from a build of the requested release."""
        if (
            canonicalize_name(metadata.name) == self.package
            and metadata.version == self.version
        ):
            self.cache.put_built_metadata(self.package, self.key, text)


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
        key = json.dumps(
            [
                url,
                version,
                archive_hash,
                sys.implementation.name,
                sys.version,
                sysconfig.get_platform(),
                sysconfig.get_config_var("SOABI"),
            ]
        )
        entry = _BuildMetadataEntry(metadata_cache, package, Version(version), key)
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
