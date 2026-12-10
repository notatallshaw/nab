"""Select metadata prefetch settings and group eligible wheel sidecars."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_index.http.transport",
    "nab_provider.fetch_port",
    "nab_provider.index.files",
)

from typing import TYPE_CHECKING

from nab_index.http.transport import TunedHttpTransport
from nab_provider.fetch_port import PrefetchSettings
from nab_provider.index.files import WheelFile

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nab_index.http.transport import AsyncHttpTransport
    from nab_provider.index.files import SdistFile


def resolve_prefetch_settings(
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


def metadata_prefetch_groups(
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


def listing_prefetch_window(
    files: Sequence[WheelFile | SdistFile], wanted: int
) -> list[WheelFile | SdistFile]:
    """Keep every sidecar choice that the requested prefetch window can visit."""
    groups = metadata_prefetch_groups(files, wanted)
    # Restore listing order for the fetcher, which groups files in reverse.
    return [file for group in reversed(groups.values()) for file in reversed(group)]
