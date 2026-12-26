"""The interface for a single local or remote index."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from packaging.utils import NormalizedName

    from ..fetch import RangeMetadataResult
    from .listing import ListingResult


class IndexClient(Protocol):
    """Structural protocol satisfied by Simple-API clients.

    The concrete implementations are
    :class:`~nab_index.simple.cached.CachedAsyncSimpleClient` and
    :class:`~nab_index.simple.local.LocalIndexClient`; tests can also
    supply a duck-typed stand-in.
    """

    async def get_listing(self, package: str) -> ListingResult:
        """Return the files and report from one project lookup."""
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
