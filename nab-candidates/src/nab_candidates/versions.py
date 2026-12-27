"""PEP 440 candidate identities and exact-pin rules for prepared catalogues."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, ClassVar, Final, Generic, TypeVar

from packaging.ranges import VersionRange
from packaging.utils import canonicalize_name

from nab_resolver.errors import ResolutionInvariantError

from ._compat import override
from .records import CandidateIdentity, HashableRecord, Record, replace_record

if TYPE_CHECKING:
    from collections.abc import Hashable, Sequence

    from packaging.requirements import Requirement
    from packaging.version import Version

    from .admission import DependencyMetadata

__all__ = [
    "VersionCandidate",
    "VersionCandidateCatalogue",
    "VersionCandidateMetadata",
    "is_pin",
]


class VersionCandidate(HashableRecord, CandidateIdentity):
    """A package choice identified by its name, version label and yanked status.

    Subclasses with additional constructor inputs declare their names in
    ``__record_init_fields__`` to preserve them when dropping extras.
    """

    __record_fields__: ClassVar[tuple[str, ...] | None]
    __slots__ = __record_fields__ = ("package", "version", "yanked", "label")
    __record_init_fields__: ClassVar[tuple[str, ...] | None] = (
        "package",
        "version",
        "yanked",
    )
    __match_args__ = ("package", "version", "yanked")

    package: Final[str]
    version: Final[Version]
    yanked: Final[bool]
    label: Final[str]

    def __init__(self, package: str, version: Version, *, yanked: bool) -> None:
        """Retain the text distinguishing numerically equal artifact versions."""
        # Pyright flags Final assignments implementing inherited read-only properties.
        self.package = package  # pyright: ignore[reportIncompatibleMethodOverride]
        self.version = version
        self.yanked = yanked  # pyright: ignore[reportIncompatibleMethodOverride]
        self.label = str(version)  # pyright: ignore[reportIncompatibleMethodOverride]

    @override
    def _comparison_values(self) -> tuple[object, ...]:
        """Use the round-trippable release label for the default identity."""
        if (
            self.__record_compare_fields__ is None
            and self.__record_fields__ is VersionCandidate.__record_fields__
        ):
            return self.package, self.label, self.yanked

        return super()._comparison_values()

    @property
    @override
    def base(self) -> str:
        """Strip a bracketed extra from the solver key."""
        return self.package.partition("[")[0]


class VersionCandidateMetadata(Record):
    """Prepared dependency ranges and their original exact-pin declarations."""

    __slots__ = __match_args__ = ("dependencies", "pins")

    dependencies: dict[str, VersionRange]
    pins: tuple[Requirement, ...]

    def __init__(
        self, dependencies: dict[str, VersionRange], pins: tuple[Requirement, ...]
    ) -> None:
        """Retain dependencies and their original admission declarations."""
        self.dependencies = dependencies
        self.pins = pins


def is_pin(requirement: Requirement) -> bool:
    """Recognize original exact equality syntax, including redundant conjuncts."""
    return any(
        item.operator == "==="
        or (item.operator == "==" and not item.version.endswith(".*"))
        for item in requirement.specifier
    )


CandidateType = TypeVar("CandidateType", bound=VersionCandidate)


CandidateDataType = TypeVar(
    "CandidateDataType", bound="DependencyMetadata[VersionRange, Requirement]"
)

if TYPE_CHECKING:
    _CandidateOrder = tuple[
        tuple[CandidateType, ...],
        VersionRange,
        bool | None,
        Hashable,
        tuple[CandidateType, ...],
    ]

_FULL_VERSION_RANGE = VersionRange.full()
_PARSED_VERSIONS = VersionRange.full(admit_arbitrary=False)


class VersionCandidateCatalogue(ABC, Generic[CandidateType, CandidateDataType]):
    """Keep candidate metadata and apply PEP 440 selection rules for one search."""

    def __init__(self, *, unavailable_reason: str) -> None:
        """Start one empty snapshot and its unavailable-read explanation."""
        self.candidates: dict[str, tuple[CandidateType, ...]] = {}
        self._default_orders: dict[str, _CandidateOrder[CandidateType]] = {}
        self._restricted_orders: dict[str, _CandidateOrder[CandidateType]] = {}
        self.facts: dict[CandidateType, CandidateDataType | None] = {}
        self.unavailable: set[CandidateType] = set()
        self.missing_listings: set[str] = set()
        self.unavailable_reason = unavailable_reason

    @staticmethod
    def full_range() -> VersionRange:
        """Return a range that allows every version."""
        return _FULL_VERSION_RANGE

    @staticmethod
    def intersect_ranges(left: VersionRange, right: VersionRange) -> VersionRange:
        """Return the versions allowed by both ranges."""
        return left & right

    @staticmethod
    def range_contains(candidate: CandidateType, allowed: VersionRange) -> bool:
        """Return whether the range includes the candidate's version."""
        return candidate.version in allowed

    @staticmethod
    def range_is_empty(allowed: VersionRange, /) -> bool:
        """Return whether a version could satisfy the supplied bounds."""
        return allowed.is_empty

    @classmethod
    def pin_allows(cls, pin: Requirement, candidate: CandidateType) -> bool:
        """Check whether the pin matches the candidate's project and version."""
        return cls.pin_project(pin) == candidate.base and pin.specifier.contains(
            candidate.version, prereleases=True
        )

    @staticmethod
    def pin_project(pin: Requirement) -> str:
        """Return the normalized project name from the original requirement."""
        return canonicalize_name(pin.name)

    @staticmethod
    def base_name(package: str) -> str:
        """Return the project key before any bracketed extras."""
        return package.partition("[")[0]

    @staticmethod
    def base_candidate(candidate: CandidateType) -> CandidateType:
        """Return the candidate for the same artifact without extras."""
        base = candidate.base
        if base == candidate.package:
            return candidate

        # Keep the direct constructor for candidates with only the default fields.
        if candidate.__record_init_fields__ is VersionCandidate.__record_init_fields__:
            # pyrefly: ignore[no-any-return-explicit] - 1.5.3 infers bare type.
            return type(candidate)(base, candidate.version, yanked=candidate.yanked)

        return replace_record(candidate, package=base)

    def candidate_prereleases(self, package: str) -> bool | None:
        """Return the listing prerelease policy, or None for automatic selection."""
        del package
        return None

    def allows_metadata_lookahead(self, candidate: CandidateType) -> bool:
        """Whether lookahead may prepare metadata before a decision."""
        del candidate
        return True

    def order_candidate_batch(
        self, package: str, candidates: Sequence[CandidateType]
    ) -> list[CandidateType]:
        """Order a release batch, retaining equal-version file order."""
        del package
        return sorted(candidates, key=lambda candidate: candidate.version, reverse=True)

    def candidate_order_revision(self, package: str) -> Hashable:
        """Return a different value when host ordering preferences change."""
        del package
        return None

    def order_candidates(
        self,
        package: str,
        allowed: VersionRange,
        choices: Sequence[CandidateType],
    ) -> list[CandidateType]:
        """Apply prerelease rules to each group, trying non-yanked files first."""
        # Every candidate already has a Version. There are no arbitrary
        # strings to match in an unrestricted listing.
        if allowed == _FULL_VERSION_RANGE:
            allowed = _PARSED_VERSIONS

        prereleases = self.candidate_prereleases(package)
        live = [item for item in choices if not item.yanked]
        yanked = [item for item in choices if item.yanked]

        result: list[CandidateType] = []
        for group in (live, yanked):
            remaining = group
            while remaining:
                accepted = list(
                    allowed.filter(
                        remaining,
                        key=lambda candidate: candidate.version,
                        prereleases=prereleases,
                    )
                )
                if not accepted:
                    break

                result.extend(self.order_candidate_batch(package, accepted))
                if prereleases is not None or len(accepted) == len(remaining):
                    break

                # Only prereleases can become eligible after removing the finals.
                # Some may already have been admitted by an explicit bound.
                admitted = {
                    item.label for item in accepted if item.version.is_prerelease
                }
                remaining = [
                    item
                    for item in remaining
                    if item.version.is_prerelease and item.label not in admitted
                ]
        return result

    def choices(self, package: str) -> tuple[CandidateType, ...]:
        """Read the list once per package and reuse it throughout this resolution."""
        cached = self.candidates.get(package)
        if cached is None:
            cached = tuple(dict.fromkeys(self.read_choices(package)))
            for candidate in cached:
                self._check_base(candidate)
            self.candidates[package] = cached
        return cached

    def cached_choices(self, package: str) -> tuple[CandidateType, ...] | None:
        """Return an existing listing without requesting any new files."""
        return self.candidates.get(package)

    def ordered(
        self, package: str, allowed: VersionRange, /
    ) -> Sequence[CandidateType]:
        """Order the cached listing using the catalogue's release preferences."""
        choices = self.choices(package)
        prereleases = self.candidate_prereleases(package)
        revision = self.candidate_order_revision(package)

        # Backtracking replaces a narrowed range without evicting the usual order.
        unrestricted = allowed == _FULL_VERSION_RANGE
        orders = self._default_orders if unrestricted else self._restricted_orders
        cached = orders.get(package)
        if cached is not None:
            listing, previous, policy, previous_revision, result = cached
            if (
                listing is choices
                and policy is prereleases
                and previous_revision == revision
                and (unrestricted or previous is allowed or previous == allowed)
            ):
                return result

        result = tuple(self.order_candidates(package, allowed, choices))
        orders[package] = choices, allowed, prereleases, revision, result
        return result

    @abstractmethod
    def read_choices(self, package: str) -> Sequence[CandidateType]:
        """Read stable candidate identities without preparing their metadata."""
        ...

    def prepare(self, candidate: CandidateType) -> CandidateDataType | None:
        """Cache final metadata outcomes while keeping unavailable reads unresolved."""
        if candidate in self.facts:
            return self.facts[candidate]
        if candidate in self.unavailable:
            return None

        self._check_base(candidate)
        data = self.read_candidate(candidate)
        # An unavailable read cannot certify that this candidate is rejected.
        if candidate not in self.unavailable:
            self.facts[candidate] = data
        return data

    def _check_base(self, candidate: CandidateType) -> None:
        """Validate the shared identifier before using a listing or direct file."""
        expected = self.base_name(candidate.package)
        if candidate.base != expected:
            message = (
                f"Candidate {candidate.package!r} has base {candidate.base!r}, "
                f"but the catalogue reports {expected!r}"
            )
            raise ResolutionInvariantError(message)

    @abstractmethod
    def read_candidate(self, candidate: CandidateType) -> CandidateDataType | None:
        """Prepare metadata or record why a read remains unavailable."""
        ...
