"""Apply a host selection policy to reachable files."""

from __future__ import annotations

from typing import TYPE_CHECKING, Generic

from nab_resolver.result import IncompleteSelectionError, walk_selected

from .admission import CandidateType, PinnedRequirementType, RangeType, dependency_names

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterator, Mapping

    from .admission import AdmissionCatalogue


class SelectedAdmission(Generic[CandidateType, RangeType, PinnedRequirementType]):
    """Apply the selection policy once all reachable dependencies are known."""

    def __init__(
        self,
        catalogue: AdmissionCatalogue[CandidateType, RangeType, PinnedRequirementType],
        roots: Mapping[str, RangeType],
        selection_is_admitted: Callable[[Mapping[str, CandidateType]], bool],
    ) -> None:
        self.catalogue = catalogue
        self.roots = roots
        self.selection_is_admitted = selection_is_admitted

    def _dependency_names(
        self, package: str, candidate: CandidateType
    ) -> Collection[str] | None:
        data = self.catalogue.facts.get(candidate)
        if data is None:
            return None

        return dependency_names(package, candidate.base, data.dependencies)

    def __call__(
        self, candidate: CandidateType, selected: Mapping[str, CandidateType]
    ) -> bool:
        return self.allows(candidate, selected.get, len(selected))

    def allows(
        self,
        candidate: CandidateType,
        lookup: Callable[[str], CandidateType | None],
        max_selected: int,
    ) -> bool:
        """Apply the policy only to a complete plan containing this candidate."""
        if max_selected < len(self.roots):
            return True

        # An unselected child means the plan is incomplete or this candidate
        # is unreachable. Neither case needs the whole selection.
        children = self._dependency_names(candidate.package, candidate)
        if children is None or any(lookup(child) is None for child in children):
            return True

        walk: Iterator[tuple[str, CandidateType, Collection[str]]] = walk_selected(
            self.roots, lookup, self._dependency_names, depth_first=True
        )
        try:
            reachable = {name: choice for name, choice, _ in walk}
        except IncompleteSelectionError:
            return True

        if reachable.get(candidate.package) != candidate:
            return True

        return self.selection_is_admitted(reachable)
