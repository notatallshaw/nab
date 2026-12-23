"""Cache scope shared by the targets and isolated builds of a single resolve."""

from __future__ import annotations

__lazy_modules__ = ("nab_project._build.env.workdir", "pathlib")

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from .._build.env.workdir import build_tempdir
from ..toml_io import project_documents

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from nab_index.http.transport import AsyncHttpTransport
    from nab_provider.metadata import WheelMetadata
    from nab_provider.policy import BuildPolicy

    from .._build.preparation import BuildInputPreparation
    from ..resolve import ResolveBatch


class ResolveCache:
    """Source metadata and build resources shared across one resolution."""

    def __init__(self, directory: Path | None) -> None:
        self.directory = directory
        self.git_refs: dict[tuple[str, str], str] = {}
        self.static_metadata: dict[Path, WheelMetadata] = {}
        self.local_metadata: dict[tuple[Path, int, int, bool], WheelMetadata] = {}
        self.vcs_metadata: dict[tuple[Path, str, BuildPolicy, bool], WheelMetadata] = {}
        self.preparation: BuildInputPreparation | None = None
        self.builds: ResolveBatch | None = None
        self.resources = ExitStack()

    @cached_property
    def temporary_wheels(self) -> Path:
        """Keep verified wheels for this resolve when persistent caching is off."""
        return Path(self.resources.enter_context(build_tempdir("nab-build-wheels-")))

    def build_batch(self, factory: Callable[[], AsyncHttpTransport]) -> ResolveBatch:
        """Share build listings and metadata across compatible inner resolutions."""
        # The resolve module imports this cache to scope the outer solve.
        from ..resolve import ResolveBatch  # noqa: PLC0415

        if self.builds is not None:
            if self.builds.transport_factory is factory:
                return self.builds

            self.builds.close()

        self.builds = self.resources.enter_context(ResolveBatch(factory))
        return self.builds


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
        # Drain build requests before releasing prepared metadata on disk.
        with cache.resources, project_documents():
            yield cache
    finally:
        current_cache.reset(token)
        if cache.preparation is not None:
            cache.preparation.close()
