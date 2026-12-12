"""Fetch operations and index settings used by project resolution."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

from nab_provider.fetch_port import FetchPort

if TYPE_CHECKING:
    from collections.abc import Sequence

    from nab_provider.fetch_port import PrefetchSettings
    from nab_provider.index.config import IndexConfig

__all__ = ["ProjectFetchPort"]


@runtime_checkable
class ProjectFetchPort(FetchPort, Protocol):
    """The fetch handle for resolving requirements and building target locks."""

    @property
    def indexes(self) -> Sequence[IndexConfig]:
        """Indexes whose names and URLs appear in the lock."""
        ...

    @property
    def prefetch_settings(self) -> PrefetchSettings:
        """Bounds for reading listings and metadata before they are needed."""
        ...

    @property
    def can_prepare_build_metadata(self) -> bool:
        """Whether the host supports preparing local builds ahead of a request."""
        ...
