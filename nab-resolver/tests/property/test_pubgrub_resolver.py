"""Property tests for the PubGrub resolver's correctness invariants.

This file walks `solver.md`_'s "Overview" and "The Algorithm"
sections paragraph by paragraph and adds a property test for each
invariant the algorithm is required to maintain.  Where the spec
states a property as natural language, the test class docstring
quotes it verbatim.  Some classes here state invariants from the
broader Boolean-satisfiability literature that the spec relies on
without restating; those classes drop the ``Quote`` prefix to make
the distinction visible.

.. _solver.md: https://github.com/dart-lang/pub/blob/master/doc/solver.md
"""

# Spec quotations preserve set-theoretic operators verbatim; long
# lines are reproduced as written.

from __future__ import annotations

from contextlib import suppress
from typing import TYPE_CHECKING

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from nab_resolver._compat import override
from nab_resolver.errors import ResolutionError, ResolutionLimitError
from nab_resolver.ranges import Range
from nab_resolver.resolver import Resolver, ResolverObserver

from ..solver_fixtures import is_proven_conflict
from .graph_oracles import Graph
from .providers import (
    FuzzProvider,
    OldestFirstProvider,
    PromotingFuzzProvider,
    brute_force_has_solution,
    reachable_packages,
    resolve_or_prove_conflict,
    verify_solution,
)
from .strategies import (
    BRUTE_FORCE_SETTINGS,
    PROPERTY_SETTINGS,
    deep_chain_graphs,
    dependency_graphs,
    dependency_ranges,
    empty_dep_graphs,
    graph_and_constraints,
    guaranteed_solvable_graphs,
    mutual_back_edge_graphs,
    mutual_dep_exhaustive_graphs,
    pinning_cascade_graphs,
    single_version_conflict_graphs,
    small_exhaustive_graphs,
    wide_fan_in_graphs,
)

if TYPE_CHECKING:
    from nab_resolver.types import Incompatibility

pytestmark = pytest.mark.property

# Per-test timeout: individual resolutions must finish in a few seconds.
RESOLUTION_TIMEOUT_SECONDS = 5


class _MonotonicityObserver(ResolverObserver[str, int]):
    """Check each learn step against the previous incompatibility count."""

    def __init__(self, resolver: Resolver[str, int]) -> None:
        self._resolver = resolver
        self._previous_size = 0

    @override
    def on_learned(self, incompatibility: Incompatibility[str, int]) -> None:
        del incompatibility
        size = len(self._resolver.incompatibilities)
        assert size >= self._previous_size
        self._previous_size = size


class _DenseLevelsObserver(ResolverObserver[str, int]):
    """Check decision depth after each backjump, for runs without restarts."""

    def __init__(self) -> None:
        self.violations: list[str] = []
        # The level just before each on_decision: starts at 1 (the
        # virtual ROOT decision), updates on backjump.
        self._current_level: int = 1

    @override
    def on_decision(self, package: str, version: int, level: int) -> None:
        expected = self._current_level + 1
        if level != expected:
            self.violations.append(
                f"on_decision saw level {level}, expected {expected}"
            )
        self._current_level = level

    @override
    def on_backjump(self, from_level: int, to_level: int) -> None:
        del from_level
        self._current_level = to_level


class _InvariantObserver(ResolverObserver[str, int]):
    """Check the jump destination and each learned clause as they arrive."""

    @override
    def on_backjump(self, from_level: int, to_level: int) -> None:
        assert 1 <= to_level < from_level

    @override
    def on_learned(self, incompatibility: Incompatibility[str, int]) -> None:
        assert incompatibility.terms


class TestQuoteResolverNeverCrashes:
    """solver.md § Overview, paragraph 4:

    > "At a high level, Pubgrub works like many other search
    > algorithms. Its core loop involves speculatively choosing
    > package versions that match outstanding dependencies. Eventually
    > one of two things happens:
    >
    > * All dependencies are satisfied, in which case a solution has
    >   been found and Pubgrub has succeeded.
    >
    > * It finds a dependency that can't be satisfied, in which case
    >   the current set of versions are incompatible and the solver
    >   needs to backtrack."

    The implementation must reach one of these two outcomes on any
    well-typed input, never crash with an unexpected exception.

    Reference:
    https://github.com/dart-lang/pub/blob/master/doc/solver.md#overview
    """

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 200)
    @given(graph=dependency_graphs())
    @PROPERTY_SETTINGS
    def test_never_crashes(self, graph: Graph) -> None:
        """A generated graph solves or produces a dependency-conflict proof."""
        provider = FuzzProvider(graph)
        resolver = Resolver(provider, max_iterations=1000)
        resolve_or_prove_conflict(resolver, {"root": Range.singleton(1)})

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 200)
    @given(graph=dependency_graphs())
    @PROPERTY_SETTINGS
    def test_terminates(self, graph: Graph) -> None:
        """Resolution stops within ``max_iterations``."""
        provider = FuzzProvider(graph)
        resolver = Resolver(provider, max_iterations=1000)

        with suppress(ResolutionLimitError):
            resolve_or_prove_conflict(resolver, {"root": Range.singleton(1)})

        assert resolver.stats.decisions <= resolver.max_iterations + 1


class TestQuoteSolutionsAreValid:
    """solver.md § Overview, paragraph 2:

    > "Given a universe of package versions with constrained
    > dependencies on one another, one of which is designated as the
    > root, version solving is the problem of finding a set of package
    > versions such that
    >
    > * each version's dependencies are satisfied;
    > * only one version of each package is selected; and
    > * no extra packages are selected, that is, all selected packages
    >   are transitively reachable from the root package."

    The resolver may not return a solution that fails any of these
    three conditions.

    Reference:
    https://github.com/dart-lang/pub/blob/master/doc/solver.md#overview
    """

    @pytest.mark.parametrize("provider_type", [FuzzProvider, OldestFirstProvider])
    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 200)
    @given(graph=dependency_graphs())
    @PROPERTY_SETTINGS
    def test_solutions_are_valid(
        self, provider_type: type[FuzzProvider], graph: Graph
    ) -> None:
        """Every selected dependency must be present and satisfy its requirement."""
        requirements = {"root": Range[int].singleton(1)}
        resolver = Resolver(provider_type(graph), max_iterations=1000)

        solution = resolve_or_prove_conflict(resolver, requirements)

        if solution is not None:
            verify_solution(solution, requirements, graph)

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 200)
    @given(graph=dependency_graphs())
    @PROPERTY_SETTINGS
    def test_no_extra_packages(self, graph: Graph) -> None:
        """All packages in the solution are reachable from root."""
        provider = FuzzProvider(graph)
        resolver = Resolver(provider, max_iterations=1000)
        solution = resolve_or_prove_conflict(resolver, {"root": Range.singleton(1)})
        if solution is None:
            return

        assert set(solution) == reachable_packages(solution, graph, {"root"})


class TestDeterministic:
    """The PubGrub spec does not state determinism explicitly, but
    every constructive step in the algorithm is a pure function of
    the partial solution and the input incompatibilities.  Given an
    identical (provider, requirements) pair, ``Resolver.resolve``
    must produce identical output every time.

    Determinism is required by the lockfile semantics in nab: a user
    re-running ``nab lock`` over the same inputs must get the same
    pins.
    """

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 200)
    @given(graph=dependency_graphs())
    @PROPERTY_SETTINGS
    def test_deterministic(self, graph: Graph) -> None:
        """Two resolutions of the same graph produce equal results."""
        requirements = {"root": Range[int].singleton(1)}
        first = Resolver(FuzzProvider(graph), max_iterations=1000)
        second = Resolver(FuzzProvider(graph), max_iterations=1000)

        original = resolve_or_prove_conflict(first, requirements)
        repeated = resolve_or_prove_conflict(second, requirements)

        assert repeated == original


class TestQuoteIncompatibilityMonotonicity:
    """solver.md § Overview, paragraph 5:

    > "Recording the root causes of conflicts allows Pubgrub to
    > avoid retreading dead ends in the search space when the
    > context has changed. This makes the solver substantially more
    > efficient than a naïve search algorithm when there are
    > consistent causes for each conflict."

    Learned incompatibilities are never retracted.  Without this
    guarantee the resolver could re-derive the same conflict in a
    loop and never make progress.

    Reference:
    https://github.com/dart-lang/pub/blob/master/doc/solver.md#overview
    """

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 200)
    @given(graph=dependency_graphs())
    @PROPERTY_SETTINGS
    def test_incompatibilities_only_grow(self, graph: Graph) -> None:
        """Each learn step preserves or grows the incompatibility-set size."""
        provider = FuzzProvider(graph)
        resolver = Resolver(provider, max_iterations=1000)
        resolver.observer = _MonotonicityObserver(resolver)

        resolve_or_prove_conflict(resolver, {"root": Range.singleton(1)})


def _check_backjumps(provider: FuzzProvider | PromotingFuzzProvider) -> None:
    resolver = Resolver(provider, observer=_InvariantObserver(), max_iterations=1000)
    resolve_or_prove_conflict(resolver, {"root": Range.singleton(1)})


class TestQuoteBackjumpsGoDown:
    """solver.md § Conflict Resolution, the backtracking step:

    > "Backtrack by removing all assignments whose decision level is
    > greater than ``previousSatisfierLevel``."

    Strict downward motion means ``previousSatisfierLevel <
    currentLevel`` for every backjump; backjumping in place or
    upward indicates an infinite loop or a bug in the
    satisfier-search routine.  Backjumping below the root (level 1)
    would drop decisions the user made.

    Each test uses a different graph generator: random, mutual-dep,
    fan-in, and a promoting provider.  All four generator/provider
    combinations have historically exposed backjump bugs.

    Reference:
    https://github.com/dart-lang/pub/blob/master/doc/solver.md#conflict-resolution
    """

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 200)
    @given(graph=dependency_graphs())
    @PROPERTY_SETTINGS
    def test_random_graphs(self, graph: Graph) -> None:
        """Random graphs preserve the backjump-strictly-downward invariant."""
        _check_backjumps(FuzzProvider(graph))

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 200)
    @given(graph=mutual_back_edge_graphs())
    @PROPERTY_SETTINGS
    def test_mutual_back_edges(self, graph: Graph) -> None:
        """Mutual-dep graphs preserve the backjump-strictly-downward invariant."""
        _check_backjumps(FuzzProvider(graph))

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 200)
    @given(graph=wide_fan_in_graphs())
    @PROPERTY_SETTINGS
    def test_wide_fan_in(self, graph: Graph) -> None:
        """Wide-fan-in graphs preserve the backjump-strictly-downward invariant."""
        _check_backjumps(FuzzProvider(graph))

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 200)
    @given(
        graph=dependency_graphs(),
        threshold=st.integers(min_value=1, max_value=20),
    )
    @PROPERTY_SETTINGS
    def test_promoting_provider(self, graph: Graph, threshold: int) -> None:
        """Promoting providers preserve the backjump-strictly-downward invariant."""
        _check_backjumps(PromotingFuzzProvider(graph, threshold))


class TestDecisionLevelMonotonicity:
    """Decisions form a dense ascending sequence per restart cycle.

    The partial solution's ``decision_level`` rises by exactly one
    on every regular decision and falls only via :meth:`on_backjump`.
    Consequently, between two consecutive ``on_decision`` callbacks
    the observed level must be one more than the level was just
    before the new decision: either ``previous_level + 1`` (no
    backjump in between) or ``backjump_target + 1`` (one or more
    backjumps preceded the new decision).

    Restart events (:func:`conflict.maybe_restart`) reset the partial
    solution silently from the observer's perspective; ``on_decision``
    and ``on_backjump`` are the only public hooks today.  The test
    therefore skips runs where ``stats.restarts > 0``: on those, the
    sequence-level invariant cannot be checked without a restart hook.

    A gap on a non-restart run would mean the partial solution skipped
    a level, which breaks the backjump-target arithmetic used by the
    conflict-resolution loop.  A repeat would mean two decisions share
    a level, which breaks the per-level satisfier-search step.
    """

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 200)
    @given(graph=dependency_graphs())
    @PROPERTY_SETTINGS
    def test_decision_levels_are_dense_and_ascending(self, graph: Graph) -> None:
        """Every recorded decision is exactly one level above the prior depth."""
        observer = _DenseLevelsObserver()
        resolver = Resolver(FuzzProvider(graph), observer=observer, max_iterations=1000)
        resolve_or_prove_conflict(resolver, {"root": Range.singleton(1)})
        if resolver.stats.restarts:
            return

        assert not observer.violations, (
            f"Decision-level invariant violations: {observer.violations}\n"
            f"Graph: {graph}"
        )


class TestAdversarialGraphShapes:
    """Specific graph shapes known to stress PubGrub-style resolvers.

    These do not derive a *new* invariant from the spec; they exercise
    the same correctness invariants over inputs the literature has
    flagged as historically problematic.
    """

    @pytest.mark.parametrize(
        "graphs",
        [
            pytest.param(deep_chain_graphs(), id="deep-chain"),
            pytest.param(pinning_cascade_graphs(), id="pinning-cascade"),
            pytest.param(mutual_back_edge_graphs(), id="mutual-dependencies"),
            pytest.param(
                single_version_conflict_graphs(), id="single-version-conflict"
            ),
            pytest.param(wide_fan_in_graphs(), id="wide-fan-in"),
            pytest.param(empty_dep_graphs(), id="empty-dependency-range"),
        ],
    )
    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 200)
    @given(data=st.data())
    @PROPERTY_SETTINGS
    def test_shape(self, graphs: st.SearchStrategy[Graph], data: st.DataObject) -> None:
        """Keep the full example budget for each shape and check every solution."""
        graph = data.draw(graphs)
        requirements = {"root": Range[int].singleton(1)}
        resolver = Resolver(FuzzProvider(graph), max_iterations=1000)

        solution = resolve_or_prove_conflict(resolver, requirements)
        if solution is None:
            return

        verify_solution(solution, requirements, graph)
        assert set(solution) == reachable_packages(solution, graph, set(requirements))

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 200)
    @given(graph=guaranteed_solvable_graphs())
    @PROPERTY_SETTINGS
    def test_guaranteed_solvable_succeeds(self, graph: Graph) -> None:
        """A graph with a dependency-free choice for every package must solve."""
        requirements = {"root": Range[int].singleton(1)}
        resolver = Resolver(FuzzProvider(graph), max_iterations=1000)

        solution = resolver.resolve(requirements)

        verify_solution(solution, requirements, graph)


def _check_against_brute_force(
    graph: Graph,
    requirements: dict[str, Range[int]],
    threshold: int,
    constraints: dict[str, Range[int]] | None = None,
) -> None:
    expected = brute_force_has_solution(graph, requirements, constraints)
    for provider in (FuzzProvider(graph), PromotingFuzzProvider(graph, threshold)):
        resolver = Resolver(provider, max_iterations=1000)
        solution = resolve_or_prove_conflict(resolver, requirements, constraints)
        assert (solution is not None) == expected
        if solution is None:
            continue

        verify_solution(solution, requirements, graph)
        for package, allowed in (constraints or {}).items():
            if package in solution:
                assert solution[package] in allowed


class TestAgreesWithBruteForce:
    """PubGrub is described as a complete search algorithm in
    `solver.md`_: it returns a solution iff one exists, and only
    returns valid solutions.

    For tiny graphs we can verify completeness directly by enumerating
    every (package, version) tuple.  Disagreement between the
    resolver and the exhaustive search is a soundness or completeness
    bug.

    .. _solver.md: https://github.com/dart-lang/pub/blob/master/doc/solver.md
    """

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 200)
    @given(
        graph=small_exhaustive_graphs(),
        threshold=st.integers(min_value=1, max_value=10),
        root_version=st.integers(),
    )
    @example(graph={"root": {1: {}}}, threshold=1, root_version=2)
    @BRUTE_FORCE_SETTINGS
    def test_agrees_with_brute_force(
        self, graph: Graph, threshold: int, root_version: int
    ) -> None:
        """Resolver agrees with exhaustive enumeration for small graphs."""
        graph = {**graph, "root": {root_version: graph["root"][1]}}
        _check_against_brute_force(
            graph, {"root": Range.singleton(root_version)}, threshold
        )

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 200)
    @given(case=graph_and_constraints())
    @example(
        (
            {
                "root": {1: {"foo": Range.at_most(7)}},
                "foo": {7: {"bar": Range.at_least(1)}, 4: {}},
                "bar": {8: {"foo": Range.less_than(2)}},
            },
            {"bar": Range.singleton(8)},
        )
    )
    @BRUTE_FORCE_SETTINGS
    def test_agrees_with_brute_force_under_constraints(
        self, case: tuple[dict, dict]
    ) -> None:
        """Resolver agrees with constrained brute force for small graphs.

        Constraints restrict but never force a package, so a constraint
        on a package that a solution never selects is vacuous. Reporting
        impossible because of such a constraint is a completeness bug.
        """
        graph, constraints = case
        _check_against_brute_force(graph, {"root": Range.singleton(1)}, 1, constraints)

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 200)
    @given(
        graph=mutual_dep_exhaustive_graphs(),
        threshold=st.integers(min_value=1, max_value=10),
    )
    @BRUTE_FORCE_SETTINGS
    def test_mutual_deps_agree_with_brute_force(
        self, graph: Graph, threshold: int
    ) -> None:
        """Mutual-dep graphs agree with exhaustive enumeration."""
        _check_against_brute_force(graph, {"root": Range.singleton(1)}, threshold)


class TestOrderInsensitivity:
    """A graph's *solvability* must not depend on the order the
    provider explores candidates in.

    Adapted from `pubgrub-rs`_'s proptest suite: if the
    newest-first provider finds a solution then the oldest-first
    provider must also find one (potentially different); if newest
    says impossible then oldest must too.

    .. _pubgrub-rs: https://github.com/pubgrub-rs/pubgrub
    """

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 50)
    @given(graph=dependency_graphs())
    @BRUTE_FORCE_SETTINGS
    def test_version_order_independence(self, graph: Graph) -> None:
        """Newest-first and oldest-first agree on solvability."""
        requirements = {"root": Range.singleton(1)}

        newest_resolver = Resolver(FuzzProvider(graph), max_iterations=1000)
        oldest_resolver = Resolver(OldestFirstProvider(graph), max_iterations=1000)

        try:
            newest = resolve_or_prove_conflict(newest_resolver, requirements)
            oldest = resolve_or_prove_conflict(oldest_resolver, requirements)
        except ResolutionLimitError:
            return
        assert (newest is None) == (oldest is None), graph


class TestIndependenceOfIrrelevantAlternatives:
    """Adapted from `pubgrub-rs`_'s proptest suite:

    a. If resolution succeeds, removing any version that was *not*
       selected must still succeed.
    b. Removing a single dependency edge cannot break a successful
       resolution.

    A failure here indicates the resolver depends on a candidate it
    didn't actually pick - a soundness leak.

    .. _pubgrub-rs: https://github.com/pubgrub-rs/pubgrub
    """

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 50)
    @given(graph=dependency_graphs())
    @BRUTE_FORCE_SETTINGS
    def test_removing_dep_cant_break(self, graph: Graph) -> None:
        """Removing any single dep edge cannot break a working resolution."""
        requirements = {"root": Range.singleton(1)}
        provider = FuzzProvider(graph)
        resolver = Resolver(provider, max_iterations=1000)
        try:
            original = resolve_or_prove_conflict(resolver, requirements)
        except ResolutionLimitError:
            return
        if original is None:
            return

        for package, versions in graph.items():
            for version, deps in versions.items():
                for dep_to_remove in deps:
                    # Only the selected dependency changes in this graph.
                    remaining = deps.copy()
                    del remaining[dep_to_remove]
                    reduced = {**graph, package: {**versions, version: remaining}}
                    reduced_provider = FuzzProvider(reduced)
                    reduced_resolver = Resolver(reduced_provider, max_iterations=1000)
                    try:
                        solution = resolve_or_prove_conflict(
                            reduced_resolver, requirements
                        )
                    except ResolutionLimitError:
                        continue
                    assert solution is not None, (
                        f"Removing {dep_to_remove!r} from {package!r}@{version} "
                        f"broke resolution.\nGraph: {graph}"
                    )
                    verify_solution(solution, requirements, reduced)

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 50)
    @given(graph=dependency_graphs())
    @example(
        graph={
            "root": {1: {"pkg0": Range.full()}},
            "pkg0": {1: {}, 2: {"pkg1": Range.full()}},
            "pkg1": {1: {"pkg2": Range.full()}},
            "pkg2": {
                1: {
                    "pkg0": Range.full(),
                    "pkg1": Range.full(),
                    "pkg3": Range.full(),
                }
            },
            "pkg3": {
                1: {"pkg0": Range.singleton(1)},
                2: {"pkg0": Range.full(), "pkg1": Range.singleton(2)},
            },
        }
    )
    @BRUTE_FORCE_SETTINGS
    def test_removing_unselected_version_cant_break(self, graph: Graph) -> None:
        """Removing an unselected version cannot break a working resolution.

        The explicit example pins the case where dropping ``pkg3``@1
        once made ``union_terms`` collapse two positive terms into a
        full-range union and discard it as a tautology, deriving an
        unsound clause and a false unsat.
        """
        requirements = {"root": Range.singleton(1)}
        provider = FuzzProvider(graph)
        resolver = Resolver(provider, max_iterations=1000)

        try:
            solution = resolve_or_prove_conflict(resolver, requirements)
        except ResolutionLimitError:
            return
        if solution is None:
            return

        for package, versions in graph.items():
            if package == "root":
                continue
            for version in versions:
                if solution.get(package) == version:
                    continue

                reduced = graph.copy()
                remaining = versions.copy()
                del remaining[version]
                if remaining:
                    reduced[package] = remaining
                else:
                    del reduced[package]

                reduced_provider = FuzzProvider(reduced)
                reduced_resolver = Resolver(reduced_provider, max_iterations=1000)
                try:
                    reduced_solution = resolve_or_prove_conflict(
                        reduced_resolver, requirements
                    )
                except ResolutionLimitError:
                    continue
                assert reduced_solution is not None, (
                    f"Removing unselected {package!r}@{version} broke resolution.\n"
                    f"Original solution: {solution}\nGraph: {graph}"
                )
                verify_solution(reduced_solution, requirements, reduced)


class TestConstraintsRespected:
    """User-supplied constraints must be respected when applicable.

    A constraint differs from a requirement: it restricts the allowed
    range of a package without forcing it to be installed.  The
    resolver must (a) honor the range when the package is in the
    solution, and (b) not pull packages in just because they have a
    constraint.  This is the same semantics as `pip's --constraint
    flag`_.

    .. _pip's --constraint flag:
       https://pip.pypa.io/en/stable/user_guide/#constraints-files
    """

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 200)
    @given(graph=dependency_graphs(), data=st.data())
    @PROPERTY_SETTINGS
    def test_solutions_satisfy_constraints(
        self, graph: Graph, data: st.DataObject
    ) -> None:
        """Constrained packages in the solution honor the constraint range."""
        constraints = self._draw_constraints(data, graph)
        provider = FuzzProvider(graph)
        resolver = Resolver(provider, max_iterations=1000)
        solution = resolve_or_prove_conflict(
            resolver, {"root": Range.singleton(1)}, constraints=constraints
        )
        if solution is None:
            return

        for package, constraint_range in constraints.items():
            if package in solution:
                assert solution[package] in constraint_range, (
                    f"Package {package!r}@{solution[package]} "
                    f"violates constraint {constraint_range}"
                )

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 200)
    @given(graph=dependency_graphs(), data=st.data())
    @PROPERTY_SETTINGS
    def test_constraints_dont_add_packages(
        self, graph: Graph, data: st.DataObject
    ) -> None:
        """Constraints alone do not pull packages into the solution."""
        constraints = self._draw_constraints(data, graph)
        provider = FuzzProvider(graph)
        resolver = Resolver(provider, max_iterations=1000)
        solution = resolve_or_prove_conflict(
            resolver, {"root": Range.singleton(1)}, constraints=constraints
        )
        if solution is None:
            return

        assert set(solution) == reachable_packages(solution, graph, {"root"})

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 200)
    @given(graph=dependency_graphs(), data=st.data())
    @PROPERTY_SETTINGS
    def test_constraint_failure_has_provenance(
        self, graph: Graph, data: st.DataObject
    ) -> None:
        """An empty-range constraint on a required package fails with proof."""
        root_deps = graph.get("root", {}).get(1, {})
        if not root_deps:
            return

        target = data.draw(st.sampled_from(sorted(root_deps.keys())))
        constraints = {target: Range.empty()}
        provider = FuzzProvider(graph)
        resolver = Resolver(provider, max_iterations=1000)

        with pytest.raises(ResolutionError) as caught:
            resolver.resolve({"root": Range.singleton(1)}, constraints=constraints)

        assert is_proven_conflict(caught.value)

    @staticmethod
    def _draw_constraints(
        data: st.DataObject,
        graph: Graph,
    ) -> dict[str, Range[int]]:
        """Draw a small set of random constraints for packages in ``graph``."""
        packages = [p for p in graph if p != "root"]
        if not packages:
            return {}

        constrained = data.draw(
            st.lists(
                st.sampled_from(packages), max_size=min(3, len(packages)), unique=True
            )
        )
        return {pkg: data.draw(dependency_ranges()) for pkg in constrained}
