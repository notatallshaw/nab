"""Search ordinary release versions before resolving individual file identities."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from itertools import chain
from typing import TYPE_CHECKING, Generic, TypeVar, cast

from packaging.ranges import VersionRange
from packaging.requirements import Requirement
from packaging.version import Version

from nab_resolver.errors import (
    ResolutionError,
    ResolutionInvariantError,
    ResolutionTerminatedError,
)
from nab_resolver.priority import compute_tier
from nab_resolver.resolver import BaseProvider, Resolver
from nab_resolver.types import Incompatibility, IncompatibilityCause, Term

from ._compat import override
from .admission import check_candidate_package
from .lookahead import (
    DecisionConflict,
    RangeConflict,
    ReleaseProbeOutcome,
    find_dependency_conflict,
    queue_blocker,
    scan_release_batch,
)
from .resolution import CandidateResolution
from .versions import VersionCandidate

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from nab_resolver.types import RangeProtocol

    from .admission import DependencyMetadata

__all__ = ["PythonFileResolution"]

_Choice = TypeVar("_Choice", bound=VersionCandidate)
# A tuple asks for extra-specific metadata once the exact base file is selected.
_Package = str | tuple[str, Version]
_METADATA_VERSION = Version("0")
_METADATA_RANGE = VersionRange.singleton(_METADATA_VERSION)
# Reserve a file decision, metadata decision and conflict round per artifact
# for both the live and admission searches before abandoning the release scan.
_FILE_HANDOFF_ROUNDS_PER_CHOICE = 6


class _NamedRanges(Mapping[_Package, VersionRange]):
    """Expose host package ranges to a resolver with extra metadata keys."""

    def __init__(self, named: Mapping[str, VersionRange]) -> None:
        self.named = named

    @override
    def __getitem__(self, package: _Package) -> VersionRange:
        if isinstance(package, str):
            allowed = self.named.get(package)
            if allowed is not None:
                return allowed
        raise KeyError(package)

    @override
    def __iter__(self) -> Iterator[_Package]:
        return iter(self.named)

    @override
    def __len__(self) -> int:
        return len(self.named)


class _NeedsFileSearchError(Exception):
    """A release number cannot represent the choice or its admission policy."""


class PythonFileResolution(CandidateResolution[_Choice, VersionRange, Requirement]):
    """Try PEP 440 version ranges before the catalogue's exact-file live search."""

    @override
    def try_live_candidates(self) -> dict[str, _Choice] | None:
        """Try release ranges, falling back when a file identity matters."""
        selected = self.try_live_releases()
        if selected is not None:
            return selected

        return super().try_live_candidates()

    def try_live_releases(self) -> dict[str, _Choice] | None:
        """Try live files using their release versions as solver choices."""
        self.provider.admission.require_remaining_rounds()

        # A nonempty model needs a decision and a completion round. Preserve
        # the file query's failure path when the release trial cannot finish.
        if not self.provider.roots or self.remaining_rounds == 1:
            return None

        query = _ReleaseProvider(self)
        resolver: Resolver[_Package, Version] = Resolver(
            query,
            max_iterations=self.remaining_rounds,
            range_type=VersionRange,
            root_version=_METADATA_VERSION,
        )

        if not self._check_root_listings(query, resolver):
            return None

        # Native constraints can answer extra names that the user never wrote.
        roots = _NamedRanges(self.provider.roots)
        constraints = _NamedRanges(self.provider.constraints)
        try:
            pins = resolver.resolve(roots, constraints)
        except ResolutionTerminatedError:
            raise
        except (_NeedsFileSearchError, ResolutionError):
            # A release-level failure can still have a solution using another file.
            pass
        else:
            selected = {
                name: query.files[name, version]
                for name, version in pins.items()
                if isinstance(name, str)
            }
            if query.accepts_files(selected) and self.admits_selection(selected):
                return selected
        finally:
            self.provider.admission.record_solver_stats(resolver.stats)
            self.provider.admission.spend(resolver.stats.rounds)

        return None

    def _check_root_listings(
        self, query: _ReleaseProvider[_Choice], resolver: Resolver[_Package, Version]
    ) -> bool:
        """Stop at the first proven conflict or defer a failed read to file search."""
        if not query.closed_listings or len(query.roots) == 1:
            return True

        # The first ranking needs every root listing. Use its exact bounds
        # here so a successful search can reuse the same candidate order.
        for package, required in query.roots.items():
            allowed = query.ranking_range(package, resolver.as_term_range(required))
            try:
                choices = query.catalogue.ordered(package, allowed)
            except ResolutionTerminatedError:
                raise
            except ResolutionError:
                return False

            if not choices:
                self.provider.check_cached_root(package)

        return True


class _ReleaseProvider(BaseProvider[_Package, Version], Generic[_Choice]):
    """Use one file per release for a disposable search over PEP 440 ranges."""

    def __init__(self, session: PythonFileResolution[_Choice]) -> None:
        self.catalogue = session.provider.catalogue
        self.roots = session.provider.roots
        self.constraints = session.provider.constraints
        self.root_order = {name: index for index, name in enumerate(self.roots)}
        self.file_trial_budget = session.remaining_rounds
        self.defer_builds = session.defer_builds
        self.preferred = session.preferred_candidate
        self.considered = session.provider.on_candidate_considered
        self.exact_dependencies = session.provider.admission.exact_dependencies
        self.closed_listings = not session.provider.extend_exact_listings

        self.files: dict[tuple[str, Version], _Choice] = {}
        self.empty_listings: set[str] = set()
        self.prepared_sources: dict[str, Mapping[str, VersionRange]] = {}
        self.source_input_conflicts: set[str] = set()
        self.files_by_version: dict[str, dict[Version, list[_Choice]]] = {}
        self.unchecked_releases: defaultdict[str, dict[Version, _Choice]] = defaultdict(
            dict
        )
        self.skipped_yanked: set[_Choice] = set()
        self.pins: dict[str, set[Requirement]] = {}
        for pin in session.provider.input_pins:
            self.pins.setdefault(self.catalogue.pin_project(pin), set()).add(pin)

        self.decisions: Mapping[_Package, Version] = {}
        self.ranges: Mapping[_Package, VersionRange] = {}
        self.clauses: list[Incompatibility[_Package, Version]] = []
        self.backtracks: list[str] = []
        self.backtrack_counts: dict[str, int] = {}

    def receive_decision_scan_hint(
        self,
        positive_ranges: Mapping[_Package, RangeProtocol[Version]],
        decisions: Mapping[_Package, Version],
    ) -> None:
        # The owning resolver constructs every bound with VersionRange.
        self.ranges = cast("Mapping[_Package, VersionRange]", positive_ranges)
        self.decisions = decisions

    @override
    def begin_decision_scan(self) -> Callable[[_Package], bool]:
        return lambda package: isinstance(package, tuple)

    @override
    def is_ready(self, package: _Package) -> bool:
        if isinstance(package, str):
            return True

        name, version = package
        return self.decisions.get(self.catalogue.base_name(name)) == version

    def ranking_range(
        self, package: str, version_range: RangeProtocol[Version]
    ) -> VersionRange:
        """Apply root constraints to the range the solver supplies for ranking."""
        allowed = self._version_range(version_range)
        constraint = self.constraints.get(package)
        if constraint is not None and package in self.roots:
            allowed &= constraint
        return allowed

    def prioritize(
        self,
        package: _Package,
        version_range: RangeProtocol[Version],
        conflict_counts: Mapping[_Package, int],
        culprit_counts: Mapping[_Package, int] | None = None,
    ) -> tuple[int, ...]:
        if not isinstance(package, str):
            return (-1,)

        allowed = self.ranking_range(package, version_range)
        base = self.catalogue.base_name(package)
        tier = compute_tier(
            package,
            conflict_counts.get(package, 0),
            0 if culprit_counts is None else culprit_counts.get(package, 0),
            culprit_counts,
            force_backtracked=package in self.backtrack_counts,
        )
        matches = len(self.catalogue.ordered(package, allowed))
        preferred = None if self.preferred is None else self.preferred(package)

        # Empty and single-file domains come first. For wider domains keep the
        # incumbent and input order ahead of the remaining file count.
        return (
            0,
            tier,
            min(matches, 2),
            int(preferred is None or preferred.version not in allowed),
            self.root_order.get(package, len(self.roots)),
            matches,
            int(base == package),
        )

    @staticmethod
    def _version_range(value: RangeProtocol[Version]) -> VersionRange:
        # PythonFileResolution constructs its resolver with this backend.
        return cast("VersionRange", value)

    def _prepare(
        self, choice: _Choice
    ) -> DependencyMetadata[VersionRange, Requirement] | None:
        data = self.catalogue.prepare(choice)
        if data is None:
            return None

        if (
            self.empty_listings
            and not self.empty_listings.isdisjoint(data.dependencies)
            and self.file_trial_budget
            >= _FILE_HANDOFF_ROUNDS_PER_CHOICE
            * len(self.catalogue.choices(choice.package))
        ):
            # Repeat the absence check over compact file domains.
            raise _NeedsFileSearchError

        # Even a release rejected by lookahead may declare an admitting pin.
        for pin in data.pins:
            self.pins.setdefault(self.catalogue.pin_project(pin), set()).add(pin)

        return data

    def _exclude_rejected_release(self, package: str, choice: _Choice) -> None:
        """Exclude a release only when every file has a definitive rejection."""
        if not self._file_rejected(choice):
            raise _NeedsFileSearchError

        # Listings are stable for the query. Index siblings only after a rejection.
        groups = self.files_by_version.get(package)
        if groups is None:
            groups = defaultdict(list)
            for candidate in self.catalogue.choices(package):
                groups[candidate.version].append(candidate)
            self.files_by_version[package] = groups

        if any(not self._file_rejected(sibling) for sibling in groups[choice.version]):
            raise _NeedsFileSearchError

        term: Term[_Package, Version] = Term(
            package, VersionRange.singleton(choice.version), positive=True
        )
        self.clauses.append(
            Incompatibility([term], cause=IncompatibilityCause.NO_VERSIONS)
        )

    def choose_version(
        self, package: _Package, version_range: RangeProtocol[Version]
    ) -> Version | None:
        if not isinstance(package, str):
            return (
                _METADATA_VERSION
                if self.has_satisfying_version(package, version_range)
                else None
            )

        allowed = self._version_range(version_range)
        base = self.catalogue.base_name(package)
        if base != package and (base_range := self.ranges.get(base)) is not None:
            narrowed = allowed & base_range
            if narrowed.is_empty and not allowed.is_empty and not base_range.is_empty:
                # Every extra requires its base at the same release. The
                # base range is a condition, since backtracking can change it.
                extra_term: Term[_Package, Version] = Term(
                    package, allowed, positive=True
                )
                base_term: Term[_Package, Version] = Term(
                    base, base_range, positive=True
                )
                self.clauses.append(
                    Incompatibility(
                        [extra_term, base_term], cause=IncompatibilityCause.DEPENDENCY
                    )
                )
                return None
            if narrowed != allowed:
                matching = next(self._live_files(package, narrowed), None)
                if matching is not None:
                    return matching.version

        choices = self._live_files(package, allowed)
        first = next(choices, None)
        if first is None:
            listed = self.catalogue.cached_choices(package)
            if self.closed_listings and listed is not None and not listed:
                self.empty_listings.add(package)
            return None
        if first.base != package:
            # Extra metadata is scheduled after the matching base choice.
            return first.version

        return self._scan_dependencies(package, first, choices)

    def _live_files(self, package: str, allowed: VersionRange) -> Iterator[_Choice]:
        """Keep a stable file identity for each version in this search."""
        for choice in self.catalogue.ordered(package, allowed):
            check_candidate_package(package, choice)
            if choice.yanked:
                if self._matches_pin(choice):
                    raise _NeedsFileSearchError

                self.skipped_yanked.add(choice)
                continue

            if not VersionRange.singleton(choice.version).is_subset(allowed):
                # A release decision cannot represent a bound on one equal label.
                raise _NeedsFileSearchError

            known = self.files.setdefault((package, choice.version), choice)
            if known is not choice and known != choice:
                if self._file_rejected(choice):
                    continue

                raise _NeedsFileSearchError

            if self.considered is not None:
                self.considered(choice)
            yield choice

    def _matches_pin(self, choice: _Choice) -> bool:
        base = choice.base
        return any(
            self.catalogue.pin_allows(pin, choice) for pin in self.pins.get(base, ())
        )

    def _file_rejected(self, choice: _Choice) -> bool:
        facts = self.catalogue.facts
        if choice in facts and facts[choice] is None:
            return True

        # An extra always requires this particular base file.
        if choice.base != choice.package:
            base = self.catalogue.base_candidate(choice)
            return base in facts and facts[base] is None

        return False

    def accepts_files(self, selected: Mapping[str, _Choice]) -> bool:
        """Check the concrete labels and any alternatives hidden by release search."""
        # A pin can be discovered after the release scan skipped the yanked file.
        # The exact search still has to prove that a selected parent permits it.
        if any(self._matches_pin(file) for file in self.skipped_yanked):
            return False

        discarded: dict[str, dict[Version, _Choice]] = {}
        for (package, version), choice in self.files.items():
            if selected.get(package) is choice:
                # Root and constraint ranges filtered the choice. A dependency
                # added later can distinguish equal versions by their label.
                data = self.catalogue.facts[choice]
                if data is None or any(
                    selected[child].version not in required
                    for child, required in data.dependencies.items()
                ):
                    return False

                continue

            # An extra can lose on its required base version before its file's
            # metadata contributes any dependency to the search.
            if choice in self.catalogue.facts:
                discarded.setdefault(package, {})[version] = choice

        return not any(
            self._has_untried_sibling(package, releases)
            for package, releases in discarded.items()
        )

    def _has_untried_sibling(
        self, package: str, releases: Mapping[Version, _Choice]
    ) -> bool:
        """Check for another file without indexing every release in the listing."""
        for file in self.catalogue.choices(package):
            tried = releases.get(file.version)
            if tried is None or file == tried or self._file_rejected(file):
                continue

            # The file search checks whether a selected parent permits a yank.
            if not file.yanked or self._matches_pin(file):
                return True
        return False

    def _blocking_decision(
        self, conflict: DecisionConflict | RangeConflict
    ) -> str | None:
        """Find a choice whose dependency conflict can be reconsidered."""
        child = conflict.package
        required = conflict.required
        root = self.roots.get(child)
        if root is not None:
            required &= root
        constraint = self.constraints.get(child)
        if constraint is not None:
            required &= constraint
        if required.is_empty:
            return None

        reconsider_root = isinstance(conflict, DecisionConflict) and root is not None
        allowed = required
        for name, version in self.decisions.items():
            if not isinstance(name, str):
                continue

            # Each release decision has already registered its exact file.
            data = self.catalogue.facts.get(self.files[name, version])
            imposed = data.dependencies.get(child) if data is not None else None
            if imposed is None:
                continue
            if imposed.is_disjoint(required):
                return name
            if reconsider_root:
                allowed &= imposed

        # A selected root can change to a known live release that still fits
        # the prepared requirements in this decision context.
        if reconsider_root and any(
            not choice.yanked for choice in self.catalogue.ordered(child, allowed)
        ):
            return child

        return None

    def _defer_preparation(
        self,
        choice: _Choice,
        conflict: DecisionConflict | RangeConflict | None,
        rejected: list[Incompatibility[_Package, Version]],
    ) -> bool | ReleaseProbeOutcome | None:
        """Decide or reconsider before preparing build-backed metadata."""
        if choice in self.catalogue.facts or self.catalogue.allows_metadata_lookahead(
            choice
        ):
            return None

        if conflict is None:
            self._reconsider_prepared_source(choice.package)
        elif (blocker := self._blocking_decision(conflict)) is not None:
            queue_blocker(blocker, self.backtrack_counts, self.backtracks)

            # Keep the dependency clause even if the parent cannot be revisited
            # directly. The solver can use it during ordinary conflict resolution.
            self.clauses.extend(rejected)
            return ReleaseProbeOutcome.RECONSIDER

        # Only the file search can try another wheel and restore the
        # original order if the trial fails.
        if self.defer_builds and self._has_build_alternative(choice):
            raise _NeedsFileSearchError

        return True

    def _has_build_alternative(self, choice: _Choice) -> bool:
        """Look for an untried release after an earlier choice failed."""
        package = choice.package
        files = self.catalogue.choices(package)
        if not any(
            file.version != choice.version and (package, file.version) in self.files
            for file in files
        ):
            return False

        allowed = self._input_range(package)
        return any(
            (package, file.version) not in self.files
            and file.version in allowed
            and not file.yanked
            and not self._file_rejected(file)
            and self.catalogue.allows_metadata_lookahead(file)
            for file in files
        )

    def _input_range(self, package: str) -> VersionRange:
        """Keep the user's bounds when reconsidering a release."""
        allowed = self.roots.get(package, VersionRange.full())
        constraint = self.constraints.get(package)
        return allowed if constraint is None else allowed & constraint

    def _reconsider_prepared_source(self, package: str) -> None:
        """Reuse the result of a deferred read before building the next file."""
        dependencies = self.prepared_sources.pop(package, None)
        if dependencies is None:
            return

        # The solver already has these dependencies. Only reconsider a choice
        # if the conflict still applies to the current decisions and ranges.
        conflict = find_dependency_conflict(
            dependencies, self.roots, self.decisions, self.ranges
        )
        if conflict is None or conflict.package == package:
            return

        blocker = self._blocking_decision(conflict)
        if blocker is None:
            return

        allowed = self._input_range(blocker)
        selected = self.decisions[blocker]
        if any(
            not choice.yanked
            and choice.version != selected
            and not self._file_rejected(choice)
            for choice in self.catalogue.ordered(blocker, allowed)
        ):
            queue_blocker(blocker, self.backtrack_counts, self.backtracks)

    def _record_prepared_source(
        self, package: str, dependencies: Mapping[str, VersionRange]
    ) -> None:
        """Hand off repeated source conflicts to the stable file order."""
        self.prepared_sources[package] = dependencies
        if not self._conflicts_with_input(dependencies):
            self.source_input_conflicts.discard(package)
            return

        if package in self.source_input_conflicts and self.file_trial_budget >= (
            _FILE_HANDOFF_ROUNDS_PER_CHOICE * len(self.catalogue.choices(package))
        ):
            # Input bounds reject successive source releases. File search can
            # keep scanning without reordering the listing after each conflict.
            raise _NeedsFileSearchError

        self.source_input_conflicts.add(package)

    def _conflicts_with_input(self, dependencies: Mapping[str, VersionRange]) -> bool:
        """Recognize conflicts that changing another selected file cannot resolve."""
        for child, required in dependencies.items():
            root = self.roots.get(child)
            constraint = self.constraints.get(child)
            allowed = constraint if root is None else root
            if root is not None and constraint is not None:
                allowed = root & constraint

            if allowed is not None and required.is_disjoint(allowed):
                return True

        return False

    def _dependency_conflict(
        self, dependencies: Mapping[str, VersionRange], *, check_decisions: bool
    ) -> DecisionConflict | RangeConflict | None:
        conflict = find_dependency_conflict(
            dependencies,
            self.roots,
            self.decisions if check_decisions else None,
            self.ranges,
        )

        # A literal can reject "1" while admitting "1.0". A clause about their
        # shared numeric version would leave the same decision available.
        if isinstance(conflict, DecisionConflict) and not conflict.required.is_disjoint(
            VersionRange.singleton(conflict.version)
        ):
            raise _NeedsFileSearchError

        return conflict

    def _scan_dependencies(
        self, package: str, first: _Choice, rest: Iterable[_Choice]
    ) -> Version | None:
        """Keep the dependency clauses for releases skipped during this scan."""
        rejected: list[Incompatibility[_Package, Version]] = []
        first_rejection: tuple[_Choice | None, DecisionConflict | RangeConflict | None]
        first_rejection = (None, None)
        first_contextual_rejection: _Choice | None = None
        common_blocker: DecisionConflict | None = None

        def probe(
            name: str, choice: _Choice, *, check_decisions: bool
        ) -> bool | ReleaseProbeOutcome | None:
            nonlocal first_rejection, first_contextual_rejection, common_blocker
            deferred = self._defer_preparation(choice, first_rejection[1], rejected)
            if deferred is not None:
                return deferred

            data = self._prepare(choice)
            if data is None:
                self._exclude_rejected_release(name, choice)
                return None

            conflict = self._dependency_conflict(
                data.dependencies, check_decisions=check_decisions
            )
            if conflict is None or conflict.package == name:
                return True

            first_rejection = (
                (choice, conflict) if first_rejection[1] is None else first_rejection
            )
            root_conflict = isinstance(conflict, RangeConflict) and conflict.root
            if first_contextual_rejection is None and not root_conflict:
                first_contextual_rejection = choice
                common_blocker = (
                    conflict if isinstance(conflict, DecisionConflict) else None
                )
            elif (
                common_blocker is not None
                and not root_conflict
                and conflict.package != common_blocker.package
            ):
                # Another dependency can fail first. Reconsider the original decision
                # only if this release independently rules out that same version.
                required = data.dependencies.get(common_blocker.package)
                common_blocker = (
                    common_blocker
                    if required is not None and common_blocker.version not in required
                    else None
                )

            parent: Term[_Package, Version] = Term(
                name, VersionRange.singleton(choice.version), positive=True
            )
            child: Term[_Package, Version] = Term(
                conflict.package, conflict.required, positive=False
            )
            rejected.append(
                Incompatibility([parent, child], cause=IncompatibilityCause.DEPENDENCY)
            )
            # A root bound rules out this release in every decision context.
            return None if root_conflict else False

        def reconsider(_name: str) -> bool:
            nonlocal first_rejection
            if common_blocker is None:
                return False

            # Let the first blocked release's dependency drive the backjump.
            first_rejection = first_contextual_rejection, common_blocker
            queue_blocker(
                common_blocker.package, self.backtrack_counts, self.backtracks
            )
            return True

        selected, _, reconsidered = scan_release_batch(
            package, chain((first,), rest), probe, reconsider=reconsider
        )
        if reconsidered:
            selected = first_rejection[0]
        else:
            self.clauses.extend(rejected)
        return None if selected is None else selected.version

    @override
    def consume_pending_clauses(self) -> list[Incompatibility[_Package, Version]]:
        pending = self.clauses
        self.clauses = []
        return pending

    @override
    def consume_force_backtrack_targets(self) -> list[_Package]:
        targets: list[_Package] = [*self.backtracks]
        self.backtracks.clear()
        return targets

    def has_satisfying_version(
        self, package: _Package, version_range: RangeProtocol[Version]
    ) -> bool:
        if not isinstance(package, str):
            return _METADATA_VERSION in version_range

        return any(
            not choice.yanked
            for choice in self.catalogue.ordered(
                package, self._version_range(version_range)
            )
        )

    def _prepare_decision(
        self, choice: _Choice
    ) -> DependencyMetadata[VersionRange, Requirement]:
        """Check files hidden by earlier decisions before preparing an archive."""
        deferred = choice.package == choice.base and choice not in self.catalogue.facts
        earlier = self.unchecked_releases[choice.package]
        if deferred and earlier:
            # A build error would prevent the final file check. Switch early
            # only if the file solver can afford to revisit these releases.
            retry_cost = _FILE_HANDOFF_ROUNDS_PER_CHOICE * len(self.files)
            if self.file_trial_budget >= retry_cost and self._has_untried_sibling(
                choice.package, earlier
            ):
                raise _NeedsFileSearchError

            # Later pins can change eligibility. Final validation checks
            # every discarded release again against the completed selection.
            earlier.clear()

        data = self._prepare(choice)
        if data is None:
            raise _NeedsFileSearchError

        earlier[choice.version] = choice
        if deferred:
            self._record_prepared_source(choice.package, data.dependencies)

        return data

    def get_dependencies(
        self, package: _Package, version: Version
    ) -> dict[_Package, RangeProtocol[Version]]:
        if isinstance(package, str):
            choice = self.files[package, version]
            base = choice.base
            if base != package:
                return {
                    base: VersionRange.singleton(version),
                    (package, version): _METADATA_RANGE,
                }
        else:
            choice = self.files[package]
            base = choice.base
            base_file = self.files.get((base, choice.version))
            if not self.is_ready(package) or base_file != self.catalogue.base_candidate(
                choice
            ):
                raise _NeedsFileSearchError

        data = self._prepare_decision(choice)
        dependencies: dict[_Package, RangeProtocol[Version]] = dict(
            data.dependencies.items()
        )
        if self.exact_dependencies is not None:
            for child in self.exact_dependencies(choice):
                name = child.package
                if name not in dependencies:
                    msg = f"Exact candidate {child!r} has no prepared dependency edge"
                    raise ResolutionInvariantError(msg)

                # A release choice can bind a known file (including its own base).
                # An unseen exact file belongs to the file search, before another
                # artifact's listing or metadata is requested for that requirement.
                if self.files.get((name, child.version)) != child:
                    raise _NeedsFileSearchError

                dependencies[name] &= VersionRange.singleton(child.version)
        return dependencies

    def widen_decision(self, package: _Package, version: Version) -> None:
        # Dependency facts belong to the actual selected file at this release.
        del package, version
