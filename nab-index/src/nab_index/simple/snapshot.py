"""A listing's shared file records and saved target-filter results."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_index.simple.files",
    "threading",
)

import threading
from functools import cached_property
from typing import TYPE_CHECKING, NamedTuple, Protocol

from .files import WheelFile

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from packaging.version import Version
    from typing_extensions import TypeIs

    from .files import SdistFile

    _ListingFiles = list[WheelFile | SdistFile]
    _ListingSource = _ListingFiles | Callable[[], _ListingFiles]

__all__ = ["FileFilterCounts", "FileFilterKey", "FileFilterResult", "ListingSnapshot"]


class _WheelTags(Protocol):
    @cached_property
    def cache_key(self) -> str: ...

    def accepts_listing_wheel(self, filename: str) -> bool: ...


class FileFilterCounts(NamedTuple):
    """Work and rejections attributed to one distribution filter."""

    distributions_seen: int
    wheels_seen: int
    sdists_seen: int
    excluded_by_dist_policy: int
    excluded_by_python: int
    excluded_by_time: int
    excluded_zip_sdists: int
    excluded_by_wheel_tags: int
    excluded_versions_no_compatible_wheel: int


class FileFilterKey(NamedTuple):
    """Inputs to the native file filter for a single raw index page."""

    python_version: str
    wheel_tags: str
    dist_policy: str
    metadata_policy: str
    allow_zip: bool
    release: str | None
    uploaded_prior_to: str | None = None


class FileFilterResult(NamedTuple):
    """Ordered candidates and the counts the filter reported for them."""

    files: tuple[tuple[Version, WheelFile | SdistFile], ...]
    counters: FileFilterCounts
    tag_exclusions: tuple[tuple[Version, int], ...]

    def wheels_fit(self, tags: _WheelTags) -> bool:
        """Check whether this target accepts every wheel in the view."""
        for _, file in self.files:
            if isinstance(file, WheelFile) and not tags.accepts_listing_wheel(
                file.filename
            ):
                return False

        return True


def _is_file_list(source: _ListingSource) -> TypeIs[_ListingFiles]:
    """Treat a callable list as decoded files, just like any other list."""
    return isinstance(source, list)


class ListingSnapshot:
    """One immutable page whose complete file records can be decoded on demand."""

    def __init__(
        self,
        load: _ListingSource,
        *,
        withdrawn_versions: frozenset[str] = frozenset(),
        filters: dict[FileFilterKey, FileFilterResult] | None = None,
    ) -> None:
        """Bind the decoded files or the loader for this page before publishing it."""
        self._source = load
        self._lock = threading.Lock()
        self.withdrawn_versions = withdrawn_versions
        self._filters: dict[FileFilterKey, FileFilterResult] = (
            {} if filters is None else filters
        )
        self._used: dict[FileFilterKey, FileFilterResult] = {}
        self._changed = False

    @property
    def changed(self) -> bool:
        """Whether this operation computed a filter that can be persisted."""
        return self._changed

    def remember(self, key: FileFilterKey, result: FileFilterResult) -> None:
        """Keep the completed filter with the page it describes."""
        with self._lock:
            self._used[key] = self._filters[key] = result
            self._changed = True

    def lookup(
        self,
        key: FileFilterKey,
        *,
        tags: _WheelTags | None = None,
        accepts: Callable[[FileFilterResult], bool] | None = None,
    ) -> FileFilterResult | None:
        """Find a saved view with the same file admission and diagnostic counts.

        A caller with prepared wheel tags can supply an equivalent check
        for all the wheels in a view from another target.
        """
        with self._lock:
            if tags is not None and key not in self._filters:
                for other, view in self._filters.items():
                    if (
                        view.tag_exclusions
                        or other.python_version != key.python_version
                    ):
                        continue
                    if other._replace(wheel_tags=tags.cache_key) != key:
                        continue

                    # Every such view contains the same complete pre-tag candidates.
                    fits = (
                        accepts(view) if accepts is not None else view.wheels_fit(tags)
                    )
                    if fits:
                        key = other
                    break

            saved = self._filters.get(key)
            if saved is not None:
                self._used[key] = saved
            return saved

    def filters_for_storage(self) -> dict[FileFilterKey, FileFilterResult]:
        """Keep the active filters and a bounded history for other targets."""
        with self._lock:
            if not _is_file_list(self._source):
                return self._used.copy()

            # Allow one source page's worth of extra rows. Each saved view
            # has a header, its admitted files and its per-version rejections.
            remaining = len(self._source)
            policies = {
                key._replace(python_version="", wheel_tags="") for key in self._used
            }
            older: dict[FileFilterKey, FileFilterResult] = {}
            for key, view in reversed(self._filters.items()):
                cost = 1 + len(view.files) + len(view.tag_exclusions)
                if key in self._used or cost > remaining:
                    continue
                if key._replace(python_version="", wheel_tags="") in policies:
                    older[key] = view
                    remaining -= cost

            # Write older scopes first so the next replacement prefers recent ones.
            return dict(reversed(older.items())) | self._used

    def loaded_files(self) -> _ListingFiles | None:
        """Return the complete files only if this operation already decoded them."""
        source = self._source
        return source if _is_file_list(source) else None

    def complete(self) -> _ListingFiles:
        """Return one shared complete listing, including rejected artifacts."""
        with self._lock:
            source = self._source
            if _is_file_list(source):
                return source

            files = source()
            self._source = files
            return files

    def owns(self, files: Sequence[WheelFile | SdistFile] | ListingSnapshot) -> bool:
        """Recognize the snapshot or its decoded file list without forcing a read."""
        return files is self or files is self._source
