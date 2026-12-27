"""Wheel listings and installation checks shared by the universal lock tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

from packaging.pylock import PackageWheel

from nab_provider.targets.environment import marker_environment
from nab_provider.testing import make_coordinator, make_metadata, make_wheel

if TYPE_CHECKING:
    from collections.abc import Mapping

    from packaging.pylock import Pylock
    from packaging.version import Version

    from nab_provider.targets.model import ResolveTarget
    from nab_provider.testing import FakeFetchPort


def wheel_index(
    packages: Mapping[str, Mapping[str, tuple[str, ...]]],
    *,
    requires_python: str | None = None,
) -> FakeFetchPort:
    """Serve a portable wheel and its dependencies for each listed release."""
    listings = {}
    metadata = {}
    for name, releases in packages.items():
        wheels = []
        for version, dependencies in releases.items():
            wheel = make_wheel(
                version,
                package=name,
                url=f"https://example.invalid/{name}-{version}.whl",
                requires_python=requires_python,
                hashes=(("sha256", "a" * 64),),
            )
            wheels.append(wheel)
            sidecar = wheel.metadata_url
            assert sidecar is not None
            metadata[sidecar] = make_metadata(name, version, *dependencies) + "\n"
        listings[name] = wheels

    return make_coordinator(listings=listings, metadata_by_url=metadata)


def selected_versions(lock: Pylock, target: ResolveTarget) -> dict[str, Version]:
    """Select one installable wheel per package using the target's markers and tags."""
    versions: dict[str, Version] = {}
    for package, artifact in lock.select(
        environment=marker_environment(target.marker_env), tags=target.tags.ordered
    ):
        assert isinstance(artifact, PackageWheel)
        assert package.version is not None
        assert package.name not in versions
        versions[package.name] = package.version
    return versions
