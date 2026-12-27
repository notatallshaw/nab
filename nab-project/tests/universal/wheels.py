"""Portable wheel listings for the universal lock tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nab_provider.testing import make_coordinator, make_metadata, make_wheel

if TYPE_CHECKING:
    from collections.abc import Mapping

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
