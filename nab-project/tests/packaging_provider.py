"""In-memory PEP 440 provider for the resolver integration tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

from packaging.ranges import VersionRange
from packaging.specifiers import SpecifierSet
from packaging.version import Version

from nab_project._compat import override
from nab_provider.ranges import require_version_range
from nab_resolver.resolver import BaseProvider

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nab_resolver.types import RangeProtocol

__all__ = ["DependencyGraph", "PackagingProvider", "PrereleaseProvider"]

DependencyGraph = dict[str, dict[Version, dict[str, SpecifierSet]]]


class PackagingProvider(BaseProvider[str, Version]):
    """In-memory provider using PEP 440 versions.

    Packages are strings, versions are :class:`packaging.version.Version`,
    and dependency constraints are :class:`packaging.specifiers.SpecifierSet`,
    converted to :class:`packaging.ranges.VersionRange` for the resolver.
    """

    def __init__(self, packages: DependencyGraph) -> None:
        """Create a provider from a package graph."""
        self._packages = packages

    def _get_versions(self, package: str) -> list[Version]:
        return sorted(self._packages.get(package, {}), reverse=True)

    def choose_version(
        self, package: str, version_range: RangeProtocol[Version]
    ) -> Version | None:
        """Pick the newest version within the allowed range."""
        return next(
            (v for v in self._get_versions(package) if v in version_range), None
        )

    def has_satisfying_version(
        self, package: str, version_range: RangeProtocol[Version]
    ) -> bool:
        """Report whether any available version falls in the range."""
        return self.choose_version(package, version_range) is not None

    def get_dependencies(
        self, package: str, version: Version
    ) -> dict[str, VersionRange]:
        """Convert SpecifierSet deps to VersionRange deps."""
        raw = self._packages.get(package, {}).get(version, {})
        return {
            dep: (spec.to_range() if spec else VersionRange.full(admit_arbitrary=False))
            for dep, spec in raw.items()
        }

    _CONFLICT_THRESHOLD = 5

    def prioritize(
        self,
        package: str,
        version_range: RangeProtocol[Version],
        conflict_counts: Mapping[str, int],
        culprit_counts: Mapping[str, int] | None = None,
    ) -> tuple[bool, int]:
        """Prioritize packages for resolution order.

        Returns a tuple compared with min(), so lower = decided first.
        Packages with many conflicts are promoted so the resolver
        discovers incompatibilities before deciding downstream packages.
        ``culprit_counts`` is accepted for protocol compatibility but
        not used by this provider.
        """
        del culprit_counts
        promoted = conflict_counts.get(package, 0) >= self._CONFLICT_THRESHOLD
        versions = self._get_versions(package)
        matching = sum(1 for v in versions if v in version_range)
        return (not promoted, matching)

    def widen_decision(self, package: str, version: Version) -> VersionRange | None:
        """No widening: dependency clauses keep the exact decided version."""
        del package, version
        return None


class PrereleaseProvider(PackagingProvider):
    """Use PEP 440 prerelease selection across the available versions."""

    @override
    def choose_version(
        self, package: str, version_range: RangeProtocol[Version]
    ) -> Version | None:
        allowed = require_version_range(package, version_range)
        return next(iter(allowed.filter(self._get_versions(package))), None)
