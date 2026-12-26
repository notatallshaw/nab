"""Shared Hypothesis strategies for nab-project property tests.

These strategies generate the artifacts the PEP 440-flavored property
tests exercise:

* ``pep440_specifiers``: random ``SpecifierSet`` from operator/version
  pairs.
* ``packaging_graphs``: random dependency graph using
  ``packaging.version.Version`` and ``packaging.specifiers.SpecifierSet``.
* ``packaging_graphs(small=True)`` limits the graph for brute-force comparison.
* ``canonical_names``/``versions``/``sha256s``: primitives for the
  PEP 751 lockfile property tests.
"""

from __future__ import annotations

from string import ascii_lowercase, digits

from hypothesis import strategies as st
from packaging.specifiers import SpecifierSet
from packaging.utils import NormalizedName, canonicalize_name
from packaging.version import Version

from nab_provider.targets.model import ResolveTarget
from nab_provider.targets.tags import PlatformSpec
from nab_test_support.property_budgets import property_settings

from ..packaging_provider import DependencyGraph

PACKAGE_NAMES = [f"pkg{i}" for i in range(10)]

VERSION_POOL = [
    Version(f"{major}.{minor}") for major in range(1, 6) for minor in range(3)
]

PROPERTY_SETTINGS = property_settings()
BRUTE_FORCE_SETTINGS = property_settings(30, deep=200)
"""Settings for properties that compare against brute-force enumeration."""

LINUX_TARGET = ResolveTarget.for_declared(
    python_version="3.11", spec=PlatformSpec("linux_x86_64")
)
"""The CPython 3.11 linux_x86_64 target the property fixtures resolve against."""


def _canonical_name(initial: str, tail: str) -> NormalizedName:
    return canonicalize_name(initial + tail.rstrip("-"))


canonical_names = st.builds(
    _canonical_name,
    st.sampled_from(ascii_lowercase),
    st.text(ascii_lowercase + digits + "-"),
)
versions = st.sampled_from(["0.1", "1.0", "1.0.0", "1.2.3", "2.0.0", "9.9"])
sha256s = st.from_regex(r"[0-9a-f]{64}", fullmatch=True)


@st.composite
def pep440_specifiers(draw: st.DrawFn) -> SpecifierSet:
    """Generate a random PEP 440 specifier set.

    Picks from operators that the intervals API handles; avoids
    ``===`` (arbitrary equality) since it has no interval
    representation.
    """
    num_specs = draw(st.integers(min_value=0, max_value=2))
    parts: list[str] = []
    for _ in range(num_specs):
        op = draw(st.sampled_from([">=", "<=", ">", "<", "==", "!="]))
        version = draw(st.sampled_from(VERSION_POOL))
        parts.append(f"{op}{version}")
    return SpecifierSet(",".join(parts))


@st.composite
def non_empty_specifiers(draw: st.DrawFn) -> SpecifierSet:
    """Generate a ``SpecifierSet`` that admits at least one version.

    Falls back to the empty ``SpecifierSet`` (which admits everything)
    if Hypothesis draws an unsatisfiable
    combination.
    """
    spec = draw(pep440_specifiers())
    if spec.is_unsatisfiable():
        return SpecifierSet()
    return spec


@st.composite
def packaging_graphs(draw: st.DrawFn, *, small: bool = False) -> DependencyGraph:
    """Keep the brute-force case small enough to enumerate every selection."""
    package_count = draw(st.integers(2, 3 if small else 6))
    packages = PACKAGE_NAMES[:package_count]
    pool = VERSION_POOL[:6] if small else VERSION_POOL
    graph: DependencyGraph = {}
    for package in packages:
        other = [name for name in packages if name != package]
        version_count = draw(st.integers(1, 3 if small else 4))
        releases = draw(
            st.lists(
                st.sampled_from(pool),
                min_size=version_count,
                max_size=version_count,
                unique=True,
            )
        )
        graph[package] = {}
        for version in releases:
            count = draw(st.integers(0, 1 if small else 2))
            if not count:
                children: list[str] = []
            elif small:
                children = [draw(st.sampled_from(other))]
            else:
                count = min(count, len(other))
                children = draw(
                    st.lists(
                        st.sampled_from(other),
                        min_size=count,
                        max_size=count,
                        unique=True,
                    )
                )
            graph[package][version] = {
                name: draw(non_empty_specifiers()) for name in children
            }

    if small:
        roots = packages[: draw(st.integers(1, 2))]
    else:
        count = draw(st.integers(1, min(3, len(packages))))
        roots = draw(
            st.lists(
                st.sampled_from(packages), min_size=count, max_size=count, unique=True
            )
        )

    graph["root"] = {
        Version("1.0"): {name: draw(non_empty_specifiers()) for name in roots}
    }
    return graph
