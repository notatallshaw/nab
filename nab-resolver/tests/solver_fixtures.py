"""Integer-version fixtures shared by the resolver tests."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

from nab_resolver._compat import override
from nab_resolver.errors import ResolutionError, ResolutionTerminatedError
from nab_resolver.ranges import Range
from nab_resolver.resolver import BaseProvider, ResolverObserver
from nab_resolver.types import (
    DecisionPriority,
    PackageType,
    RangeProtocol,
    RangeRelation,
)


class IntegerProvider(BaseProvider[PackageType, int]):
    """In-memory provider for integer versions and arbitrary package keys."""

    def __init__(
        self,
        packages: Mapping[
            PackageType, Mapping[int, Mapping[PackageType, RangeProtocol[int]]]
        ],
        *,
        widened: RangeProtocol[int] | None = None,
    ) -> None:
        self._packages = packages
        self._widened = widened

    def _get_versions(self, package: PackageType) -> list[int]:
        return sorted(self._packages.get(package, ()), reverse=True)

    def choose_version(
        self, package: PackageType, version_range: RangeProtocol[int]
    ) -> int | None:
        for version in self._get_versions(package):
            if version in version_range:
                return version
        return None

    def has_satisfying_version(
        self, package: PackageType, version_range: RangeProtocol[int]
    ) -> bool:
        return any(v in version_range for v in self._get_versions(package))

    def get_dependencies(
        self, package: PackageType, version: int
    ) -> Mapping[PackageType, RangeProtocol[int]]:
        return self._packages.get(package, {}).get(version, {})

    def prioritize(
        self,
        package: PackageType,
        version_range: RangeProtocol[int],
        conflict_counts: Mapping[PackageType, int],
        culprit_counts: Mapping[PackageType, int] | None = None,
    ) -> DecisionPriority:
        versions = self._get_versions(package)
        return sum(1 for v in versions if v in version_range)

    def widen_decision(
        self, package: PackageType, version: int
    ) -> RangeProtocol[int] | None:
        """Return the supplied range for clauses that can share a version span."""
        return self._widened


class DictProvider(IntegerProvider[str]):
    """Use string package names for ordinary dependency graphs."""


Graph = dict[str, dict[int, dict[str, Range[int]]]]
LogEntry = tuple[str, str, int | None]


class CallLogProvider(DictProvider):
    """DictProvider that appends the questions it is asked to a shared log."""

    def __init__(
        self,
        packages: Mapping[str, Mapping[int, Mapping[str, RangeProtocol[int]]]],
        log: list[LogEntry],
    ) -> None:
        super().__init__(packages)
        self._log = log

    @override
    def choose_version(
        self, package: str, version_range: RangeProtocol[int]
    ) -> int | None:
        chosen = super().choose_version(package, version_range)
        self._log.append(("choose_version", package, chosen))
        return chosen

    @override
    def get_dependencies(
        self, package: str, version: int
    ) -> Mapping[str, RangeProtocol[int]]:
        self._log.append(("get_dependencies", package, version))
        return super().get_dependencies(package, version)


class DecisionLogObserver(ResolverObserver[str, int]):
    """Writes decisions into the provider's log so the two interleave."""

    def __init__(self, log: list[LogEntry]) -> None:
        self._log = log

    @override
    def on_decision(self, package: str, version: int, level: int) -> None:
        self._log.append(("decide", package, version))


class FlaggedRange:
    """``Range[int]`` plus VersionRange's arbitrary-string admission flag.

    A metadata marker changes equality without changing membership.
    ``full()`` sets the flag, ``empty()`` clears it, and the four operations
    below carry it by VersionRange's rules.  As there, the flag admits strings
    only at full bounds, so a full-bounded flagged range is a strict superset
    of its unflagged twin and ``is_subset`` checks that flag. ``===`` literals
    and pre-release regions are left out; the subset identity under test needs neither.
    """

    __slots__ = ("arbitrary", "base", "metadata")

    # Counts every ``__eq__`` call, so a test can pin one that is skipped.
    eq_calls: ClassVar[int] = 0

    def __init__(
        self, base: Range[int], *, arbitrary: bool = False, metadata: bool = False
    ) -> None:
        self.base = base
        self.arbitrary = arbitrary
        self.metadata = metadata

    @classmethod
    def empty(cls) -> FlaggedRange:
        return cls(Range.empty())

    @classmethod
    def full(cls) -> FlaggedRange:
        return cls(Range.full(), arbitrary=True)

    @classmethod
    def singleton(cls, version: int) -> FlaggedRange:
        return cls(Range.singleton(version))

    @property
    def is_empty(self) -> bool:
        return self.base.is_empty

    def __bool__(self) -> bool:
        """Return false even for nonempty sets. The protocol uses is_empty."""
        return False

    def arbitrary_active(self) -> bool:
        """Whether the flag admits strings under ``VersionRange`` rules."""
        return self.arbitrary and self.base == Range.full()

    def __contains__(self, version: int) -> bool:
        """Test membership; the flag admits no integer."""
        return version in self.base

    def __and__(self, other: object) -> FlaggedRange:
        """Intersect; the flag needs both sides and a result with versions."""
        if not isinstance(other, FlaggedRange):
            return NotImplemented

        new_base = self.base & other.base
        return FlaggedRange(
            new_base,
            arbitrary=self.arbitrary and other.arbitrary and not new_base.is_empty,
            metadata=self.metadata or other.metadata,
        )

    def __or__(self, other: object) -> FlaggedRange:
        """Union; only an operand that has versions passes the flag on.

        An empty operand carries the flag inertly, so ``~~full()`` is
        ``full()`` again while re-widening bounds does not revive the
        admission.
        """
        if not isinstance(other, FlaggedRange):
            return NotImplemented

        new_base = self.base | other.base
        if new_base.is_empty:
            arbitrary = self.arbitrary or other.arbitrary
        else:
            arbitrary = (self.arbitrary and not self.base.is_empty) or (
                other.arbitrary and not other.base.is_empty
            )
        return FlaggedRange(
            new_base, arbitrary=arbitrary, metadata=self.metadata or other.metadata
        )

    def __invert__(self) -> FlaggedRange:
        """Complement, carrying the flag through."""
        return FlaggedRange(
            ~self.base, arbitrary=self.arbitrary, metadata=self.metadata
        )

    def __sub__(self, other: object) -> FlaggedRange:
        """Difference, dropping the flag unless nothing was removed."""
        if not isinstance(other, FlaggedRange):
            return NotImplemented

        new_base = self.base - other.base
        return FlaggedRange(
            new_base,
            arbitrary=self.arbitrary and new_base == self.base,
            metadata=self.metadata,
        )

    def is_subset(self, other: FlaggedRange) -> bool:
        """Subset on versions; a live admission needs another live one."""
        if self.arbitrary_active() and not other.arbitrary_active():
            return False
        return self.base.is_subset(other.base)

    def is_superset(self, other: FlaggedRange) -> bool:
        return other.is_subset(self)

    def is_disjoint(self, other: FlaggedRange) -> bool:
        """Disjoint when the intersection lacks versions and arbitrary admission."""
        combined = self & other
        return combined.base.is_empty and not combined.arbitrary_active()

    def relation(self, other: FlaggedRange) -> RangeRelation:
        """Classify against ``other``, so the flag reaches term classification."""
        subset = self.is_subset(other)
        disjoint = self.is_disjoint(other)
        if subset:
            return RangeRelation.EMPTY if disjoint else RangeRelation.SUBSET
        return RangeRelation.DISJOINT if disjoint else RangeRelation.OVERLAPPING

    @override
    def __eq__(self, other: object) -> bool:
        """Equal when the interval sets and the flags both match."""
        FlaggedRange.eq_calls += 1
        return (
            isinstance(other, FlaggedRange)
            and self.base == other.base
            and self.arbitrary == other.arbitrary
            and self.metadata == other.metadata
        )

    @override
    def __hash__(self) -> int:
        """Hash interval membership and metadata."""
        return hash((self.base, self.arbitrary, self.metadata))

    @override
    def __repr__(self) -> str:
        """Render the interval set, naming the flag when it is set."""
        suffix = ", arbitrary" if self.arbitrary else ""
        if self.metadata:
            suffix += ", metadata"
        return f"FlaggedRange({self.base!r}{suffix})"


def is_proven_conflict(error: ResolutionError) -> bool:
    """A solver fault can carry a diagnostic incompatibility without proving a conflict."""
    return (
        not isinstance(error, ResolutionTerminatedError)
        and error.incompatibility is not None
    )
