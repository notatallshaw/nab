"""Declared source records shared by the provider and its fetch host."""

from __future__ import annotations

__lazy_modules__ = ("copy", "packaging.specifiers", "packaging.utils")

from copy import copy
from typing import TYPE_CHECKING

from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

from nab_candidates.records import replace_record

from ..policy import BuildPolicy
from ..value import SlottedValue

if TYPE_CHECKING:
    from collections.abc import Collection
    from pathlib import Path

    from packaging.requirements import Requirement

    from ..metadata import WheelMetadata

__all__ = [
    "ArchiveMaterializations",
    "ArchiveSource",
    "LocalSource",
    "SourceMaterialization",
    "SourceRequest",
    "VcsSource",
    "workspace_requirement",
]


def workspace_requirement(req: Requirement, members: frozenset[str]) -> Requirement:
    """Drop the version bound for a named workspace dependency."""
    if not req.specifier or canonicalize_name(req.name) not in members:
        return req

    local = copy(req)
    local.specifier = SpecifierSet()
    return local


class LocalSource(SlottedValue):
    """A source tree on disk used as the only candidate for a package.

    The package is pinned to the version the tree declares in
    ``[project].version``, or to the one the build backend computes when that
    field is dynamic.

    ``path`` is absolute; ``subdirectory`` is a path under it for monorepo
    layouts, and ``editable`` records an editable install in the lockfile.

    For a discovered member, ``workspace_member_path`` retains its path as
    written in the configuration. ``workspace_version_overrides`` names the
    other workspace packages whose bounds this member can ignore.
    """

    __slots__ = (
        "cache_built_metadata",
        "editable",
        "name",
        "path",
        "subdirectory",
        "workspace_member_path",
        "workspace_version_overrides",
    )
    __match_args__ = (
        "name",
        "path",
        "editable",
        "subdirectory",
        "cache_built_metadata",
        "workspace_member_path",
        "workspace_version_overrides",
    )

    def __init__(
        self,
        name: str,
        path: str,
        *,
        editable: bool = False,
        subdirectory: str | None = None,
        cache_built_metadata: bool = False,
        workspace_member_path: str | None = None,
        workspace_version_overrides: frozenset[str] | None = None,
    ) -> None:
        """Record the tree at ``path`` as the only candidate for ``name``."""
        self.name = name
        self.path = path
        self.editable = editable
        self.subdirectory = subdirectory
        self.cache_built_metadata = cache_built_metadata
        self.workspace_member_path = workspace_member_path
        self.workspace_version_overrides = workspace_version_overrides

    def dependency_metadata(
        self, metadata: WheelMetadata, local_names: Collection[str]
    ) -> WheelMetadata:
        """Apply local source substitutions to this member's dependency metadata."""
        members = self.workspace_version_overrides
        if members is None:
            return metadata

        active = members.intersection(local_names)
        return replace_record(
            metadata,
            requires_dist=[
                workspace_requirement(req, active) for req in metadata.requires_dist
            ],
        )

    @property
    def descriptor(self) -> str:
        """How this source is named in error messages."""
        return f"local source {self.name!r}"


class VcsSource(SlottedValue):
    """A VCS reference used as the only candidate for a package.

    ``url`` is a pip-style VCS URL, e.g.
    ``git+https://github.com/x/y.git@<sha>#subdirectory=pkg``.  The clone is
    read for metadata as a :class:`LocalSource` is.
    """

    __slots__ = __match_args__ = ("name", "url", "cache_built_metadata")

    def __init__(
        self, name: str, url: str, *, cache_built_metadata: bool = False
    ) -> None:
        """Record the repository at ``url`` as the only candidate for ``name``."""
        self.name = name
        self.url = url
        self.cache_built_metadata = cache_built_metadata

    @property
    def descriptor(self) -> str:
        """How this source is named in error messages."""
        return f"vcs source {self.name!r}"


class ArchiveSource(SlottedValue):
    """A direct-URL archive used as the only candidate for a package.

    ``url`` carries the archive's hash, and an optional subdirectory, in its
    fragment: ``https://example.com/x-1.0.tar.gz#sha256=<hex>``.  The archive
    is hash-verified and extracted, then read for metadata as a
    :class:`LocalSource` is.
    """

    __slots__ = __match_args__ = ("name", "url", "cache_built_metadata")

    def __init__(
        self, name: str, url: str, *, cache_built_metadata: bool = False
    ) -> None:
        """Record the archive at ``url`` as the only candidate for ``name``."""
        self.name = name
        self.url = url
        self.cache_built_metadata = cache_built_metadata

    @property
    def descriptor(self) -> str:
        """How this source is named in error messages."""
        return f"archive source {self.name!r}"


class SourceRequest(SlottedValue):
    """One declared source and everything a host needs to materialise it.

    ``build_policy`` is the source's effective policy, per-package overrides
    already applied.  ``require_pin`` applies only to a VCS clone, where it
    demands a full commit sha.
    """

    __slots__ = (
        "archive_cache_dir",
        "build_policy",
        "package",
        "require_pin",
        "source",
        "vcs_cache_dir",
    )
    __match_args__ = (
        "package",
        "source",
        "build_policy",
        "vcs_cache_dir",
        "archive_cache_dir",
        "require_pin",
    )

    def __init__(
        self,
        package: str,
        source: LocalSource | VcsSource | ArchiveSource,
        build_policy: BuildPolicy,
        vcs_cache_dir: Path | None,
        archive_cache_dir: Path | None,
        *,
        require_pin: bool,
    ) -> None:
        """Record what a host needs to materialise ``source`` for ``package``."""
        self.package = package
        self.source = source
        self.build_policy = build_policy
        self.vcs_cache_dir = vcs_cache_dir
        self.archive_cache_dir = archive_cache_dir
        self.require_pin = require_pin


class SourceMaterialization(SlottedValue):
    """What a host produced for one declared source.

    ``path`` is the directory the metadata was read from.  ``commit_sha`` is
    the resolved commit of a VCS clone, and ``None`` for a local directory or
    an archive.
    """

    __slots__ = ("commit_sha", "metadata", "path")
    __match_args__ = ("path", "metadata", "commit_sha")

    def __init__(
        self, path: Path, metadata: WheelMetadata, commit_sha: str | None
    ) -> None:
        """Record the tree at ``path`` and the metadata read out of it."""
        self.path = path
        self.metadata = metadata
        self.commit_sha = commit_sha


# One resolve owns the mapping. The URL includes all digests and the subdirectory.
ArchiveMaterializations = dict[
    tuple[str, str, BuildPolicy, "Path | None", bool], SourceMaterialization
]
