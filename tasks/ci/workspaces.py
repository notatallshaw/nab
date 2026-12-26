"""The test suites and installed packages shared by Nox and CI."""

from __future__ import annotations

from typing import NamedTuple


class Workspace(NamedTuple):
    """An installation, the suites it runs and the modules checked for coverage."""

    packages: tuple[str, ...]
    suites: tuple[str, ...]
    coverage: tuple[str, ...]


# Nox adds packages to one environment in this order. Each suite must run
# before installing any downstream package that might mask a missing dependency.
_RESOLVER = ("nab-resolver",)
_CANDIDATES = (*_RESOLVER, "nab-candidates")
_PROVIDER = (*_CANDIDATES, "nab-markersets", "nab-index", "nab-provider")
MEMBERS = (*_PROVIDER, "nab-project")
ALL_PACKAGES = (*MEMBERS, ".")

WORKSPACES = {
    "resolver": Workspace(_RESOLVER, ("nab-resolver/tests",), ("nab_resolver",)),
    "candidates": Workspace(
        _CANDIDATES, ("nab-candidates/tests",), ("nab_candidates",)
    ),
    "provider": Workspace(
        _PROVIDER,
        ("nab-markersets/tests", "nab-provider/tests"),
        ("nab_markersets",),
    ),
    # The project fetch tests complete provider and index coverage.
    "project": Workspace(
        MEMBERS,
        ("nab-provider/tests", "nab-project/tests", "nab-index/tests"),
        ("nab_provider", "nab_project", "nab_index"),
    ),
    "umbrella": Workspace(ALL_PACKAGES, ("tests",), ("nab",)),
}
