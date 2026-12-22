"""Resolve prepared catalogues and return their selected dependency graph."""

from __future__ import annotations

from collections.abc import Hashable, Mapping
from itertools import islice
from typing import TYPE_CHECKING, Generic

from nab_resolver.errors import (
    ResolutionError,
    ResolutionInvariantError,
    ResolutionTerminatedError,
)
from nab_resolver.ranges import Range
from nab_resolver.resolver import Resolver
from nab_resolver.result import IncompleteSelectionError, walk_selected

from ._compat import override
from .admission import (
    UNLISTED_FILE_TOKEN,
    CandidateType,
    PinnedRequirementType,
    RangeType,
    dependency_names,
)
from .file_search import (
    CatalogueAdmission,
    CatalogueExpandedError,
    FileMetadataKey,
    FileSearchKey,
    FileSearchProvider,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Sequence

    from nab_resolver.resolver import ResolverStats
    from nab_resolver.types import RangeProtocol

    from .file_search import CandidateCatalogue

__all__ = ["CandidateResolution", "CandidateSelection"]


class CandidateSelection(Generic[CandidateType]):
    """Selected candidate identities, dependency edges and admission reasons."""

    __slots__ = ("admission_sources", "candidates", "edges", "roots")

    def __init__(
        self,
        candidates: dict[str, CandidateType],
        edges: tuple[tuple[str, str], ...],
        roots: tuple[str, ...],
        admission_sources: dict[str, tuple[str, ...]],
    ) -> None:
        """Store the candidates, roots, dependency edges and reasons for yanks."""
        self.candidates = candidates
        self.edges = edges
        self.roots = roots
        self.admission_sources = admission_sources


class CandidateResolution(Generic[CandidateType, RangeType, PinnedRequirementType]):
    """Share cached metadata and a solver round limit across selection attempts."""

    def __init__(
        self,
        provider: FileSearchProvider[CandidateType, RangeType, PinnedRequirementType],
        *,
        preferred_candidate: Callable[[str], CandidateType | None] | None = None,
        try_live: bool = False,
    ) -> None:
        """Configure candidate selection using the provider's cached metadata."""
        self.provider = provider
        self.preferred_candidate = preferred_candidate
        self.try_live = try_live
        if preferred_candidate is not None:
            provider.preferred_candidate = preferred_candidate

    @classmethod
    def from_catalogue(  # noqa: PLR0913 - preserve independent catalogue callbacks
        cls,
        catalogue: CandidateCatalogue[CandidateType, RangeType, PinnedRequirementType],
        roots: Mapping[str, RangeType],
        input_pins: Sequence[PinnedRequirementType],
        constraints: Mapping[str, RangeType],
        *,
        refresh_incomplete: bool = False,
        extend_exact_listings: bool | None = None,
        selection_policy: Callable[[Mapping[str, CandidateType]], bool] | None = None,
        preferred_candidate: Callable[[str], CandidateType | None] | None = None,
        on_candidate_considered: Callable[[CandidateType], None] | None = None,
        exact_dependencies: Callable[[CandidateType], Sequence[CandidateType]]
        | None = None,
        max_rounds: int | None = None,
        try_live: bool = False,
    ) -> CandidateResolution[CandidateType, RangeType, PinnedRequirementType]:
        """Resolve files using the supplied catalogue and selection rules.

        ``try_live`` first excludes yanked choices, returning to admission
        proofs when a matching exact pin could permit one.
        The default expands listings when prepared exact edges or known
        extra files identify an unlisted artifact. Set
        ``extend_exact_listings=True`` if reading other candidates can
        introduce sources needed to recover from a version conflict. The
        search may then need metadata for alternatives before it can rule out
        an unlisted file. Set ``extend_exact_listings=False`` when the host
        supplies a fresh listing after discovery.
        """
        admission = (
            None
            if selection_policy is None
            else _SelectedAdmission(catalogue, roots, selection_policy)
        )
        search = CatalogueAdmission(
            catalogue,
            roots,
            input_pins,
            constraints,
            refresh_incomplete=refresh_incomplete,
            extend_exact_listings=extend_exact_listings,
            exact_dependencies=exact_dependencies,
        )
        if max_rounds is not None:
            search.remaining = max_rounds

        provider = FileSearchProvider(
            search,
            metadata_is_admitted=admission,
            on_candidate_considered=on_candidate_considered,
        )

        return cls(
            provider,
            preferred_candidate=preferred_candidate,
            try_live=try_live,
        )

    @property
    def stats(self) -> ResolverStats[Hashable]:
        """Return cumulative work across preferred and ordinary queries."""
        return self.provider.stats

    @property
    def remaining_rounds(self) -> int:
        """Return the solver rounds remaining across this session's queries."""
        return self.provider.admission.remaining

    def _try_preferred(self) -> dict[str, CandidateType] | None:
        """Try one preferred plan before searching the full catalogue."""
        preferred = self.preferred_candidate
        if preferred is None or not self.provider.roots:
            return None

        # The preferred trial only grows one plan. Keep per-file callbacks
        # during preparation and check a whole-plan policy once at the end.
        admission = self.provider.metadata_is_admitted
        check_plan = isinstance(admission, _SelectedAdmission)
        trial = _PreferredProvider(
            self.provider.admission,
            preferred,
            metadata_is_admitted=None if check_plan else admission,
            on_candidate_considered=self.provider.on_candidate_considered,
        )
        roots: dict[FileSearchKey, RangeProtocol[int]] = {}
        for package, allowed in self.provider.roots.items():
            encoded = trial.encode_range(package, allowed)
            if encoded.is_empty:
                self.provider.check_cached_root(package)
                return None

            roots[package] = encoded

        resolver = Resolver(trial, max_iterations=self.provider.admission.remaining)
        try:
            selected = resolver.try_resolve_preferred(roots, _PreferredTokens(trial))
        except ResolutionTerminatedError:
            raise
        except ResolutionError:
            return None
        finally:
            self.provider.admission.record_solver_stats(resolver.stats)
            self.provider.admission.spend(resolver.stats.rounds)

        if selected is None:
            return None

        choices = {
            package: trial.tokens.files[token]
            for package, token in selected.items()
            if isinstance(package, str)
        }
        if check_plan and not self.admits_selection(choices):
            return None

        return choices

    def try_live_candidates(self) -> dict[str, CandidateType] | None:
        """Try live choices, yielding to admission proofs when an exact pin matters."""
        self.provider.admission.require_remaining_rounds()
        trial = _LiveProvider(
            self.provider.admission,
            preferred_candidate=self.preferred_candidate,
            on_candidate_considered=self.provider.on_candidate_considered,
        )
        trial.tokens = self.provider.tokens
        resolver = trial.new_resolver(self.remaining_rounds)
        try:
            roots = trial.encode_roots()
            # Discovering a missing root file requires the complete search.
            if trial.extend_exact_listings and any(
                allowed.single_version() == UNLISTED_FILE_TOKEN
                for allowed in roots.values()
            ):
                return None

            pins = resolver.resolve(roots)
        except (_NeedsYankAdmissionError, CatalogueExpandedError):
            return None
        except ResolutionTerminatedError:
            raise
        except ResolutionError as error:
            if (
                error.incompatibility is not None
                and not trial.skipped_yanked
                and self.provider.can_reuse_live_failure(trial)
            ):
                raise

            return None
        finally:
            self.provider.admission.record_solver_stats(resolver.stats)
            self.provider.admission.spend(resolver.stats.rounds)

        selected = {
            name: trial.tokens.files[token]
            for name, token in pins.items()
            if isinstance(name, str)
        }
        if trial.incomplete:
            return None

        return selected if self.admits_selection(selected) else None

    def admits_selection(self, selected: Mapping[str, CandidateType]) -> bool:
        """Apply the host's metadata policy to a complete model."""
        admission = self.provider.metadata_is_admitted
        if admission is None:
            return True

        subjects: Iterable[CandidateType] = selected.values()
        if isinstance(admission, _SelectedAdmission):
            # One requested root validates the whole reachable model.
            subjects = (selected[name] for name in islice(self.provider.roots, 1))
        return all(admission(candidate, selected) for candidate in subjects)

    def select(self) -> dict[str, CandidateType]:
        """Select exact candidates within the shared query budget."""
        self.provider.admission.require_remaining_rounds()
        try:
            selected = self._try_preferred()
            if selected is None and self.try_live:
                selected = self.try_live_candidates()
            if selected is None:
                selected = self.provider.select()
        except ResolutionTerminatedError:
            raise
        except Exception:
            self.provider.admission.require_remaining_rounds()
            raise
        return selected

    def solve(self) -> CandidateSelection[CandidateType]:
        """Return the selected candidates and their prepared dependency graph."""
        selected = self.select()
        edges: list[tuple[str, str]] = []
        for package, candidate in selected.items():
            data = self.provider.catalogue.facts.get(candidate)
            if data is None:
                message = f"Selected candidate {candidate!r} has no prepared metadata"
                raise ResolutionInvariantError(message)

            base = candidate.base
            edges.extend(
                (package, child)
                for child in dependency_names(package, base, data.dependencies)
            )

        return CandidateSelection(
            selected,
            tuple(edges),
            tuple(self.provider.roots),
            self.provider.admission.explain(selected),
        )


class _NeedsYankAdmissionError(Exception):
    """An observed exact declaration can permit a yanked candidate."""


class _LiveProvider(
    FileSearchProvider[CandidateType, RangeType, PinnedRequirementType]
):
    """Keep metadata sequencing while trying live choices before admission proofs."""

    def __init__(
        self,
        admission: CatalogueAdmission[CandidateType, RangeType, PinnedRequirementType],
        *,
        preferred_candidate: Callable[[str], CandidateType | None] | None,
        on_candidate_considered: Callable[[CandidateType], None] | None,
    ) -> None:
        super().__init__(
            admission,
            preferred_candidate=preferred_candidate,
            on_candidate_considered=on_candidate_considered,
        )
        self.pins: Sequence[PinnedRequirementType] = self.input_pins
        self.skipped_yanked = False

    @override
    def receive_decision_scan_hint(
        self,
        positive_ranges: Mapping[FileSearchKey, RangeProtocol[int]],
        decisions: Mapping[FileSearchKey, int],
    ) -> None:
        self.positive = positive_ranges
        self.decisions = decisions

    @override
    def is_ready(self, package: FileSearchKey) -> bool:
        """Live metadata needs no yank admission check."""
        del package
        return True

    @override
    def eligible(self, candidate: CandidateType) -> bool:
        if candidate.yanked:
            self.skipped_yanked = True
            if any(self.catalogue.pin_allows(pin, candidate) for pin in self.pins):
                raise _NeedsYankAdmissionError

            return False

        return super().eligible(candidate)

    @override
    def _base_rejected(self, base: CandidateType) -> bool:
        """Check an extra's live base using the catalogue's lookahead policy."""
        catalogue = self.catalogue
        # An extra can introduce its base before the solver has a base decision.
        # A refused base rules out this extra without adding it to the trail.
        if (
            not base.yanked
            and base not in catalogue.facts
            and base.package not in self.positive
            and catalogue.allows_metadata_lookahead(base)
        ):
            constraint = self.constraints.get(base.package, catalogue.full_range())
            if catalogue.range_contains(base, constraint):
                if self.on_candidate_considered is not None:
                    self.on_candidate_considered(base)
                catalogue.prepare(base)

        return super()._base_rejected(base)

    @override
    def get_dependencies(
        self, package: FileSearchKey, version: int
    ) -> dict[FileSearchKey, Range[int]]:
        if not isinstance(package, FileMetadataKey):
            return super().get_dependencies(package, version)

        data = self.prepared_data(package.candidate)
        self.pins = (*self.input_pins, *data.pins)
        try:
            return super().get_dependencies(package, version)
        finally:
            self.pins = self.input_pins


class _SelectedAdmission(Generic[CandidateType, RangeType, PinnedRequirementType]):
    """Apply the selection policy once all reachable dependencies are known."""

    def __init__(
        self,
        catalogue: CandidateCatalogue[CandidateType, RangeType, PinnedRequirementType],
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

        base = candidate.base
        return dependency_names(package, base, data.dependencies)

    def __call__(
        self, candidate: CandidateType, selected: Mapping[str, CandidateType]
    ) -> bool:
        # An unselected dependency makes the plan incomplete if this file
        # is reachable. An unreachable file cannot trigger the policy either.
        if len(selected) < len(self.roots):
            return True

        children = self._dependency_names(candidate.package, candidate)
        if children is None or any(child not in selected for child in children):
            return True

        try:
            reachable = {
                name: choice
                for name, choice, _ in walk_selected(
                    self.roots, selected.get, self._dependency_names, depth_first=True
                )
            }
        except IncompleteSelectionError:
            return True

        if reachable.get(candidate.package) != candidate:
            return True

        return self.selection_is_admitted(reachable)


class _PreferredProvider(
    FileSearchProvider[CandidateType, RangeType, PinnedRequirementType]
):
    """Offer one eligible incumbent per package only for a disposable SAT trial."""

    def __init__(
        self,
        admission: CatalogueAdmission[CandidateType, RangeType, PinnedRequirementType],
        preferred: Callable[[str], CandidateType | None],
        *,
        metadata_is_admitted: Callable[
            [CandidateType, Mapping[str, CandidateType]], bool
        ]
        | None,
        on_candidate_considered: Callable[[CandidateType], None] | None = None,
    ) -> None:
        super().__init__(
            admission,
            metadata_is_admitted=metadata_is_admitted,
            on_candidate_considered=on_candidate_considered,
        )
        # Only the ordinary search can consider files beyond the incumbent plan.
        self.extend_exact_listings = False
        self.read_preferred = preferred
        self.preferred_choices: dict[str, CandidateType | None] = {}

    def preferred(self, package: str) -> CandidateType | None:
        if package not in self.preferred_choices:
            candidate = self.read_preferred(package)
            if candidate is not None:
                # An extra can require its base file without calling encode_range.
                constraint = self.constraints.get(package)
                if candidate.yanked or (
                    constraint is not None
                    and not self.catalogue.range_contains(candidate, constraint)
                ):
                    candidate = None
            self.preferred_choices[package] = candidate
        return self.preferred_choices[package]

    @override
    def receive_partial_solution_hint(
        self,
        positive_ranges: Mapping[FileSearchKey, RangeProtocol[int]],
        decisions: Mapping[FileSearchKey, int],
    ) -> None:
        """Only per-file admission needs the decisions made so far."""
        del positive_ranges
        self.decisions = decisions

    @override
    def is_ready(self, package: FileSearchKey) -> bool:
        """Every preferred file is non-yanked and reached from a root."""
        del package
        return True

    @override
    def encode_range(self, package: str, allowed: RangeType) -> Range[int]:
        candidate = self.preferred(package)
        if candidate is None or not self.catalogue.range_contains(candidate, allowed):
            return Range[int].empty()

        return Range[int].singleton(self.identify(candidate))

    @override
    def choose_version(
        self, package: FileSearchKey, version_range: RangeProtocol[int]
    ) -> int | None:
        if not isinstance(package, str):
            return super().choose_version(package, version_range)

        candidate = self.preferred(package)
        if candidate is None:
            return None

        token = self.identify(candidate)
        if token not in version_range:
            return None

        # A refused trial still considered its real candidate choices.
        if self.on_candidate_considered is not None:
            self.on_candidate_considered(candidate)
        return token


class _PreferredTokens(
    Mapping[FileSearchKey, int],
    Generic[CandidateType, RangeType, PinnedRequirementType],
):
    """Discover expected tokens lazily as the incumbent model grows."""

    def __init__(
        self,
        provider: _PreferredProvider[CandidateType, RangeType, PinnedRequirementType],
    ) -> None:
        self.provider = provider

    @override
    def __getitem__(self, package: FileSearchKey) -> int:
        if (
            isinstance(package, FileMetadataKey)
            and package.candidate in self.provider.tokens.files
        ):
            return 0
        if isinstance(package, str):
            candidate = self.provider.preferred(package)
            if candidate is not None:
                return self.provider.identify(candidate)
        raise KeyError(package)

    @override
    def __iter__(self) -> Iterator[FileSearchKey]:
        for package, candidate in self.provider.preferred_choices.items():
            if candidate is not None:
                yield package
                yield FileMetadataKey(self.provider.identify(candidate))

    @override
    def __len__(self) -> int:
        return 2 * sum(
            candidate is not None
            for candidate in self.provider.preferred_choices.values()
        )
