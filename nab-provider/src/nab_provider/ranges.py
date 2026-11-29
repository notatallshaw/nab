"""The PEP 440 range backend used by the Python provider."""

from __future__ import annotations

__lazy_modules__ = ("packaging.specifiers",)

from bisect import bisect_left
from itertools import accumulate
from typing import TYPE_CHECKING, NamedTuple

from packaging.ranges import VersionRange
from packaging.specifiers import InvalidSpecifier, SpecifierSet

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from packaging.version import Version

    from nab_resolver.types import RangeProtocol

__all__ = ["RecordCounter", "VersionRange"]


class RecordCounter:
    """Count records per version inside a range by bisecting sorted keys.

    ``VersionRange.filter(prereleases=True)`` admits a version exactly when its
    key falls in ``[lower.filter_key(), upper.filter_key())`` for one interval,
    so a sorted key list with prefix sums answers a count in O(k log n).
    """

    __slots__ = ("keys", "prefix")

    def __init__(
        self, versions: Sequence[Version], counts: Mapping[Version, int]
    ) -> None:
        """Sort the versions' keys once and prefix-sum their record counts."""
        pairs = sorted(
            ((version._key_cache or version._key), counts[version])  # noqa: SLF001
            for version in versions
        )
        self.keys = [key for key, _ in pairs]
        self.prefix = [0, *accumulate(count for _, count in pairs)]

    def count(self, version_range: VersionRange) -> int | None:
        """Return the matching record count, or None when literals decide it."""
        if (
            version_range._admit  # noqa: SLF001
            or version_range._reject  # noqa: SLF001
            or version_range._arbitrary_active()  # noqa: SLF001
        ):
            return None
        keys = self.keys
        prefix = self.prefix
        size = len(keys)
        total = 0
        for lower, upper in version_range._bounds:  # noqa: SLF001
            low = (
                0
                if lower.version is None
                else bisect_left(keys, lower._filter_key or lower.filter_key())  # noqa: SLF001
            )
            high = (
                size
                if upper.version is None
                else bisect_left(keys, upper._filter_key or upper.filter_key())  # noqa: SLF001
            )
            if high > low:
                total += prefix[high] - prefix[low]
        return total


# More exclusions make the requirement harder to read than the original range.
_MAX_EXCLUSIONS = 3


def require_version_range(
    package: str, constraint: RangeProtocol[Version]
) -> VersionRange:
    """Require the native PEP 440 backend before making a candidate decision."""
    if isinstance(constraint, VersionRange):
        return constraint
    received = type(constraint)
    msg = (
        f"{package!r} uses {received.__module__}.{received.__qualname__}. "
        "Use nab_provider.ranges.VersionRange for Python requirements and "
        'construct Resolver with range_type=VersionRange and root_version="0".'
    )
    raise TypeError(msg)


class DisplayNarrowing(NamedTuple):
    """A cached display range. A missing result keeps the caller's constraint."""

    result: VersionRange | None
    # A fallback can use bounds from this particular input.
    source: VersionRange | None = None


def narrow_over_listing(
    constraint: VersionRange, universe: Sequence[Version]
) -> DisplayNarrowing:
    """Render the same selection over a known ascending release listing."""
    selected = [version for version in universe if version in constraint]
    if not selected:
        return DisplayNarrowing(None)
    if len(selected) == len(universe):
        return DisplayNarrowing(VersionRange.full(admit_arbitrary=False))

    spelled = _requirement_over_listing(constraint, universe, selected)
    if spelled is not None:
        return DisplayNarrowing(spelled)

    # An interval containing no listed release keeps its original bounds after snapping.
    has_specifier = constraint.to_specifier_set() is not None
    result = constraint if has_specifier else constraint.snap_bounds(universe)
    return DisplayNarrowing(result, source=constraint)


def _requirement_over_listing(
    constraint: VersionRange,
    universe: Sequence[Version],
    selected: Sequence[Version],
) -> VersionRange | None:
    """Return the requirement admitting exactly ``selected`` out of ``universe``.

    Bounds ``selected`` on each side ``constraint`` is bounded, then excludes
    by name every other listed version those bounds admit.  Built out of
    specifiers, so it has a text form to render.

    ``None`` when a bound carries a local segment, which an ordering specifier
    does not accept, when the span holds more than ``_MAX_EXCLUSIONS`` versions
    to exclude, or when excluding one by name would take a selected version
    with it.
    """
    clauses: list[str] = []
    if not VersionRange.from_bounds(None, selected[0]).is_subset(constraint):
        clauses.append(f">={selected[0]}")
    if not VersionRange.from_bounds(selected[-1], None).is_subset(constraint):
        clauses.append(f"<={selected[-1]}")

    try:
        bounded = SpecifierSet(",".join(clauses)).to_range()
    except InvalidSpecifier:
        return None

    chosen = set(selected)
    holes: list[Version] = []
    for version in universe:
        if version not in chosen and version in bounded:
            holes.append(version)
            if len(holes) > _MAX_EXCLUSIONS:
                return None

    if not holes:
        return bounded

    clauses.extend(f"!={hole}" for hole in holes)
    stated = SpecifierSet(",".join(clauses)).to_range()

    # ``!=1.0`` also excludes ``1.0+cu118``: PEP 440 ignores a candidate's
    # local label when the specifier carries none.
    if any(version not in stated for version in selected):
        return None
    return stated
