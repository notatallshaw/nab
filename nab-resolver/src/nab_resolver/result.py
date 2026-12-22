"""Walk the reachable portion of an installer's selected dependency graph."""

from __future__ import annotations

__lazy_modules__ = ("collections",)

from collections import deque
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Mapping

    from .types import PackageType

__all__ = ["IncompleteSelectionError", "dependency_origins", "walk_selected"]

OriginType = TypeVar("OriginType")
SelectedCandidateType = TypeVar("SelectedCandidateType")


class IncompleteSelectionError(Exception):
    """A reachable package lacks a selected candidate or readable dependencies."""

    def __init__(self, package: object) -> None:
        """Retain the first incomplete package in traversal order."""
        self.package = package
        super().__init__(f"Incomplete selected metadata for {package!r}")


def walk_selected(
    roots: Iterable[PackageType],
    lookup: Callable[[PackageType], SelectedCandidateType | None],
    dependency_names: Callable[
        [PackageType, SelectedCandidateType], Collection[PackageType] | None
    ],
    *,
    depth_first: bool = False,
) -> Iterator[tuple[PackageType, SelectedCandidateType, Collection[PackageType]]]:
    """Visit the selected reachable graph once using the caller's metadata policy.

    Pass a lookup such as ``selected.get``. Returning ``None`` from either
    callback signals an incomplete selection. Callback errors propagate.
    """
    seen: set[PackageType] = set()
    pending: deque[PackageType] = deque(roots)
    while pending:
        package = pending.pop() if depth_first else pending.popleft()
        if package in seen:
            continue

        candidate = lookup(package)
        if candidate is None:
            raise IncompleteSelectionError(package)

        dependencies = dependency_names(package, candidate)
        if dependencies is None:
            raise IncompleteSelectionError(package)

        # Revisit suppression applies only after the caller has supplied metadata.
        seen.add(package)
        yield package, candidate, dependencies
        pending.extend(child for child in dependencies if child not in seen)


def dependency_origins(
    roots: Mapping[OriginType, Iterable[PackageType]],
    dependencies: Callable[[PackageType], Iterable[PackageType]],
) -> dict[PackageType, list[OriginType]]:
    """Report which requests reach each package, in the order of the requests.

    Each request can start at several package keys. Read dependencies once per
    key, even across requests. Keep distinct keys for optional dependencies
    until the caller projects the result onto the packages it will install.
    """
    origins: dict[PackageType, list[OriginType]] = {}
    children: dict[PackageType, tuple[PackageType, ...]] = {}
    for origin, starts in roots.items():
        pending = list(starts)
        while pending:
            package = pending.pop()
            requests = origins.get(package)
            if requests is None:
                children[package] = tuple(dependencies(package))
                origins[package] = [origin]
            elif requests[-1] is origin:
                # Each request finishes before the next starts. Its presence
                # at the end of the list also breaks cycles within this walk.
                continue
            else:
                requests.append(origin)

            pending.extend(children[package])

    return origins
