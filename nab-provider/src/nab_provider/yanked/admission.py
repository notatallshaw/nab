"""Attach the shared yank admission search to the target's candidate catalogue."""

from __future__ import annotations

from typing import TYPE_CHECKING

from packaging.ranges import VersionRange
from packaging.requirements import Requirement

from nab_candidates.file_search import CatalogueAdmission
from nab_resolver.ranges import IntegerRangeMembership

from .._compat import override
from .catalogue import Candidate

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from packaging.version import Version

    from ..provider import Provider
    from .catalogue import ProviderCandidateCatalogue

__all__ = ["TargetYankAdmission"]


class TargetYankAdmission(CatalogueAdmission[Candidate, VersionRange, Requirement]):
    """Retain native adoption and diagnostic statistics around the shared search."""

    def __init__(
        self,
        catalogue: ProviderCandidateCatalogue,
        roots: Mapping[str, VersionRange],
        input_pins: Sequence[Requirement],
        constraints: Mapping[str, VersionRange],
        *,
        max_steps: int = 100_000,
    ) -> None:
        """Keep the catalogue and integer range cache for the target search."""
        self._native_catalogue = catalogue
        self.integer_membership = IntegerRangeMembership()
        super().__init__(
            catalogue,
            roots,
            input_pins,
            constraints,
            max_steps=max_steps,
            refresh_incomplete=False,
        )

    @property
    @override
    def catalogue(self) -> ProviderCandidateCatalogue:
        """Return the native catalogue used for preparation and adoption."""
        return self._native_catalogue

    def adopt(
        self, selected: Mapping[str, Candidate]
    ) -> tuple[dict[str, Version], Provider]:
        """Attach the allowing input or dependency pins to the selected provider."""
        sources = self.explain(selected)
        return self.catalogue.adopt(selected, sources)
