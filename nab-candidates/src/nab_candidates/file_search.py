"""Enforce grounded candidate admission using shared PubGrub proxy packages."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Hashable
from functools import partial
from itertools import chain
from typing import TYPE_CHECKING, Final, Generic, Protocol, TypeVar, cast

from nab_resolver.errors import (
    ResolutionError,
    ResolutionInvariantError,
    ResolutionTerminatedError,
)
from nab_resolver.priority import compute_tier
from nab_resolver.ranges import Range
from nab_resolver.resolver import BaseProvider, Resolver
from nab_resolver.result import IncompleteSelectionError, walk_selected
from nab_resolver.root import ROOT
from nab_resolver.types import Incompatibility, IncompatibilityCause, Term

from ._candidate_tokens import CandidateTokenRange
from ._compat import override
from .admission import (
    UNLISTED_FILE_TOKEN,
    AdmissionCatalogue,
    AdmissionScope,
    AdmissionStatus,
    CandidateType,
    DependencyMetadata,
    IncompleteAdmissionError,
    PinnedRequirementType,
    RangeType,
    YankAdmissionSearch,
    check_candidate_package,
    dependency_names,
    encode_dependencies,
)
from .records import HashableRecord

if TYPE_CHECKING:
    from collections.abc import (
        Callable,
        Collection,
        Iterable,
        Iterator,
        Mapping,
        Sequence,
    )
    from collections.abc import Set as AbstractSet

    from nab_resolver.resolver import ResolverProvider
    from nab_resolver.root import RootPackage
    from nab_resolver.types import RangeProtocol

__all__ = [
    "CandidateCatalogue",
    "CandidateTokens",
    "CatalogueAdmission",
    "CatalogueExpandedError",
    "FileMetadataKey",
    "FileSearchKey",
    "FileSearchProvider",
    "YankAdmissionKey",
]

ClausePackageType = TypeVar("ClausePackageType", bound=Hashable)
_FORCED_CHOICE_COUNT_LIMIT = 2


class CatalogueExpandedError(Exception):
    """An ordinary version bound needs a fresh domain for exact files."""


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

    def cached_choices(self, package: str) -> Sequence[CandidateType] | None:
        """Return a listing if known without asking the installer to read it."""
        ...

    def prepare(
        self, candidate: CandidateType
    ) -> DependencyMetadata[RangeType, PinnedRequirementType] | None:
        """Prepare metadata only after the provider has established admission."""
        ...

    def allows_metadata_lookahead(self, candidate: CandidateType) -> bool:
        """Whether release lookahead may prepare metadata before a decision."""
        ...

    def range_is_empty(self, allowed: RangeType, /) -> bool:
        """Whether these bounds could match any version, listed or unlisted."""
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
        extend_exact_listings: bool | None = False,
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
            extend_exact_listings=extend_exact_listings is not False,
            discover_unseen=extend_exact_listings is True,
        )
        self._catalogue = catalogue

    @property
    @override
    def catalogue(
        self,
    ) -> CandidateCatalogue[CandidateType, RangeType, PinnedRequirementType]:
        """Return the catalogue whose immutable facts the search shares."""
        return self._catalogue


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


class CandidateTokens(Generic[CandidateType]):
    """Index the file identities shared by queries over one catalogue."""

    def __init__(self) -> None:
        """Start the indexes before any file has an assigned token."""
        self.files: dict[int, CandidateType] = {}
        self.ids: dict[CandidateType, int] = {}
        self.by_package: dict[str, list[int]] = {}

    def identify(self, candidate: CandidateType) -> int:
        """Return the existing token or add one to all three indexes."""
        token = self.ids.get(candidate)
        if token is None:
            token = len(self.files) + 1
            self.ids[candidate] = token
            self.files[token] = candidate
            self.by_package.setdefault(candidate.package, []).append(token)

        return token


class FileSearchProvider(
    BaseProvider[FileSearchKey, int],
    Generic[CandidateType, RangeType, PinnedRequirementType],
):
    """Choose compatible candidates and check the pins that permit yanked files."""

    selection_policy: Callable[[Mapping[str, CandidateType]], bool] | None
    _full_integer_range: Range[int] = Range.full()
    _metadata_version: Range[int] = Range.singleton(0)
    _metadata_cell: Range[int] = CandidateTokenRange.singleton(0)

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
            [ResolverProvider[FileSearchKey, int], int, type[Range[int]]],
            Resolver[FileSearchKey, int],
        ]
        | None = None,
        preferred_candidate: Callable[[str], CandidateType | None] | None = None,
        on_candidate_considered: Callable[[CandidateType], None] | None = None,
        compact_tokens: bool = False,
    ) -> None:
        """Configure this query's metadata checks, preferences and token encoding.

        Use ``compact_tokens`` to combine consecutive file IDs from fixed listings
        into half-open cells. Expandable listings use point ranges for discovery.
        A custom solver factory receives the range type alongside its round limit.
        """
        if compact_tokens and admission.extend_exact_listings:
            msg = "expandable file listings require point token ranges"
            raise ValueError(msg)

        self._admission = admission
        self.extend_exact_listings = admission.extend_exact_listings
        self._bound_catalogue = admission.catalogue
        self._token_ranges: type[Range[int]] = Range
        self._exact_cells: dict[Range[int], int] | None = None
        if compact_tokens:
            self._use_compact_token_ranges()
        self.roots = admission.roots
        self.constraints = admission.constraints
        self.input_pins = admission.input_pins

        self.scope: AdmissionScope[CandidateType] = (
            AdmissionScope() if scope is None else scope
        )
        self.fixed: dict[str, CandidateType] = {
            candidate.package: candidate for candidate in self.scope.fixed
        }

        self.tokens = CandidateTokens[CandidateType]()
        self._metadata_dependencies: dict[int, dict[FileSearchKey, Range[int]]] = {}
        self._last_prepared_file: dict[str, int] = {}
        self._deferred_builds: set[str] = set()
        self._file_to_retry: int | None = None
        self._ordinary_listings: dict[str, Sequence[CandidateType]] = {}
        self._ordinary_domains: dict[
            str, dict[FileMetadataKey | None, tuple[RangeType, Range[int]]]
        ] = {}
        self._exact_owners: dict[int, set[tuple[FileSearchKey, int]]] = {}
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
        self._filtered_domains = False
        self.stats = admission.stats

        # A per-file callback can inspect any decision or keep the snapshot.
        self.metadata_is_admitted = metadata_is_admitted
        self.selection_policy = None
        self._query_is_complete = query_is_complete
        self.resolver_factory = resolver_factory
        self.preferred_candidate = preferred_candidate
        self.on_candidate_considered = on_candidate_considered

    def encode_tokens(self, tokens: Iterable[int]) -> Range[int]:
        """Encode a set of registered tokens in this query's range format."""
        return self._token_ranges.from_versions(tokens)

    def _use_compact_token_ranges(self) -> None:
        """Represent file and metadata tokens with the same half-open cells."""
        self._token_ranges = CandidateTokenRange
        self._metadata_version = self._metadata_cell
        self._exact_cells = {}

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

    def prepared_data(
        self, token: int
    ) -> DependencyMetadata[RangeType, PinnedRequirementType]:
        """Return the prepared facts required by a selected metadata proxy."""
        candidate = self.tokens.files[token]
        data = self.catalogue.facts.get(candidate)
        if data is None:
            msg = f"Selected candidate {candidate!r} has no prepared metadata"
            raise ResolutionInvariantError(msg)

        return data

    def empty_requirements(
        self, clause: Incompatibility[FileSearchKey, int]
    ) -> Iterator[tuple[str, RangeType]]:
        """Recover declared requirements whose encoded candidate domains are empty."""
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
            elif parent is ROOT:
                allowed = self.roots[term.package]
            else:
                # Implicit base bindings retain their file identities in the proof.
                continue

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
        left_first: bool = True,
    ) -> list[Incompatibility[str | RootPackage, int]]:
        """Recover package requirements from a conflict, retaining file identities."""
        from nab_resolver.proofs import external_clauses  # noqa: PLC0415 - failure diagnostics only.

        projected: list[Incompatibility[str | RootPackage, int]] = []
        for clause in external_clauses(derivation, left_first=left_first):
            if clause.cause not in {
                IncompatibilityCause.ROOT,
                IncompatibilityCause.DEPENDENCY,
            }:
                continue

            terms: list[Term[str | RootPackage, int]] = []
            for term in clause.terms:
                package = term.package
                allowed: RangeProtocol[int]
                if isinstance(package, FileMetadataKey):
                    named: str | RootPackage = self.tokens.files[
                        package.candidate
                    ].package
                    allowed = self._token_ranges.singleton(package.candidate)
                elif isinstance(package, str):
                    named = package
                    allowed = term.constraint
                elif package is ROOT:
                    named = cast("RootPackage", ROOT)
                    allowed = term.constraint
                else:
                    break
                terms.append(Term(named, allowed, positive=term.is_positive()))
            else:
                if terms:
                    projected.append(Incompatibility(terms, cause=clause.cause))
        return projected

    def matching_candidates(
        self, package: str, allowed: RangeProtocol[int]
    ) -> Iterator[CandidateType]:
        """Recover registered files represented by a projected package range."""
        token = self._exact_token(package, allowed)
        if token is not None:
            yield self.tokens.files[token]
            return

        for token in self.tokens.by_package.get(package, ()):
            if token in allowed:
                yield self.tokens.files[token]

    def identify(self, candidate: CandidateType) -> int:
        """Assign a stable token for a file in this catalogue."""
        return self.tokens.identify(candidate)

    def encode_range(self, package: str, allowed: RangeType) -> Range[int]:
        """Translate a version constraint into distinct candidate choices."""
        listed = self.catalogue.choices(package)
        if package in self.catalogue.missing_listings:
            self.incomplete = True
        allowed = self.catalogue.intersect_ranges(
            allowed, self.constraints.get(package, self.catalogue.full_range())
        )
        versions = self.encode_tokens(
            self.identify(candidate)
            for candidate in self.catalogue.ordered(package, allowed)
            if self.eligible(candidate)
        )
        if not self.extend_exact_listings:
            if listed and not self._filtered_domains:
                # An ordered subset can change as more metadata becomes known.
                self._filtered_domains = versions.count_sorted_members(
                    self.tokens.by_package.get(package, ()), limit=len(listed)
                ) != len(listed)
            return versions

        self._ordinary_listings[package] = listed
        exact = Range[int].from_versions(
            self.identify(candidate)
            for candidate in self.admission.exact_files.get(package, ())
            if candidate not in listed
            and self.catalogue.range_contains(candidate, allowed)
            and self.eligible(candidate)
        )
        if (versions.is_empty or package in self.admission.open_file_domains) and (
            not self.catalogue.range_is_empty(allowed)
        ):
            # Let other selected packages reveal an exact file for this bound.
            return versions | exact | Range[int].singleton(UNLISTED_FILE_TOKEN)

        return versions | exact

    def encode_roots(self) -> dict[FileSearchKey, Range[int]]:
        """Keep the original root domains apart from later solver decisions."""
        roots: dict[FileSearchKey, Range[int]] = {}
        for package, allowed in self.roots.items():
            domain = self.encode_range(package, allowed)
            roots[package] = domain
            if self.extend_exact_listings:
                self._ordinary_domains[package] = {None: (allowed, domain)}
        return roots

    def _encode_ordinary_dependency(
        self, owner: FileMetadataKey, package: str, allowed: RangeType
    ) -> Range[int]:
        domain = self.encode_range(package, allowed)
        active = self._ordinary_domains.setdefault(package, {})
        if package not in self.admission.open_file_domains and active:
            self._check_domain_overlap(package, allowed, domain, active)

        active[owner] = allowed, domain
        return domain

    def _check_domain_overlap(
        self,
        package: str,
        allowed: RangeType,
        domain: Range[int],
        encoded: Mapping[FileMetadataKey | None, tuple[RangeType, Range[int]]],
    ) -> None:
        overlap = domain
        active = []
        for owner, (bounds, tokens) in encoded.items():
            if owner is None or owner in self.decisions:
                overlap &= tokens
                active.append(bounds)
        if not overlap.is_empty:
            return

        intersect = self.catalogue.intersect_ranges
        allowed = intersect(
            allowed, self.constraints.get(package, self.catalogue.full_range())
        )
        for bounds in active:
            allowed = intersect(allowed, bounds)
        if self.catalogue.range_is_empty(allowed):
            return

        # The version bounds intersect even though no listed identity fits.
        self.admission.open_file_domains.add(package)
        raise CatalogueExpandedError

    def _register_exact(
        self, owner: tuple[FileSearchKey, int], candidate: CandidateType, token: int
    ) -> None:
        """Retain the active edge and rebuild an ordinary domain when it grows."""
        if not self.extend_exact_listings:
            return

        self._exact_owners.setdefault(token, set()).add(owner)
        package = candidate.package
        known = self.admission.exact_files.setdefault(package, {})
        if candidate in known:
            return

        known[candidate] = None
        listed = self._ordinary_listings.get(package)
        if listed is not None and candidate not in listed:
            raise CatalogueExpandedError

    def _encode_exact_dependency(
        self,
        owner: tuple[FileSearchKey, int],
        candidate: CandidateType,
        allowed: RangeType,
    ) -> Range[int]:
        domain = self.encode_candidate(candidate, allowed)
        if not domain.is_empty:
            self._register_exact(owner, candidate, self.tokens.ids[candidate])
        return domain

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

        token = self.identify(candidate)
        domain = self._token_ranges.singleton(token)
        if self._exact_cells is not None:
            # An exact dependency can name a file outside the ordinary listing.
            self._exact_cells[domain] = token

        return domain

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

        # Only directly requested files with an input pin can skip the
        # parent proof. A constraint can pin a file without requiring it.
        files = self.tokens.files
        yanked = [token for token in choices.values() if files[token].yanked]
        if all(
            files[token].package in self.roots
            and self.admission.input_pin_allows(files[token])
            for token in yanked
        ):
            self.supports = self._unconditional_supports(choices)
        else:
            self.supports = self.ground()

        for token in yanked:
            support = self.supports.get(token)
            if support is not None:
                proofs = self.proofs.setdefault(YankAdmissionKey(token), {})
                proofs.setdefault(support, len(proofs) + 1)

        self._grounded_choices = choices
        self._grounded_revision = revision

    def ground(self) -> dict[int, Support]:
        """Derive permission from input pins and already-permitted parents."""
        catalogue = self.catalogue
        empty: Support = frozenset()
        unproven = {
            token
            for name, token in self.decisions.items()
            if isinstance(name, str) and self.tokens.files[token].yanked
        }
        demand = dict.fromkeys(self.roots, empty)
        pins: defaultdict[str, list[tuple[PinnedRequirementType, Support]]] = (
            defaultdict(list)
        )
        admitted: dict[int, Support] = {}

        # Decisions and metadata stay fixed for this walk. Only a yanked file
        # waiting for a pin can become eligible in a later pass.
        pending = list(demand)
        while pending:
            waiting: list[str] = []
            children: list[str] = []
            new_pins = False
            for package in pending:
                token = self.decisions.get(package)
                if token is None:
                    continue

                candidate = self.tokens.files[token]
                base = candidate.base
                support = self.admission_support(
                    candidate, demand[package], pins.get(base, ())
                )
                if support is None:
                    waiting.append(package)
                    continue

                admitted[token] = support
                unproven.discard(token)

                data = catalogue.facts.get(candidate)
                if data is None:
                    continue

                # Once all yanked files have a proof, the rest of the walk
                # only needs to mark reachable files ready for metadata.
                support = support | {token} if unproven else empty
                for child in dependency_names(package, base, data.dependencies):
                    if child not in demand:
                        demand[child] = support
                        children.append(child)

                if not unproven:
                    continue

                for pin in data.pins:
                    pins[catalogue.pin_project(pin)].append((pin, support))
                    new_pins = True

            # Previously requested files precede new children in discovery order.
            pending = waiting + children if children or new_pins else []

        return admitted

    def _unconditional_supports(self, choices: dict[str, int]) -> dict[int, Support]:
        """Mark reachable files ready when no permission depends on a parent."""
        support: Support = frozenset()
        if choices.keys() <= self.roots.keys():
            return dict.fromkeys(choices.values(), support)

        demanded = set(self.roots)
        pending = deque(self.roots)
        admitted: dict[int, Support] = {}
        while pending:
            package = pending.popleft()
            token = choices.get(package)
            if token is None:
                continue

            admitted[token] = support
            candidate = self.tokens.files[token]
            data = self.catalogue.facts.get(candidate)
            if data is None:
                continue

            for child in dependency_names(package, candidate.base, data.dependencies):
                if child not in demanded:
                    demanded.add(child)
                    pending.append(child)

        return admitted

    def admission_support(
        self,
        candidate: CandidateType,
        demand: Support,
        pins: Sequence[tuple[PinnedRequirementType, Support]],
    ) -> Support | None:
        """Combine the parents requiring a candidate with those supplying its pin."""
        if not candidate.yanked or self.admission.input_pin_allows(candidate):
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

            # Retry the package before the same dependency can block it again.
            # Metadata for selected files still comes first.
            return (
                int(package not in self._deferred_builds),
                tier,
                self._matching_count(package, version_range),
                preferred_rank,
            )
        if isinstance(package, FileMetadataKey):
            return (-1, 0, 0, 0)

        return (2, 0, 0, 0)

    def _matching_count(self, package: str, allowed: RangeProtocol[int]) -> int:
        """Count up to two identities; priority only distinguishes forced domains."""
        tokens = self.tokens.by_package.get(package, ())
        if isinstance(allowed, Range) and type(allowed) is Range:
            return allowed.count_sorted_members(
                tokens, limit=_FORCED_CHOICE_COUNT_LIMIT
            )

        count = 0
        for token in tokens:
            if token in allowed:
                count += 1
                if count == _FORCED_CHOICE_COUNT_LIMIT:
                    break

        return count

    def _preferred_token(self, package: str) -> int | None:
        """Look up the preferred candidate's token without reading its metadata."""
        preferred = (
            None
            if self.preferred_candidate is None
            else self.preferred_candidate(package)
        )
        return None if preferred is None else self.tokens.ids.get(preferred)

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

    def _build_blockers(self, previous: int) -> list[FileSearchKey]:
        """Find decisions that prevent reuse of the last prepared file."""
        catalogue = self.catalogue
        blockers: dict[str, None] = {}
        for child, required in self.prepared_data(previous).dependencies.items():
            allowed = self._bounded_range(child, required)
            files = self._metadata_dependencies[previous][child]
            if files.is_empty or catalogue.range_is_empty(allowed):
                return []

            # Either the dependency or its parent can have been chosen first.
            # The solver jumps before the earliest conflicting decision.
            selected = self.decisions.get(child)
            if selected is not None and selected not in files:
                blockers[child] = None

            for token, bound in self._dependency_ranges[child].items():
                if FileMetadataKey(token) not in self.decisions:
                    continue

                overlap = catalogue.intersect_ranges(allowed, bound)
                if not catalogue.range_is_empty(overlap):
                    continue

                parent = self.tokens.files[token].package
                if parent in self.fixed or len(self.tokens.by_package[parent]) == 1:
                    return []

                blockers[parent] = None

        return list(blockers)

    @override
    def consume_force_backtrack_targets(self) -> list[FileSearchKey]:
        """Reconsider conflicting choices before committing to a build."""
        previous = self._file_to_retry
        if previous is None:
            return []

        self._file_to_retry = None
        blockers = self._build_blockers(previous)
        if blockers:
            # Reorder at most once per package. Keep the source available
            # if changing the order still leaves no usable alternative.
            self._deferred_builds.add(self.tokens.files[previous].package)
        return blockers

    def eligible(self, candidate: CandidateType) -> bool:
        """Apply this check's parent versions and non-yanked restrictions."""
        if candidate.base in self.scope.live and candidate.yanked:
            return False

        return self.fixed.get(candidate.package, candidate) == candidate

    def choose_version(
        self, package: FileSearchKey, version_range: RangeProtocol[int]
    ) -> int | None:
        """Choose a candidate or explain why its current context cannot proceed."""
        self._file_to_retry = None
        if not self.is_ready(package):
            self.block_context(package)
            return None

        if isinstance(package, str):
            token = self.candidate_token(package, version_range)
            if token is None:
                return None

            candidate = self.tokens.files[token]
            previous = self._last_prepared_file.get(package)
            if (
                previous is not None
                and package not in self._deferred_builds
                and previous in self.positive.get(package, self._full_integer_range)
                and candidate not in self.catalogue.facts
                and not self.catalogue.allows_metadata_lookahead(candidate)
            ):
                self._file_to_retry = previous

            if self.on_candidate_considered is not None:
                self.on_candidate_considered(candidate)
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
        tokens = self.tokens.by_package.get(package, ())
        if isinstance(allowed, Range) and type(allowed) is Range:
            token = (
                allowed.single_version()
                if self._exact_cells is None
                else self._exact_cells.get(allowed)
            )
            if token is None or type(token) is int:
                candidate = self.tokens.files.get(token) if token is not None else None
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
            candidate = self.tokens.files[token]
            listed = self._ordinary_listings.get(package)
            if (
                listed is not None
                and candidate in self.admission.exact_files.get(package, ())
                and candidate not in listed
                and not any(
                    self.decisions.get(key) == version
                    for key, version in self._exact_owners.get(token, ())
                )
            ):
                return None

            if self._file_rejected(candidate):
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
            if self._file_rejected(candidate):
                rejected.append(token)
                continue

            chosen = token
            break
        if rejected:
            self._reject_candidates(package, rejected)
        return chosen

    def _file_rejected(self, candidate: CandidateType) -> bool:
        """Check for a definitive metadata refusal."""
        catalogue = self.catalogue
        if catalogue.facts.get(candidate, candidate) is None:
            return True

        return candidate.base != candidate.package and self._base_rejected(
            catalogue.base_candidate(candidate)
        )

    def _base_rejected(self, base: CandidateType) -> bool:
        """Reuse a definitive refusal of the extra's exact base."""
        return self.catalogue.facts.get(base, base) is None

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
            or len(ordered) <= 1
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
            token = self.tokens.ids.get(candidate)
            # Even an excluded yanked file can trigger an admission check.
            if candidate.yanked or token is None or token in version_range:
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
        rejected = self._token_ranges.from_versions(tokens)
        self.pending.append(
            Incompatibility(
                [Term(package, rejected, positive=True)],
                cause=IncompatibilityCause.NO_VERSIONS,
            )
        )

    def _selected_file(self, package: str) -> CandidateType | None:
        token = self.decisions.get(package)
        return None if token is None else self.tokens.files[token]

    def _file_snapshot(self) -> dict[str, CandidateType]:
        return {
            name: self.tokens.files[value]
            for name, value in self.decisions.items()
            if isinstance(name, str)
        }

    def _dependency_names(
        self, package: str, candidate: CandidateType
    ) -> Collection[str] | None:
        data = self.catalogue.facts.get(candidate)
        if data is None:
            return None

        return dependency_names(package, candidate.base, data.dependencies)

    def _admits_metadata(self, candidate: CandidateType) -> bool:
        admission = self.metadata_is_admitted
        if admission is not None and not admission(candidate, self._file_snapshot()):
            return False

        # Decisions include metadata proxies, so this count is an upper bound.
        if self.selection_policy is None or len(self.decisions) < len(self.roots):
            return True

        # A missing child makes the plan incomplete if this file is reachable.
        children = self._dependency_names(candidate.package, candidate)
        if children is None or any(
            self._selected_file(child) is None for child in children
        ):
            return True

        return self.admits_plan(self._selected_file, candidate)

    def admits_plan(
        self,
        lookup: Callable[[str], CandidateType | None],
        candidate: CandidateType | None = None,
    ) -> bool:
        """Check a complete trial or the plan containing a newly prepared file."""
        if self.selection_policy is None or not self.roots:
            return True

        walk: Iterator[tuple[str, CandidateType, Collection[str]]] = walk_selected(
            self.roots, lookup, self._dependency_names, depth_first=True
        )
        try:
            reachable = {name: choice for name, choice, _ in walk}
        except IncompleteSelectionError:
            return True

        if candidate is not None and reachable.get(candidate.package) != candidate:
            return True

        return self.selection_policy(reachable)

    def prepare_candidate(
        self, package: FileMetadataKey, version_range: RangeProtocol[int]
    ) -> int | None:
        """Read permitted metadata, then validate the current selection."""
        token = package.candidate
        candidate = self.tokens.files[token]
        if candidate.yanked:
            status = self.admission.check(
                candidate,
                self._file_snapshot(),
                self.scope,
                known_live_source=self._can_discover_live_source
                if self.extend_exact_listings
                else None,
            )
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

        if (
            self.metadata_is_admitted is not None or self.selection_policy is not None
        ) and not self._admits_metadata(candidate):
            # Let the solver record a declared edge that already rules out
            # this selection. Other policy refusals need a context clause.
            dependency_conflicts = any(
                (choice := self._selected_file(child)) is not None
                and not self.catalogue.range_contains(choice, allowed)
                for child, allowed in data.dependencies.items()
            )
            if not dependency_conflicts:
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
            candidate = self.tokens.files[version]
            check_candidate_package(package, candidate)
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
                result[base] = self._encode_exact_dependency(
                    (package, version), underlying, catalogue.full_range()
                )
            return result
        if isinstance(package, YankAdmissionKey):
            support = next(s for s, v in self.proofs[package].items() if v == version)
            return {
                self.tokens.files[i].package: self._token_ranges.singleton(i)
                for i in support
            }

        # Remember the last alternative even if its dependencies were cached.
        token = package.candidate
        self._last_prepared_file[self.tokens.files[token].package] = token
        cached = self._metadata_dependencies.get(token)
        if cached is not None:
            return cached.copy()

        data = self.prepared_data(token)
        dependencies = encode_dependencies(
            self.tokens.files[token],
            data.dependencies,
            self.admission.exact_dependencies,
            partial(self._encode_ordinary_dependency, package)
            if self.extend_exact_listings
            else self.encode_range,
            partial(self._encode_exact_dependency, (package, version))
            if self.extend_exact_listings
            else self.encode_candidate,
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
            metadata_is_admitted=self.metadata_is_admitted,
            query_is_complete=self._query_is_complete,
            resolver_factory=self.resolver_factory,
            preferred_candidate=self.preferred_candidate,
            on_candidate_considered=self.on_candidate_considered,
            compact_tokens=self._token_ranges is CandidateTokenRange,
        )

        # Scopes use one candidate snapshot and retain each choice's token identity.
        query.tokens = self.tokens
        query.selection_policy = self.selection_policy

        return query

    def run_query(
        self, scope: AdmissionScope[CandidateType]
    ) -> dict[str, CandidateType]:
        """Resolve under one set of restrictions with the shared work budget."""
        while True:
            try:
                return self.new_query(scope).solve_query()
            except CatalogueExpandedError:  # noqa: PERF203 - Rebuild the solver trail.
                continue

    def _has_fixed_listings(self) -> bool:
        """Whether the default file search can prove absence from listings alone."""
        return (
            not self.extend_exact_listings
            and self._query_is_complete is None
            and self.resolver_factory is None
        )

    def check_cached_root(self, package: str) -> None:
        """Report a known root conflict before fetching unrelated listings."""
        if not self._has_fixed_listings():
            return

        catalogue = self.catalogue
        listed = catalogue.cached_choices(package)
        if listed is None or package in catalogue.missing_listings:
            return

        # A missing preference or a filtered order alone cannot prove absence.
        allowed = self._bounded_range(package, catalogue.full_range())
        if any(catalogue.range_contains(file, allowed) for file in listed):
            return

        # Use the ordinary solver to retain the proof and charge its rounds.
        query = self.new_query(AdmissionScope())
        query.roots = {package: self.roots[package]}
        query.solve_query()

    def can_reuse_live_failure(
        self,
        live_query: FileSearchProvider[CandidateType, RangeType, PinnedRequirementType],
    ) -> bool:
        """Check whether the live proof covers the ordinary query's file domains."""
        if (
            not self._has_fixed_listings()
            or live_query.incomplete
            or live_query._filtered_domains
        ):
            return False

        # Every encoded edge registers its choices. A remaining unread edge could
        # introduce a file, even when its parent's metadata is already cached.
        facts = self.catalogue.facts
        return all(
            token in live_query._metadata_dependencies or facts.get(file, file) is None
            for token, file in live_query.tokens.files.items()
        )

    def new_resolver(self, limit: int) -> Resolver[FileSearchKey, int]:
        """Refresh deferred queries when this snapshot gains a real fact."""
        if not self.extend_exact_listings and self._exact_cells is None:
            # Use the same intervals for decisions and exclusions so
            # consecutive file tokens stay together as choices are removed.
            self._use_compact_token_ranges()

        return Resolver(
            self,
            max_iterations=limit,
            range_type=self._token_ranges,
            availability_generation=lambda: len(self.catalogue.facts),
            availability_support=(
                self._availability_support
                if self.extend_exact_listings
                and self.metadata_is_admitted is None
                and self.selection_policy is None
                else None
            ),
        )

    def _availability_support(
        self, package: FileSearchKey, decisions: Mapping[FileSearchKey, int]
    ) -> Iterable[FileSearchKey]:
        """Keep decisions that could change which files the query discovers."""
        if not isinstance(package, str) or UNLISTED_FILE_TOKEN not in self.positive.get(
            package, self._full_integer_range
        ):
            return decisions

        # When the listing and metadata close a branch to further sources, its
        # real and metadata choices cannot contribute to this absence proof.
        possible_sources = self._possible_source_branches(
            name for name in decisions if isinstance(name, str)
        )
        independent = {
            token
            for name, token in decisions.items()
            if isinstance(name, str) and name not in possible_sources
        }
        return [
            name
            for name, token in decisions.items()
            if (token if isinstance(name, str) else name.candidate) not in independent
        ]

    def _possible_source_branches(self, packages: Iterable[str]) -> set[str]:
        """Find decisions that could reach an exact source or unread metadata."""
        parents: dict[str, set[str]] = defaultdict(set)
        pending = set(packages)
        visited: set[str] = set()
        possible: set[str] = set()

        while pending:
            package = pending.pop()
            visited.add(package)
            dependencies = self._closed_branch_dependencies(package)
            if dependencies is None:
                possible.add(package)
                continue

            for child in dependencies:
                parents[child].add(package)
                if child not in visited:
                    pending.add(child)

        # A chosen parent can change which sources its dependency selects.
        sources = list(possible)
        while sources:
            newly_reachable = parents[sources.pop()] - possible
            possible.update(newly_reachable)
            sources.extend(newly_reachable)
        return possible

    def _closed_branch_dependencies(self, package: str) -> set[str] | None:
        """Find ordinary dependencies when all of a listing's files are known."""
        catalogue = self.catalogue
        listing = catalogue.cached_choices(package)
        if (
            listing is None
            or package in catalogue.missing_listings
            or self.admission.exact_files.get(package)
        ):
            return None

        facts = catalogue.facts
        exact_dependencies = self.admission.exact_dependencies
        allowed = self._bounded_range(package, catalogue.full_range())
        children: set[str] = set()
        for candidate in listing:
            if not catalogue.range_contains(candidate, allowed):
                continue

            if candidate.base != package or candidate.yanked or candidate not in facts:
                return None

            data = facts[candidate]
            if data is None:
                continue
            if data.pins or (
                exact_dependencies is not None and exact_dependencies(candidate)
            ):
                return None

            children.update(data.dependencies)

        return children

    def _open_failed_domains(self, proof: Incompatibility[FileSearchKey, int]) -> bool:
        """Retry a conflict whose version bounds could admit an unseen exact file."""
        domains = {
            term.package
            for clause in proof.walk()
            for term in clause.terms
            if isinstance(term.package, str)
            and term.package in self._ordinary_domains
            and term.package not in self.admission.open_file_domains
        }
        if not domains or not self._can_discover_files(domains):
            return False

        self.admission.open_file_domains.update(domains)
        return True

    def _can_discover_live_source(self, package: str) -> bool:
        return self._can_discover_files({package}, live_only=True)

    def _can_discover_files(
        self, domains: set[str], *, live_only: bool = False
    ) -> bool:
        """Check whether an open trail could reach an unlisted file."""
        catalogue = self.catalogue
        full = catalogue.full_range()
        facts = catalogue.facts
        exact_dependencies = self.admission.exact_dependencies
        pending: deque[tuple[str, RangeType, CandidateType | None]] = deque(
            (name, allowed, None) for name, allowed in self.roots.items()
        )
        visited: set[CandidateType] = set()
        listings: dict[str, frozenset[CandidateType] | None] = dict.fromkeys(domains)
        while pending:
            name, allowed, fixed_file = pending.popleft()
            allowed = self._bounded_range(name, allowed)
            if catalogue.range_is_empty(allowed):
                continue

            files = self._discovery_files(name, fixed_file)
            if files is None:
                return True

            for file, base in self._reachable_files(files, allowed, visited):
                if any(
                    (not live_only or not source.yanked)
                    and self._unlisted_source(source, listings)
                    for source in (file, base)
                ):
                    return True

                if file not in facts and self.admission.discover_unseen:
                    return True

                # The extra's identity determines its base before metadata is read.
                if file.base != name:
                    pending.append((file.base, full, base))

                data = facts.get(file)
                if data is None:
                    continue

                pending.extend(
                    (child, required, None)
                    for child, required in data.dependencies.items()
                )
                if exact_dependencies is not None:
                    pending.extend(
                        (child.package, data.dependencies[child.package], child)
                        for child in exact_dependencies(file)
                        if child.package in data.dependencies
                    )

        return False

    def _discovery_files(
        self, package: str, fixed_file: CandidateType | None
    ) -> Iterable[CandidateType] | None:
        """Return known identities or report a listing that may reveal more sources."""
        if fixed_file is not None:
            return (fixed_file,)

        listed = self.catalogue.cached_choices(package)
        if listed is None and self.admission.discover_unseen:
            return None

        return chain(listed or (), self.admission.exact_files.get(package, ()))

    def _reachable_files(
        self,
        files: Iterable[CandidateType],
        allowed: RangeType,
        visited: set[CandidateType],
    ) -> Iterator[tuple[CandidateType, CandidateType]]:
        """Visit an identity once, even when multiple requirements reach it."""
        for file in files:
            if file in visited or not self.catalogue.range_contains(file, allowed):
                continue

            visited.add(file)
            base = self.catalogue.base_candidate(file)
            if self._can_select_file(file, base):
                yield file, base

    def _can_select_file(self, file: CandidateType, base: CandidateType) -> bool:
        """Apply restrictions fixed for the whole discovery check."""
        catalogue = self.catalogue
        if not self.eligible(file) or not self.eligible(base):
            return False

        facts = catalogue.facts
        if (file in facts and facts[file] is None) or (
            base in facts and facts[base] is None
        ):
            return False

        allowed = self._bounded_range(base.package, catalogue.full_range())
        return catalogue.range_contains(base, allowed)

    def _bounded_range(self, package: str, allowed: RangeType) -> RangeType:
        catalogue = self.catalogue
        root = self.roots.get(package)
        if root is not None:
            allowed = catalogue.intersect_ranges(allowed, root)

        constraint = self.constraints.get(package)
        if constraint is not None:
            allowed = catalogue.intersect_ranges(allowed, constraint)

        return allowed

    def _unlisted_source(
        self, file: CandidateType, listings: dict[str, frozenset[CandidateType] | None]
    ) -> bool:
        package = file.package
        if package not in listings:
            return False

        listed = listings[package]
        if listed is None:
            # A proof can probe many files against this same listing.
            listed = listings[package] = frozenset(
                self.catalogue.cached_choices(package) or ()
            )

        return (
            file not in listed
            and file not in self.admission.exact_files.get(package, ())
            and self.eligible(file)
            and self.catalogue.range_contains(
                file, self._bounded_range(package, self.catalogue.full_range())
            )
        )

    def solve_query(self) -> dict[str, CandidateType]:
        """Resolve this scope and charge the rounds before returning its choices."""
        self.admission.require_remaining_rounds()
        factory = self.resolver_factory
        limit = self.admission.remaining
        if factory is not None:
            solver = factory(self, limit, self._token_ranges)
        elif self.extend_exact_listings or self.admission.refresh_incomplete:
            solver = self.new_resolver(limit)
        else:
            solver = Resolver(self, range_type=self._token_ranges, max_iterations=limit)

        try:
            roots = self.encode_roots()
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
            # A known source can still give a complete plan when other files
            # or listings could not be read.
            if (
                self.extend_exact_listings
                and exc.incompatibility is not None
                and self._open_failed_domains(exc.incompatibility)
            ):
                raise CatalogueExpandedError from exc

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
            name: self.tokens.files[token]
            for name, token in selected.items()
            if isinstance(name, str)
        }
