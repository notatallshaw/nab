"""Observed-pattern covers over rows with varying source predicates."""

from __future__ import annotations

from itertools import product
from typing import TYPE_CHECKING

import pytest

from nab_markersets._algebra import environment as marker_env
from nab_markersets._algebra import formula, rendering
from nab_markersets._algebra import operations as engine
from nab_markersets._algebra import rows as row_operations
from nab_markersets.markersets import DecisionStore, MarkerSet

if TYPE_CHECKING:
    from collections.abc import Sequence


def _observed_patterns(
    atoms: Sequence[formula.Atom], row: row_operations.Row
) -> set[int]:
    """Enumerate actual cells and evaluate each source predicate as a Boolean."""
    restricted = [
        marker_env.restrict_tree(formula.AtomLeaf(atom), row.pins) for atom in atoms
    ]
    predicates = list(
        dict.fromkeys(
            (
                *formula.collect_atoms(row.bound),
                *(atom for node in restricted for atom in formula.collect_atoms(node)),
            )
        )
    )
    space = engine.cell_space(
        formula.make_and(formula.AtomLeaf(atom) for atom in predicates),
        100_000,
        engine.Memo(),
    )
    patterns = set()
    for cells in product(*space.partitions):
        truth = {
            atom: value
            for columns, cell in zip(space.atomlists, cells, strict=True)
            for atom, value in zip(columns, cell.vector, strict=True)
        }
        if engine._eval_cell(row.bound, truth):
            pattern = sum(
                1 << index
                for index, node in enumerate(restricted)
                if engine._eval_cell(node, truth)
            )
            patterns.add(pattern)
    return patterns


@pytest.mark.parametrize(
    ("text", "universe"),
    [
        ('"a" in extras', 'sys_platform == "linux"'),
        ('"a" not in extras and "b" in extras', '"c" in extras'),
        (
            '"a" in extras and "g" in dependency_groups',
            '"a" in extras or "g" not in dependency_groups',
        ),
        ('"a" in extras and sys_platform == "linux"', 'sys_platform == "linux"'),
        (
            'python_version >= "3.11" and "a" in extras',
            'python_version >= "3.10" and python_version < "3.12"',
        ),
        (
            'python_version == "3.11" and python_full_version < "3.11"',
            'python_full_version >= "3.10" and python_full_version < "3.12"',
        ),
        ('os_name == "posix" and "a" in platform_release', 'os_name == "posix"'),
        ('"linux" == sys_platform and "x" in os_name', 'sys_platform != "win32"'),
        (
            '"3" in python_version and "a" in extras',
            'python_version >= "3.9" and python_version < "3.12"',
        ),
        ('"a" in extras', 'sys_platform == "linux" and sys_platform == "win32"'),
        ('"a" in extras and "a" not in extras', 'sys_platform == "linux"'),
        (
            '"a" in extras or python_version >= "3.11"',
            '(sys_platform == "linux" and python_version >= "3.10") or (sys_platform == "linux" and python_version >= "3.11")',
        ),
    ],
)
def test_patterns_match_independent_cell_evaluation(text: str, universe: str) -> None:
    source = row_operations._prepare_cover(rendering.to_nnf(formula.parse(text)))
    store = engine.Memo()
    rows = row_operations._decompose_rows(formula.parse(universe), store)
    for row in rows:
        columns = row_operations._row_pattern_columns(source.atoms, row, 100_000, store)
        assert columns is not None
        assert row_operations._split_row_patterns(
            columns, 0, 100_000
        ) == _observed_patterns(source.atoms, row)


def test_false_source_patterns_block_widening_to_full() -> None:
    source = MarkerSet.from_marker('"a" in extras')
    within = MarkerSet.from_marker('sys_platform == "linux"')
    simplified = source.simplify(within=within, store=DecisionStore())
    assert not simplified.is_full()
    assert simplified.evaluate({"sys_platform": "linux", "extras": {"a"}})
    assert not simplified.evaluate({"sys_platform": "linux", "extras": set()})


def test_varying_cover_keeps_its_public_fixed_point() -> None:
    source = MarkerSet.from_marker(
        'python_version == "3.10" or python_version == "3.11"'
        ' or (python_version >= "3.10" and platform_system != "Linux")'
    )
    within = MarkerSet.from_marker(
        'python_version >= "3.9" and python_version < "3.12"'
    )
    simplified = source.simplify(within=within)
    text = simplified.to_marker_string()
    assert text == 'python_version >= "3.10"'
    assert simplified.equivalent_within(source, within)
    assert (
        MarkerSet.from_marker(text).simplify(within=within).to_marker_string() == text
    )


def test_prefix_patterns_keep_columns_above_bit_64() -> None:
    columns = tuple(1 if index % 2 else 2 for index in range(70))
    row = row_operations._RowTruth(columns, 3, 2)
    odd = sum(1 << index for index in range(70) if index % 2)
    even = sum(1 << index for index in range(70) if not index % 2)
    assert row_operations._split_row_patterns(row, 0, 100_000) == {odd, even}


@pytest.mark.parametrize(
    ("columns", "within", "size", "limit"),
    [
        ((1,), 3, 2, 1),
        ((1 << 1023, 1), (1 << 1024) - 1, 1024, 250),
        (tuple(1 if index % 2 else 2 for index in range(70)), 3, 2, 250),
    ],
)
def test_buffer_refusal_preserves_the_remaining_work(
    monkeypatch: pytest.MonkeyPatch,
    columns: tuple[int, ...],
    within: int,
    size: int,
    limit: int,
) -> None:
    monkeypatch.setattr(engine.work_meter, "remaining", 10_000, raising=False)
    assert (
        row_operations._split_row_patterns(
            row_operations._RowTruth(columns, within, size), 0, limit
        )
        is None
    )
    assert 0 < engine.work_meter.remaining <= 10_000


def test_prefix_payload_work_has_an_exact_exhaustion_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = row_operations._RowTruth(
        tuple(1 if index % 2 else 2 for index in range(70)), 3, 2
    )
    monkeypatch.setattr(engine.work_meter, "remaining", 1676, raising=False)
    with pytest.raises(engine.IntractableMarkerSet, match="work exceeds"):
        row_operations._split_row_patterns(row, 0, 100_000)
    monkeypatch.setattr(engine.work_meter, "remaining", 1677)
    assert row_operations._split_row_patterns(row, 0, 100_000) is not None
    assert engine.work_meter.remaining == 0


def test_varying_suffix_keeps_forbidden_patterns_from_the_constant_prefix() -> None:
    source = MarkerSet.from_marker('os_name == "posix" or "a" in extras')
    within = MarkerSet.from_marker(
        '(os_name == "nt" and "a" not in extras) or os_name == "posix"'
    )
    result = source.simplify(within=within)
    assert not result.is_full()
    assert not result.evaluate({"os_name": "nt", "extras": set()})
    assert result.evaluate({"os_name": "posix", "extras": set()})
    assert result.equivalent_within(source, within)


def test_fully_bound_varying_predicates_avoid_dnf_expansion() -> None:
    choice = MarkerSet.from_marker('"a" in extras or "b" in extras')
    source = MarkerSet.full()
    for _ in range(20):
        source &= choice
    within = MarkerSet.from_marker(
        'sys_platform == "linux" and ("a" in extras or "b" in extras)'
    )
    assert source.simplify(within=within).is_full()


@pytest.mark.parametrize("limit", [1, 400])
def test_inadmissible_set_or_column_work_declines(
    monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    monkeypatch.setattr(engine.work_meter, "remaining", 1_000_000, raising=False)
    atoms = row_operations._prepare_cover(
        formula.parse(" and ".join(f'"e{index}" in extras' for index in range(6)))
    ).atoms
    assert (
        row_operations._row_pattern_columns(
            atoms, row_operations.Row({}, formula.TRUE), limit, engine.Memo()
        )
        is None
    )


def test_known_cap_refusal_does_not_retry_the_varying_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []
    original = row_operations._row_pattern_columns

    def columns(
        atoms: Sequence[formula.Atom],
        row: row_operations.Row,
        max_cells: int,
        store: engine.Memo,
    ) -> row_operations._RowTruth | None:
        calls.append(row)
        return original(atoms, row, max_cells, store)

    monkeypatch.setattr(row_operations, "_row_pattern_columns", columns)
    source = formula.parse('"a" in extras')
    within = formula.parse(" and ".join(f'"e{index}" in extras' for index in range(6)))
    with pytest.raises(engine.IntractableMarkerSet):
        row_operations.simplify_within(source, within, 32, 1_000_000)
    assert calls == []


def test_cross_axis_cell_refusal_keeps_the_remaining_meter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    atoms = row_operations._prepare_cover(
        formula.parse(
            '"a" in extras and "b" in extras and "c" in extras'
            ' and "a" in dependency_groups and "b" in dependency_groups and "c" in dependency_groups'
        )
    ).atoms
    monkeypatch.setattr(engine.work_meter, "remaining", 10_000, raising=False)
    assert (
        row_operations._row_pattern_columns(
            atoms, row_operations.Row({}, formula.TRUE), 64, engine.Memo()
        )
        is None
    )
    assert 0 < engine.work_meter.remaining < 10_000


def test_row_work_exhaustion_never_starts_greedy_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = engine.cell_space
    fallback_calls = []
    greedy = row_operations._simplify_greedy

    def exhaust(
        node: formula.Formula, max_cells: int, store: engine.Memo
    ) -> engine.CellSpace:
        engine.charge_work(1_000_001)
        return original(node, max_cells, store)

    def fallback(
        node: formula.Formula,
        rows: Sequence[row_operations.Row],
        max_cells: int,
        store: engine.Memo,
    ) -> formula.Formula:
        fallback_calls.append(node)
        return greedy(node, rows, max_cells, store)

    monkeypatch.setattr(engine, "cell_space", exhaust)
    monkeypatch.setattr(row_operations, "_simplify_greedy", fallback)
    monkeypatch.setattr(engine.work_meter, "remaining", 777, raising=False)
    with pytest.raises(engine.IntractableMarkerSet, match="work exceeds"):
        row_operations.simplify_within(
            formula.parse('"a" in extras'), formula.TRUE, 100_000, 1_000_000
        )
    assert fallback_calls == []
    assert engine.work_meter.remaining == 777


@pytest.mark.parametrize("reason", ["buffers", "aggregate"])
def test_optional_refusal_carries_spent_work_into_fallback(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    if reason == "buffers":
        source = formula.parse(
            " and ".join(
                f'"e{index}" in {variable}'
                for variable in ("extras", "dependency_groups")
                for index in range(3)
            )
        )
        within = formula.TRUE
    else:
        source = formula.parse(
            " or ".join(
                [
                    *(f'sys_platform == "p{index}"' for index in range(70)),
                    '"a" in extras',
                    '"g" in dependency_groups',
                ]
            )
        )
        within = formula.parse(
            " or ".join(f'sys_platform == "p{index}"' for index in range(4))
        )
    charges, remaining = [], []
    original_charge = engine.charge_work
    greedy = row_operations._simplify_greedy

    def charge(units: int) -> None:
        charges.append(units)
        original_charge(units)

    def fallback(
        node: formula.Formula,
        rows: Sequence[row_operations.Row],
        max_cells: int,
        store: engine.Memo,
    ) -> formula.Formula:
        assert engine.work_meter.remaining == 1_000_000 - sum(charges)
        remaining.append(engine.work_meter.remaining)
        return greedy(node, rows, max_cells, store)

    monkeypatch.setattr(engine, "charge_work", charge)
    monkeypatch.setattr(row_operations, "_simplify_greedy", fallback)
    monkeypatch.setattr(engine.work_meter, "remaining", 777, raising=False)
    if reason == "buffers":
        with pytest.raises(engine.IntractableMarkerSet):
            row_operations.simplify_within(source, within, 512, 1_000_000)
    else:
        result = row_operations.simplify_within(source, within, 512, 1_000_000)
        assert MarkerSet._wrap(result).is_full()
    assert len(remaining) == 1
    assert 0 < remaining[0] < 1_000_000
    assert engine.work_meter.remaining == 777


def test_known_doomed_powerset_does_not_start_cell_preparation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(engine.work_meter, "remaining", 1_000_000, raising=False)
    calls = []
    original = engine.cell_space

    def space(
        node: formula.Formula, max_cells: int, store: engine.Memo
    ) -> engine.CellSpace:
        calls.append(node)
        return original(node, max_cells, store)

    monkeypatch.setattr(engine, "cell_space", space)
    atoms = row_operations._prepare_cover(
        formula.parse(" and ".join(f'"e{index}" in extras' for index in range(16)))
    ).atoms
    assert (
        row_operations._row_pattern_columns(
            atoms, row_operations.Row({}, formula.TRUE), 100_000, engine.Memo()
        )
        is None
    )
    assert calls == []


@pytest.mark.parametrize("pinned", [False, True])
def test_small_buffer_budget_retains_a_valid_greedy_result(pinned: bool) -> None:
    text = '"a" in extras and os_name == "posix"' if pinned else '"a" in extras'
    source = formula.parse(text)
    within = formula.parse('os_name == "posix"')
    result = MarkerSet._wrap(
        row_operations.simplify_within(source, within, 16, 1_000_000)
    )
    assert result.to_marker_string() == '"a" in extras'
    assert result.equivalent_within(MarkerSet._wrap(source), MarkerSet._wrap(within))


def test_greedy_atom_shrink_can_admit_a_varying_refinement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = []
    original = row_operations._split_row_patterns

    def split(
        row: row_operations._RowTruth, existing: int, max_cells: int
    ) -> set[int] | None:
        result = original(row, existing, max_cells)
        attempts.append((len(row.columns), result is None))
        return result

    monkeypatch.setattr(row_operations, "_split_row_patterns", split)
    result = row_operations.simplify_within(
        formula.parse(
            '"a" in extras and "g" in dependency_groups and os_name == "posix"'
        ),
        formula.parse('os_name == "posix" and "g" in dependency_groups'),
        95,
        1_000_000,
    )
    assert attempts[0][1]
    assert not attempts[-1][1]
    assert MarkerSet._wrap(result).to_marker_string() == '"a" in extras'
