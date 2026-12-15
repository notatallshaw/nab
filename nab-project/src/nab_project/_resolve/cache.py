"""Cache scope shared by the targets and isolated builds of a single resolve."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from ..toml_io import project_documents

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from nab_provider.metadata import WheelMetadata
    from nab_provider.policy import BuildPolicy

    from .._build.preparation import BuildInputPreparation


class ResolveCache:
    """Cache location and source metadata shared by one target matrix."""

    def __init__(self, directory: Path | None) -> None:
        self.directory = directory
        self.git_refs: dict[tuple[str, str], str] = {}
        self.static_metadata: dict[Path, WheelMetadata] = {}
        self.local_metadata: dict[tuple[Path, int, int, bool], WheelMetadata] = {}
        self.vcs_metadata: dict[tuple[Path, str, BuildPolicy, bool], WheelMetadata] = {}
        self.preparation: BuildInputPreparation | None = None


# Materialization runs on the caller's thread. The coordinator may outlive the resolve.
current_cache: ContextVar[ResolveCache | None] = ContextVar(
    "resolve_cache", default=None
)


@contextmanager
def resolve_cache_scope(directory: Path | None) -> Generator[ResolveCache, None, None]:
    """Scope the cache directory, Git ref selections and metadata to one resolve."""
    cache = ResolveCache(directory)
    token = current_cache.set(cache)
    try:
        with project_documents():
            yield cache
    finally:
        current_cache.reset(token)
        if cache.preparation is not None:
            cache.preparation.close()
