"""Unit suite for MarkerSet.simplify and the corpus differential harness.

The direct-call cases pin byte-exact ``to_marker_string`` output and
within-universe equivalence for the operator's two tiers; the harness runs the
operator over the lock corpus and cross-checks soundness and minimality against
an independent brute-force oracle.
"""

from __future__ import annotations

import importlib.util
from collections import defaultdict
from functools import reduce
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from packaging.markers import Marker

from nab_markersets._algebra import clauses as clause_forms
from nab_markersets._algebra import formula, partitions, rendering, work
from nab_markersets._algebra import operations as engine
from nab_markersets._algebra import rows as row_operations
from nab_markersets.errors import IntractableMarkerSet, UnserializableMarkerSet
from nab_markersets.markersets import _MAX_CELLS, _MAX_WORK, DecisionStore, MarkerSet

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from nab_markersets._algebra.formula import Atom
    from nab_markersets._algebra.partitions import Cell, CellPoint

_spec = importlib.util.spec_from_file_location(
    "simplify_corpus_fixtures",
    Path(__file__).with_name("simplify_corpus_fixtures.py"),
)
assert _spec is not None
assert _spec.loader is not None
corpus = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(corpus)


def ms(text: str) -> MarkerSet:
    return MarkerSet.from_marker(text)


def union(*texts: str) -> MarkerSet:
    result = MarkerSet.empty()
    for text in texts:
        result = result | ms(text)
    return result


SPAN = (
    '(python_version == "3.10" and sys_platform == "linux") '
    'or (python_version == "3.11" and sys_platform == "linux") '
    'or (python_version == "3.12" and sys_platform == "linux")'
)
PY_ROWS = (
    'python_version == "3.10"',
    'python_version == "3.11"',
    'python_version == "3.12"',
)


def test_context_free_factoring_keeps_python_axis() -> None:
    result = ms(SPAN).simplify(within=MarkerSet.full())
    assert result.to_marker_string() == (
        'sys_platform == "linux" and (python_version == "3.10" '
        'or python_version == "3.11" or python_version == "3.12")'
    )
    assert result.equivalent(ms(SPAN))


def test_universe_aware_drop_and_dedupe_collapses() -> None:
    within = union(*PY_ROWS)
    result = ms(SPAN).simplify(within=within)
    assert result.to_marker_string() == 'sys_platform == "linux"'
    assert (result & within).equivalent(ms(SPAN) & within)


def test_universe_aware_diverges_outside_universe() -> None:
    result = ms(SPAN).simplify(within=union(*PY_ROWS))
    outside = {
        "python_version": "3.13",
        "python_full_version": "3.13.0",
        "sys_platform": "linux",
    }
    assert result.evaluate(outside) is True
    assert ms(SPAN).evaluate(outside) is False


def test_partial_span_keeps_win32_branch() -> None:
    marker = SPAN + ' or (python_version == "3.10" and sys_platform == "win32")'
    result = ms(marker).simplify(within=union(*PY_ROWS))
    assert result.to_marker_string() == (
        '(python_version == "3.10" and sys_platform == "win32") '
        'or sys_platform == "linux"'
    )


def test_single_minor_tautology_drops() -> None:
    marker = 'python_version == "3.11" and sys_platform == "linux"'
    result = ms(marker).simplify(within=union('python_version == "3.11"'))
    assert result.to_marker_string() == 'sys_platform == "linux"'


def test_membership_atoms_survive_while_python_drops() -> None:
    marker = 'python_version == "3.11" and "cpu" in extras and "gpu" not in extras'
    result = ms(marker).simplify(within=union('python_version == "3.11"'))
    assert result.to_marker_string() == ('"cpu" in extras and "gpu" not in extras')


def test_dev0_split_boundary_bounds_drop() -> None:
    minor = 'python_full_version >= "3.11.dev0" and python_full_version < "3.12"'
    marker = minor + ' and sys_platform == "linux"'
    result = ms(marker).simplify(within=union(minor))
    assert result.to_marker_string() == 'sys_platform == "linux"'


def test_full_set_serialises_to_none() -> None:
    result = MarkerSet.full().simplify(within=MarkerSet.full())
    assert result.to_marker_string() is None


def test_empty_self_stays_empty() -> None:
    result = MarkerSet.empty().simplify(within=MarkerSet.full())
    assert result.is_empty() is True


def test_empty_within_universe_collapses_to_empty() -> None:
    result = ms('sys_platform == "win32"').simplify(
        within=union('sys_platform == "linux"')
    )
    assert result.is_empty() is True


def test_idempotence() -> None:
    once = ms(SPAN).simplify(within=MarkerSet.full())
    text = once.to_marker_string()
    assert text is not None
    twice = ms(text).simplify(within=MarkerSet.full())
    assert twice.to_marker_string() == text


def test_determinism_under_shuffled_input() -> None:
    shuffled = (
        '(sys_platform == "linux" and python_version == "3.12") '
        'or (sys_platform == "linux" and python_version == "3.10") '
        'or (python_version == "3.11" and sys_platform == "linux")'
    )
    assert (
        ms(shuffled).simplify(within=MarkerSet.full()).to_marker_string()
        == ms(SPAN).simplify(within=MarkerSet.full()).to_marker_string()
    )


def test_second_round_removes_what_the_first_round_made_removable() -> None:
    # The greedy loop runs to a fixpoint rather than once. Its first round drops
    # nothing and only shrinks: the third clause loses its python bound, and the
    # other two then cover what is left of it, which is what the second round
    # removes. A single pass leaves it in.
    marker = ms(
        '(os_name == "posix" and python_version < "3.12" and python_version >= "3.10")'
        ' or (sys_platform == "win32" and python_version >= "3.10")'
        ' or (sys_platform == "win32" and python_version < "3.12"'
        ' and os_name == "posix")'
    )
    within = ms('sys_platform == "win32" or python_version >= "3.10"')

    assert marker.simplify(within=within).to_marker_string() == (
        '(os_name == "posix" and python_version < "3.12")'
        ' or (python_version >= "3.10" and sys_platform == "win32")'
    )


def test_within_a_version_complement() -> None:
    # No marker string spells the universe, which is no reason to refuse a
    # question that is decidable over it.
    within = ~ms('python_version < "3.10"')
    marker = ms('python_version >= "3.10" and sys_platform == "linux"')
    assert marker.equivalent_within(ms('sys_platform == "linux"'), within) is True
    assert marker.simplify(within=within).to_marker_string() == (
        'sys_platform == "linux"'
    )


def test_within_empty_raises() -> None:
    with pytest.raises(ValueError, match="empty set"):
        ms(SPAN).simplify(within=MarkerSet.empty())


def test_non_dnf_product_overrun_raises() -> None:
    terms = [ms(f'extra == "a{i}"') | ms(f'extra == "b{i}"') for i in range(25)]
    conjunction = reduce(MarkerSet.intersection, terms)
    with pytest.raises(IntractableMarkerSet):
        conjunction.simplify(within=MarkerSet.full())


def test_within_full_equals_context_free() -> None:
    via_full = ms(SPAN).simplify(within=MarkerSet.full())
    assert via_full.to_marker_string() == (
        'sys_platform == "linux" and (python_version == "3.10" '
        'or python_version == "3.11" or python_version == "3.12")'
    )


def _grouped_fixtures() -> dict[tuple[str, tuple[str, ...]], list[dict]]:
    groups: dict[tuple[str, tuple[str, ...]], list[dict]] = defaultdict(list)
    for fixture in corpus.FIXTURES:
        key = (fixture["lock"], tuple(fixture["environments"]))
        groups[key].append(fixture)
    return groups


def test_corpus_operator_sound_minimal_and_reproduces_tiers() -> None:
    total = context_aware = context_free = 0
    for (_lock, environments), items in _grouped_fixtures().items():
        within = union(*environments)
        universe = [corpus.env_dict_from_marker(e) for e in environments]
        marker_strings = [item["marker"] for item in items]
        marker_vars = corpus.marker_vars_of(marker_strings)
        observed = corpus.observed_values(marker_strings, universe, marker_vars)
        grid = corpus.build_grid_universe(marker_vars, observed)

        for item in items:
            marker = item["marker"]
            total += len(marker)
            ca_text = ms(marker).simplify(within=within).to_marker_string()
            cf_text = ms(marker).simplify(within=MarkerSet.full()).to_marker_string()
            context_aware += len(ca_text or "")
            context_free += len(cf_text or "")

            original_selection = corpus.selects(marker, universe)
            assert corpus.selects(ca_text, universe) == original_selection
            assert corpus.selects(cf_text, universe) == original_selection

            ca_oracle = corpus.achievable_min_marker(
                original_selection, universe, marker_vars
            )
            grid_selection = corpus.selects(marker, grid)
            assert corpus.selects(cf_text, grid) == grid_selection
            cf_oracle = corpus.achievable_min_marker(grid_selection, grid, marker_vars)
            assert len(ca_text or "") <= len(ca_oracle)
            assert len(cf_text or "") <= len(cf_oracle)

    assert total == corpus.TOTAL_CHARS
    context_aware_pct = round(100 * (total - context_aware) / total, 1)
    context_free_pct = round(100 * (total - context_free) / total, 1)
    assert context_aware_pct >= corpus.CONTEXT_AWARE_PCT
    assert context_aware == corpus.OPERATOR_CONTEXT_AWARE_CHARS
    assert context_free == corpus.OPERATOR_CONTEXT_FREE_CHARS
    assert context_free_pct >= corpus.CONTEXT_FREE_PCT


def test_corpus_oracle_reproduces_documented_tiers() -> None:
    total = context_aware = context_free = 0
    for (_lock, environments), items in _grouped_fixtures().items():
        universe = [corpus.env_dict_from_marker(e) for e in environments]
        marker_strings = [item["marker"] for item in items]
        marker_vars = corpus.marker_vars_of(marker_strings)
        observed = corpus.observed_values(marker_strings, universe, marker_vars)
        grid = corpus.build_grid_universe(marker_vars, observed)
        for item in items:
            marker = item["marker"]
            total += len(marker)
            context_aware += len(
                corpus.achievable_min_marker(
                    corpus.selects(marker, universe), universe, marker_vars
                )
            )
            context_free += len(
                corpus.achievable_min_marker(
                    corpus.selects(marker, grid), grid, marker_vars
                )
            )
    assert total == corpus.TOTAL_CHARS
    assert context_aware == corpus.CONTEXT_AWARE_CHARS
    assert context_free == corpus.CONTEXT_FREE_CHARS


def _u(*texts: str) -> formula.Formula:
    return formula.make_or(formula.parse(t) for t in texts)


ORACLE_TRIPLES = [
    (SPAN, SPAN, _u(*PY_ROWS)),
    ('sys_platform == "linux"', SPAN, _u(*PY_ROWS)),
    ('sys_platform == "linux"', SPAN, formula.TRUE),
    (
        'python_version == "3.11" and sys_platform == "linux"',
        SPAN,
        _u(*PY_ROWS),
    ),
    (
        'sys_platform == "linux"',
        'sys_platform == "linux" and python_version == "3.11"',
        _u('python_version == "3.10"', 'python_version == "3.11"'),
    ),
    (
        'sys_platform == "linux" and python_version == "3.11"',
        'sys_platform == "linux"',
        _u('python_version == "3.10"', 'python_version == "3.11"'),
    ),
    (
        'sys_platform == "linux"',
        SPAN,
        formula.parse('python_version == "3.11" and sys_platform == "linux"'),
    ),
    (
        'sys_platform == "linux"',
        SPAN,
        _u(
            'python_version == "3.11"',
            'python_version == "3.11" and sys_platform == "linux"',
        ),
    ),
    (
        'sys_platform == "linux"',
        SPAN,
        formula.parse(
            'sys_platform == "linux" and '
            '(python_version == "3.10" or python_version == "3.11")'
        ),
    ),
    (
        'implementation_version == "3.11.0"',
        'implementation_version == "3.11.0"',
        _u('implementation_version == "3.11.0" and sys_platform == "linux"'),
    ),
    # A row's `==` on a version-dispatch variable is PEP 440 equality, not exact
    # string equality: `platform_release == "5.10"` still admits "5.10.0", so
    # the row must not substitute the literal into atoms reading the string.
    (
        'platform_release in "5.10 6.1"',
        'sys_platform == "linux" or sys_platform != "linux"',
        _u('platform_release == "5.10"'),
    ),
    (
        '"5.10.0" in platform_release',
        'sys_platform == "linux" and sys_platform != "linux"',
        _u('platform_release == "5.10"'),
    ),
    (
        '"5.10.0" in platform_release or python_version >= "3.12"',
        'python_version >= "3.12"',
        _u('platform_release == "5.10"'),
    ),
    # A version complement has no NNF, so these universes split on their own
    # top-level ``or`` instead.
    (
        'python_version >= "3.10"',
        'python_version >= "3.10" or sys_platform == "linux"',
        (~ms('python_version < "3.10"'))._tree,
    ),
    (
        'sys_platform == "linux" and python_version >= "3.10"',
        'sys_platform == "linux"',
        (
            ms('sys_platform == "linux"') & ~ms('python_version < "3.10"')
            | ms('sys_platform == "win32"')
        )._tree,
    ),
]


@pytest.mark.parametrize(("left", "right", "universe"), ORACLE_TRIPLES)
def test_row_oracle_matches_whole_matrix(
    left: str, right: str, universe: formula.Formula
) -> None:
    lf = formula.parse(left)
    rf = formula.parse(right)
    assert row_operations.equivalent_within_rows(lf, rf, universe, _MAX_CELLS) == (
        whole_matrix_equivalent_within(lf, rf, universe)
    )


def whole_matrix_equivalent_within(
    left: formula.Formula, right: formula.Formula, universe: formula.Formula
) -> bool:
    """Reference oracle for equivalent_within_rows, over the whole matrix at once.

    Complements the universe in one shot rather than per row, so it agrees with
    the shipped decision on a narrow universe and raises on a wide one.
    """
    store = engine.Memo()
    return engine.is_empty(
        formula.make_and((left, universe, formula.make_not(right))), _MAX_CELLS, store
    ) and engine.is_empty(
        formula.make_and((right, universe, formula.make_not(left))), _MAX_CELLS, store
    )


def _wide_universe() -> MarkerSet:
    return union(*corpus.wide_universe())


def _narrow_universe() -> MarkerSet:
    return union(*corpus.narrow_universe())


def _narrow_linux_span() -> str:
    return " or ".join(
        f'(python_version == "{py}" and sys_platform == "linux" '
        'and platform_machine == "x86_64")'
        for py in corpus.NARROW_PYS
    )


def test_wide_full_span_raises_on_whole_matrix_today() -> None:
    marker = corpus.wide_curated()[0]["marker"]
    with pytest.raises(IntractableMarkerSet):
        whole_matrix_equivalent_within(
            formula.parse(marker),
            formula.parse(marker),
            _wide_universe()._tree,
        )


def test_wide_full_span_collapses_to_platform_pin() -> None:
    marker = corpus.wide_curated()[0]["marker"]
    within = _wide_universe()
    result = ms(marker).simplify(within=within)
    assert result.to_marker_string() == (
        'platform_machine == "x86_64" and sys_platform == "linux"'
    )
    assert row_operations.equivalent_within_rows(
        formula.parse(marker), result._tree, within._tree, _MAX_CELLS
    )


def test_wide_full_span_under_full_keeps_python_axis() -> None:
    marker = corpus.wide_curated()[0]["marker"]
    text = ms(marker).simplify(within=MarkerSet.full()).to_marker_string()
    assert text is not None
    assert "python_version" in text


def test_wide_curated_dual_soundness() -> None:
    for case in corpus.wide_curated():
        marker = case["marker"]
        environments = case["environments"]
        within = union(*environments)
        result = ms(marker).simplify(within=within)
        text = result.to_marker_string()
        assert row_operations.equivalent_within_rows(
            formula.parse(marker), formula.parse(text or ""), within._tree, _MAX_CELLS
        )
        raw = Marker(marker)
        simplified = None if text is None else Marker(text)
        for row in environments:
            env = corpus.env_dict_from_marker(row)
            expected = raw.evaluate(env)
            got = True if simplified is None else simplified.evaluate(env)
            assert got == expected


def test_partial_span_keeps_python_atom() -> None:
    marker = " or ".join(
        f'(python_version == "{py}" and sys_platform == "linux" '
        'and platform_machine == "x86_64")'
        for py in corpus.NARROW_PYS[2:]
    )
    within = _narrow_universe()
    text = ms(marker).simplify(within=within).to_marker_string()
    assert text is not None
    assert "python_version" in text
    assert row_operations.equivalent_within_rows(
        formula.parse(marker), formula.parse(text), within._tree, _MAX_CELLS
    )


def test_membership_and_negated_extra_survive_over_universe() -> None:
    marker = f'({_narrow_linux_span()}) and "cpu" in extras and "gpu" not in extras'
    text = ms(marker).simplify(within=_narrow_universe()).to_marker_string()
    assert text is not None
    assert '"cpu" in extras' in text
    assert '"gpu" not in extras' in text
    assert "python_version" not in text


def test_dev0_split_not_merged_with_release_neighbor() -> None:
    lower = 'python_full_version >= "3.11.dev0" and python_full_version < "3.12"'
    upper = 'python_full_version >= "3.12" and python_full_version < "3.13"'
    marker = f'({lower} and sys_platform == "linux")'
    within = union(lower, upper)
    text = ms(marker).simplify(within=within).to_marker_string()
    assert text is not None
    outside = {
        "python_version": "3.12",
        "python_full_version": "3.12.0",
        "sys_platform": "linux",
    }
    assert Marker(marker).evaluate(outside) is False
    assert Marker(text).evaluate(outside) is False


def test_determinism_under_shuffled_universe() -> None:
    marker = _narrow_linux_span()
    rows = corpus.narrow_universe()
    forward = ms(marker).simplify(within=union(*rows)).to_marker_string()
    reverse = ms(marker).simplify(within=union(*reversed(rows))).to_marker_string()
    assert (
        forward == reverse == 'platform_machine == "x86_64" and sys_platform == "linux"'
    )


def test_universe_aware_idempotence() -> None:
    within = _narrow_universe()
    once = ms(_narrow_linux_span()).simplify(within=within).to_marker_string()
    assert once is not None
    twice = ms(once).simplify(within=within).to_marker_string()
    assert twice == once


def test_degeneration_pins_nothing_simplifies_under_budget() -> None:
    marker = 'python_version >= "3.9" and sys_platform == "linux"'
    within = union('python_version >= "3.9"')
    result = ms(marker).simplify(within=within)
    assert result.to_marker_string() == 'sys_platform == "linux"'


def test_degeneration_pins_nothing_overruns_and_raises() -> None:
    span = " or ".join(
        f'(python_version == "{py}" and sys_platform == "{sp}" '
        f'and platform_machine == "{mach}")'
        for py in corpus.WIDE_PYS
        for sp, mach in corpus.WIDE_PLATS
    )
    sysp = " or ".join(f'sys_platform == "{sp}"' for sp in ("linux", "darwin", "win32"))
    mach = " or ".join(
        f'platform_machine == "{m}"' for m in ("x86_64", "aarch64", "arm64", "AMD64")
    )
    pyv = " or ".join(f'python_version == "{py}"' for py in corpus.WIDE_PYS)
    universe = formula.parse(f"({sysp}) and ({mach}) and ({pyv})")
    with pytest.raises(IntractableMarkerSet):
        row_operations.equivalent_within_rows(
            formula.parse(span), formula.parse(span), universe, _MAX_CELLS
        )


def test_work_budget_overrun_raises() -> None:
    """A run past the work budget raises rather than running to a fixpoint.

    The same input succeeds under the shipped budget.
    """
    within = _narrow_universe()
    marker = formula.parse(_narrow_linux_span())
    with pytest.raises(IntractableMarkerSet, match="max_work"):
        row_operations.simplify_within(marker, within._tree, _MAX_CELLS, 1)
    assert ms(_narrow_linux_span()).simplify(within=within).to_marker_string() == (
        'platform_machine == "x86_64" and sys_platform == "linux"'
    )


def test_work_meter_is_unset_outside_a_simplify() -> None:
    within = _narrow_universe()
    ms(_narrow_linux_span()).simplify(within=within)
    assert getattr(work.meter, "remaining", None) is None


def _partition_counter(monkeypatch: pytest.MonkeyPatch) -> Callable[[], int]:
    """Count fresh truth-vector reductions for axis partitions."""
    calls = 0
    real = partitions._reduce_cells

    def counting(
        points: Iterable[CellPoint],
        atoms: Sequence[Atom],
        max_cells: int,
        memo: engine.Memo,
        *,
        value_points: bool = False,
    ) -> list[Cell]:
        nonlocal calls
        calls += 1
        return real(points, atoms, max_cells, memo, value_points=value_points)

    monkeypatch.setattr(partitions, "_reduce_cells", counting)
    return lambda: calls


def _decision_counter(monkeypatch: pytest.MonkeyPatch) -> Callable[[], int]:
    """Count emptiness decisions that the store could not answer."""
    calls = 0
    real = engine._decide_empty

    def counting(
        node: formula.Formula, max_cells: int, memo: engine.Memo
    ) -> engine._Decision:
        nonlocal calls
        calls += 1
        return real(node, max_cells, memo)

    monkeypatch.setattr(engine, "_decide_empty", counting)
    return lambda: calls


def _truth_counter(monkeypatch: pytest.MonkeyPatch) -> Callable[[], int]:
    """Start counting atom-truth evaluations, and return a reader for the count.

    Counts the calls that reach :func:`_holds_value`, so a truth served from an
    operation's memo adds nothing.
    """
    calls = 0
    real = formula._holds_value

    def counting(atom: Atom, text: str) -> bool:
        nonlocal calls
        calls += 1
        return real(atom, text)

    monkeypatch.setattr(formula, "_holds_value", counting)
    return lambda: calls


def _row_universe() -> MarkerSet:
    """Return a universe of six rows, each pinning a python minor and a platform."""
    return union(
        *(
            f'python_version == "3.{minor}" and sys_platform == "{platform}"'
            for minor in (10, 11, 12)
            for platform in ("linux", "darwin")
        )
    )


def _row_preparation_counter(monkeypatch: pytest.MonkeyPatch) -> Callable[[], int]:
    """Count universe disjuncts whose pins are prepared rather than reused."""
    calls = 0
    original = row_operations._row_pins

    def counting(node: formula.Formula) -> dict[str, str]:
        nonlocal calls
        calls += 1
        return original(node)

    monkeypatch.setattr(row_operations, "_row_pins", counting)
    return lambda: calls


def test_shared_rows_serve_simplification_and_its_equivalence_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = ms('python_version < "3.12"')
    universe = _row_universe()
    store = DecisionStore()
    prepared = _row_preparation_counter(monkeypatch)

    result = marker.simplify(within=universe, store=store)
    assert prepared() == 6
    assert marker.equivalent_within(result, universe, store=store)
    assert prepared() == 6

    text = universe.to_marker_string()
    assert text is not None
    rebuilt = ms(text)
    assert rebuilt is not universe
    assert marker.equivalent_within(result, rebuilt, store=store)
    assert prepared() == 6

    assert marker.equivalent_within(result, rebuilt)
    assert prepared() == 12


def test_shared_rows_keep_distinct_universes_separate() -> None:
    marker = ms('sys_platform == "linux"')
    store = DecisionStore()

    assert marker.simplify(within=marker, store=store).is_full()
    assert marker.simplify(within=ms('sys_platform == "win32"'), store=store).is_empty()


# Operands reaching all three axis kinds: a version axis, a set axis through
# ``extra``, and an opaque contains axis. A universe row pins ``sys_platform`` away,
# so a scenario without the last two would exercise the value axis alone.
_SPREAD = ' and extra == "gpu" and "arm" in platform_machine'


def test_one_operation_partitions_each_axis_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The six rows share one machine partition and three Python version partitions."""
    left = ms('python_version < "3.12"' + _SPREAD)
    right = ms('python_version < "3.12" and sys_platform != "aix"' + _SPREAD)

    partitions = _partition_counter(monkeypatch)
    assert left.equivalent_within(right, _row_universe()) is True

    assert partitions() == 4


def test_simplify_keeps_its_partitions_to_one_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two identical simplifies each pay for their own partitions.

    ``simplify_within`` creates the store its greedy fixpoint reuses, so a second
    call repeats the whole cost. A store reaching past one call would make the repeat
    nearly free, which is what this refuses.
    """
    universe = _row_universe()
    marker = ms('python_version < "3.12"' + _SPREAD)

    partitions = _partition_counter(monkeypatch)
    marker.simplify(within=universe)
    first = partitions()
    marker.simplify(within=universe)

    assert first > 0
    assert partitions() == 2 * first


def test_shared_store_reuses_partitions_between_distinct_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    universe = _row_universe()
    markers = [
        ms('python_version < "3.12"' + _SPREAD),
        ms('python_version >= "3.11"' + _SPREAD),
    ]
    partitions = _partition_counter(monkeypatch)

    expected = [marker.simplify(within=universe) for marker in markers]
    cold = partitions()
    store = DecisionStore()
    shared = [marker.simplify(within=universe, store=store) for marker in markers]

    assert shared == expected
    assert partitions() - cold < cold


def test_one_operation_reads_each_atom_truth_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Partitioning and row restriction share scalar truths within a decision."""
    left = ms('python_version < "3.12"' + _SPREAD)
    right = ms('python_version < "3.12" and sys_platform != "aix"' + _SPREAD)

    truths = _truth_counter(monkeypatch)
    assert left.equivalent_within(right, _row_universe()) is True

    assert truths() == 124


def test_atoms_keep_no_truths_between_operations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second identical decision re-evaluates every atom truth.

    The memo belongs to the decision, not to the atom, so an ``Atom`` that
    outlives one carries nothing from it. A per-atom cache would make the
    repeat nearly free, which is what this refuses; a caller wanting the reuse
    passes a store instead.
    """
    universe = _row_universe()
    left = ms('python_version < "3.12"' + _SPREAD)
    right = ms('python_version < "3.12" and sys_platform != "aix"' + _SPREAD)

    truths = _truth_counter(monkeypatch)
    left.equivalent_within(right, universe)
    first = truths()
    left.equivalent_within(right, universe)

    assert first > 0
    assert truths() == 2 * first


def test_partition_is_keyed_on_atom_order_not_just_the_set() -> None:
    """A partition's cell vectors stay aligned with the atom list it was built for.

    ``collect_atoms`` returns encounter order and nothing normalises it, while
    ``_rows_equivalent`` builds its two halves with the operands in opposite
    positions. So one operation can reach one axis with one atom set in two orders,
    and keying on an unordered set would answer the second from the first's cells.
    """
    atoms = formula.collect_atoms(
        formula.parse('python_version < "3.11" and python_version >= "3.10"')
    )
    axis = atoms[0].axis()
    memo = engine.Memo()

    forward = engine.partition_axis(axis, atoms, _MAX_CELLS, memo)
    backward = engine.partition_axis(axis, list(reversed(atoms)), _MAX_CELLS, memo)

    for cell in forward:
        assert cell.vector == tuple(atom.holds(cell.point) for atom in atoms)
    for cell in backward:
        assert cell.vector == tuple(atom.holds(cell.point) for atom in reversed(atoms))


def test_clause_decisions_reuse_work_across_atom_orders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reordered clause reuses its decision without evaluating cells again."""
    atoms = formula.collect_atoms(
        formula.parse('python_version < "3.11" and python_version >= "3.10"')
    )
    store = engine.Memo()
    decisions = _decision_counter(monkeypatch)

    forward = clause_forms.clause_formula(atoms)
    assert engine.is_empty(forward, _MAX_CELLS, store) is False
    first = decisions()

    backward = clause_forms.clause_formula(reversed(atoms))
    assert engine.is_empty(backward, _MAX_CELLS, store) is False
    assert first == 1
    assert decisions() == first


def test_partitions_do_not_outlive_one_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second identical decision pays for its partitions again.

    A decision handed no store makes its own, so nothing carries to the next.
    Reuse is the caller's to ask for, not something the module keeps on its
    own; :func:`test_a_shared_store_serves_the_next_decision` is the other half.
    """
    universe = _row_universe()
    left = ms('python_version < "3.12"' + _SPREAD)
    right = ms('python_version < "3.12" and sys_platform != "aix"' + _SPREAD)

    partitions = _partition_counter(monkeypatch)
    left.equivalent_within(right, universe)
    first = partitions()
    left.equivalent_within(right, universe)

    assert first > 0
    assert partitions() == 2 * first


def test_a_shared_store_serves_the_next_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second comparison reuses all four scalar partitions from the first."""
    universe = _row_universe()
    left = ms('python_version < "3.12"' + _SPREAD)
    right = ms('python_version < "3.12" and sys_platform != "aix"' + _SPREAD)
    store = DecisionStore()

    partitions = _partition_counter(monkeypatch)
    assert left.equivalent_within(right, universe, store=store) is True
    first = partitions()
    assert left.equivalent_within(right, universe, store=store) is True

    assert first == 4
    assert partitions() == first


def test_shared_decisions_follow_the_current_parser_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(engine, "get_int_max_str_digits", lambda: 1000)
    marker = ms('python_full_version == "3.13.4"')
    store = DecisionStore()
    decisions = _decision_counter(monkeypatch)

    assert not marker.is_empty(store=store)
    assert not marker.is_empty(store=store)
    assert decisions() == 1

    monkeypatch.setattr(engine, "get_int_max_str_digits", lambda: 900)
    assert not marker.is_empty(store=store)
    assert not marker.is_empty(store=store)
    assert decisions() == 2


def test_a_shared_store_serves_the_next_decision_its_truths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A warm store avoids new predicate evaluations for this decision."""
    universe = _row_universe()
    left = ms('python_version < "3.12"' + _SPREAD)
    right = ms('python_version < "3.12" and sys_platform != "aix"' + _SPREAD)
    store = DecisionStore()

    truths = _truth_counter(monkeypatch)
    left.equivalent_within(right, universe, store=store)
    first = truths()
    left.equivalent_within(right, universe, store=store)

    assert first == 124
    assert truths() == first


def test_a_shared_store_serves_a_repeated_simplify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A simplify handed the previous one's store partitions no axis again.

    Driven at the engine because :meth:`MarkerSet.simplify` guards the empty
    universe on a store of its own, which the next test measures.
    """
    universe = _row_universe()
    tree = formula.parse('python_version < "3.12"' + _SPREAD)
    store = engine.Memo()

    partitions = _partition_counter(monkeypatch)
    row_operations.simplify_within(tree, universe._tree, _MAX_CELLS, _MAX_WORK, store)
    first = partitions()
    row_operations.simplify_within(tree, universe._tree, _MAX_CELLS, _MAX_WORK, store)

    assert first > 0
    assert partitions() == first


def test_the_store_reaches_the_engine_from_simplify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store :meth:`MarkerSet.simplify` is handed reaches every decision under it.

    Including the empty-universe guard, so a repeat partitions nothing again.
    :func:`test_simplify_keeps_its_partitions_to_one_call` measures the doubled
    count when no store is passed.
    """
    universe = _row_universe()
    marker = ms('python_version < "3.12"' + _SPREAD)
    store = DecisionStore()

    partitions = _partition_counter(monkeypatch)
    marker.simplify(within=universe, store=store)
    first = partitions()
    marker.simplify(within=universe, store=store)

    assert first > 0
    assert partitions() == first


def test_the_store_reaches_every_decision_under_serialisation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Serialization and its round-trip check reuse the supplied partitions."""
    marker = ms('python_version < "3.12"' + _SPREAD)
    text = marker.to_marker_string()

    partitions = _partition_counter(monkeypatch)
    assert marker.to_marker_string(store=DecisionStore()) == text
    cold = partitions()

    warm = DecisionStore()
    marker.is_full(store=warm)
    before = partitions()
    assert marker.to_marker_string(store=warm) == text

    assert cold == 3
    assert partitions() == before


@pytest.mark.parametrize("shared", [False, True])
def test_serialisation_rejects_an_inequivalent_round_trip(
    monkeypatch: pytest.MonkeyPatch, *, shared: bool
) -> None:
    marker = ms('os_name == "posix"')
    store = DecisionStore() if shared else None
    assert marker.to_marker_string(store=store) == 'os_name == "posix"'
    monkeypatch.setattr(rendering, "serialize", lambda _node: 'os_name == "nt"')

    with pytest.raises(UnserializableMarkerSet, match="not round-trip sound"):
        marker.to_marker_string(store=store)


def test_a_shared_store_answers_what_fresh_stores_answer() -> None:
    """One store across a run of decisions answers as a fresh store per decision.

    Soundness rather than speed: what a decision reads back was stored by a
    decision over a different tree.
    """
    universe = _row_universe()
    texts = [
        'python_version < "3.12"' + _SPREAD,
        'python_version >= "3.11" and sys_platform == "linux"',
        'sys_platform == "linux" or sys_platform == "darwin"',
        'python_version < "3.12" and sys_platform != "aix"' + _SPREAD,
    ]
    store = DecisionStore()

    for text in texts:
        marker = ms(text)
        assert marker.simplify(within=universe, store=store).to_marker_string() == (
            marker.simplify(within=universe).to_marker_string()
        )
        assert marker.equivalent_within(universe, universe, store=store) == (
            marker.equivalent_within(universe, universe)
        )
        assert (marker & ~universe).witness(store=store) == (
            marker & ~universe
        ).witness()


def test_a_warm_store_does_not_buy_work_budget() -> None:
    """A stored partition is still charged to the running simplify's meter.

    Skipping the charge on a store hit would leave a lock's later markers
    decidable only because an earlier one paid for their axes.
    """
    within = _narrow_universe()
    marker = formula.parse(_narrow_linux_span())
    store = engine.Memo()

    row_operations.simplify_within(marker, within._tree, _MAX_CELLS, _MAX_WORK, store)
    with pytest.raises(IntractableMarkerSet, match="max_work"):
        row_operations.simplify_within(marker, within._tree, _MAX_CELLS, 1, store)
