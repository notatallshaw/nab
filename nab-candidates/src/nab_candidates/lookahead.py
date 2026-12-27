"""Check whether a release's dependencies fit the current package choices."""

from __future__ import annotations

from enum import Enum, auto
from typing import TYPE_CHECKING, NamedTuple

from packaging.ranges import VersionRange

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from typing import Protocol, TypeVar

    from packaging.version import Version

    from nab_resolver.types import RangeProtocol

    _PackageState_co = TypeVar("_PackageState_co", covariant=True)

    class _PackageLookup(Protocol[_PackageState_co]):
        """Look up a package in a snapshot that may also contain metadata keys."""

        def get(self, package: str, /) -> _PackageState_co | None: ...

    _Candidate = TypeVar("_Candidate")
    _Candidate_contra = TypeVar("_Candidate_contra", contravariant=True)

    class _ReleaseProbe(Protocol[_Candidate_contra]):
        def __call__(
            self,
            package: str,
            candidate: _Candidate_contra,
            /,
            *,
            check_decisions: bool,
        ) -> bool | ReleaseProbeOutcome | None: ...

    class _ScanStats(Protocol):
        look_ahead_rejections: int


__all__ = [
    "LOOKAHEAD_ABORT_THRESHOLD",
    "MAX_FORCE_BACKTRACKS_PER_PACKAGE",
    "DecisionConflict",
    "RangeConflict",
    "ReleaseProbeOutcome",
    "find_dependency_conflict",
    "queue_blocker",
    "scan_release_batch",
]

# Reconsider a blocker only when every rejection in a scan points to its
# same decision. Repeated backtracks help on long histories but can oscillate.
LOOKAHEAD_ABORT_THRESHOLD = 4
MAX_FORCE_BACKTRACKS_PER_PACKAGE = 3


class ReleaseProbeOutcome(Enum):
    """Request reconsideration without inspecting the next release."""

    RECONSIDER = auto()


class DecisionConflict(NamedTuple):
    """A selected version outside a release's declared dependency range."""

    package: str
    required: VersionRange
    version: Version


class RangeConflict(NamedTuple):
    """A root or derived bound disjoint from the release's dependency."""

    package: str
    required: VersionRange
    allowed: VersionRange
    root: bool


def find_dependency_conflict(
    dependencies: Mapping[str, VersionRange],
    roots: Mapping[str, VersionRange],
    decisions: _PackageLookup[Version] | None,
    ranges: _PackageLookup[RangeProtocol[Version]],
    *,
    candidate: tuple[str, Version] | None = None,
) -> DecisionConflict | RangeConflict | None:
    """Return the first conflicted declaration, checking root bounds first.

    As in the solver, use the same range backend for the dependency and the
    snapshot. The caller supplies dependency names as solver keys.

    Check a self-dependency against the candidate itself. For other packages,
    a concrete decision takes precedence over its wider search range.
    Passing no decisions skips the partial solution checks.
    """
    for package, required in dependencies.items():
        if candidate is not None and package == candidate[0]:
            candidate_version = candidate[1]
            if candidate_version not in required:
                return RangeConflict(
                    package,
                    required,
                    VersionRange.singleton(candidate_version),
                    root=False,
                )

            continue

        root = roots.get(package)
        if root is not None and required.is_disjoint(root):
            return RangeConflict(package, required, root, root=True)

        if decisions is None:
            continue

        version = decisions.get(package)
        if version is not None:
            if version not in required:
                return DecisionConflict(package, required, version)

            continue

        allowed = ranges.get(package)
        if allowed is not None and not isinstance(allowed, VersionRange):
            msg = (
                f"{package!r} has a {type(allowed).__name__} bound. "
                "Use VersionRange from packaging.ranges for both the dependency "
                "and the solver."
            )
            raise TypeError(msg)

        if allowed is not None and required.is_disjoint(allowed):
            return RangeConflict(package, required, allowed, root=False)

    return None


def queue_blocker(
    package: str,
    counts: dict[str, int],
    pending: list[str],
    *,
    limit: int = MAX_FORCE_BACKTRACKS_PER_PACKAGE,
) -> None:
    """Queue a repeated blocker for reconsideration within its resolution budget."""
    count = counts.get(package, 0)
    if package not in pending and count < limit:
        pending.append(package)
        counts[package] = count + 1


def scan_release_batch(
    package: str,
    choices: Iterable[_Candidate],
    probe: _ReleaseProbe[_Candidate],
    *,
    decision_rejections: int = 0,
    decision_limit: int | None = None,
    reconsider_after: int = LOOKAHEAD_ABORT_THRESHOLD,
    reconsider: Callable[[str], bool] | None = None,
    stats: _ScanStats | None = None,
) -> tuple[_Candidate, int, bool] | tuple[None, int, bool]:
    """Return a choice, the decision-rejection count, and whether to reconsider.

    A probe can return None for a rejection that supplies no evidence about the
    current decisions, or ``RECONSIDER`` to stop before it reads more metadata.
    The caller owns the prepared facts and clauses.
    """
    for choice in choices:
        check_decisions = decision_limit is None or decision_rejections < decision_limit
        compatible = probe(package, choice, check_decisions=check_decisions)
        if compatible is True:
            return choice, decision_rejections, False
        if compatible is ReleaseProbeOutcome.RECONSIDER:
            return None, decision_rejections, True

        if stats is not None:
            stats.look_ahead_rejections += 1
        if compatible is None or not check_decisions:
            continue

        decision_rejections += 1
        if (
            reconsider is not None
            and decision_rejections >= reconsider_after
            and reconsider(package)
        ):
            return None, decision_rejections, True

    return None, decision_rejections, False
