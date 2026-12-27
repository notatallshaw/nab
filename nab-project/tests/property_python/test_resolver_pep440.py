"""Property tests for the resolver with PEP 440 version primitives.

This file mirrors :mod:`tests.property.test_pubgrub_resolver` but
uses ``packaging.version.Version`` and
``packaging.specifiers.SpecifierSet`` instead of the toy
``Range[int]`` provider.  It catches bugs in the ``VersionRange``
adapter or the ``PackagingProvider`` that wouldn't surface against
the toy provider.

Reference: `PEP 440`_, `PEP 503`_, `PubGrub solver.md`_.

.. _PEP 440: https://peps.python.org/pep-0440/
.. _PEP 503: https://peps.python.org/pep-0503/
.. _PubGrub solver.md: https://github.com/dart-lang/pub/blob/master/doc/solver.md
"""

from __future__ import annotations

import itertools

import pytest
from hypothesis import example, given
from packaging.ranges import VersionRange
from packaging.specifiers import SpecifierSet
from packaging.version import Version

from nab_resolver.resolver import Resolver
from nab_test_support.conflicts import resolve_or_prove_conflict

from ..packaging_provider import DependencyGraph, PackagingProvider
from .strategies import (
    BRUTE_FORCE_SETTINGS,
    PROPERTY_SETTINGS,
    packaging_graphs,
)

pytestmark = pytest.mark.property

RESOLUTION_TIMEOUT_SECONDS = 5


def _verify_solution(
    solution: dict[str, Version],
    requirements: dict[str, VersionRange],
    graph: DependencyGraph,
) -> None:
    """Assert that ``solution`` satisfies ``requirements`` and graph deps."""
    for package, required_range in requirements.items():
        assert package in solution, f"Required package {package!r} not in solution"
        assert solution[package] in required_range, (
            f"{package!r} version {solution[package]} not in range {required_range}"
        )

    reachable: set[str] = set()
    pending = list(requirements)
    while pending:
        package = pending.pop()
        if package in reachable:
            continue
        reachable.add(package)
        version = solution[package]
        assert version in graph.get(package, {}), (
            f"Unpublished pin: {package}=={version}"
        )
        deps = graph[package][version]
        for dep_package, dep_spec in deps.items():
            assert dep_package in solution, (
                f"Dependency {dep_package!r} of {package!r}@{version} not in solution"
            )
            assert solution[dep_package] in dep_spec, (
                f"{dep_package!r}@{solution[dep_package]} "
                f"of {package!r}@{version} not in {dep_spec}"
            )
            pending.append(dep_package)

    assert set(solution) == reachable


def _brute_force_has_solution(
    graph: DependencyGraph,
    requirements: dict[str, VersionRange],
) -> bool:
    """For up to three packages with three releases each, try at most 27 assignments."""
    names = sorted(name for name, versions in graph.items() if versions)
    for versions in itertools.product(*(sorted(graph[name]) for name in names)):
        selection = dict(zip(names, versions, strict=True))
        pending: list[tuple[str, VersionRange | SpecifierSet]] = list(
            requirements.items()
        )
        visited: set[str] = set()
        while pending:
            name, allowed = pending.pop()
            version = selection.get(name)
            if version is None or version not in allowed:
                break

            # Check every incoming requirement, expanding the chosen release once.
            if name not in visited:
                visited.add(name)
                pending.extend(graph[name][version].items())
        else:
            return True

    return False


class TestSolutionsAreValidPEP440:
    """Returned solutions must satisfy every constraint in the input
    graph (the same invariant tested in
    :class:`tests.property.test_pubgrub_resolver.TestQuoteSolutionsAreValid`).

    This file's PEP 440 incarnation of the property catches bugs in
    the ``packaging.specifiers`` to ``VersionRange`` lifting that
    the integer-version test wouldn't see.
    """

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 100)
    @given(graph=packaging_graphs())
    @PROPERTY_SETTINGS
    def test_solutions_are_valid(self, graph: DependencyGraph) -> None:
        """Every returned PEP 440 solution satisfies all constraints."""
        provider = PackagingProvider(graph)
        requirements = {"root": VersionRange.singleton(Version("1.0"))}
        resolver = Resolver(
            provider, range_type=VersionRange, root_version="0", max_iterations=1000
        )
        solution = resolve_or_prove_conflict(resolver, requirements)
        if solution is not None:
            _verify_solution(solution, requirements, graph)


class TestAgreesWithBruteForcePEP440:
    """For tiny PEP 440 graphs the resolver agrees with exhaustive
    enumeration over the search space.

    A disagreement is a soundness or completeness bug; failures here
    are usually traceable to ``VersionRange`` boundary handling
    (PEP 440's ``!=`` and pre-release exclusion rules).
    """

    @pytest.mark.timeout(RESOLUTION_TIMEOUT_SECONDS * 100)
    @given(graph=packaging_graphs(small=True))
    @example(
        graph={
            "root": {Version("1.0"): {"a": SpecifierSet(), "b": SpecifierSet()}},
            "a": {Version("1"): {"shared": SpecifierSet("==1")}},
            "b": {Version("1"): {"shared": SpecifierSet("==2")}},
            "shared": {Version("1"): {}, Version("2"): {}},
        }
    )
    @BRUTE_FORCE_SETTINGS
    def test_agrees_with_brute_force(self, graph: DependencyGraph) -> None:
        """Resolver agrees with brute-force enumeration on PEP 440 graphs."""
        requirements = {"root": VersionRange.singleton(Version("1.0"))}
        brute_force_sat = _brute_force_has_solution(graph, requirements)

        provider = PackagingProvider(graph)
        resolver = Resolver(
            provider, range_type=VersionRange, root_version="0", max_iterations=1000
        )
        solution = resolve_or_prove_conflict(resolver, requirements)

        assert (solution is not None) == brute_force_sat, (graph, solution)
        if solution is not None:
            _verify_solution(solution, requirements, graph)
