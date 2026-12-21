"""Walk the reachable portion of an installer's selected dependency graph."""

from __future__ import annotations

__lazy_modules__ = ("collections", "collections.abc")

from collections import deque
from collections.abc import Mapping
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator

    from .types import PackageType

__all__ = ["IncompleteSelectionError", "walk_selected"]

SelectedCandidateType = TypeVar("SelectedCandidateType")


class IncompleteSelectionError(Exception):
    """A reachable package lacks a selected candidate or readable dependencies."""

    def __init__(self, package: object) -> None:
        """Retain the first incomplete package in traversal order."""
        self.package = package
        super().__init__(f"Incomplete selected metadata for {package!r}")


def walk_selected(
    roots: Iterable[PackageType],
    selected: Mapping[PackageType, SelectedCandidateType]
    | Callable[[PackageType], SelectedCandidateType | None],
    dependency_names: Callable[
        [PackageType, SelectedCandidateType], Collection[PackageType] | None
    ],
    *,
    depth_first: bool = False,
) -> Iterator[tuple[PackageType, SelectedCandidateType, Collection[PackageType]]]:
    """Visit the selected reachable graph once using the caller's metadata policy.

    Supply a mapping or a lookup that returns a candidate by name. A missing
    candidate or unread dependencies signal an incomplete selection. Callback
    errors propagate.
    """
    lookup = selected.get if isinstance(selected, Mapping) else selected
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
