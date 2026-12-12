"""Exercise the provider through its fetch port in a fresh interpreter."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from packaging.ranges import VersionRange
from packaging.specifiers import SpecifierSet
from packaging.version import Version

from nab_candidates.records import record_fields, replace_record
from nab_index.simple.config import IndexConfig
from nab_index.simple.files import WheelFile
from nab_provider.provider import Provider
from nab_provider.testing import make_coordinator, make_wheel
from nab_resolver.resolver import Resolver

_CONTEXT_MODULES = {
    "nab_index.http",
    "nab_index.cache",
    "nab_index.simple.client",
    "nab_index.vcs._checkout",
    "nab_index.vcs._mercurial",
    "truststore",
    "urllib3",
    "nab_markersets._algebra",
    "nab_markersets.conversions",
    "nab_markersets.markersets",
    "nab_project",
    "nab_provider.targets.markers",
    "nab_provider.targets.boundaries",
    "nab_provider.targets.matrix",
    "nab_provider.targets.selectors",
    "nab_provider.requirements.expand",
    "nab_provider.requirements.inputs",
    "nab_provider.targets.model",
}


def solve_declarations() -> None:
    """Resolve extras and a conditional dependency from supplied metadata."""
    wheel = make_wheel("1.0", package="demo")
    metadata = (
        "Metadata-Version: 2.1\nName: demo\nVersion: 1.0\n"
        "Provides-Extra: speed\n"
        "Requires-Dist: demo>=1; extra == 'speed'\n"
        "Requires-Dist: absent; python_version < '2'\n\n"
    )
    port = make_coordinator([wheel], package="demo", metadata_text=metadata)
    roots = {
        "demo": SpecifierSet("==1.0").to_range(),
        "demo[speed]": VersionRange.full(),
    }
    provider = Provider(port, root_requirements=roots, root_extras={("demo", "speed")})
    resolver = Resolver(provider, range_type=VersionRange, root_version=Version("0"))

    solution = resolver.solve(roots)

    assert solution.pins == {"demo": Version("1.0"), "demo[speed]": Version("1.0")}
    assert solution.edges == (("demo[speed]", "demo"),)
    assert solution.roots == ("demo", "demo[speed]")
    assert not _CONTEXT_MODULES & sys.modules.keys()


def test_copy_index_records() -> None:
    config = IndexConfig("primary", "https://example.org/simple/")
    wheel = make_wheel()

    mirror: IndexConfig = replace_record(config, url="https://mirror.example.org/")
    updated: WheelFile = replace_record(wheel, requires_python=">=3.11")

    assert mirror.name == config.name
    assert mirror.url != config.url
    assert updated.requires_python == ">=3.11"
    assert wheel.requires_python is None
    assert record_fields(updated) == record_fields(WheelFile)


def test_solve_without_project_or_marker_algebra() -> None:
    subprocess.run(  # noqa: S603 - run this checked file in a fresh interpreter
        [sys.executable, str(Path(__file__).resolve())], check=True
    )


if __name__ == "__main__":
    solve_declarations()
