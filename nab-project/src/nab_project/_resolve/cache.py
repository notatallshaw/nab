"""Cache scope shared by the targets and isolated builds of a single resolve."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from nab_provider.metadata import WheelMetadata
    from nab_provider.policy import BuildPolicy


class ResolveCache:
    """Cache location and source metadata shared by one target matrix."""

    def __init__(self, directory: Path | None) -> None:
        self.directory = directory
        self.git_refs: dict[tuple[str, str], str] = {}
        self.local_metadata: dict[tuple[Path, int, int, bool], WheelMetadata] = {}
        self.vcs_metadata: dict[tuple[Path, str, BuildPolicy, bool], WheelMetadata] = {}


# Materialization runs on the caller's thread. The coordinator may outlive the resolve.
current_cache: ContextVar[ResolveCache | None] = ContextVar(
    "resolve_cache", default=None
)


@contextmanager
def resolve_cache_scope(directory: Path | None) -> Generator[None, None, None]:
    """Scope the cache directory, Git ref selections and metadata to one resolve."""
    token = current_cache.set(ResolveCache(directory))
    try:
        yield
    finally:
        current_cache.reset(token)
