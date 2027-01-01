"""Resolve prepared catalogues and return their selected dependency graph."""

from __future__ import annotations

from collections.abc import Hashable, Mapping
from typing import TYPE_CHECKING, Generic

from nab_resolver.errors import (
    ResolutionError,
    ResolutionInvariantError,
    ResolutionTerminatedError,
)
from nab_resolver.ranges import Range
from nab_resolver.resolver import Resolver
from nab_resolver.types import Incompatibility, IncompatibilityCause, Term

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
    from collections.abc import Callable, Iterator, Sequence

    from typing_extensions import Self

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
        defer_builds: bool = False,
    ) -> None:
        """Configure candidate selection using the provider's cached metadata."""
        self.provider = provider
        self.preferred_candidate = preferred_candidate
        self.try_live = try_live or defer_builds
        self.defer_builds = defer_builds
        if preferred_candidate is not None:
            provider.preferred_candidate = preferred_candidate

    @classmethod
    def from_catalogue(  # noqa: PLR0913 - preserve independent catalogue callbacks
        cls,
        catalogue: CandidateCatalogue[CandidateType, RangeType, PinnedRequirementType],
        roots: Mapping[str, RangeType],
        input_pins: Sequence[PinnedRequirementType] = (),
        constraints: Mapping[str, RangeType] | None = None,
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
        defer_builds: bool = False,
    ) -> Self:
        """Resolve files using the supplied catalogue and selection rules.

        Supply original exact pins in ``input_pins`` to permit yanked files.
        A narrow range alone does not grant that permission. Omitted
        constraints leave the roots and dependencies unchanged.

        ``try_live`` first excludes yanked choices, returning to admission
        proofs when a matching exact pin could permit one.
        ``defer_builds`` enables that trial and lets the file search try
        older wheels before a preferred source build after a conflict.

        The default expands listings when prepared exact edges or known
        extra files identify an unlisted artifact. Set
        ``extend_exact_listings=True`` if reading other candidates can
        introduce sources needed to recover from a version conflict. The
        search may then need metadata for alternatives before it can rule out
        an unlisted file. Set ``extend_exact_listings=False`` when the host
        supplies a fresh listing after discovery.
        """
        search = CatalogueAdmission(
            catalogue,
            roots,
            input_pins,
            {} if constraints is None else constraints,
            refresh_incomplete=refresh_incomplete,
            extend_exact_listings=extend_exact_listings,
            exact_dependencies=exact_dependencies,
        )
        if max_rounds is not None:
            search.remaining = max_rounds

        provider = FileSearchProvider(
            search,
            on_candidate_considered=on_candidate_considered,
        )
        provider.selection_policy = selection_policy

        return cls(
            provider,
            preferred_candidate=preferred_candidate,
            try_live=try_live,
            defer_builds=defer_builds,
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
        trial = _PreferredProvider(
            self.provider.admission,
            preferred,
            metadata_is_admitted=self.provider.metadata_is_admitted,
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
        if not self.provider.admits_plan(choices.get):
            return None

        return choices

    def try_live_candidates(self) -> dict[str, CandidateType] | None:
        """Try live choices, yielding to admission proofs when an exact pin matters."""
        try:
            return self._try_live_files(allow_retry=self.defer_builds)
        except _RetryWithBuildError:
            return self._try_live_files(allow_retry=False)

    def _try_live_files(self, *, allow_retry: bool) -> dict[str, CandidateType] | None:
        self.provider.admission.require_remaining_rounds()
        trial = _LiveProvider(
            self.provider.admission,
            preferred_candidate=self.preferred_candidate,
            on_candidate_considered=self.provider.on_candidate_considered,
            allow_retry=allow_retry,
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
        except (_NeedsFullSearchError, CatalogueExpandedError):
            return None
        except ResolutionTerminatedError:
            raise
        except ResolutionError as error:
            if trial.deferred_build:
                raise _RetryWithBuildError from error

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
        if admission is not None and not all(
            admission(candidate, selected) for candidate in selected.values()
        ):
            return False

        return self.provider.admits_plan(selected.get)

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


class _RetryWithBuildError(Exception):
    """Resume the original order after trying to avoid a build."""


class _NeedsFullSearchError(Exception):
    """The live trial needs the full file search."""


class _LiveProvider(
    FileSearchProvider[CandidateType, RangeType, PinnedRequirementType]
):
    """Keep metadata sequencing while trying live choices before admission proofs."""

    def __init__(
        self,
        admission: CatalogueAdmission[CandidateType, RangeType, PinnedRequirementType],
        *,
        allow_retry: bool,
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
        self._allow_retry = allow_retry
        self.deferred_build = False
        self._choice_budget = 0
        self._tried: set[str] = set()

    def _needs_build(self, token: int) -> bool:
        file = self.tokens.files[token]
        return (
            file not in self.catalogue.facts
            and not self.catalogue.allows_metadata_lookahead(file)
        )

    @override
    def candidate_token(
        self, package: str, version_range: RangeProtocol[int]
    ) -> int | None:
        if not self._allow_retry:
            return super().candidate_token(package, version_range)

        # Count the work to replay the current search. Once we defer a
        # build, every choice consumes that allowance, including cache hits.
        if self.deferred_build:
            if not self._choice_budget:
                raise _RetryWithBuildError

            self._choice_budget -= 1
        else:
            self._choice_budget += 1

        token = super().candidate_token(package, version_range)
        if token is None:
            return None
        if not self.deferred_build and package not in self._tried:
            return token

        if not self._needs_build(token):
            return token

        # If the alternative needs a build too, restore the original file order
        # before the installer runs either build.
        if self.deferred_build:
            raise _RetryWithBuildError

        # There must be an earlier choice to change. Avoid repeating a
        # search that has already tried each registered file twice on average.
        if not self.decisions or self._choice_budget > 2 * len(self.tokens.files):
            return token

        # Limit only this trial. Keep older wheels available and discard
        # any proof of failure that relied on skipping these files.
        self.deferred_build = True

        # In addition to replay, allow each request a first choice and
        # one alternative. Discovering more versions cannot grow this budget.
        self._choice_budget += 2 * len(self.roots)
        archives = self.encode_tokens(
            other
            for other in self.tokens.by_package[package]
            if self._needs_build(other)
        )
        self.pending.append(
            Incompatibility(
                [Term(package, archives, positive=True)],
                cause=IncompatibilityCause.NO_VERSIONS,
            )
        )
        return None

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
                raise _NeedsFullSearchError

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
            dependencies = super().get_dependencies(package, version)
        finally:
            self.pins = self.input_pins

        # A missing dependency cannot be repaired by changing a decision.
        if self._allow_retry and all(
            not domain.is_empty for domain in dependencies.values()
        ):
            self._tried.add(self.tokens.files[package.candidate].package)

        return dependencies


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
