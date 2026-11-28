"""Resolve yanked candidates through permission and metadata proxies."""

from __future__ import annotations

__lazy_modules__ = (
    "collections",
    "nab_candidates.candidate_tokens",
    "nab_provider._provider.listing_diagnosis",
    "nab_provider.diagnostics",
    "nab_provider.extra_keys",
    "nab_provider.ranges",
    "nab_provider.yank_candidates",
    "nab_resolver.errors",
    "nab_resolver.ranges",
    "nab_resolver.types",
)

from collections import deque
from typing import TYPE_CHECKING

from nab_candidates.candidate_tokens import CandidateTokenRange
from nab_candidates.provider import (
    MetadataProxy,
    Package,
    PermissionProxy,
    PreferenceProvider,
)
from nab_candidates.releases import PreparedVersionResolution
from nab_resolver.errors import ResolutionError, ResolutionTerminatedError
from nab_resolver.priority import TIER_AFFECTED, compute_tier
from nab_resolver.ranges import IntegerRangeMembership, Range
from nab_resolver.resolver import DEFAULT_MAX_ITERATIONS
from nab_resolver.types import Incompatibility, IncompatibilityCause, Term

from ._compat import override
from ._provider.listing_diagnosis import MetadataBlock, metadata_diagnostic
from .diagnostics import ResolutionMessage
from .extra_keys import split_extra
from .ranges import VersionRange, require_version_range
from .yank_candidates import Candidate, YankCandidates, add_range, is_pin, merge_stats
from .yank_preference import (
    IncompletePreferenceError,
    PreferenceScope,
    PreparationStatus,
    YankPreference,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

    from packaging.requirements import Requirement
    from packaging.version import Version

    from nab_resolver.types import RangeProtocol, RootRequirement

    from .diagnostics import Diagnostic
    from .errors import YankAdmissionRequiredError
    from .provider import Provider

__all__ = ["MetadataProxy", "PermissionProxy", "YankProxyProvider"]
_MAX_SOLVER_ROUNDS = DEFAULT_MAX_ITERATIONS
_ROOT_SCOPE = PreferenceScope()


class _AdmissionRequiredError(Exception):
    """An encountered exact pin requires the admission search."""


class YankProxyProvider(PreferenceProvider["Candidate", "VersionRange", "Requirement"]):
    """Use internal packages to enforce yank permission in PubGrub."""

    def __init__(
        self,
        provider: Provider,
        factory: Callable[[], Provider],
        roots: Sequence[RootRequirement[str, Version]],
        requirements: Sequence[Requirement],
        constraint_ranges: Mapping[str, VersionRange],
        *,
        preferences: Mapping[str, Version],
        preference: YankPreference | None = None,
        scope: PreferenceScope = _ROOT_SCOPE,
    ) -> None:
        """Retain original declarations and target policy for lazy admission."""
        self.root_requirements = tuple(roots)
        if preference is None:
            catalogue = YankCandidates(provider, factory, preferences=preferences)
            root_ranges: dict[str, VersionRange] = {}
            for root in roots:
                constraint = require_version_range(root.package, root.constraint)
                add_range(root_ranges, root.package, constraint)
            pins = tuple(req for req in requirements if is_pin(req))
            preference = YankPreference(
                catalogue,
                root_ranges,
                pins,
                constraint_ranges,
                max_steps=_MAX_SOLVER_ROUNDS,
            )
        self._native_preference = preference
        super().__init__(preference, scope=scope)
        self._mixed_release_packages: set[str] = set()
        self._dependency_parents: dict[str, set[str]] = {}
        self._last_dependencies: dict[str, tuple[int, dict[str, Range[int]]]] = {}
        self.live_trial = False
        self._trial_pins = self.input_pins
        self._full_version_range = VersionRange.full()
        self._full_integer_range: Range[int] = Range.full()
        self._metadata_version = self._token_ranges.singleton(0)
        self._integer_membership = IntegerRangeMembership()

    @property
    @override
    def preference(self) -> YankPreference:
        """The scoped search whose selected files the native provider can adopt."""
        return self._native_preference

    @property
    @override
    def catalogue(self) -> YankCandidates:
        """The native catalogue retaining fetched candidate metadata."""
        return self.preference.catalogue

    @override
    def encode_range(self, package: str, allowed: VersionRange) -> Range[int]:
        """Translate a version constraint into distinct candidate choices."""
        self.catalogue.choices(package)
        if package in self.catalogue.missing_listings:
            self.incomplete = True

        # An extra requires its own base version. Root requirements and user
        # constraints on that base apply even before the solver chooses it.
        base, _extra = split_extra(package)
        allowed &= self.constraints.get(base, self._full_version_range)
        if base in self.roots:
            allowed &= self.roots[base]

        choices = self.catalogue.ordered(package, allowed)
        if choices and package not in self._mixed_release_packages:
            first_is_prerelease = choices[0].version.is_prerelease
            if any(
                choice.version.is_prerelease != first_is_prerelease
                for choice in choices
            ):
                self._mixed_release_packages.add(package)
        encoded = self._token_ranges.from_versions(
            self.identify(candidate)
            for candidate in choices
            if self.eligible(candidate)
        )
        if self.live_trial and encoded.is_empty and self.decisions:
            withdrawn = [candidate for candidate in choices if candidate.withdrawn]
            if withdrawn and self._selected_parent_declares_pin(withdrawn):
                # The admission search checks the witness against the final choices.
                raise _AdmissionRequiredError

        return encoded

    def _selected_parent_declares_pin(self, withdrawn: Sequence[Candidate]) -> bool:
        """Whether a reachable live decision declares a pin for this empty domain."""
        pending = deque(self.roots)
        seen = set(pending)
        while pending:
            package = pending.popleft()
            token = self.decisions.get(package)
            if token is None:
                continue

            # Live trials select only non-yanked candidates. Their metadata may
            # still be pending when another parent requires a withdrawn release.
            candidate = self.items[token]
            data = self.catalogue.prepare(candidate)
            if data is None:
                if candidate in self.catalogue.unavailable:
                    self.incomplete = True
                continue

            if any(
                self.catalogue.pin_allows(pin, choice)
                for pin in data.pins
                for choice in withdrawn
            ):
                return True

            for child in data.dependencies:
                if child not in seen:
                    seen.add(child)
                    pending.append(child)

        return False

    @override
    def receive_decision_scan_hint(
        self,
        positive_ranges: Mapping[Package, RangeProtocol[int]],
        decisions: Mapping[Package, int],
    ) -> None:
        """Refresh permission and readiness after propagation or backtracking."""
        self.decisions = decisions
        self.positive = positive_ranges
        if self.live_trial:
            return
        self.supports = self.ground()
        for token, support in self.supports.items():
            if self.items[token].withdrawn:
                proofs = self.proofs.setdefault(PermissionProxy(token), {})
                if support not in proofs:
                    proofs[support] = len(proofs) + 1

    @override
    def is_ready(self, package: Package) -> bool:
        """Wait for an exact-pin reason before preparing yanked metadata."""
        if self.live_trial:
            return True
        if isinstance(package, MetadataProxy):
            return package.candidate in self.supports
        if isinstance(package, PermissionProxy):
            allowed: RangeProtocol[int] = self.positive.get(
                package, self._full_integer_range
            )
            return any(v in allowed for v in self.proofs.get(package, {}).values())
        return True

    @override
    def prioritize(
        self,
        package: Package,
        version_range: RangeProtocol[int],
        conflict_counts: Mapping[Package, int],
        culprit_counts: Mapping[Package, int] | None = None,
    ) -> tuple[int, int]:
        """Propagate a conflicted live package's metadata before unrelated choices."""
        del version_range
        if isinstance(package, str):
            # Restarts must revise real-package order while permission stays lazy.
            tier = compute_tier(
                package,
                conflict_counts.get(package, 0),
                0 if culprit_counts is None else culprit_counts.get(package, 0),
                culprit_counts,
            )
            # Revisit a repeatedly conflicting live package before trying more
            # unrelated releases. Otherwise wait for parent prerelease requirements.
            if self.live_trial and tier == TIER_AFFECTED:
                return (0, tier)
            return (2 if package in self._mixed_release_packages else 0, tier)

        if isinstance(package, MetadataProxy):
            if self.live_trial and conflict_counts:
                # A different release of a package involved in a conflict can
                # narrow the choices that would otherwise be made next.
                parent = self.items[package.candidate].package
                if conflict_counts.get(parent, 0) or (
                    culprit_counts is not None and culprit_counts.get(parent, 0)
                ):
                    return (-1, 0)
            return (1, 0)

        return (3, 0)

    @override
    def block_context(self, package: Package) -> None:
        """Reject selected choices without excluding a candidate globally."""
        terms: list[Term[Package, int]] = [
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
    def eligible(self, candidate: Candidate) -> bool:
        """Apply this check's parent versions and non-yanked restrictions."""
        if candidate.withdrawn:
            if self.live_trial:
                if any(
                    self.catalogue.pin_allows(pin, candidate)
                    for pin in self._trial_pins
                ):
                    raise _AdmissionRequiredError
                return False
            if candidate.base in self.scope.live:
                return False

        fixed = self.fixed.get(candidate.package)
        return fixed is None or fixed == candidate

    @override
    def choose_version(
        self, package: Package, version_range: RangeProtocol[int]
    ) -> int | None:
        """Choose a candidate or explain why its current context cannot proceed."""
        if not self.is_ready(package):
            self.block_context(package)
            return None
        if isinstance(package, str):
            return self._choose_candidate(package, version_range)
        if isinstance(package, PermissionProxy):
            return next(
                (
                    v
                    for v in self.proofs.get(package, {}).values()
                    if self._integer_membership.contains(version_range, v)
                ),
                None,
            )
        token = package.candidate
        candidate = self.items[token]
        if candidate.withdrawn:
            selected = {
                name: self.items[value]
                for name, value in self.decisions.items()
                if isinstance(name, str)
            }
            status = self.preference.check(candidate, selected, self.scope)
            if status is not PreparationStatus.ALLOWED:
                self.incomplete |= status is PreparationStatus.INCOMPLETE
                self.block_context(package)
                return None
        data = self.catalogue.prepare(candidate)
        if data is None:
            if candidate in self.catalogue.unavailable:
                self.incomplete = True
            return None
        return 0 if self._integer_membership.contains(version_range, 0) else None

    def _choose_candidate(
        self, package: str, version_range: RangeProtocol[int]
    ) -> int | None:
        """Choose an eligible package candidate within the encoded range."""
        for order in self._ordering_ranges(package):
            for candidate in self.catalogue.ordered(package, order):
                if not self.eligible(candidate):
                    continue
                token = self.identify(candidate)
                if self._integer_membership.contains(version_range, token):
                    return token
        return None

    def _ordering_ranges(self, package: str) -> Iterator[VersionRange]:
        """Rank prereleases using the requirements of the currently selected parents."""
        constraint = self.constraints.get(package, self._full_version_range)
        if package in self._mixed_release_packages:
            required = self.roots.get(package, self._full_version_range) & constraint
            for parent in self._dependency_parents.get(package, ()):
                token = self.decisions.get(parent)
                if token is not None:
                    data = self.catalogue.facts.get(self.items[token])
                    if data is not None and package in data.dependencies:
                        required &= data.dependencies[package]
            if required != constraint:
                yield required

        # Only the solver's encoded range can rule out a candidate. A previous
        # metadata read can tell us how to rank it before its clause is active.
        yield constraint

    @override
    def get_dependencies(
        self, package: Package, version: int
    ) -> dict[Package, Range[int]]:
        """Return dependencies for a candidate or selected permission reason."""
        if isinstance(package, str):
            candidate = self.items[version]
            result: dict[Package, Range[int]] = {
                MetadataProxy(version): self._metadata_version
            }
            if candidate.withdrawn:
                result[PermissionProxy(version)] = self._full_integer_range
            base, extra = split_extra(package)
            if extra is not None:
                underlying = Candidate(
                    base, candidate.version, withdrawn=candidate.withdrawn
                )
                result[base] = self._token_ranges.singleton(self.identify(underlying))
            return result
        if isinstance(package, PermissionProxy):
            support = next(s for s, v in self.proofs[package].items() if v == version)
            return {
                self.items[i].package: self._token_ranges.singleton(i) for i in support
            }

        token = package.candidate
        parent = self.items[token]
        dependencies: dict[Package, Range[int]] = {}
        for child, allowed in self._encode_dependencies(token, parent).items():
            if child in self._mixed_release_packages:
                self._dependency_parents.setdefault(child, set()).add(parent.package)
            dependencies[child] = allowed
        return dependencies

    def _encode_dependencies(
        self, token: int, parent: Candidate
    ) -> dict[str, Range[int]]:
        """Translate one candidate's prepared requirements for this query."""
        cached = self._last_dependencies.get(parent.package)
        if cached is not None and cached[0] == token:
            return cached[1]

        data = self.catalogue.prepared_data(parent)
        self._trial_pins = (*self.input_pins, *data.pins)
        try:
            encoded = {
                child: self.encode_range(child, allowed)
                for child, allowed in data.dependencies.items()
            }
        finally:
            self._trial_pins = self.input_pins

        # A newly selected parent can authorize a withdrawn release when a
        # dependency has no live candidates. Recheck those domains on each visit.
        if self.live_trial and all(
            not allowed.is_empty for allowed in encoded.values()
        ):
            self._last_dependencies[parent.package] = token, encoded
        return encoded

    @override
    def new_query(self, scope: PreferenceScope) -> YankProxyProvider:
        """Share cached metadata and candidate identities with a new provider."""
        query = YankProxyProvider(
            self.catalogue.provider,
            self.catalogue.factory,
            self.root_requirements,
            self.input_pins,
            self.constraints,
            preferences=self.catalogue.preferences,
            preference=self.preference,
            scope=scope,
        )
        query.items = self.items
        query.identities = self.identities
        query.package_tokens = self.package_tokens
        query._integer_membership = self._integer_membership
        return query

    @override
    def run_query(
        self, scope: PreferenceScope, *, live_trial: bool = False
    ) -> dict[str, Candidate]:
        """Resolve under one set of restrictions with the shared work budget."""
        query: YankProxyProvider = self.new_query(scope)
        # The public provider exposes exact points. Only this solver and its
        # private query exchange half-open cells, including the metadata token.
        query._token_ranges = CandidateTokenRange
        query._metadata_version = CandidateTokenRange.singleton(0)
        query.live_trial = live_trial
        return query.solve_query()

    def _failure_diagnostics(
        self, incompatibility: Incompatibility[Package, int]
    ) -> tuple[tuple[str, Diagnostic], ...]:
        """Translate final proof leaves into the original package requirements."""
        failures: dict[str, VersionRange] = {}
        rejections: dict[str, dict[Candidate, MetadataBlock]] = {}
        for node in incompatibility.walk():
            for package, allowed in self.empty_requirements(node):
                failures[package] = (
                    failures.get(package, VersionRange.empty()) | allowed
                )
            if node.cause is IncompatibilityCause.NO_VERSIONS:
                for term in node.terms:
                    proxy = term.package
                    if isinstance(proxy, MetadataProxy):
                        candidate = self.items[proxy.candidate]
                        block = self.catalogue.rejections.get(candidate)
                        if block is not None:
                            rejections.setdefault(candidate.package, {})[candidate] = (
                                block
                            )

        entries: list[tuple[str, Diagnostic]] = []
        for package, allowed in failures.items():
            diagnostic = self.catalogue.provider.get_no_versions_reason(
                package, allowed
            )
            if diagnostic is not None:
                entries.append((package, diagnostic))
        entries.extend(
            (
                package,
                metadata_diagnostic(
                    self.catalogue.provider,
                    split_extra(package)[0],
                    tuple(blocks.values()),
                ),
            )
            for package, blocks in rejections.items()
        )
        return tuple(entries)

    def resolve(
        self, *, withdrawal: YankAdmissionRequiredError | None = None
    ) -> tuple[dict[str, Version], Provider]:
        """Check alternatives to a withdrawn release before adopting exact files."""
        session = _NativeResolution(
            self,
            withdrawal=withdrawal,
            preferred_candidate=self.catalogue.preferred_candidate
            if self.catalogue.preferences
            else None,
        )
        try:
            selected = session.select()
        except ResolutionError as exc:
            proof = exc.incompatibility
            if proof is None or isinstance(
                exc, (IncompletePreferenceError, ResolutionTerminatedError)
            ):
                raise
            entries = self._failure_diagnostics(proof)
            summary = "no solution satisfies the requirements and yanked-file policy"
            message = ResolutionMessage(summary, entries)
            error = ResolutionError(message)
            error.verbose_message = message.render(verbose=True)
            raise error from exc
        finally:
            self._integer_membership.clear()

            merge_stats(self.catalogue.provider.stats, self.catalogue.child_stats)
        return self.preference.adopt(selected)


class _NativeResolution(PreparedVersionResolution["Candidate"]):
    """Use shared release ranges and the target's exact-file admission policy."""

    def __init__(
        self,
        query: YankProxyProvider,
        *,
        withdrawal: YankAdmissionRequiredError | None,
        preferred_candidate: Callable[[str], Candidate | None] | None,
    ) -> None:
        super().__init__(query, preferred_candidate=preferred_candidate, try_live=True)
        self._query = query
        self._withdrawal = withdrawal

    @override
    def try_live_candidates(self) -> dict[str, Candidate] | None:
        withdrawal = self._withdrawal
        if (
            withdrawal is not None
            and self.remaining_rounds > 1
            and self._has_live_release_alternative(withdrawal)
        ):
            return super().try_live_candidates()

        return self.try_live_files()

    def _has_live_release_alternative(
        self, withdrawal: YankAdmissionRequiredError
    ) -> bool:
        name = withdrawal.package
        choices = self._query.catalogue.choices(name)
        if any(
            not choice.withdrawn and choice.version == withdrawal.version
            for choice in choices
        ):
            # The blocked release has live and yanked files at the same version.
            return False

        # Only the original target bounds are fixed across backtracking.
        allowed = self._query.roots.get(name, VersionRange.full())
        constraint = self._query.constraints.get(name)
        if constraint is not None:
            allowed &= constraint

        return any(
            not choice.withdrawn and choice.version in allowed for choice in choices
        )

    @override
    def try_live_files(self) -> dict[str, Candidate] | None:
        try:
            return self._query.run_query(_ROOT_SCOPE, live_trial=True)
        except _AdmissionRequiredError:
            # A matching pin makes the full admission proof relevant.
            return None
