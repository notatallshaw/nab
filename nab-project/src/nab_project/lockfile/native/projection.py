"""Project checked package rows for native lock writers."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_project.lockfile._emission.artifacts",
    "nab_project.lockfile._emission.projection",
    "nab_project.lockfile.builder",
    "nab_project.lockfile.errors",
    "nab_provider.targets.markers",
    "packaging.specifiers",
    "packaging.version",
)

from typing import TYPE_CHECKING, NamedTuple

from packaging.specifiers import SpecifierSet
from packaging.version import Version

from nab_provider.targets.markers import intractable_as_error

from .._emission.artifacts import pin_to_package
from .._emission.projection import project_rows
from ..builder import require_artifact_hashes
from ..errors import LockValidationError

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from packaging.markers import Marker
    from packaging.pylock import Package
    from packaging.utils import NormalizedName

    from ..model import LockInput, PinShape


class ProjectedPackage(NamedTuple):
    """A merged package row with its resolved source and conditional dependencies."""

    source: Package
    version: Version
    labels: Sequence[str]

    @property
    def name(self) -> NormalizedName:
        """Return the projected package name."""
        return self.source.name

    @property
    def marker(self) -> Marker | None:
        """Return the row's install condition."""
        return self.source.marker


def _project_pin(
    pin: PinShape,
    marker: Marker | None = None,
    *,
    lock_dir: Path,
    _labels: Sequence[str] = (),
    dependencies: list[dict[str, str]] | None = None,
) -> ProjectedPackage:
    source = pin_to_package(pin, marker, lock_dir=lock_dir, dependencies=dependencies)
    # Native project locks also record versions for VCS and directory pins.
    return ProjectedPackage(source, Version(pin.version), _labels)


def project_packages(
    lock_input: LockInput, project_dir: Path
) -> list[ProjectedPackage]:
    """Merge conditional pins with paths relative to the consuming project."""
    require_artifact_hashes(lock_input)
    with intractable_as_error():
        packages = project_rows(
            lock_input, lock_dir=project_dir, package_output=_project_pin
        )
    # Native writers keep the original restriction text after validation.
    if lock_input.requires_python:
        SpecifierSet(lock_input.requires_python)

    # Native readers identify an index release without its environment marker.
    releases: set[tuple[str, Version, str]] = set()
    for package in packages:
        index = package.source.index
        if index is None:
            continue

        key = (package.name, package.version, index)
        if key in releases:
            msg = (
                f"{package.name}=={package.version} needs different artifacts "
                f"from {index} "
                "across targets; write separate native lock plans"
            )
            raise LockValidationError(msg)

        releases.add(key)

    return packages
