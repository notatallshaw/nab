"""Project the solver's final decisions onto the requested dependency graph."""

from __future__ import annotations

from collections import deque
from typing import TYPE_CHECKING

from ..root import ROOT

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from ..types import PackageType, RangeProtocol, VersionType


def build_solution_data(
    decisions: Mapping[PackageType, VersionType],
    roots: Iterable[PackageType],
    get_dependencies: Callable[
        [PackageType, VersionType], Mapping[PackageType, RangeProtocol[VersionType]]
    ],
) -> tuple[
    dict[PackageType, VersionType],
    tuple[tuple[PackageType, PackageType], ...],
    tuple[PackageType, ...],
]:
    """Return the pins and breadth-first edges from the ordered direct requirements."""
    root_packages = tuple(package for package in roots if package is not ROOT)
    edges: list[tuple[PackageType, PackageType]] = []
    reachable = set(root_packages)
    queue = deque(root_packages)
    while queue:
        package = queue.popleft()
        version = decisions.get(package)
        if package is ROOT or version is None:
            unreachable = f"Bug: reachable package {package!r} has no decision"
            raise RuntimeError(unreachable)

        for dependency in get_dependencies(package, version):
            edges.append((package, dependency))
            if dependency not in reachable:
                reachable.add(dependency)
                queue.append(dependency)

    # Pins follow decision order. Edges follow the breadth-first walk.
    pins = {
        package: version
        for package, version in decisions.items()
        if package in reachable
    }
    return pins, tuple(edges), root_packages
