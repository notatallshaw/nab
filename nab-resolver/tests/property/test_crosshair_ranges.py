"""Check integer ranges and terms with Hypothesis's CrossHair backend.

Run these bounded symbolic checks with ``pytest -m crosshair``.
"""

from __future__ import annotations

import pytest

pytest.importorskip("hypothesis_crosshair_provider")

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from nab_resolver.ranges import Range
from nab_resolver.types import Term

pytestmark = pytest.mark.crosshair


CROSSHAIR_SETTINGS = settings(
    backend="crosshair",
    max_examples=20,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.large_base_example],
)
"""Limit how many examples the symbolic backend explores per test."""


def _int_range_from_kind(kind: int, lo: int, hi: int) -> Range[int]:
    """Choose a range constructor and apply the given integer bounds."""
    if kind == 0:
        return Range.empty()
    if kind == 1:
        return Range.full()
    if kind == 2:
        return Range.singleton(lo)
    if kind == 3:
        return Range.at_least(lo)
    if kind == 4:
        return Range.less_than(hi)
    if lo >= hi:
        return Range.empty()
    return Range.between(lo, hi)


@given(
    kind=st.integers(min_value=0, max_value=5),
    lo=st.integers(min_value=0, max_value=20),
    hi=st.integers(min_value=0, max_value=20),
    probe=st.integers(min_value=0, max_value=20),
)
@CROSSHAIR_SETTINGS
def test_double_complement_pointwise(kind: int, lo: int, hi: int, probe: int) -> None:
    """``v in R`` iff ``v in ~~R`` for every constructed Range and probe v.

    Boolean-lattice double-negation law.  A pointwise check makes
    this test sensitive to interval-representation bugs that an
    equality check would miss.
    """
    range_ = _int_range_from_kind(kind, lo, hi)
    assert (probe in range_) == (probe in ~~range_)


@given(
    kind_a=st.integers(min_value=0, max_value=5),
    lo_a=st.integers(min_value=0, max_value=20),
    hi_a=st.integers(min_value=0, max_value=20),
    kind_b=st.integers(min_value=0, max_value=5),
    lo_b=st.integers(min_value=0, max_value=20),
    hi_b=st.integers(min_value=0, max_value=20),
    probe=st.integers(min_value=0, max_value=20),
)
@CROSSHAIR_SETTINGS
def test_de_morgan_intersection_pointwise(
    kind_a: int,
    lo_a: int,
    hi_a: int,
    kind_b: int,
    lo_b: int,
    hi_b: int,
    probe: int,
) -> None:
    """Check De Morgan's intersection law at each generated probe."""
    range_a = _int_range_from_kind(kind_a, lo_a, hi_a)
    range_b = _int_range_from_kind(kind_b, lo_b, hi_b)
    left = ~(range_a & range_b)
    right = ~range_a | ~range_b
    assert (probe in left) == (probe in right)


@given(
    kind_a=st.integers(min_value=0, max_value=5),
    lo_a=st.integers(min_value=0, max_value=20),
    hi_a=st.integers(min_value=0, max_value=20),
    kind_b=st.integers(min_value=0, max_value=5),
    lo_b=st.integers(min_value=0, max_value=20),
    hi_b=st.integers(min_value=0, max_value=20),
    probe=st.integers(min_value=0, max_value=20),
)
@CROSSHAIR_SETTINGS
def test_intersection_subset_of_both(
    kind_a: int,
    lo_a: int,
    hi_a: int,
    kind_b: int,
    lo_b: int,
    hi_b: int,
    probe: int,
) -> None:
    """If ``v in A & B`` then ``v in A`` and ``v in B``."""
    range_a = _int_range_from_kind(kind_a, lo_a, hi_a)
    range_b = _int_range_from_kind(kind_b, lo_b, hi_b)
    intersection = range_a & range_b
    if probe in intersection:
        assert probe in range_a
        assert probe in range_b


@given(
    kind=st.integers(min_value=0, max_value=5),
    lo=st.integers(min_value=0, max_value=20),
    hi=st.integers(min_value=0, max_value=20),
    polarity=st.booleans(),
    probe=st.integers(min_value=0, max_value=20),
)
@CROSSHAIR_SETTINGS
def test_term_double_negation_pointwise(
    kind: int, lo: int, hi: int, polarity: bool, probe: int
) -> None:
    """``not not T`` allows ``v`` iff ``T`` allows ``v``.

    Stated at the Term level (with polarity).  Combines the Range
    double-complement law with the polarity flip in ``Term.negate``.
    """
    range_ = _int_range_from_kind(kind, lo, hi)
    term = Term("pkg", range_, positive=polarity)
    double = term.negate().negate()

    def _allows(t: Term[str, int]) -> bool:
        return probe in t.constraint if t.is_positive() else probe not in t.constraint

    assert _allows(term) == _allows(double)


@given(
    kind=st.integers(min_value=0, max_value=5),
    lo=st.integers(min_value=0, max_value=20),
    hi=st.integers(min_value=0, max_value=20),
    probe=st.integers(min_value=0, max_value=20),
)
@CROSSHAIR_SETTINGS
def test_complement_partition(kind: int, lo: int, hi: int, probe: int) -> None:
    """For every version ``v``, exactly one of ``v in R`` and ``v in ~R`` holds.

    A range and its complement partition the universe; a Z3 model
    that violates this would expose a subtle interval-boundary bug
    in either ``__contains__`` or ``__invert__``.
    """
    range_ = _int_range_from_kind(kind, lo, hi)
    complement = ~range_
    assert (probe in range_) is not (probe in complement)


@given(
    lower=st.integers(min_value=-4, max_value=4),
    upper=st.integers(min_value=-4, max_value=4),
    limit=st.integers(min_value=0, max_value=6),
)
@CROSSHAIR_SETTINGS
def test_count_across_open_bounds(lower: int, upper: int, limit: int) -> None:
    """Count a sparse sequence with duplicates using direct integer comparisons."""
    values = (-3, -1, -1, 0, 3)
    range_ = Range.greater_than(lower) & Range.less_than(upper)
    expected = min(limit, sum(lower < value < upper for value in values))

    assert range_.count_sorted_members(values, limit=limit) == expected
