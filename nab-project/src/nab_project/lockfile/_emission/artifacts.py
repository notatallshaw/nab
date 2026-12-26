"""Convert pins and their artifacts into lock package fields."""

from __future__ import annotations

__lazy_modules__ = (
    "datetime",
    "nab_project.lockfile.builder",
    "nab_project.lockfile.errors",
    "nab_project.lockfile.model",
    "packaging.pylock",
    "packaging.specifiers",
    "packaging.utils",
    "packaging.version",
)

from datetime import timezone
from typing import TYPE_CHECKING

from packaging.pylock import (
    Package,
    PackageArchive,
    PackageDirectory,
    PackageSdist,
    PackageVcs,
    PackageWheel,
)
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

from ...paths import relative_lock_path
from ..builder import validate_artifact_hashes
from ..errors import LockValidationError
from ..model import ArchivePin, IndexPin, LocalPin, VcsPin

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime
    from pathlib import Path

    from packaging.markers import Marker
    from packaging.utils import NormalizedName
    from typing_extensions import TypedDict

    from ..model import PinShape, SdistArtifact, WheelArtifact

    class ArtifactFields(TypedDict, closed=True):
        """Validated artifact constructor fields in PEP 751 field order."""

        name: str
        upload_time: datetime | None
        url: str | None
        path: str | None
        size: int | None
        hashes: dict[str, str]

    class IndexFields(TypedDict, closed=True):
        """One index package's normalized fields before string serialization."""

        name: NormalizedName
        version: Version
        marker: Marker | None
        requires_python: SpecifierSet | None
        dependencies: list[dict[str, str]] | None
        index: str
        sdist: ArtifactFields | None
        wheels: tuple[ArtifactFields, ...] | None


def pin_to_package(
    pin: PinShape,
    marker: Marker | None = None,
    *,
    lock_dir: Path,
    _labels: Sequence[str] = (),
    dependencies: list[dict[str, str]] | None = None,
) -> Package:

    if isinstance(pin, IndexPin):
        fields = index_fields(pin, marker, lock_dir=lock_dir, dependencies=dependencies)
        return index_package(fields)

    if isinstance(pin, LocalPin):
        # PEP 751: omit version for directory sources; it is not
        # deterministic (the source tree may change at install time).
        # The path is recorded relative to the lock file for portability.
        return Package(
            name=canonicalize_name(pin.name),
            version=None,
            marker=marker,
            dependencies=dependencies,
            directory=PackageDirectory(
                path=relative_lock_path(pin.path, lock_dir),
                editable=pin.editable,
                subdirectory=pin.subdirectory,
            ),
        )

    if isinstance(pin, VcsPin):
        # PEP 751: omit version for VCS sources for the same reason.
        # vcs.url is the bare repository URL; the ref and subdirectory
        # travel in their own fields below.
        return Package(
            name=canonicalize_name(pin.name),
            version=None,
            marker=marker,
            dependencies=dependencies,
            vcs=PackageVcs(
                type=pin.vcs_type,
                url=pin.bare_repo_url,
                commit_id=pin.commit_id,
                subdirectory=pin.subdirectory,
                requested_revision=pin.requested_revision,
            ),
        )

    if isinstance(pin, ArchivePin):
        validate_artifact_hashes(pin.name, pin.hashes)
        # An archive is content-pinned by its hash, so the version is
        # stable and recorded (unlike the directory/VCS cases above).
        return Package(
            name=canonicalize_name(pin.name),
            version=Version(pin.version),
            marker=marker,
            dependencies=dependencies,
            archive=PackageArchive(
                url=pin.url,
                hashes=dict(pin.hashes),
                subdirectory=pin.subdirectory,
            ),
        )

    msg = f"unknown pin shape: {pin!r}"
    raise TypeError(msg)


def _normalize_upload_time(upload_time: datetime | None) -> datetime | None:
    """Return the artifact timestamp in UTC as required by PEP 751."""
    if upload_time is None:
        return None
    if upload_time.utcoffset() is None:
        msg = "upload-time must have a timezone"
        raise LockValidationError(msg)

    try:
        return upload_time.astimezone(timezone.utc)
    except (OverflowError, ValueError) as e:
        msg = "upload-time cannot be represented in UTC"
        raise LockValidationError(msg) from e


def index_package(fields: IndexFields) -> Package:
    """Build the native index models from already-validated policy fields."""
    sdist = fields["sdist"]
    wheels = fields["wheels"]
    return Package(
        name=fields["name"],
        version=fields["version"],
        marker=fields["marker"],
        dependencies=fields["dependencies"],
        requires_python=fields["requires_python"],
        index=fields["index"],
        sdist=PackageSdist(**sdist) if sdist is not None else None,
        wheels=tuple(PackageWheel(**wheel) for wheel in wheels) if wheels else None,
    )


def _validate_artifact_size(size: int | None) -> int | None:
    if size is not None and size < 0:
        msg = "artifact size must be non-negative"
        raise LockValidationError(msg)

    return size


def _artifact_fields(
    artifact: WheelArtifact | SdistArtifact, *, lock_dir: Path
) -> ArtifactFields:
    """Validate and normalize an artifact before choosing its output shape."""
    size = _validate_artifact_size(artifact.size)
    validate_artifact_hashes(artifact.filename, artifact.hashes)
    if artifact.local_path is not None:
        name = artifact.filename
        path = relative_lock_path(artifact.local_path.resolve(), lock_dir)
        url = None
    else:
        name = artifact.filename
        url = artifact.url
        path = None
    hashes = dict(sorted(artifact.hashes))
    upload_time = _normalize_upload_time(artifact.upload_time)
    return {
        "name": name,
        "upload_time": upload_time,
        "url": url,
        "path": path,
        "size": size,
        "hashes": hashes,
    }


def index_fields(
    pin: IndexPin,
    marker: Marker | None,
    *,
    lock_dir: Path,
    dependencies: list[dict[str, str]] | None,
) -> IndexFields:
    """Preserve package parsing and artifact checks for both index outputs."""
    name = canonicalize_name(pin.name)
    version = Version(pin.version)
    python = SpecifierSet(pin.requires_python) if pin.requires_python else None
    index = pin.index

    sdist = _artifact_fields(pin.sdist, lock_dir=lock_dir) if pin.sdist else None
    wheels = (
        tuple(
            _artifact_fields(wheel, lock_dir=lock_dir)
            for wheel in sorted(pin.wheels, key=wheel_sort_key)
        )
        or None
    )

    return {
        "name": name,
        "version": version,
        "marker": marker,
        "requires_python": python,
        "dependencies": dependencies,
        "index": index,
        "sdist": sdist,
        "wheels": wheels,
    }


def wheel_sort_key(wheel: WheelArtifact) -> tuple[str, str, str]:
    """Sort wheels by filename, URL and local path."""
    return (wheel.filename, wheel.url or "", str(wheel.local_path or ""))
