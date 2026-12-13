"""Check whether selected requirements permit using a yanked package file."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Hashable
from enum import Enum, auto
from typing import TYPE_CHECKING, Final, Generic, Protocol, TypeVar

from nab_resolver.errors import (
    ResolutionError,
    ResolutionInvariantError,
    ResolutionLimitError,
    ResolutionTerminatedError,
)
from nab_resolver.ranges import Range
from nab_resolver.resolver import BaseProvider, Resolver, ResolverStats

from ._candidate_tokens import CandidateTokenRange
from ._compat import override
from .records import CandidateIdentity

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence
    from collections.abc import Set as AbstractSet
    from typing import TypeGuard

    from nab_resolver.types import RangeProtocol


__all__ = [
    "UNLISTED_FILE_TOKEN",
    "AdmissionCatalogue",
    "AdmissionScope",
    "AdmissionStatus",
    "DependencyMetadata",
    "IncompleteAdmissionError",
    "UnavailableMetadataError",
    "YankAdmissionSearch",
]

# Real file tokens start at one. An ordinary range can reserve zero for files
# that an exact edge has yet to disclose.
UNLISTED_FILE_TOKEN: Final = 0

CandidateType = TypeVar("CandidateType", bound=CandidateIdentity)
RangeType = TypeVar("RangeType")
PinnedRequirementType = TypeVar("PinnedRequirementType")
CovariantRangeType = TypeVar(  # noqa: PLC0105 - spell out covariance.
    "CovariantRangeType", covariant=True
)
CovariantPinnedRequirementType = TypeVar(  # noqa: PLC0105 - spell out covariance.
    "CovariantPinnedRequirementType", covariant=True
)
StatisticsPackageType = TypeVar("StatisticsPackageType", bound=Hashable)


class DependencyMetadata(Protocol[CovariantRangeType, CovariantPinnedRequirementType]):
    """Prepared dependency ranges and original admission declarations."""

    @property
    def dependencies(self) -> Mapping[str, CovariantRangeType]:
        """Dependency ranges belonging to this exact candidate."""
        ...

    @property
    def pins(self) -> Sequence[CovariantPinnedRequirementType]:
        """Original exact-pin declarations from this candidate."""
        ...


class AdmissionCatalogue(Protocol[CandidateType, RangeType, PinnedRequirementType]):
    """Use stable candidate lists and append-only, immutable dependency facts.

    Each candidate's identity and existing dependency facts stay fixed.
    Incomplete-proof caches use the fact count as their revision.
    Record a listing failure before returning its query.
    """

    @property
    def facts(
        self,
    ) -> Mapping[
        CandidateType, DependencyMetadata[RangeType, PinnedRequirementType] | None
    ]:
        """Prepared candidate facts; None records rejected metadata."""
        ...

    @property
    def missing_listings(self) -> AbstractSet[str]:
        """Package listings whose absence has not been established."""
        ...

    def choices(self, package: str) -> Sequence[CandidateType]:
        """Return all fixed candidate identities for one package."""
        ...

    def ordered(self, package: str, allowed: RangeType, /) -> Sequence[CandidateType]:
        """Order candidates within the supplied version bounds."""
        ...

    def full_range(self) -> RangeType:
        """Return the identity for version-range intersection."""
        ...

    def intersect_ranges(self, left: RangeType, right: RangeType) -> RangeType:
        """Intersect two ranges using the native version algebra."""
        ...

    def range_contains(self, candidate: CandidateType, allowed: RangeType) -> bool:
        """Test a candidate version against native bounds."""
        ...

    def pin_allows(self, pin: PinnedRequirementType, candidate: CandidateType) -> bool:
        """Check whether an original pin permits this yanked candidate."""
        ...

    def pin_project(self, pin: PinnedRequirementType) -> str:
        """Return the normalized project named by an original pin."""
        ...

    def base_name(self, package: str) -> str:
        """Remove an extras proxy from a package identifier."""
        ...

    def base_candidate(self, candidate: CandidateType) -> CandidateType:
        """Return the matching base identity for an extra candidate."""
        ...


def check_candidate_package(package: str, candidate: CandidateIdentity) -> None:
    """Require the metadata identity to include the requested extras."""
    if candidate.package != package:
        message = f"Expected a candidate for {package!r}, got {candidate.package!r}"
        raise ResolutionInvariantError(message)


def dependency_names(
    package: str, base: str, dependencies: Collection[str]
) -> Collection[str]:
    """Include the base artifact required by an extra even if its metadata omits it."""
    if base != package and base not in dependencies:
        return (*dependencies, base)

    return dependencies


class UnavailableMetadataError(Exception):
    """Unread metadata cannot establish the failure of a preferred choice."""


class AdmissionScope(Generic[CandidateType]):
    """Keep selected ancestors fixed and selected non-yanked packages non-yanked."""

    __slots__ = ("_fixed", "_live", "_target")

    def __init__(
        self,
        fixed: frozenset[CandidateType] = frozenset(),
        live: frozenset[str] = frozenset(),
        target: str = "",
    ) -> None:
        """Fix selected ancestors and preserve the required non-yanked choices."""
        self._fixed: Final[frozenset[CandidateType]] = fixed
        self._live: Final[frozenset[str]] = live
        self._target: Final[str] = target

    @property
    def fixed(self) -> frozenset[CandidateType]:
        """Candidate identities fixed by independently grounded ancestors."""
        return self._fixed

    @property
    def live(self) -> frozenset[str]:
        """Package bases restricted to non-yanked choices."""
        return self._live

    @property
    def target(self) -> str:
        """Package whose non-yanked alternatives this query must retain."""
        return self._target

    @override
    def __hash__(self) -> int:
        """Hash the immutable query restrictions."""
        return hash((self.fixed, self.live, self.target))

    @override
    def __eq__(self, other: object) -> bool:
        """Compare each restriction without inspecting candidate metadata."""
        if not isinstance(other, AdmissionScope):
            return NotImplemented

        return (self.fixed, self.live, self.target) == (
            other.fixed,
            other.live,
            other.target,
        )


class AdmissionStatus(Enum):
    """Whether non-yanked alternatives allow preparing a yanked candidate."""

    ALLOWED = auto()
    IMPOSSIBLE = auto()
    INCOMPLETE = auto()


class IncompleteAdmissionError(ResolutionError):
    """An interrupted or unknown query cannot prove that live choices fail."""


# Cache proofs by scope and the exact selected candidate identities.
_Context = tuple[AdmissionScope[CandidateType], frozenset[CandidateType]]


class _SuspendSearchError(Exception):
    """Suspend the current resolver callback while a proof is outstanding."""


class _ProofRequestError(
    _SuspendSearchError, Generic[CandidateType, RangeType, PinnedRequirementType]
):
    """Return control to the admission search that requested this proof."""

    def __init__(
        self,
        search: YankAdmissionSearch[CandidateType, RangeType, PinnedRequirementType],
        proof: AdmissionScope[CandidateType] | _Context[CandidateType],
    ) -> None:
        super().__init__("a admission proof is required")
        self.search = search
        self.proof = proof

    def resume(self, stack: list[AdmissionScope[CandidateType]]) -> None:
        """Schedule a live scope or check the requesting assignment's context."""
        if isinstance(self.proof, AdmissionScope):
            stack.append(self.proof)
        else:
            self.search.check_context(self.proof)


def _requested_by(
    error: _SuspendSearchError,
    search: YankAdmissionSearch[CandidateType, RangeType, PinnedRequirementType],
) -> TypeGuard[_ProofRequestError[CandidateType, RangeType, PinnedRequirementType]]:
    """Narrow the proof to the candidate type of the search that requested it."""
    return isinstance(error, _ProofRequestError) and error.search is search


class YankAdmissionSearch(
    ABC, Generic[CandidateType, RangeType, PinnedRequirementType]
):
    """Check non-yanked alternatives while keeping earlier choices fixed."""

    def __init__(
        self,
        roots: Mapping[str, RangeType],
        input_pins: Sequence[PinnedRequirementType],
        constraints: Mapping[str, RangeType],
        *,
        max_steps: int = 100_000,
        refresh_incomplete: bool = False,
        exact_dependencies: Callable[[CandidateType], Sequence[CandidateType]]
        | None = None,
        extend_exact_listings: bool = False,
        discover_unseen: bool = False,
    ) -> None:
        """Retain shared facts and the original target declarations."""
        self.roots = roots
        self.input_pins = input_pins
        self.constraints = constraints
        self.remaining = max_steps
        self.refresh_incomplete = refresh_incomplete
        self.exact_dependencies = exact_dependencies
        self.extend_exact_listings = extend_exact_listings
        self.discover_unseen = discover_unseen
        self.exact_files: dict[str, dict[CandidateType, None]] = {}
        self.open_file_domains: set[str] = set()
        self.stats: ResolverStats[Hashable] = ResolverStats()

        self._input_by_project: dict[str, list[PinnedRequirementType]] | None = None
        self._input_matches: dict[CandidateType, bool] | None = None
        self.outcomes: dict[AdmissionScope[CandidateType], AdmissionStatus] = {}
        self.incomplete_facts: dict[AdmissionScope[CandidateType], int] = {}
        self.refuted: set[_Context[CandidateType]] = set()
        self.possible: dict[_Context[CandidateType], int] = {}

    def spend(self, steps: int) -> None:
        """Charge work from any resolver query against the cumulative limit."""
        self.remaining -= steps
        if self.remaining < 0:
            message = "live admission analysis is incomplete: search limit reached"
            raise ResolutionLimitError(message)

    def require_remaining_rounds(self) -> None:
        """Stop before querying the catalogue if the search has used its last round."""
        if self.remaining <= 0:
            message = "live admission analysis is incomplete: search limit reached"
            raise ResolutionLimitError(message)

    @property
    @abstractmethod
    def catalogue(
        self,
    ) -> AdmissionCatalogue[CandidateType, RangeType, PinnedRequirementType]:
        """Return the candidate catalogue used throughout the search."""
        ...

    def record_solver_stats(self, stats: ResolverStats[StatisticsPackageType]) -> None:
        """Accumulate scalar and per-package work across all scoped queries."""
        stats.accumulate_into(self.stats)

    def input_pin_allows(self, candidate: CandidateType) -> bool:
        """Match the fixed input pins separately from selected parents' pins."""
        if not self.input_pins:
            return False
        if self._input_matches is None:
            return any(
                self.catalogue.pin_allows(pin, candidate) for pin in self.input_pins
            )

        cached = self._input_matches.get(candidate)
        if cached is not None:
            return cached

        # Build the index only when a yanked file needs permission.
        by_project = self._input_by_project
        if by_project is None:
            by_project = {}
            for pin in self.input_pins:
                name = self.catalogue.pin_project(pin)
                by_project.setdefault(name, []).append(pin)
            self._input_by_project = by_project

        matches = any(
            self.catalogue.pin_allows(pin, candidate)
            for pin in by_project.get(candidate.base, ())
        )
        self._input_matches[candidate] = matches
        return matches

    def parents(
        self, candidate: CandidateType, selected: Mapping[str, CandidateType]
    ) -> frozenset[CandidateType]:
        """Find ancestors reachable from roots without the candidate's metadata."""
        base = candidate.base
        parents = self._grounded_parents(selected, excluded_base=base)
        pending = [name for name, value in selected.items() if value.base == base]
        pending.extend((base, candidate.package))

        ancestors: set[str] = set()
        while pending:
            for parent in parents.get(pending.pop(), ()):
                if parent not in ancestors:
                    ancestors.add(parent)
                    pending.append(parent)
        return frozenset(selected[name] for name in ancestors)

    def _grounded_parents(
        self, selected: Mapping[str, CandidateType], *, excluded_base: str
    ) -> dict[str, list[str]]:
        """Index the edges reachable without reading the candidate under review."""
        parents: dict[str, list[str]] = {}
        demanded = set(self.roots)
        pending = deque(self.roots)
        pins: dict[str, list[PinnedRequirementType]] = {}
        waiting: dict[str, list[str]] = {}
        while pending:
            name = pending.popleft()
            try:
                parent = selected[name]
            except KeyError:
                continue
            base = parent.base
            if base == excluded_base:
                continue

            data = self.catalogue.facts.get(parent)
            if data is None:
                continue

            # A later reachable parent can supply the pin this package needs.
            if (
                parent.yanked
                and not self.input_pin_allows(parent)
                and not any(
                    self.catalogue.pin_allows(pin, parent) for pin in pins.get(base, ())
                )
            ):
                waiting.setdefault(base, []).append(name)
                continue

            for child in dependency_names(name, base, data.dependencies):
                parents.setdefault(child, []).append(name)
                if child not in demanded:
                    demanded.add(child)
                    pending.append(child)

            for pin in data.pins:
                project = self.catalogue.pin_project(pin)
                pins.setdefault(project, []).append(pin)
                pending.extend(waiting.pop(project, ()))

        return parents

    def fixed_range(
        self, candidate: CandidateType, parents: frozenset[CandidateType]
    ) -> RangeType:
        """Intersect target requirements from inputs and reachable selected parents."""
        required = {
            candidate.base,
            candidate.package,
        }
        allowed = self.catalogue.full_range()
        declarations = [self.roots]
        for parent in parents:
            data = self.catalogue.facts.get(parent)
            if data is None:
                name = parent.package
                version = parent.label
                message = (
                    f"missing dependency metadata for fixed parent {name}=={version}"
                )
                raise ResolutionInvariantError(message)

            declarations.append(data.dependencies)
        for dependencies in declarations:
            for package, version_range in dependencies.items():
                if self.catalogue.base_name(package) == candidate.base:
                    required.add(package)
                    allowed = self.catalogue.intersect_ranges(allowed, version_range)
        for package in required:
            allowed = self.catalogue.intersect_ranges(
                allowed, self.constraints.get(package, self.catalogue.full_range())
            )
        return allowed

    def _has_exact_parent(
        self, candidate: CandidateType, parents: frozenset[CandidateType]
    ) -> bool:
        """Check whether an ancestor fixes this identity or an extra's base."""
        exact_dependencies = self.exact_dependencies
        if exact_dependencies is None:
            return False

        for parent in parents:
            for child in exact_dependencies(parent):
                if child == candidate:
                    return True

                # An extra constrains only its own base artifact.
                if (
                    child.package != child.base
                    and self.catalogue.base_candidate(child) == candidate
                ):
                    return True
        return False

    def _has_live_alternative(self, base: str, allowed: RangeType) -> bool:
        """Include discovered exact sources when deciding whether to search."""
        catalogue = self.catalogue
        return any(
            not choice.yanked and catalogue.range_contains(choice, allowed)
            for choice in self.exact_files.get(base, ())
        ) or any(not choice.yanked for choice in catalogue.ordered(base, allowed))

    def check(
        self,
        candidate: CandidateType,
        selected: Mapping[str, CandidateType],
        scope: AdmissionScope[CandidateType],
        *,
        known_live_source: Callable[[str], bool] | None = None,
    ) -> AdmissionStatus:
        """Request non-yanked alternatives before preparing yanked metadata."""
        if not candidate.yanked:
            return AdmissionStatus.ALLOWED

        parents = self.parents(candidate, selected)
        allowed = self.fixed_range(candidate, parents)
        if not self.catalogue.range_contains(candidate, allowed):
            return AdmissionStatus.IMPOSSIBLE

        base = candidate.base
        exact_parent = self._has_exact_parent(candidate, parents)
        if (
            not exact_parent
            and not self.discover_unseen
            and not self._has_live_alternative(base, allowed)
            and (known_live_source is None or not known_live_source(base))
        ):
            # A cached file can survive a failed listing of its alternatives.
            return (
                AdmissionStatus.INCOMPLETE
                if base in self.catalogue.missing_listings
                else AdmissionStatus.ALLOWED
            )

        live = (
            scope.live
            | {base}
            | {value.base for value in selected.values() if not value.yanked}
        )
        query = AdmissionScope(parents, frozenset(live), base)

        # Append-only fact counts identify the revision behind each proof.
        outcome = self.outcomes.get(query)
        if outcome is AdmissionStatus.INCOMPLETE:
            if not self.refresh_incomplete or self.incomplete_facts.get(query) == len(
                self.catalogue.facts
            ):
                return outcome

            outcome = None
        if outcome is None:
            if not scope.live < query.live:
                message = "live admission analysis is incomplete: cyclic query"
                raise ResolutionInvariantError(message)

            raise _ProofRequestError(self, query)

        context = (scope, frozenset(selected.values()))
        if context in self.refuted:
            return AdmissionStatus.IMPOSSIBLE
        if self.possible.get(context) != len(self.catalogue.facts):
            raise _ProofRequestError(self, context)

        return AdmissionStatus.ALLOWED

    def run(
        self,
        callback: Callable[[AdmissionScope[CandidateType]], dict[str, CandidateType]],
    ) -> dict[str, CandidateType]:
        """Retry scopes after failed proofs and return a complete solution."""
        # Only original pins survive changes to the selected parents. Keep
        # their matches across retries, never across independent searches.
        self._input_matches = {}
        try:
            return self._run_scopes(callback)
        finally:
            self._input_matches = None
            self._input_by_project = None

    def _run_scopes(
        self,
        callback: Callable[[AdmissionScope[CandidateType]], dict[str, CandidateType]],
    ) -> dict[str, CandidateType]:
        stack = [AdmissionScope[CandidateType]()]
        while True:
            self.require_remaining_rounds()

            scope = stack[-1]
            # Unwind the callback before a prerequisite consumes the shared budget.
            try:
                selected = callback(scope)
            except _SuspendSearchError as request:
                if not _requested_by(request, self):
                    raise

                request.resume(stack)
            except ResolutionTerminatedError:
                raise
            except ResolutionError as exc:
                if len(stack) == 1:
                    raise

                self.record_failure(scope, exc)
                stack.pop()
            else:
                if scope.target and not any(
                    value.base == scope.target for value in selected.values()
                ):
                    message = (
                        "live admission analysis is incomplete: target disappeared"
                    )
                    raise ResolutionInvariantError(message)

                return selected

    def record_failure(
        self, scope: AdmissionScope[CandidateType], error: ResolutionError
    ) -> None:
        """Retain a failed scope and the metadata revision supporting its result."""
        incomplete = isinstance(error, IncompleteAdmissionError)
        self.outcomes[scope] = (
            AdmissionStatus.INCOMPLETE if incomplete else AdmissionStatus.IMPOSSIBLE
        )
        if incomplete:
            self.incomplete_facts[scope] = len(self.catalogue.facts)

    def _selected_data(
        self, package: str, selected: Mapping[str, CandidateType]
    ) -> tuple[CandidateType, DependencyMetadata[RangeType, PinnedRequirementType]]:
        """Return the chosen candidate and the dependency facts supporting its proof."""
        if package not in selected:
            message = (
                f"cannot explain yanked admission: no selected candidate for {package}"
            )
            raise ResolutionInvariantError(message)

        candidate = selected[package]
        data = self.catalogue.facts.get(candidate)
        if data is None:
            message = f"cannot explain yanked admission: missing metadata for {package}"
            raise ResolutionInvariantError(message)

        return candidate, data

    def explain(
        self, selected: Mapping[str, CandidateType]
    ) -> dict[str, tuple[str, ...]]:
        """Find an allowing input or dependency pin for each selected yank."""
        declarations: dict[str, list[tuple[PinnedRequirementType, str]]] = {}
        for requirement in self.input_pins:
            declarations.setdefault(self.catalogue.pin_project(requirement), []).append(
                (requirement, f"input pin {requirement}")
            )

        pending = deque(self.roots)
        demanded = set(self.roots)
        expanded: set[str] = set()
        waiting: dict[str, set[str]] = {}
        sources: dict[str, tuple[str, ...]] = {}

        while pending:
            package = pending.popleft()
            candidate, data = self._selected_data(package, selected)
            base = candidate.base

            # An unadmitted yanked parent cannot supply pins to its children.
            if candidate.yanked:
                source = next(
                    (
                        text
                        for requirement, text in declarations.get(base, ())
                        if self.catalogue.pin_allows(requirement, candidate)
                    ),
                    None,
                )
                if source is None:
                    waiting.setdefault(base, set()).add(package)
                    continue

                sources.setdefault(base, (source,))

            expanded.add(package)
            for child in dependency_names(package, base, data.dependencies):
                if child not in demanded:
                    demanded.add(child)
                    pending.append(child)

            for requirement in data.pins:
                base = self.catalogue.pin_project(requirement)
                name = candidate.package
                label = candidate.label
                text = f"{name}=={label} requires {requirement}"
                declarations.setdefault(base, []).append((requirement, text))
                pending.extend(sorted(waiting.pop(base, ())))

        if expanded != set(selected):
            message = "cannot explain yanked admission: selection is not rooted"
            raise ResolutionInvariantError(message)

        return sources

    def check_context(self, context: _Context[CandidateType]) -> None:
        """Check for known conflicts after the requesting solver unwinds."""
        provider = _KnownFacts(
            self.catalogue,
            self.constraints,
            context,
            exact_dependencies=self.exact_dependencies,
            extend_exact_listings=self.extend_exact_listings,
        )
        solver: Resolver[str, int] = Resolver(
            provider, range_type=CandidateTokenRange, max_iterations=self.remaining
        )
        refuted = False
        try:
            roots = {
                name: provider.encode(name, allowed)
                for name, allowed in self.roots.items()
            }
            solver.resolve(roots)
        except UnavailableMetadataError:
            # An unfinished file domain cannot refute this selected context.
            pass
        except ResolutionTerminatedError:
            raise
        except ResolutionError as exc:
            if exc.incompatibility is None:
                message = "live admission analysis is incomplete: context check stopped"
                raise IncompleteAdmissionError(message) from exc

            refuted = True
        finally:
            self.record_solver_stats(solver.stats)
            self.spend(solver.stats.rounds)

        if refuted:
            self.refuted.add(context)
        else:
            self.possible[context] = len(self.catalogue.facts)


def encode_dependencies(
    candidate: CandidateType,
    dependencies: Mapping[str, RangeType],
    exact_dependencies: Callable[[CandidateType], Sequence[CandidateType]] | None,
    encode_range: Callable[[str, RangeType], Range[int]],
    encode_candidate: Callable[[CandidateType, RangeType], Range[int]],
) -> dict[str, Range[int]]:
    """Refine prepared dependency edges with conjunctive candidate identities."""
    exact: dict[str, Range[int]] = {}
    if exact_dependencies is not None:
        for child in exact_dependencies(candidate):
            package = child.package
            if package not in dependencies:
                message = f"Exact candidate {child!r} has no prepared dependency edge"
                raise ResolutionInvariantError(message)

            # Different identities are simultaneous requirements, even at one version.
            encoded = encode_candidate(child, dependencies[package])
            exact[package] = exact.get(package, Range[int].full()) & encoded

    return {
        package: exact[package] if package in exact else encode_range(package, allowed)
        for package, allowed in dependencies.items()
    }


class _KnownFacts(
    BaseProvider[str, int], Generic[CandidateType, RangeType, PinnedRequirementType]
):
    """Keep selected candidates fixed and leave unread dependencies unconstrained."""

    def __init__(
        self,
        catalogue: AdmissionCatalogue[CandidateType, RangeType, PinnedRequirementType],
        constraints: Mapping[str, RangeType],
        context: _Context[CandidateType],
        *,
        exact_dependencies: Callable[[CandidateType], Sequence[CandidateType]]
        | None = None,
        extend_exact_listings: bool = False,
    ) -> None:
        self.catalogue = catalogue
        self.constraints = constraints
        self.exact_dependencies = exact_dependencies
        self.extend_exact_listings = extend_exact_listings

        scope, selected = context
        self.fixed = {value.package: value for value in scope.fixed}
        self.fixed.update((value.package, value) for value in selected)
        self.live = scope.live

        # Unread metadata stays unconstrained throughout this proof snapshot.
        self.facts = dict(catalogue.facts)

        self.items: dict[int, CandidateType] = {}
        self.identities: dict[CandidateType, int] = {}
        self._exact_cells: dict[RangeProtocol[int], int] = {}
        self._ordinary_packages: set[str] = set()
        self._exact_files: dict[str, dict[CandidateType, None]] = {}

    def identify(self, candidate: CandidateType) -> int:
        token = self.identities.get(candidate)
        if token is None:
            token = len(self.items) + 1
            self.items[token] = candidate
            self.identities[candidate] = token
            if self.exact_dependencies is not None:
                self._exact_cells[CandidateTokenRange.singleton(token)] = token
        return token

    def choices(self, package: str, allowed: RangeType) -> list[CandidateType]:
        candidates = self.catalogue.ordered(
            package,
            self.catalogue.intersect_ranges(
                allowed, self.constraints.get(package, self.catalogue.full_range())
            ),
        )

        if package in self.catalogue.missing_listings:
            raise UnavailableMetadataError(package)

        return [candidate for candidate in candidates if self.eligible(candidate)]

    def eligible(self, candidate: CandidateType) -> bool:
        """Keep frozen choices, live restrictions and known metadata rejections."""
        package = candidate.package
        return (
            self.fixed.get(package, candidate) == candidate
            and not (candidate.yanked and candidate.base in self.live)
            and (candidate not in self.facts or self.facts[candidate] is not None)
        )

    def encode_candidate(
        self, candidate: CandidateType, allowed: RangeType
    ) -> Range[int]:
        """Encode one known identity while retaining frozen proof restrictions."""
        package = candidate.package
        allowed = self.catalogue.intersect_ranges(
            allowed, self.constraints.get(package, self.catalogue.full_range())
        )
        if not self.eligible(candidate) or not self.catalogue.range_contains(
            candidate, allowed
        ):
            return Range[int].empty()

        if self.extend_exact_listings and package not in self.fixed:
            exact = self._exact_files.setdefault(package, {})
            if candidate not in exact:
                if package in self._ordinary_packages:
                    # Earlier bounds could not encode this file. The complete
                    # query can expand its catalogue and search again.
                    raise UnavailableMetadataError(package)

                exact[candidate] = None

        token = self.identify(candidate)
        cell = CandidateTokenRange.singleton(token)
        if self.exact_dependencies is None:
            # An extra can name its base file without an exact-edge callback.
            self._exact_cells[cell] = token

        return cell

    def singleton_token(self, package: str, allowed: RangeProtocol[int]) -> int | None:
        """Recognize a registered exact domain without consulting the catalogue."""
        token = self._exact_cells.get(allowed)
        return (
            token
            if token is not None and self.items[token].package == package
            else None
        )

    def encode(self, package: str, allowed: RangeType) -> Range[int]:
        if self.extend_exact_listings:
            fixed = self.fixed.get(package)
            if fixed is not None:
                return self.encode_candidate(fixed, allowed)

            # Leave unread sources unconstrained, just like unread dependencies.
            self._ordinary_packages.add(package)
            domain = CandidateTokenRange.singleton(UNLISTED_FILE_TOKEN)
            for candidate in self._exact_files.get(package, ()):
                domain |= self.encode_candidate(candidate, allowed)
            return domain

        return CandidateTokenRange.from_versions(
            self.identify(candidate) for candidate in self.choices(package, allowed)
        )

    def prioritize(
        self,
        package: str,
        version_range: RangeProtocol[int],
        conflict_counts: Mapping[str, int],
        culprit_counts: Mapping[str, int] | None = None,
    ) -> int:
        del conflict_counts, culprit_counts
        if (
            self.extend_exact_listings and UNLISTED_FILE_TOKEN in version_range
        ) or self.singleton_token(package, version_range) is not None:
            return 1

        return len(self.catalogue.choices(package))

    def choose_version(
        self, package: str, version_range: RangeProtocol[int]
    ) -> int | None:
        if self.extend_exact_listings and UNLISTED_FILE_TOKEN in version_range:
            return UNLISTED_FILE_TOKEN

        token = self.singleton_token(package, version_range)
        if token is not None:
            # Registration already applied this frozen proof's restrictions.
            return token

        return next(
            (
                self.identify(value)
                for value in self.choices(package, self.catalogue.full_range())
                if self.identify(value) in version_range
            ),
            None,
        )

    def has_satisfying_version(
        self, package: str, version_range: RangeProtocol[int]
    ) -> bool:
        return self.choose_version(package, version_range) is not None

    def widen_decision(self, package: str, version: int) -> None:
        del package, version

    def get_dependencies(self, package: str, version: int) -> dict[str, Range[int]]:
        if version == UNLISTED_FILE_TOKEN:
            return {}

        candidate = self.items[version]
        data = self.facts.get(candidate)
        result = (
            {}
            if data is None
            else encode_dependencies(
                candidate,
                data.dependencies,
                self.exact_dependencies,
                self.encode,
                self.encode_candidate,
            )
        )

        # Extra metadata belongs to exactly the same base artifact.
        base = self.catalogue.base_name(package)
        if base != package:
            underlying = self.catalogue.base_candidate(candidate)
            result[base] = result.get(base, Range[int].full()) & self.encode_candidate(
                underlying, self.catalogue.full_range()
            )
        return result
