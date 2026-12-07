"""Check direct predicate restriction and reuse of completed raw universe work."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from nab_markersets._algebra import environment as marker_env
from nab_markersets._algebra import formula
from nab_markersets._algebra import operations as engine
from nab_markersets._algebra import rows as row_operations
from nab_markersets.markersets import DecisionStore, MarkerSet

if TYPE_CHECKING:
    from collections.abc import Mapping


def _walks(monkeypatch: pytest.MonkeyPatch) -> list[formula.Formula]:
    """Observe real raw traversals without changing their charges."""
    calls: list[formula.Formula] = []
    original = row_operations._charge_formula_work

    def charge(node: formula.Formula) -> row_operations._FormulaWork:
        calls.append(node)
        return original(node)

    monkeypatch.setattr(row_operations, "_charge_formula_work", charge)
    return calls


@pytest.mark.parametrize(
    ("text", "environment"),
    [
        ('sys_platform == "linux"', {}),
        ('sys_platform == "linux"', {"sys_platform": "linux"}),
        ('sys_platform == "linux"', {"sys_platform": "win32"}),
        ('"linux" == sys_platform', {"sys_platform": "linux"}),
        ('python_version == "3.11"', {"python_full_version": "3.11.2"}),
        ('python_version == "3.11"', {"python_version": "3.12"}),
        ('"3" in python_version', {"python_full_version": "3.11"}),
        ('"x" in os_name', {"os_name": "posix"}),
        ('"x" in platform_release', {"platform_release": "x1"}),
        ('"a" in extras', {"extras": {"a"}}),
        ('"a" not in extras', {"extras": {"a"}}),
        ('"docs" in dependency_groups', {"dependency_groups": {"docs"}}),
    ],
)
def test_cover_predicates_keep_generic_restriction_semantics(
    text: str, environment: Mapping[str, object]
) -> None:
    leaf = formula.parse(text)
    assert isinstance(leaf, formula.AtomLeaf)
    actual = row_operations._restrict_cover_atom(leaf.atom, environment, engine.Memo())
    expected = marker_env.restrict_tree(leaf, environment)
    assert actual.key() == expected.key()


@pytest.mark.parametrize("varying", [False, True])
def test_row_predicates_avoid_generic_tree_dispatch(
    monkeypatch: pytest.MonkeyPatch, *, varying: bool
) -> None:
    atom = formula.collect_atoms(formula.parse('sys_platform == "linux"'))[0]
    row = row_operations.Row({"sys_platform": "linux"}, formula.TRUE)
    calls: list[formula.Formula] = []
    original = marker_env.restrict_tree

    def restrict(node: formula.Formula, env: Mapping[str, object]) -> formula.Formula:
        calls.append(node)
        return original(node, env)

    constructed: list[formula.Atom] = []
    original_init = formula.AtomLeaf.__init__

    def initialize(leaf: formula.AtomLeaf, predicate: formula.Atom) -> None:
        constructed.append(predicate)
        original_init(leaf, predicate)

    monkeypatch.setattr(marker_env, "restrict_tree", restrict)
    monkeypatch.setattr(formula.AtomLeaf, "__init__", initialize)
    monkeypatch.setattr(engine.work_meter, "remaining", 100_000, raising=False)
    if varying:
        result = row_operations._row_pattern_columns(
            (atom,), row, 100_000, engine.Memo()
        )
        assert result is not None
        assert result.columns == (1,)
        assert result.within == 1
    else:
        result = row_operations._fixed_row_pattern((atom,), row, 100_000, engine.Memo())
        assert result == row_operations._RowPattern(nonempty=True, bits=1)
    assert calls == []
    assert constructed == []


def test_related_public_simplifications_share_only_the_universe_walk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    within = MarkerSet.from_marker(
        '(sys_platform == "linux" and os_name == "posix") or '
        '(sys_platform == "win32" and os_name == "nt")'
    )
    first = MarkerSet.from_marker('sys_platform == "linux"')
    second = MarkerSet.from_marker('os_name == "posix"')
    calls = _walks(monkeypatch)
    store = DecisionStore()
    left = first.simplify(within=within, store=store)
    right = second.simplify(within=within, store=store)
    assert sum(node is within._tree for node in calls) == 1
    assert sum(node is first._tree for node in calls) == 1
    assert sum(node is second._tree for node in calls) == 1

    second.simplify(within=within, store=DecisionStore())
    assert sum(node is within._tree for node in calls) == 2

    assert left.equivalent_within(first, within)
    assert right.equivalent_within(second, within)


def test_public_comparisons_share_the_universe_walk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    within = MarkerSet.from_marker(
        '(sys_platform == "linux" and os_name == "posix") or '
        '(sys_platform == "win32" and os_name == "nt")'
    )
    linux = MarkerSet.from_marker('sys_platform == "linux"')
    posix = MarkerSet.from_marker('os_name == "posix"')
    calls = _walks(monkeypatch)
    store = DecisionStore()

    assert linux.equivalent_within(posix, within, store=store)
    assert posix.equivalent_within(linux, within, store=store)
    assert sum(node is within._tree for node in calls) == 1

    assert linux.equivalent_within(posix, within, store=DecisionStore())
    assert sum(node is within._tree for node in calls) == 2


def test_unknown_owned_cost_is_completed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    universe = formula.parse('sys_platform == "linux" or sys_platform == "win32"')
    store = engine.Memo()
    rows = row_operations._decompose_rows(universe, store)
    assert store.row_work is not None
    assert store.row_work.units is None
    record = store.row_work
    equal = formula.parse('sys_platform == "linux" or sys_platform == "win32"')
    assert equal.key() == universe.key()
    assert equal.key() is not universe.key()
    assert row_operations._decompose_rows(equal, store, raw_work=123) is rows
    assert store.row_work is record
    calls = _walks(monkeypatch)
    monkeypatch.setattr(engine.work_meter, "remaining", 10_000, raising=False)
    units = row_operations._charge_universe_work(universe, store)
    assert row_operations._decompose_rows(universe, store, raw_work=units) is rows
    record = store.row_work
    assert row_operations._charge_universe_work(universe, store) == units
    assert store.row_work is record
    assert calls == [universe]
    assert engine.work_meter.remaining == 10_000 - 2 * units


def test_equivalence_reuses_the_completed_universe_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    universe = formula.parse('sys_platform == "linux" or sys_platform == "win32"')
    store = engine.Memo()
    monkeypatch.setattr(engine.work_meter, "remaining", 10_000, raising=False)
    units = row_operations._charge_universe_work(universe, store)
    rows = row_operations._decompose_rows(universe, store, raw_work=units)
    calls = _walks(monkeypatch)
    comparison_units = units + 2 + len(rows)
    engine.work_meter.remaining = comparison_units

    assert row_operations.equivalent_within_rows(
        formula.TRUE, formula.TRUE, universe, 100_000, store
    )
    assert engine.work_meter.remaining == 0
    assert calls == [formula.TRUE, formula.TRUE]

    engine.work_meter.remaining = comparison_units - 1
    with pytest.raises(engine.IntractableMarkerSet, match="work exceeds"):
        row_operations.equivalent_within_rows(
            formula.TRUE, formula.TRUE, universe, 100_000, store
        )
    assert engine.work_meter.remaining == -1
    assert calls == [formula.TRUE] * 4

    record = store.row_work
    engine.work_meter.remaining = 2
    with pytest.raises(engine.IntractableMarkerSet, match="work exceeds"):
        row_operations.equivalent_within_rows(
            formula.TRUE, formula.TRUE, universe, 100_000, store
        )
    assert engine.work_meter.remaining == -units
    assert store.row_work is record
    assert calls == [formula.TRUE] * 6


@pytest.mark.parametrize("preowned", [False, True])
def test_unmetered_equivalence_preserves_completed_and_missing_costs(
    monkeypatch: pytest.MonkeyPatch, *, preowned: bool
) -> None:
    universe = formula.parse('sys_platform == "linux" or sys_platform == "win32"')
    store = engine.Memo()
    expected_units = None
    if preowned:
        monkeypatch.setattr(engine.work_meter, "remaining", 10_000, raising=False)
        units = row_operations._charge_universe_work(universe, store)
        expected_units = units
        row_operations._decompose_rows(universe, store, raw_work=units)
    monkeypatch.setattr(engine.work_meter, "remaining", None, raising=False)

    assert row_operations.equivalent_within_rows(
        formula.TRUE, formula.TRUE, universe, 100_000, store
    )
    assert engine.work_meter.remaining is None
    assert store.row_work is not None
    assert store.row_work.units == expected_units


def test_equal_distinct_and_older_keys_are_conservative_misses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = formula.parse('sys_platform == "linux" or sys_platform == "win32"')
    equal = formula.parse('sys_platform == "linux" or sys_platform == "win32"')
    recent = formula.parse('os_name == "posix"')
    store = engine.Memo()
    calls = _walks(monkeypatch)
    monkeypatch.setattr(engine.work_meter, "remaining", 100_000, raising=False)
    units = row_operations._charge_universe_work(first, store)
    rows = row_operations._decompose_rows(first, store, raw_work=units)
    record = store.row_work
    assert equal.key() == first.key()
    assert equal.key() is not first.key()
    assert row_operations._decompose_rows(equal, store, raw_work=units) is rows
    assert store.row_work is record
    assert row_operations._charge_universe_work(equal, store) == units

    recent_units = row_operations._charge_universe_work(recent, store)
    row_operations._decompose_rows(recent, store, raw_work=recent_units)
    record = store.row_work
    assert row_operations._decompose_rows(first, store, raw_work=units) is rows
    assert store.row_work is record
    assert row_operations._charge_universe_work(first, store) == units
    assert calls == [first, equal, recent, first]


def test_raw_work_counts_repeated_subtrees(monkeypatch: pytest.MonkeyPatch) -> None:
    leaf = formula.parse('sys_platform == "linux"')
    assert isinstance(leaf, formula.AtomLeaf)
    universe = formula.AndNode((leaf, leaf))
    expected = 3 + 2 * (
        1
        + sum(
            len(value)
            for value in row_operations._atom_key(leaf.atom)
            if isinstance(value, str)
        )
    )
    store = engine.Memo()
    monkeypatch.setattr(engine.work_meter, "remaining", 10_000, raising=False)
    assert row_operations._charge_universe_work(universe, store) == expected
    row_operations._decompose_rows(universe, store, raw_work=expected)
    assert row_operations._charge_universe_work(universe, store) == expected
    assert engine.work_meter.remaining == 10_000 - 2 * expected


@pytest.mark.parametrize("units", [(1 << 64) - 1, 1 << 64])
def test_retained_work_cost_has_a_bounded_integer_payload(units: int) -> None:
    universe = formula.parse('sys_platform == "linux"')
    store = engine.Memo()
    row_operations._decompose_rows(universe, store, raw_work=units)
    assert store.row_work is not None
    assert store.row_work.units == (units if units.bit_length() <= 64 else None)


@pytest.mark.parametrize("preowned", [False, True])
def test_failed_raw_walk_never_builds_a_key_or_record(
    monkeypatch: pytest.MonkeyPatch, *, preowned: bool
) -> None:
    universe = formula.parse('sys_platform == "linux" or sys_platform == "win32"')
    store = engine.Memo()
    if preowned:
        row_operations._decompose_rows(
            formula.parse('os_name == "posix"'), store, raw_work=100
        )
    record = store.row_work
    row_count = len(store.rows)
    monkeypatch.setattr(engine.work_meter, "remaining", 0, raising=False)
    with pytest.raises(engine.IntractableMarkerSet, match="work exceeds"):
        row_operations._charge_universe_work(universe, store)
    assert universe._key is None
    assert store.row_work is record
    assert len(store.rows) == row_count


def test_failed_row_preparation_preserves_the_last_owned_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = engine.Memo()
    row_operations._decompose_rows(
        formula.parse('os_name == "posix"'), store, raw_work=100
    )
    record = store.row_work

    def failed(_node: formula.Formula) -> dict[str, object]:
        raise ValueError("row preparation failed")

    monkeypatch.setattr(row_operations, "_row_pins", failed)
    with pytest.raises(ValueError, match="row preparation failed"):
        row_operations._decompose_rows(
            formula.parse('sys_platform == "linux"'), store, raw_work=200
        )
    assert store.row_work is record
    assert len(store.rows) == 1


@pytest.mark.parametrize("constant_source", [False, True])
def test_cached_work_keeps_budget_failures_and_outer_meter(
    monkeypatch: pytest.MonkeyPatch, *, constant_source: bool
) -> None:
    universe = formula.parse('sys_platform == "linux" or sys_platform == "win32"')
    source = (
        formula.TRUE if constant_source else formula.parse('sys_platform == "linux"')
    )
    store = engine.Memo()
    monkeypatch.setattr(engine.work_meter, "remaining", 100_000, raising=False)
    source_start = engine.work_meter.remaining
    row_operations._charge_formula_work(source)
    source_units = source_start - engine.work_meter.remaining
    universe_units = row_operations._charge_universe_work(universe, store)
    row_operations._decompose_rows(universe, store, raw_work=universe_units)
    for actual_store in (store, engine.Memo()):
        engine.work_meter.remaining = 321
        with pytest.raises(engine.IntractableMarkerSet, match="work exceeds"):
            row_operations.simplify_within(
                source,
                universe,
                100_000,
                source_units + universe_units - 1,
                actual_store,
            )
        assert engine.work_meter.remaining == 321


def test_constant_sources_still_precharge_an_uncached_universe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    universe = formula.parse('sys_platform == "linux"')
    store = engine.Memo()
    calls = _walks(monkeypatch)
    monkeypatch.setattr(engine.work_meter, "remaining", None, raising=False)
    assert (
        row_operations.simplify_within(formula.TRUE, universe, 100_000, 100_000, store)
        is formula.TRUE
    )
    assert calls == [formula.TRUE, universe]
    assert store.rows == {}
    assert store.row_work is None
    assert engine.work_meter.remaining is None


def _check_raw_work_budget(
    monkeypatch: pytest.MonkeyPatch, node: formula.Formula, units: int, nodes: int
) -> None:
    """Check the exact successful and exhausted budget for one raw formula."""
    monkeypatch.setattr(engine.work_meter, "remaining", units, raising=False)
    assert row_operations._charge_formula_work(node) == (nodes, units)
    assert engine.work_meter.remaining == 0

    engine.work_meter.remaining = units - 1
    with pytest.raises(engine.IntractableMarkerSet, match="work exceeds"):
        row_operations._charge_formula_work(node)
    assert engine.work_meter.remaining == -1


@pytest.mark.parametrize(
    ("text", "units"),
    [
        ('sys_platform == "linux"', 37),
        ('"linux" == sys_platform', 37),
        ('python_version == "3.10"', 45),
        ('"café" in extras', 22),
        ('"café" not in extras', 26),
    ],
)
def test_raw_work_prices_declared_text(
    monkeypatch: pytest.MonkeyPatch, text: str, units: int
) -> None:
    _check_raw_work_budget(monkeypatch, formula.parse(text), units, 1)


@pytest.mark.parametrize(
    ("repeat", "negate", "units", "nodes"),
    [
        pytest.param(False, True, 38, 2, id="negated"),
        pytest.param(True, False, 77, 3, id="repeated"),
        pytest.param(True, True, 78, 4, id="negated-repeated"),
    ],
)
def test_raw_work_prices_repeated_and_negated_nodes(
    monkeypatch: pytest.MonkeyPatch,
    units: int,
    nodes: int,
    *,
    repeat: bool,
    negate: bool,
) -> None:
    leaf = formula.parse('sys_platform == "linux"')
    node = formula.AndNode((leaf, leaf)) if repeat else leaf
    if negate:
        node = formula.NotNode(node)
    _check_raw_work_budget(monkeypatch, node, units, nodes)


def test_raw_work_does_not_build_atom_ordering_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    leaf = formula.parse('sys_platform == "linux"')
    node = formula.AndNode((leaf, formula.NotNode(leaf)))
    original = row_operations._atom_key
    calls: list[formula.Atom] = []

    def recorded(atom: formula.Atom) -> row_operations.AtomKey:
        calls.append(atom)
        return original(atom)

    monkeypatch.setattr(row_operations, "_atom_key", recorded)
    monkeypatch.setattr(engine.work_meter, "remaining", 78, raising=False)

    assert row_operations._charge_formula_work(node) == (4, 78)
    assert engine.work_meter.remaining == 0

    assert calls == []
