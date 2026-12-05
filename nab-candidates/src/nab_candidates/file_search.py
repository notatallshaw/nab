"""Enforce grounded candidate admission using shared PubGrub proxy packages."""

from __future__ import annotations

from collections import deque
from collections.abc import Hashable
from typing import TYPE_CHECKING, Final, Generic, Protocol, TypeVar

from nab_resolver.errors import (
    ResolutionError,
    ResolutionInvariantError,
    ResolutionTerminatedError,
)
from nab_resolver.priority import compute_tier
from nab_resolver.ranges import Range
from nab_resolver.resolver import BaseProvider, Resolver
from nab_resolver.root import ROOT
from nab_resolver.types import Incompatibility, IncompatibilityCause, Term

from ._compat import override
from .admission import (
    AdmissionCatalogue,
    AdmissionScope,
    AdmissionStatus,
    CandidateType,
    DependencyMetadata,
    IncompleteAdmissionError,
    PinnedRequirementType,
    RangeType,
    YankAdmissionSearch,
    dependency_names,
    encode_dependencies,
)
from .records import HashableRecord

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence
    from collections.abc import Set as AbstractSet

    from nab_resolver.resolver import ResolverProvider
    from nab_resolver.types import RangeProtocol

__all__ = [
    "CandidateCatalogue",
    "CatalogueAdmission",
    "FileMetadataKey",
    "FileSearchKey",
    "FileSearchProvider",
    "YankAdmissionKey",
]

ProjectedVersionType = TypeVar("ProjectedVersionType", bound=Hashable)
ClausePackageType = TypeVar("ClausePackageType", bound=Hashable)


class CandidateCatalogue(
    AdmissionCatalogue[CandidateType, RangeType, PinnedRequirementType],
    Protocol[CandidateType, RangeType, PinnedRequirementType],
):
    """An admission catalogue that can prepare a selected candidate's metadata."""

    @property
    def unavailable(self) -> AbstractSet[CandidateType]:
        """Candidate metadata whose absence has not been established."""
        ...

    @property
    def unavailable_reason(self) -> str:
        """Describe the latest listing or metadata uncertainty."""
        ...

    def prepare(
        self, candidate: CandidateType
    ) -> DependencyMetadata[RangeType, PinnedRequirementType] | None:
        """Prepare metadata only after the provider has established admission."""
        ...

    def allows_metadata_lookahead(self, candidate: CandidateType) -> bool:
        """Whether release lookahead may prepare metadata before a decision."""
        ...


class CatalogueAdmission(
    YankAdmissionSearch[CandidateType, RangeType, PinnedRequirementType]
):
    """Check non-yanked alternatives using the same catalogue for each query."""

    def __init__(
        self,
        catalogue: CandidateCatalogue[CandidateType, RangeType, PinnedRequirementType],
        roots: Mapping[str, RangeType],
        input_pins: Sequence[PinnedRequirementType],
        constraints: Mapping[str, RangeType],
        *,
        max_steps: int = 100_000,
        refresh_incomplete: bool = False,
        exact_dependencies: Callable[[CandidateType], Sequence[CandidateType]]
        | None = None,
    ) -> None:
        """Share the catalogue and the solver round limit across queries."""
        super().__init__(
            roots,
            input_pins,
            constraints,
            max_steps=max_steps,
            refresh_incomplete=refresh_incomplete,
            exact_dependencies=exact_dependencies,
        )
        self._catalogue = catalogue

    @property
    @override
    def catalogue(
        self,
    ) -> CandidateCatalogue[CandidateType, RangeType, PinnedRequirementType]:
        """Return the catalogue whose immutable facts the search shares."""
        return self._catalogue

    def new_resolver(
        self, provider: ResolverProvider[FileSearchKey, int], limit: int
    ) -> Resolver[FileSearchKey, int]:
        """Refresh deferred queries only when this snapshot gains a real fact."""
        return Resolver(
            provider,
            max_iterations=limit,
            availability_generation=lambda: len(self.catalogue.facts),
        )


class YankAdmissionKey(HashableRecord):
    """Choose selected parents that permit a yanked candidate."""

    __slots__ = __match_args__ = ("candidate",)

    candidate: Final[int]

    def __init__(self, candidate: int) -> None:
        """Retain the selected candidate identifier."""
        self.candidate = candidate

    @override
    def _comparison_values(self) -> tuple[object, ...]:
        """Return fixed identity fields, honoring subclass comparison declarations."""
        if type(self) is not YankAdmissionKey:
            return super()._comparison_values()

        return (self.candidate,)


class FileMetadataKey(HashableRecord):
    """Expose a candidate's dependencies after establishing permission."""

    __slots__ = ("_hash", "candidate")
    __match_args__ = ("candidate",)

    candidate: Final[int]
    _hash: Final[int]

    def __init__(self, candidate: int) -> None:
        """Retain the selected candidate identifier."""
        self.candidate = candidate
        # Propagation repeatedly hashes the same metadata key.
        self._hash = hash((candidate,))

    @override
    def __hash__(self) -> int:
        """Hash the candidate tuple, retaining subclass comparison overrides."""
        if type(self) is not FileMetadataKey:
            return super().__hash__()

        return self._hash

    @override
    def _comparison_values(self) -> tuple[object, ...]:
        """Return fixed identity fields, honoring subclass comparison declarations."""
        if type(self) is not FileMetadataKey:
            return super()._comparison_values()

        return (self.candidate,)


FileSearchKey = str | YankAdmissionKey | FileMetadataKey
Support = frozenset[int]


def _incomplete_query(detail: str) -> IncompleteAdmissionError:
    """Keep the reason a query stopped without a usable proof."""
    message = "yanked dependency resolution is incomplete"
    if detail:
        message += f": {detail}"
    return IncompleteAdmissionError(message)


class FileSearchProvider(
    BaseProvider[FileSearchKey, int],
    Generic[CandidateType, RangeType, PinnedRequirementType],
):
    """Choose compatible candidates and check the pins that permit yanked files."""

    _full_integer_range: Range[int] = Range.full()
    _metadata_version: Range[int] = Range.singleton(0)

    def __init__(
        self,
        admission: CatalogueAdmission[CandidateType, RangeType, PinnedRequirementType],
        *,
        scope: AdmissionScope[CandidateType] | None = None,
        metadata_is_admitted: Callable[
            [CandidateType, Mapping[str, CandidateType]], bool
        ]
        | None = None,
        query_is_complete: Callable[[AdmissionScope[CandidateType]], bool]
        | None = None,
        resolver_factory: Callable[
            [ResolverProvider[FileSearchKey, int], int], Resolver[FileSearchKey, int]
        ]
        | None = None,
        preferred_candidate: Callable[[str], CandidateType | None] | None = None,
        on_candidate_considered: Callable[[CandidateType], None] | None = None,
    ) -> None:
        """Configure the metadata checks and candidate preferences for this query."""
        self._admission = admission
        self._bound_catalogue = admission.catalogue
        self._token_ranges: type[Range[int]] = Range
        self.roots = admission.roots
        self.constraints = admission.constraints
        self.input_pins = admission.input_pins

        self.scope: AdmissionScope[CandidateType] = (
            AdmissionScope() if scope is None else scope
        )
        self.fixed: dict[str, CandidateType] = {
            candidate.package: candidate for candidate in self.scope.fixed
        }

        self.items: dict[int, CandidateType] = {}
        self.identities: dict[CandidateType, int] = {}
        self.package_tokens: dict[str, list[int]] = {}
        self._metadata_dependencies: dict[int, dict[FileSearchKey, Range[int]]] = {}
        self._order_prefixes: dict[
            tuple[str, bool], tuple[tuple[CandidateType, ...], int, int, int]
        ] = {}
        self._dependency_ranges: dict[str, dict[int, RangeType]] = {}
        self.proofs: dict[YankAdmissionKey, dict[Support, int]] = {}
        self.supports: dict[int, Support] = {}
        self._grounded_choices: dict[str, int] | None = None
        self._grounded_revision: int | None = None
        self.decisions: Mapping[FileSearchKey, int] = {}
        self.positive: Mapping[FileSearchKey, RangeProtocol[int]] = {}
        self.pending: list[Incompatibility[FileSearchKey, int]] = []
        self.incomplete = False
        self.stats = admission.stats

        self._metadata_is_admitted = metadata_is_admitted
        self._query_is_complete = query_is_complete
        self.resolver_factory = resolver_factory
        self.preferred_candidate = preferred_candidate
        self.on_candidate_considered = on_candidate_considered

    @property
    def admission(
        self,
    ) -> CatalogueAdmission[CandidateType, RangeType, PinnedRequirementType]:
        """The search retaining outcomes and the round budget for this query."""
        return self._admission

    @property
    def catalogue(
        self,
    ) -> CandidateCatalogue[CandidateType, RangeType, PinnedRequirementType]:
        """The candidate and metadata snapshot shared by this query."""
        return self._bound_catalogue

    @staticmethod
    def from_catalogue(  # noqa: PLR0913 - preserve independent catalogue callbacks
        catalogue: CandidateCatalogue[CandidateType, RangeType, PinnedRequirementType],
        roots: Mapping[str, RangeType],
        input_pins: Sequence[PinnedRequirementType],
        constraints: Mapping[str, RangeType],
        *,
        refresh_incomplete: bool = False,
        metadata_is_admitted: Callable[
            [CandidateType, Mapping[str, CandidateType]], bool
        ]
        | None = None,
        query_is_complete: Callable[[AdmissionScope[CandidateType]], bool]
        | None = None,
        resolver_factory: Callable[
            [ResolverProvider[FileSearchKey, int], int], Resolver[FileSearchKey, int]
        ]
        | None = None,
        on_candidate_considered: Callable[[CandidateType], None] | None = None,
        exact_dependencies: Callable[[CandidateType], Sequence[CandidateType]]
        | None = None,
    ) -> FileSearchProvider[CandidateType, RangeType, PinnedRequirementType]:
        """Own the default admission search and its cumulative query lifetime."""
        admission = CatalogueAdmission(
            catalogue,
            roots,
            input_pins,
            constraints,
            refresh_incomplete=refresh_incomplete,
            exact_dependencies=exact_dependencies,
        )

        return FileSearchProvider(
            admission,
            metadata_is_admitted=metadata_is_admitted,
            query_is_complete=query_is_complete,
            resolver_factory=resolver_factory,
            on_candidate_considered=on_candidate_considered,
        )

    def prepared_data(
        self, token: int
    ) -> DependencyMetadata[RangeType, PinnedRequirementType]:
        """Return the prepared facts required by a selected metadata proxy."""
        candidate = self.items[token]
        data = self.catalogue.facts.get(candidate)
        if data is None:
            msg = f"Selected candidate {candidate!r} has no prepared metadata"
            raise ResolutionInvariantError(msg)
        return data

    def empty_requirements(
        self, clause: Incompatibility[FileSearchKey, int]
    ) -> Iterator[tuple[str, RangeType]]:
        """Recover original requirements whose encoded candidate domains are empty."""
        if clause.cause not in {
            IncompatibilityCause.ROOT,
            IncompatibilityCause.DEPENDENCY,
        }:
            return

        parent = clause.terms[0].package
        for term in clause.terms[1:]:
            if not isinstance(term.package, str) or not term.constraint.is_empty:
                continue

            if isinstance(parent, FileMetadataKey):
                data = self.prepared_data(parent.candidate)
                allowed = data.dependencies[term.package]
            else:
                allowed = self.roots[term.package]
            yield (
                term.package,
                self.catalogue.intersect_ranges(
                    allowed,
                    self.constraints.get(term.package, self.catalogue.full_range()),
                ),
            )

    def project_requirements(
        self,
        derivation: Incompatibility[ClausePackageType, int] | None,
        *,
        version_of: Callable[[CandidateType], ProjectedVersionType],
        range_type: type[RangeProtocol[ProjectedVersionType]],
        left_first: bool = True,
    ) -> list[Incompatibility[object, ProjectedVersionType]]:
        """Recover the original package version requirements from a conflict."""
        # Only error reporting walks clauses outside the solver.
        from nab_resolver.proofs import external_clauses  # noqa: PLC0415

        projected: list[Incompatibility[object, ProjectedVersionType]] = []
        for clause in external_clauses(derivation, left_first=left_first):
            if clause.cause not in {
                IncompatibilityCause.ROOT,
                IncompatibilityCause.DEPENDENCY,
            }:
                continue

            terms: list[Term[object, ProjectedVersionType]] = []
            for term in clause.terms:
                # Solver-root terms share the proof with encoded catalogue packages.
                package: object = term.package
                if isinstance(package, FileMetadataKey):
                    candidate = self.items[package.candidate]
                    named: object = candidate.package
                    allowed = range_type.singleton(version_of(candidate))
                elif isinstance(package, str):
                    named = package
                    allowed = range_type.empty()
                    for token, candidate in self.items.items():
                        if candidate.package == package and token in term.constraint:
                            allowed |= range_type.singleton(version_of(candidate))
                elif package is ROOT:
                    named = ROOT
                    allowed = range_type.full()
                else:
                    break
                terms.append(Term(named, allowed, positive=term.is_positive()))
            else:
                if terms:
                    projected.append(Incompatibility(terms, cause=clause.cause))
        return projected

    def identify(self, candidate: CandidateType) -> int:
        """Assign a stable identity without relying on the size of the catalogue."""
        token = self.identities.get(candidate)
        if token is None:
            token = len(self.items) + 1
            self.identities[candidate] = token
            self.items[token] = candidate
            package = candidate.package
            self.package_tokens.setdefault(package, []).append(token)
        return token

    def encode_range(self, package: str, allowed: RangeType) -> Range[int]:
        """Translate a version constraint into distinct candidate choices."""
        self.catalogue.choices(package)
        if package in self.catalogue.missing_listings:
            self.incomplete = True
        allowed = self.catalogue.intersect_ranges(
            allowed, self.constraints.get(package, self.catalogue.full_range())
        )
        return Range[int].from_versions(
            self.identify(candidate)
            for candidate in self.catalogue.ordered(package, allowed)
            if self.eligible(candidate)
        )

    def encode_candidate(
        self, candidate: CandidateType, allowed: RangeType
    ) -> Range[int]:
        """Encode a known exact identity while retaining scope and input bounds."""
        package = candidate.package
        allowed = self.catalogue.intersect_ranges(
            allowed, self.constraints.get(package, self.catalogue.full_range())
        )
        if not self.eligible(candidate) or not self.catalogue.range_contains(
            candidate, allowed
        ):
            return Range[int].empty()

        return Range[int].singleton(self.identify(candidate))

    def receive_decision_scan_hint(
        self,
        positive_ranges: Mapping[FileSearchKey, RangeProtocol[int]],
        decisions: Mapping[FileSearchKey, int],
    ) -> None:
        """Refresh permission and readiness after propagation or backtracking."""
        self.decisions = decisions
        self.positive = positive_ranges
        choices = {
            name: token for name, token in decisions.items() if isinstance(name, str)
        }
        revision = len(self.catalogue.facts)
        if choices == self._grounded_choices and revision == self._grounded_revision:
            return
        if any(self.items[token].yanked for token in choices.values()):
            self.supports = self.ground()
        else:
            self.supports = self._ground_live()
        self._grounded_choices = choices
        self._grounded_revision = revision
        for token, support in self.supports.items():
            if self.items[token].yanked:
                proofs = self.proofs.setdefault(YankAdmissionKey(token), {})
                if support not in proofs:
                    proofs[support] = len(proofs) + 1

    def ground(self) -> dict[int, Support]:
        """Derive permission from input pins and already-permitted parents."""
        demand: dict[str, Support] = {name: frozenset() for name in self.roots}
        pins: list[tuple[PinnedRequirementType, Support]] = [
            (req, frozenset()) for req in self.input_pins
        ]
        admitted: dict[int, Support] = {}
        expanded: set[int] = set()
        while True:
            changed = False
            for package, demand_support in tuple(demand.items()):
                token = self.decisions.get(package)
                if token is None:
                    continue
                candidate = self.items[token]
                if token not in admitted:
                    support = self.admission_support(candidate, demand_support, pins)
                    if support is None:
                        continue
                    admitted[token] = support
                    changed = True

                data = self.catalogue.facts.get(candidate)
                if token in expanded or data is None:
                    continue
                expanded.add(token)
                support = admitted[token] | {token}

                base = candidate.base
                for child in dependency_names(package, base, data.dependencies):
                    if child not in demand:
                        demand[child] = support
                        changed = True
                pins.extend((req, support) for req in data.pins)
                changed |= bool(data.pins)

            if not changed:
                return admitted

    def _ground_live(self) -> dict[int, Support]:
        """Find rooted support when every selected candidate is live."""
        demand: dict[str, Support] = {name: frozenset() for name in self.roots}
        pending = deque(self.roots)
        admitted: dict[int, Support] = {}
        while pending:
            package = pending.popleft()
            token = self.decisions.get(package)
            if token is None or token in admitted:
                continue
            admitted[token] = demand[package]
            candidate = self.items[token]
            data = self.catalogue.facts.get(candidate)
            if data is None:
                continue

            support = admitted[token] | {token}
            base = candidate.base
            for child in dependency_names(package, base, data.dependencies):
                if child not in demand:
                    demand[child] = support
                    pending.append(child)
        return admitted

    def admission_support(
        self,
        candidate: CandidateType,
        demand: Support,
        pins: Sequence[tuple[PinnedRequirementType, Support]],
    ) -> Support | None:
        """Combine the parents requiring a candidate with those supplying its pin."""
        if not candidate.yanked:
            return demand

        for requirement, support in pins:
            if self.catalogue.pin_allows(requirement, candidate):
                return demand | support
        return None

    @override
    def begin_decision_scan(self) -> Callable[[FileSearchKey], bool]:
        """Permission readiness can change when another package is decided."""
        return lambda _package: True

    @override
    def is_ready(self, package: FileSearchKey) -> bool:
        """Wait for an exact-pin reason before preparing yanked metadata."""
        if isinstance(package, FileMetadataKey):
            return package.candidate in self.supports
        if isinstance(package, YankAdmissionKey):
            allowed = self.positive.get(package, self._full_integer_range)
            return any(v in allowed for v in self.proofs.get(package, {}).values())
        return True

    def prioritize(
        self,
        package: FileSearchKey,
        version_range: RangeProtocol[int],
        conflict_counts: Mapping[FileSearchKey, int],
        culprit_counts: Mapping[FileSearchKey, int] | None = None,
    ) -> tuple[int, ...]:
        """Propagate live metadata, then rank forced and preferred package choices."""
        if isinstance(package, str):
            # Restarts must revise real-package order while permission stays lazy.
            tier = compute_tier(
                package,
                conflict_counts.get(package, 0),
                0 if culprit_counts is None else culprit_counts.get(package, 0),
                culprit_counts,
            )
            token = self._preferred_token(package)
            preferred_rank = int(token is None or token not in version_range)
            return (
                0,
                tier,
                self._matching_count(package, version_range),
                preferred_rank,
            )
        if isinstance(package, FileMetadataKey):
            return (-1, 0, 0, 0)
        return (2, 0, 0, 0)

    def _matching_count(self, package: str, allowed: RangeProtocol[int]) -> int:
        """Count up to two identities; priority only distinguishes forced domains."""
        tokens = self.package_tokens.get(package, ())
        if isinstance(allowed, Range) and type(allowed) is Range:
            return allowed.count_sorted_members(tokens, limit=2)

        count = 0
        for token in tokens:
            if token in allowed:
                count += 1
                if count == 2:  # noqa: PLR2004 - priority caps the count here
                    break

        return count

    def _preferred_token(self, package: str) -> int | None:
        """Look up the preferred candidate's token without reading its metadata."""
        preferred = (
            None
            if self.preferred_candidate is None
            else self.preferred_candidate(package)
        )
        return None if preferred is None else self.identities.get(preferred)

    def block_context(self, package: FileSearchKey) -> None:
        """Reject selected choices without excluding a candidate globally."""
        terms: list[Term[FileSearchKey, int]] = [
            Term(package, self._full_integer_range, positive=True)
        ]
        terms.extend(
            Term(name, self._token_ranges.singleton(value), positive=True)
            for name, value in self.decisions.items()
            if isinstance(name, str)
        )
        self.pending.append(
            Incompatibility(terms, cause=IncompatibilityCause.NO_VERSIONS)
        )

    @override
    def consume_pending_clauses(self) -> list[Incompatibility[FileSearchKey, int]]:
        """Return incompatibilities that depend on the selected candidates."""
        pending = self.pending
        self.pending = []
        return pending

    def eligible(self, candidate: CandidateType) -> bool:
        """Apply this check's parent versions and non-yanked restrictions."""
        if candidate.base in self.scope.live and candidate.yanked:
            return False

        return self.fixed.get(candidate.package, candidate) == candidate

    def choose_version(
        self, package: FileSearchKey, version_range: RangeProtocol[int]
    ) -> int | None:
        """Choose a candidate or explain why its current context cannot proceed."""
        if not self.is_ready(package):
            self.block_context(package)
            return None
        if isinstance(package, str):
            # Cached dependencies need incompatibilities before excluding candidates.
            token = self.candidate_token(package, version_range)
            # Choice probes can repeat before metadata is prepared.
            if token is not None and self.on_candidate_considered is not None:
                self.on_candidate_considered(self.items[token])
            return token
        if isinstance(package, YankAdmissionKey):
            return next(
                (
                    v
                    for v in self.proofs.get(package, {}).values()
                    if v in version_range
                ),
                None,
            )
        return self.prepare_candidate(package, version_range)

    def _exact_token(self, package: str, allowed: RangeProtocol[int]) -> int | None:
        """Find a registered token when the query permits only that identity."""
        tokens = self.package_tokens.get(package, ())
        if isinstance(allowed, Range) and type(allowed) is Range:
            token = allowed.single_version()
            if token is None or type(token) is int:
                candidate = self.items.get(token) if token is not None else None
                return (
                    token
                    if candidate is not None and candidate.package == package
                    else None
                )

        # An alternative range can define equality with the solver's point ranges.
        return next(
            (token for token in tokens if allowed == Range.singleton(token)), None
        )

    def candidate_token(
        self, package: str, version_range: RangeProtocol[int]
    ) -> int | None:
        """Choose an identity without listing an already registered exact domain."""
        allowed = self.constraints.get(package, self.catalogue.full_range())
        token = self._exact_token(package, version_range)
        if token is not None:
            candidate = self.items[token]
            if (
                candidate in self.catalogue.facts
                and self.catalogue.facts[candidate] is None
            ):
                self._reject_candidates(package, [token])
                return None

            return (
                token
                if self.eligible(candidate)
                and self.catalogue.range_contains(candidate, allowed)
                else None
            )

        rejected: list[int] = []
        chosen: int | None = None
        for candidate in self._ordered_candidates(package, allowed, version_range):
            if not self.eligible(candidate):
                continue
            token = self.identify(candidate)
            if token not in version_range:
                continue
            if (
                candidate in self.catalogue.facts
                and self.catalogue.facts[candidate] is None
            ):
                rejected.append(token)
                continue
            chosen = token
            break
        if rejected:
            self._reject_candidates(package, rejected)
        return chosen

    def _ordered_candidates(
        self,
        package: str,
        constraint: RangeType,
        version_range: RangeProtocol[int],
    ) -> Iterator[CandidateType]:
        """Rank eligible identities using the requirements active on this trail."""
        catalogue = self.catalogue
        required = constraint
        root = self.roots.get(package)
        if root is not None:
            required = catalogue.intersect_ranges(required, root)

        for token, allowed in self._dependency_ranges.get(package, {}).items():
            if FileMetadataKey(token) in self.decisions:
                required = catalogue.intersect_ranges(required, allowed)

        # The token range owns eligibility. These ranges only rank its choices.
        if required != constraint:
            yield from self.scan_order(package, required, version_range, primary=True)
        yield from self.scan_order(package, constraint, version_range, primary=False)

    def scan_order(
        self,
        package: str,
        allowed: RangeType,
        version_range: RangeProtocol[int],
        *,
        primary: bool,
    ) -> Iterator[CandidateType]:
        """Reuse a stable order's prefix while its identities remain excluded."""
        ordered = self.catalogue.ordered(package, allowed)
        if (
            type(ordered) is not tuple
            or len(ordered) < 2  # noqa: PLR2004 - singleton orders need no prefix
            or not isinstance(version_range, Range)
            or type(version_range) is not Range
        ):
            yield from ordered
            return

        key = package, primary
        cached = self._order_prefixes.get(key)
        offset = 0
        lower = upper = None
        if cached is not None and cached[0] is ordered:
            _, end, first, last = cached
            # Checking the span can conservatively restart the scan after a
            # backtrack or when another requirement changes the token domain.
            if version_range.is_disjoint(Range.between(first, last + 1)):
                offset, lower, upper = end, first, last

        start = offset
        while offset < len(ordered):
            candidate = ordered[offset]
            token = self.identities.get(candidate)
            # Even an excluded yanked file can trigger an admission check.
            if (
                candidate.yanked
                or token is None
                or not version_range.is_disjoint(Range.singleton(token))
            ):
                break

            lower = token if lower is None else min(lower, token)
            upper = token if upper is None else max(upper, token)
            offset += 1

        if offset != start and lower is not None and upper is not None:
            self._order_prefixes[key] = ordered, offset, lower, upper
        if offset == 0:
            yield from ordered
        else:
            for index in range(offset, len(ordered)):
                yield ordered[index]

    def _reject_candidates(self, package: str, tokens: Sequence[int]) -> None:
        """Publish final catalogue rejections before skipping their identities."""
        self.pending.append(
            Incompatibility(
                [Term(package, Range[int].from_versions(tokens), positive=True)],
                cause=IncompatibilityCause.NO_VERSIONS,
            )
        )

    def prepare_candidate(
        self, package: FileMetadataKey, version_range: RangeProtocol[int]
    ) -> int | None:
        """Read permitted metadata, then validate the current selection."""
        token = package.candidate
        candidate = self.items[token]
        if candidate.yanked:
            selected = {
                name: self.items[value]
                for name, value in self.decisions.items()
                if isinstance(name, str)
            }
            status = self.admission.check(candidate, selected, self.scope)
            if status is not AdmissionStatus.ALLOWED:
                self.incomplete |= status is AdmissionStatus.INCOMPLETE
                if (
                    status is not AdmissionStatus.INCOMPLETE
                    or not self.admission.refresh_incomplete
                ):
                    self.block_context(package)
                return None

        data = self.catalogue.prepare(candidate)
        if data is None:
            if candidate in self.catalogue.unavailable:
                self.incomplete = True
            else:
                rejected_versions = Range[int].full()
                self.pending.append(
                    Incompatibility(
                        [Term(package, rejected_versions, positive=True)],
                        cause=IncompatibilityCause.NO_VERSIONS,
                    )
                )
            return None

        if self._metadata_is_admitted is not None:
            selected = {
                name: self.items[value]
                for name, value in self.decisions.items()
                if isinstance(name, str)
            }
            if not self._metadata_is_admitted(candidate, selected):
                self.block_context(package)
                return None

        return 0 if 0 in version_range else None

    def has_satisfying_version(
        self, package: FileSearchKey, version_range: RangeProtocol[int]
    ) -> bool:
        """Probe the same domain used by candidate selection."""
        return self.choose_version(package, version_range) is not None

    def get_dependencies(
        self, package: FileSearchKey, version: int
    ) -> dict[FileSearchKey, Range[int]]:
        """Return dependencies for a candidate or selected permission reason."""
        if isinstance(package, str):
            candidate = self.items[version]
            catalogue = self.catalogue
            result: dict[FileSearchKey, Range[int]] = {
                FileMetadataKey(version): self._metadata_version,
            }
            if candidate.yanked:
                result[YankAdmissionKey(version)] = self._full_integer_range
            base = candidate.base
            if base != package:
                # The extra must bind to the same version text and yanked files.
                underlying = catalogue.base_candidate(candidate)
                result[base] = self._token_ranges.singleton(self.identify(underlying))
            return result
        if isinstance(package, YankAdmissionKey):
            support = next(s for s, v in self.proofs[package].items() if v == version)
            return {
                self.items[i].package: self._token_ranges.singleton(i) for i in support
            }

        token = package.candidate
        cached = self._metadata_dependencies.get(token)
        if cached is not None:
            return cached.copy()

        data = self.prepared_data(token)
        dependencies = encode_dependencies(
            self.items[token],
            data.dependencies,
            self.admission.exact_dependencies,
            self.encode_range,
            self.encode_candidate,
        )
        # Metadata and registered identities keep their meaning within this query.
        encoded: dict[FileSearchKey, Range[int]] = dict(dependencies.items())
        self._metadata_dependencies[token] = encoded
        for child, allowed in data.dependencies.items():
            self._dependency_ranges.setdefault(child, {})[token] = allowed
        return encoded.copy()

    def widen_decision(self, package: FileSearchKey, version: int) -> None:
        """Keep incompatibilities specific to a candidate or permission reason."""
        del package, version

    def select(self) -> dict[str, CandidateType]:
        """Resolve the catalogue with all admission proofs and one shared budget."""
        return self.admission.run(self.run_query)

    def new_query(
        self, scope: AdmissionScope[CandidateType]
    ) -> FileSearchProvider[CandidateType, RangeType, PinnedRequirementType]:
        """Reuse the candidates and selection rules for a new set of restrictions."""
        query = FileSearchProvider(
            self.admission,
            scope=scope,
            metadata_is_admitted=self._metadata_is_admitted,
            query_is_complete=self._query_is_complete,
            resolver_factory=self.resolver_factory,
            preferred_candidate=self.preferred_candidate,
            on_candidate_considered=self.on_candidate_considered,
        )

        # Scopes use one candidate snapshot and retain each choice's token identity.
        query.items = self.items
        query.identities = self.identities
        query.package_tokens = self.package_tokens

        return query

    def run_query(
        self, scope: AdmissionScope[CandidateType]
    ) -> dict[str, CandidateType]:
        """Resolve under one set of restrictions with the shared work budget."""
        return self.new_query(scope).solve_query()

    def solve_query(self) -> dict[str, CandidateType]:
        """Resolve this scope and charge the rounds before returning its choices."""
        self.admission.require_remaining_rounds()
        solver = (
            Resolver(
                self,
                range_type=self._token_ranges,
                max_iterations=self.admission.remaining,
            )
            if self.resolver_factory is None
            else self.resolver_factory(self, self.admission.remaining)
        )
        try:
            roots: dict[FileSearchKey, Range[int]] = {
                name: self.encode_range(name, allowed)
                for name, allowed in self.roots.items()
            }
        except ResolutionTerminatedError:
            raise
        except ResolutionError as exc:
            # A failure to read root candidates leaves the search inconclusive.
            raise _incomplete_query(str(exc)) from exc

        try:
            selected = solver.resolve(roots)
        except ResolutionTerminatedError:
            raise
        except ResolutionError as exc:
            if (
                self.incomplete
                or exc.incompatibility is None
                or (
                    self._query_is_complete is not None
                    and not self._query_is_complete(self.scope)
                )
            ):
                detail = (
                    self.catalogue.unavailable_reason if self.incomplete else str(exc)
                )
                raise _incomplete_query(detail) from exc

            raise
        finally:
            self.admission.record_solver_stats(solver.stats)
            self.admission.spend(solver.stats.rounds)

        return {
            name: self.items[token]
            for name, token in selected.items()
            if isinstance(name, str)
        }
