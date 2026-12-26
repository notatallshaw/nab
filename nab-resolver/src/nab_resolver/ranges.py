"""Generic version range with interval operations.

A Range represents a set of versions as a canonical list of intervals; see
``Range.__init__`` for what makes a list canonical. Supports intersection,
union, complement, and containment.

This is equivalent to pubgrub-rs's ``version_ranges::Ranges<V>``:
https://github.com/pubgrub-rs/pubgrub/tree/release/version-ranges

The type parameter V can be any ordered, hashable type. The simple test
provider uses int; the Python provider uses packaging.version.Version.
"""

from __future__ import annotations

__lazy_modules__ = ("bisect",)

from bisect import bisect_left, bisect_right
from collections.abc import Hashable
from typing import TYPE_CHECKING, Generic, Protocol, TypeAlias, TypeVar

from ._compat import override
from .types import RangeRelation, VersionType

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from typing import TypeGuard

    from typing_extensions import Self
    from typing_extensions import TypeVar as TypeVarWithDefault

    _AcceptedVersion_contra = TypeVar("_AcceptedVersion_contra", contravariant=True)

    class _SupportsMembership(Protocol[_AcceptedVersion_contra]):
        def __contains__(self, value: _AcceptedVersion_contra, /) -> bool: ...


# Bound once so the hot return paths load a module global instead of a class
# attribute.
_EMPTY_REL = RangeRelation.EMPTY
_SUBSET_REL = RangeRelation.SUBSET
_DISJOINT_REL = RangeRelation.DISJOINT
_OVERLAPPING_REL = RangeRelation.OVERLAPPING

__all__ = [
    "NEGATIVE_INFINITY",
    "POSITIVE_INFINITY",
    "Bound",
    "IntegerRangeMembership",
    "Interval",
    "Range",
]


class _NegativeInfinity:
    """Sentinel that sorts before every version.

    Used as the lower bound of unbounded intervals like ``(-inf, 5)``.
    Use the module-level ``NEGATIVE_INFINITY`` constant, not this class.
    """

    def __lt__(self, other: object) -> bool:
        return not isinstance(other, _NegativeInfinity)

    def __le__(self, other: object) -> bool:
        return True

    def __gt__(self, other: object) -> bool:
        return False

    def __ge__(self, other: object) -> bool:
        return isinstance(other, _NegativeInfinity)

    @override
    def __eq__(self, other: object) -> bool:
        """Test equality by comparing interval tuples."""
        return isinstance(other, _NegativeInfinity)

    @override
    def __hash__(self) -> int:
        """Hash based on interval tuples."""
        return hash("_NegativeInfinity")

    @override
    def __repr__(self) -> str:
        return "-inf"


class _PositiveInfinity:
    """Sentinel that sorts after every version.

    Used as the upper bound of unbounded intervals like ``[5, +inf)``.
    Use the module-level ``POSITIVE_INFINITY`` constant, not this class.
    """

    def __lt__(self, other: object) -> bool:
        return False

    def __le__(self, other: object) -> bool:
        return isinstance(other, _PositiveInfinity)

    def __gt__(self, other: object) -> bool:
        return not isinstance(other, _PositiveInfinity)

    def __ge__(self, other: object) -> bool:
        return True

    @override
    def __eq__(self, other: object) -> bool:
        """Test equality by comparing interval tuples."""
        return isinstance(other, _PositiveInfinity)

    @override
    def __hash__(self) -> int:
        """Hash based on interval tuples."""
        return hash("_PositiveInfinity")

    @override
    def __repr__(self) -> str:
        return "+inf"


NEGATIVE_INFINITY = _NegativeInfinity()
POSITIVE_INFINITY = _PositiveInfinity()


class Bound(Hashable, Protocol):
    """Hashable endpoints that can be ordered within one version domain."""

    def __lt__(self, other: Self, /) -> bool:
        """Return whether this endpoint precedes the other."""
        ...

    def __le__(self, other: Self, /) -> bool:
        """Return whether this endpoint precedes or equals the other."""
        ...

    def __gt__(self, other: Self, /) -> bool:
        """Return whether this endpoint follows the other."""
        ...


_Version = TypeVar("_Version", bound=Bound)

# Interval without a type argument keeps its original Bound endpoints.
# The default is only needed for checking, so the resolver stays dependency-free.
if TYPE_CHECKING:
    _FiniteVersion = TypeVarWithDefault("_FiniteVersion", bound=Hashable, default=Bound)
else:
    _FiniteVersion = VersionType

_Endpoint: TypeAlias = _FiniteVersion | _NegativeInfinity | _PositiveInfinity
Interval: TypeAlias = tuple[
    _Endpoint[_FiniteVersion], bool, _Endpoint[_FiniteVersion], bool
]


def _ends_before(interval: Interval[Bound], other: Interval[Bound]) -> bool:
    """Return whether ``interval`` finishes below everything in ``other``."""
    upper, upper_inclusive = interval[2], interval[3]
    lower, lower_inclusive = other[0], other[1]
    if upper is POSITIVE_INFINITY or lower is NEGATIVE_INFINITY:
        return False
    if upper == lower:
        # They meet at a point, which they share only if both ends include it.
        return not (upper_inclusive and lower_inclusive)

    return upper < lower


def _advance_left(left: Interval[Bound], right: Interval[Bound]) -> bool:
    """Return whether a walk over two interval lists should step ``left``.

    Whichever interval ends first cannot meet anything further along the other
    list, so it is the one to retire.
    """
    left_upper = left[2]
    right_upper = right[2]
    if left_upper is POSITIVE_INFINITY:
        return right_upper is POSITIVE_INFINITY
    if right_upper is POSITIVE_INFINITY:
        return True

    return left_upper <= right_upper


def _interval_is_empty(interval: Interval[Bound]) -> bool:
    """Return True if the interval contains no versions."""
    lower, lower_inclusive, upper, upper_inclusive = interval
    if lower is NEGATIVE_INFINITY or upper is POSITIVE_INFINITY:
        return False
    if lower > upper:
        return True
    return lower == upper and not (lower_inclusive and upper_inclusive)


class Range(Generic[_Version]):
    """A set of versions represented as a canonical list of intervals.

    Modeled after pubgrub-rs ``version_ranges::Ranges<V>``:
    https://docs.rs/version-ranges/latest/version_ranges/struct.Ranges.html

    Each interval is ``(lower, lower_inclusive, upper, upper_inclusive)``.
    See :meth:`__init__` for the invariant the interval list must satisfy.
    """

    __slots__ = ("_hash", "_intervals")

    def __init__(self, intervals: tuple[Interval[_Version], ...] = ()) -> None:
        """Create a range from intervals that already satisfy the invariant.

        The intervals must be sorted by lower bound, must not overlap or
        touch, must each hold at least one version, and must be exclusive at
        ``NEGATIVE_INFINITY`` and ``POSITIVE_INFINITY``.  Every operator
        returns through here, so this neither checks nor normalizes: the
        classmethods and the operators maintain the invariant, and a caller
        that assembles its own tuple owns it.

        Equality and hashing compare interval tuples, so two lists denoting
        the same set must be the same list, and
        ``((1, True, 2, False), (2, True, 3, True))`` is not a legal way to
        write ``[1, 3]``.
        """
        self._intervals: tuple[Interval[_Version], ...] = intervals
        self._hash = 0

    @classmethod
    def empty(cls) -> Range[_Version]:
        """Create a range containing no versions."""
        return cls(())

    @classmethod
    def full(cls) -> Range[_Version]:
        """Create a range containing all versions.

        Mirrors :meth:`packaging.ranges.VersionRange.full`.
        """
        return cls(((NEGATIVE_INFINITY, False, POSITIVE_INFINITY, False),))

    @classmethod
    def singleton(cls, version: _Version) -> Range[_Version]:
        """Create a range containing exactly one version.

        Mirrors :meth:`packaging.ranges.VersionRange.singleton`.
        For a set of versions use :meth:`from_versions`.
        """
        return cls(((version, True, version, True),))

    @classmethod
    def from_versions(cls, versions: Iterable[_Version]) -> Range[_Version]:
        """Create a range holding exactly the given versions.

        The iterable is consumed once and equal versions collapse.
        Distinct versions never merge: a range has no notion of one
        version following another, so the result still excludes
        everything strictly between them.

        Cheaper than folding :meth:`singleton` with ``|``.
        """
        distinct = sorted(set(versions))
        return cls(tuple((version, True, version, True) for version in distinct))

    @classmethod
    def at_least(cls, version: _Version) -> Range[_Version]:
        """Create ``[version, +inf)``."""
        return cls(((version, True, POSITIVE_INFINITY, False),))

    @classmethod
    def greater_than(cls, version: _Version) -> Range[_Version]:
        """Create ``(version, +inf)``."""
        return cls(((version, False, POSITIVE_INFINITY, False),))

    @classmethod
    def at_most(cls, version: _Version) -> Range[_Version]:
        """Create ``(-inf, version]``."""
        return cls(((NEGATIVE_INFINITY, False, version, True),))

    @classmethod
    def less_than(cls, version: _Version) -> Range[_Version]:
        """Create ``(-inf, version)``."""
        return cls(((NEGATIVE_INFINITY, False, version, False),))

    @classmethod
    def between(cls, lower: _Version, upper: _Version) -> Range[_Version]:
        """Create ``[lower, upper)``, or the empty range if ``lower >= upper``."""
        interval = (lower, True, upper, False)
        return cls(()) if _interval_is_empty(interval) else cls((interval,))

    def _equal_bounds(
        self, interval: Interval[_Version]
    ) -> TypeGuard[tuple[_Version, bool, _Version, bool]]:
        # Only finite endpoints can coincide in a canonical interval.
        return interval[0] == interval[2]

    def single_version(self) -> _Version | None:
        """Return the value of a closed point, or None for any other range."""
        intervals = self._intervals
        if len(intervals) != 1:
            return None

        interval = intervals[0]
        if interval[1] and interval[3] and self._equal_bounds(interval):
            return interval[0]

        return None

    @property
    def is_empty(self) -> bool:
        """``True`` if this range contains no versions."""
        return len(self._intervals) == 0

    def __contains__(self, version: _Version) -> bool:
        """Test whether version falls within this range."""
        for lower, lower_inclusive, upper, upper_inclusive in self._intervals:
            if lower is not NEGATIVE_INFINITY and (
                version < lower or (version == lower and not lower_inclusive)
            ):
                continue
            if upper is not POSITIVE_INFINITY and (
                version > upper or (version == upper and not upper_inclusive)
            ):
                continue
            return True
        return False

    def count_sorted_members(
        self: Range[int], values: Sequence[int], *, limit: int
    ) -> int:
        """Count members of an ascending integer sequence, up to the given limit."""
        if not values or limit <= 0:
            return 0

        count = 0
        for lower, lower_inclusive, upper, upper_inclusive in self._intervals:
            left = bisect_left if lower_inclusive else bisect_right
            right = bisect_right if upper_inclusive else bisect_left
            start = 0 if lower is NEGATIVE_INFINITY else left(values, lower)
            end = (
                len(values)
                if upper is POSITIVE_INFINITY
                else right(values, upper, start)
            )
            count += end - start
            if count >= limit:
                return limit

        return count

    def _common_bounds(
        self, left: Interval[_Version], right: Interval[_Version]
    ) -> Interval[_Version]:
        """Take the later start and earlier end, even if they leave no overlap."""
        lower, include_lower, upper, include_upper = left
        right_lower, include_right_lower, right_upper, include_right_upper = right
        if lower == right_lower:
            include_lower = include_lower and include_right_lower
        elif lower is NEGATIVE_INFINITY or (
            right_lower is not NEGATIVE_INFINITY and lower < right_lower
        ):
            lower, include_lower = right_lower, include_right_lower

        if upper == right_upper:
            include_upper = include_upper and include_right_upper
        elif upper is POSITIVE_INFINITY or (
            right_upper is not POSITIVE_INFINITY and upper > right_upper
        ):
            upper, include_upper = right_upper, include_right_upper

        return lower, include_lower, upper, include_upper

    def __and__(self, other: object) -> Range[_Version]:
        """Compute the intersection of two ranges (versions in both)."""
        if not isinstance(other, Range):
            return NotImplemented

        result: list[Interval[_Version]] = []
        left_index = right_index = 0
        while left_index < len(self._intervals) and right_index < len(other._intervals):
            left_interval = self._intervals[left_index]
            right_interval = other._intervals[right_index]

            bounds = self._common_bounds(left_interval, right_interval)
            if not _interval_is_empty(bounds):
                result.append(bounds)

            # An interval ending here cannot intersect any later interval.
            left_upper = left_interval[2]
            right_upper = right_interval[2]
            if left_upper == right_upper:
                left_index += 1
                right_index += 1
            elif left_upper is POSITIVE_INFINITY or (
                right_upper is not POSITIVE_INFINITY and left_upper > right_upper
            ):
                right_index += 1
            else:
                left_index += 1

        return Range(tuple(result))

    def __or__(self, other: object) -> Range[_Version]:
        """Union of two ranges (versions in either)."""
        if not isinstance(other, Range):
            return NotImplemented

        return Range(_normalize_intervals([*self._intervals, *other._intervals]))

    def __invert__(self) -> Range[_Version]:
        """Return the gaps between and around the stored intervals."""
        result: list[Interval[_Version]] = []
        start: _Endpoint[_Version] = NEGATIVE_INFINITY
        include_start = False

        for lower, include_lower, upper, include_upper in self._intervals:
            # Canonical intervals always leave a gap, even when that gap
            # is just the one endpoint both neighboring intervals exclude.
            if lower is not NEGATIVE_INFINITY:
                result.append((start, include_start, lower, not include_lower))
            start = upper
            include_start = not include_upper

        # With no intervals, the trailing gap spans the entire range.
        if start is not POSITIVE_INFINITY:
            result.append((start, include_start, POSITIVE_INFINITY, False))

        return Range(tuple(result))

    def __sub__(self, other: object) -> Range[_Version]:
        """Set difference: versions in self but not in other.

        Carves each of this range's intervals against ``other``'s in a single
        walk of both lists, so the complement of ``other`` is never built.
        """
        if not isinstance(other, Range):
            return NotImplemented

        right_intervals = other._intervals
        right_count = len(right_intervals)
        result: list[Interval[_Version]] = []
        right_index = 0

        for left in self._intervals:
            # A right interval below this one is below every later one too.
            while right_index < right_count and _ends_before(
                right_intervals[right_index], left
            ):
                right_index += 1

            # Check the bounds in place. Building a temporary interval at
            # each cut slows down subtraction on fragmented ranges.
            lower, include_lower, upper, include_upper = left
            consumed = False
            scan = right_index
            while scan < right_count:
                start, include_start, end, include_end = right_intervals[scan]
                if (
                    upper is not POSITIVE_INFINITY
                    and start is not NEGATIVE_INFINITY
                    and (
                        not (include_upper and include_start)
                        if upper == start
                        else upper < start
                    )
                ):
                    break

                # Keep the prefix below the next cut, if any.
                if start is not NEGATIVE_INFINITY and not (
                    lower is not NEGATIVE_INFINITY
                    and start is not POSITIVE_INFINITY
                    and (
                        lower > start
                        or (lower == start and (not include_lower or include_start))
                    )
                ):
                    result.append((lower, include_lower, start, not include_start))

                if end is POSITIVE_INFINITY or (
                    end is not NEGATIVE_INFINITY
                    and upper is not POSITIVE_INFINITY
                    and (
                        end > upper
                        or (end == upper and (include_end or not include_upper))
                    )
                ):
                    consumed = True
                    break

                # Resume after this cut, keeping the original upper bound.
                lower, include_lower = end, not include_end
                scan += 1

            if not consumed and not (
                lower is not NEGATIVE_INFINITY
                and upper is not POSITIVE_INFINITY
                and (
                    lower > upper
                    or (lower == upper and not (include_lower and include_upper))
                )
            ):
                result.append((lower, include_lower, upper, include_upper))

        return Range(tuple(result))

    def is_subset(self, other: Range[_Version]) -> bool:
        """Return whether every version in self is also in other.

        Walks both interval lists once and stops at the first uncovered
        interval.  This leans on the invariant: consecutive intervals in
        ``other`` always leave a gap, so an interval of self is covered only
        when a single interval of other holds all of it.
        """
        right_intervals = other._intervals
        right_count = len(right_intervals)
        right_index = 0

        for left in self._intervals:
            while right_index < right_count and _ends_before(
                right_intervals[right_index], left
            ):
                right_index += 1

            if right_index >= right_count:
                return False

            right = right_intervals[right_index]
            if self._common_bounds(left, right) != left:
                return False

        return True

    def is_superset(self, other: Range[_Version]) -> bool:
        """Return whether every version in other is also in self."""
        return other.is_subset(self)

    def is_disjoint(self, other: Range[_Version]) -> bool:
        """Stop at the first shared version or the end of either range."""
        left_intervals = self._intervals
        right_intervals = other._intervals
        left_count = len(left_intervals)
        right_count = len(right_intervals)
        left_index = right_index = 0

        while left_index < left_count and right_index < right_count:
            left = left_intervals[left_index]
            right = right_intervals[right_index]

            if not _interval_is_empty(self._common_bounds(left, right)):
                return False

            if _advance_left(left, right):
                left_index += 1
            else:
                right_index += 1

        return True

    def relation(self, other: Range[_Version]) -> RangeRelation:
        """Return how self's members sit against other's.

        An empty range is both a subset and disjoint, so handle it first.

        One walk answers subset and disjoint together, on the same invariant
        :meth:`is_subset` relies on.  Each interval of self is decided by the
        first interval of other that does not end below it: everything the
        walk skipped ended below, and the invariant leaves a gap after the one
        it stopped on, so nothing else can cover what that one leaves out.
        """
        if self.is_empty:
            return _EMPTY_REL

        right_intervals = other._intervals
        right_count = len(right_intervals)
        right_index = 0

        # subset is cleared by an interval of self that other leaves
        # uncovered, disjoint by one that meets other.
        subset = True
        disjoint = True

        for left in self._intervals:
            while right_index < right_count and _ends_before(
                right_intervals[right_index], left
            ):
                right_index += 1

            if right_index >= right_count:
                # Every remaining interval of self sits above all of other, so
                # none is covered and none meets anything.
                subset = False
                break

            right = right_intervals[right_index]
            if _ends_before(left, right):
                # Keep this right interval for the next one on the left.
                subset = False
                continue

            disjoint = False
            if self._common_bounds(left, right) != left:
                return _OVERLAPPING_REL

        if subset:
            return _SUBSET_REL
        if disjoint:
            return _DISJOINT_REL
        return _OVERLAPPING_REL

    @override
    def __eq__(self, other: object) -> bool:
        """Test equality by comparing interval tuples."""
        if not isinstance(other, Range):
            return NotImplemented
        return self._intervals == other._intervals

    @override
    def __hash__(self) -> int:
        """Hash the interval tuple once and keep the answer.

        A range is immutable and is hashed over and over as a cache key, and
        each hash walks every interval and every bound in it.  Zero marks "not
        computed yet", so a tuple that really hashes to zero is stored as one.
        """
        cached = self._hash
        if cached == 0:
            cached = hash(self._intervals) or 1
            self._hash = cached
        return cached

    def __getstate__(self) -> tuple[tuple[Interval[_Version], ...]]:
        """Return the intervals alone, keeping the memo out of the pickle.

        The infinity sentinels hash as plain strings, so a memo computed in
        one process is wrong in a process running a different
        ``PYTHONHASHSEED``.  The wrapping tuple is what makes the empty range
        survive: protocols 0 and 1 discard a pickle state that is falsy, and
        an empty range's intervals are ``()``.
        """
        return (self._intervals,)

    def __setstate__(self, state: tuple[tuple[Interval[_Version], ...]]) -> None:
        """Restore canonical infinity bounds and leave the hash to be recomputed."""
        (intervals,) = state
        self._intervals = tuple(
            (
                NEGATIVE_INFINITY if isinstance(lower, _NegativeInfinity) else lower,
                lower_inclusive,
                POSITIVE_INFINITY if isinstance(upper, _PositiveInfinity) else upper,
                upper_inclusive,
            )
            for lower, lower_inclusive, upper, upper_inclusive in intervals
        )
        self._hash = 0

    @override
    def __repr__(self) -> str:
        """Return a debug representation."""
        return f"Range({self._intervals!r})"

    @override
    def __str__(self) -> str:
        """Return a human-readable representation."""
        if self.is_empty:
            return "<empty>"
        if self._intervals == ((NEGATIVE_INFINITY, False, POSITIVE_INFINITY, False),):
            return "*"
        parts = []
        for lower, lower_inclusive, upper, upper_inclusive in self._intervals:
            if lower == upper and lower_inclusive and upper_inclusive:
                parts.append(str(lower))
            else:
                left_bracket = "[" if lower_inclusive else "("
                right_bracket = "]" if upper_inclusive else ")"
                parts.append(f"{left_bracket}{lower}, {upper}{right_bracket}")
        return " | ".join(parts)

    def __bool__(self) -> bool:
        """Return True if this range is non-empty."""
        return not self.is_empty


def _lower_bound_key(interval: Interval[Bound]) -> tuple[int] | tuple[int, Bound, int]:
    lower, lower_inclusive, _upper, _upper_inclusive = interval
    if lower is NEGATIVE_INFINITY:
        return (0,)
    return (1, lower, 0 if lower_inclusive else 1)


def _normalize_intervals(
    intervals: list[Interval[_Version]],
) -> tuple[Interval[_Version], ...]:
    """Sort intervals by lower bound and merge overlapping or adjacent ones.

    Order, overlap and touching are all it repairs.  An empty interval, a
    reversed one or an inclusive infinity bound comes through untouched unless
    a merge happens to absorb or rebuild it, so this is not a way to normalize
    a list that breaks the ``Range`` invariant.
    """
    if not intervals:
        return ()

    intervals.sort(key=_lower_bound_key)

    merged: list[Interval[_Version]] = [intervals[0]]
    for interval in intervals[1:]:
        lower, lower_inclusive, upper, upper_inclusive = interval
        merged_lower, merged_lower_inclusive, merged_upper, merged_upper_inclusive = (
            merged[-1]
        )

        # Infinities at the boundary always overlap; otherwise compare values.
        intervals_overlap = (
            merged_upper is POSITIVE_INFINITY
            or lower is NEGATIVE_INFINITY
            or (
                merged_upper > lower
                or (
                    merged_upper == lower
                    and (merged_upper_inclusive or lower_inclusive)
                )
            )
        )

        if not intervals_overlap:
            merged.append(interval)
            continue

        if merged_upper is POSITIVE_INFINITY or upper is POSITIVE_INFINITY:
            upper, upper_inclusive = POSITIVE_INFINITY, False
        elif merged_upper > upper:
            continue
        elif merged_upper == upper:
            upper = merged_upper
            upper_inclusive = merged_upper_inclusive or upper_inclusive

        merged[-1] = (merged_lower, merged_lower_inclusive, upper, upper_inclusive)

    return tuple(merged)


class _IntegerMembershipEntry:
    """Keep the range alive alongside its lookup for integer probes."""

    __slots__ = ("boundaries", "owner", "points")

    def __init__(
        self, owner: Hashable, intervals: tuple[Interval[Hashable], ...]
    ) -> None:
        self.owner = owner
        self.points = _integer_points(intervals)
        self.boundaries = (
            _integer_boundaries(intervals) if self.points is None else None
        )


class IntegerRangeMembership:
    """Reuse integer point and half-open interval lookups until cleared.

    Other probes and ranges retain their own membership behavior. Owners are
    retained until :meth:`clear`, so use one lookup for a bounded operation.
    """

    __slots__ = ("_entries",)

    def __init__(self) -> None:
        """Start an empty lookup owned by its caller."""
        self._entries: dict[int, _IntegerMembershipEntry] = {}

    def contains(
        self,
        version_range: _SupportsMembership[VersionType],
        value: VersionType,
    ) -> bool:
        """Index integer points and sorted half-open integer intervals."""
        # Keep the original version for the fallback range's membership rule.
        probe: Hashable = value
        if (
            not isinstance(version_range, Range)
            or type(version_range) is not Range
            or type(probe) is not int
        ):
            return value in version_range

        key = id(version_range)
        entry = self._entries.get(key)

        # Copies can preserve identity keys while reconstructing their owners.
        if entry is None or entry.owner is not version_range:
            # Retaining the owner prevents reuse of its identity before clear().
            entry = _IntegerMembershipEntry(
                version_range,
                version_range._intervals,  # noqa: SLF001 - this module owns the range representation
            )
            self._entries[key] = entry

        points = entry.points
        if points is not None:
            return probe in points

        if entry.boundaries is not None:
            return bisect_right(entry.boundaries, probe) % 2 == 1

        return value in version_range

    def clear(self) -> None:
        """Release every retained range and derived lookup."""
        self._entries.clear()


def _integer_points(
    intervals: tuple[Interval[Hashable], ...],
) -> frozenset[int] | None:
    """Return one integer per closed point or width-one half-open interval."""
    points: set[int] = set()
    for lower, lower_inclusive, upper, upper_inclusive in intervals:
        if type(lower) is not int or type(upper) is not int or not lower_inclusive:
            return None

        if upper != (lower if upper_inclusive else lower + 1):
            return None

        points.add(lower)
    return frozenset(points)


def _integer_boundaries(
    intervals: tuple[Interval[Hashable], ...],
) -> tuple[int, ...] | None:
    """Index ordered finite integer cells without expanding them into points."""
    boundaries: list[int] = []
    for lower, lower_inclusive, upper, upper_inclusive in intervals:
        if (
            type(lower) is not int
            or type(upper) is not int
            or not lower_inclusive
            or upper_inclusive
            or upper <= lower
            or (boundaries and lower < boundaries[-1])
        ):
            return None

        boundaries.extend((lower, upper))
    return tuple(boundaries)
