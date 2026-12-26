"""Check reused row lookups, equivalent work charges and temporary ownership."""

from __future__ import annotations

import gc
import weakref
from collections.abc import Iterator, Sequence
from functools import partial
from typing import TYPE_CHECKING

import pytest

from nab_markersets._algebra import formula, rendering, work
from nab_markersets._algebra import operations as engine
from nab_markersets._algebra import rows as row_operations
from nab_markersets.markersets import MarkerSet

if TYPE_CHECKING:
    from typing_extensions import Self


@pytest.fixture(autouse=True)
def _meter() -> Iterator[None]:
    """Give private row-preparation calls an owned work meter."""
    with work.budget(1_000_000, fresh=True):
        yield


def _prepare(
    source: str, universe: str, max_cells: int, store: engine.Memo
) -> tuple[tuple[formula.Atom, ...], row_operations.Row, row_operations._PreparedRow]:
    """Classify one actual residual row that needs varying-predicate columns."""
    cover = row_operations._prepare_cover(rendering.to_nnf(formula.parse(source)))
    rows = row_operations._decompose_rows(formula.parse(universe), store)
    assert len(rows) == 1
    prepared = row_operations._fixed_row_pattern(cover.atoms, rows[0], max_cells, store)
    assert isinstance(prepared, row_operations._PreparedRow)
    return cover.atoms, rows[0], prepared


@pytest.mark.parametrize(
    ("source", "universe"),
    [
        ('python_full_version >= "3.11.2"', 'python_version == "3.11"'),
        (
            '"a" in extras',
            'sys_platform == "linux" and ("a" in extras or "b" in extras)',
        ),
        (
            'sys_platform == "linux" and "a" in extras',
            'sys_platform == "linux" and ("a" in extras or "b" in extras)',
        ),
        (
            'sys_platform == "linux" and python_full_version >= "3.11.2"',
            'sys_platform == "win32" and python_version == "3.11"',
        ),
        ('os_name in "ab"', 'os_name != "z"'),
        ('os_name in "ab"', 'os_name != "z" and os_name != "z"'),
        (
            'python_version >= "3.11"',
            'python_version >= "3.10" and python_version < "3.12"',
        ),
    ],
)
def test_prepared_columns_match_full_preparation_and_work(
    source: str, universe: str
) -> None:
    store = engine.Memo()
    atoms, row, prepared = _prepare(source, universe, 100_000, store)
    with work.budget(1_000_000, fresh=True):
        expected = row_operations._row_pattern_columns(atoms, row, 100_000, store)
        remaining = work.meter.remaining
    with work.budget(1_000_000, fresh=True):
        assert row_operations._prepared_row_columns(prepared, 100_000) == expected
        assert work.meter.remaining == remaining


@pytest.mark.parametrize("mask_budget", [0, 16_384])
def test_work_parity_includes_large_cached_and_uncached_tables(
    monkeypatch: pytest.MonkeyPatch, mask_budget: int
) -> None:
    monkeypatch.setattr(engine, "_MASK_CACHE_MAX_UNITS", mask_budget)
    store = engine.Memo()
    universe = " or ".join(f'"{name}" in extras' for name in "bcdefg")
    atoms = (formula.collect_atoms(formula.parse('"a" in extras'))[0],)
    row = row_operations.Row({}, formula.parse(universe))
    prepared = row_operations._fixed_row_pattern(atoms, row, 100_000, store)
    assert isinstance(prepared, row_operations._PreparedRow)
    assert prepared.size >= engine._MASK_CACHE_MIN_CELLS
    assert bool(store.masks) is bool(mask_budget)
    with work.budget(1_000_000, fresh=True):
        expected = row_operations._row_pattern_columns(atoms, row, 100_000, store)
        remaining = work.meter.remaining
    with work.budget(1_000_000, fresh=True):
        assert row_operations._prepared_row_columns(prepared, 100_000) == expected
        assert work.meter.remaining == remaining


def test_prepared_columns_avoid_recompiling_the_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []
    original = engine._compile_cell_truth_masks

    def compile_masks(space: engine.CellSpace, size: int) -> engine.MaskTable:
        calls.append(size)
        return original(space, size)

    monkeypatch.setattr(engine, "_compile_cell_truth_masks", compile_masks)
    store = engine.Memo()
    atoms, row, prepared = _prepare(
        'python_full_version >= "3.11.2"', 'python_version == "3.11"', 100_000, store
    )
    assert calls == [prepared.size]
    assert prepared.size < engine._MASK_CACHE_MIN_CELLS
    columns = row_operations._prepared_row_columns(prepared, 100_000)
    assert calls == [prepared.size]
    assert row_operations._row_pattern_columns(atoms, row, 100_000, store) == columns
    assert calls == [prepared.size, prepared.size]


def test_prepared_work_has_the_same_exhaustion_boundary() -> None:
    store = engine.Memo()
    atoms, row, prepared = _prepare(
        'python_full_version >= "3.11.2"', 'python_version == "3.11"', 100_000, store
    )
    with work.budget(1_000_000, fresh=True):
        expected = row_operations._row_pattern_columns(atoms, row, 100_000, store)
        assert work.meter.remaining is not None
        units = 1_000_000 - work.meter.remaining

    operations = (
        partial(row_operations._prepared_row_columns, prepared, 100_000),
        partial(row_operations._row_pattern_columns, atoms, row, 100_000, store),
    )
    for budget in (0, prepared.setup_units - 1, prepared.setup_units, units - 1, units):
        for operation in operations:
            with work.budget(budget, fresh=True):
                if budget < units:
                    with pytest.raises(
                        engine.IntractableMarkerSet, match="work exceeds"
                    ):
                        operation()
                else:
                    assert operation() == expected
                    assert work.meter.remaining == 0


def test_column_evaluation_follows_its_full_work_charge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = engine.Memo()
    _atoms, _row, prepared = _prepare(
        'python_full_version >= "3.11.2"', 'python_version == "3.11"', 100_000, store
    )
    calls = []
    original = engine.eval_mask

    def evaluate(
        node: formula.Formula, truth: dict[formula.Atom, int], full: int
    ) -> int:
        calls.append(node)
        return original(node, truth, full)

    monkeypatch.setattr(engine, "eval_mask", evaluate)
    with work.budget(prepared.setup_units + prepared.evaluation_units - 1, fresh=True):
        with pytest.raises(engine.IntractableMarkerSet, match="work exceeds"):
            row_operations._prepared_row_columns(prepared, 100_000)
        assert calls == []


@pytest.mark.parametrize("max_cells", [8, 35, 36, 100_000])
def test_source_column_cap_still_follows_setup_charges(max_cells: int) -> None:
    pins = {
        "sys_platform": "linux",
        "os_name": "posix",
        "platform_machine": "x86_64",
        "platform_system": "Linux",
        "platform_version": "6.0",
        "implementation_name": "cpython",
        "platform_python_implementation": "CPython",
    }
    fixed = " and ".join(f'{key} == "{value}"' for key, value in pins.items())
    store = engine.Memo()
    atoms, row, prepared = _prepare(
        f'{fixed} and "a" in extras',
        f'{fixed} and ("a" in extras or "b" in extras)',
        max_cells,
        store,
    )
    with work.budget(1_000_000, fresh=True):
        expected = row_operations._row_pattern_columns(atoms, row, max_cells, store)
        remaining = work.meter.remaining
    with work.budget(1_000_000, fresh=True):
        assert row_operations._prepared_row_columns(prepared, max_cells) == expected
        assert work.meter.remaining == remaining
        assert (expected is not None) is (max_cells >= 36)

    with work.budget(1_000_000, fresh=True):
        source = row_operations._prepare_cover(
            rendering.to_nnf(formula.parse(f'{fixed} and "a" in extras'))
        )
        result = row_operations._row_cover(source, [row], max_cells, engine.Memo())
        assert (result is not None) is (max_cells == 100_000)


def test_aggregate_pattern_cap_can_refuse_an_admitted_table() -> None:
    masks = (0b10101010, 0b11001100, 0b11110000)
    columns = row_operations._RowTruth(
        tuple(masks[index % 3] for index in range(70)), 255, 8
    )
    split = row_operations._split_row_patterns(columns, 0, 500)

    assert split is not None
    assert len(split) == 8

    patterns: set[int] = set()
    assert not row_operations._add_row_patterns(
        columns, patterns, atom_count=70, max_cells=500
    )
    assert len(patterns) == 8


def test_split_buffer_prices_the_existing_prefix() -> None:
    columns = row_operations._RowTruth(
        (0xAAAA, 0xCCCC, 0xF0F0, 0xFF00), (1 << 15) | 1, 16
    )
    assert row_operations._split_row_patterns(columns, 0, 130) == {0, 15}
    patterns = set(range(12))
    assert not row_operations._add_row_patterns(
        columns, patterns, atom_count=4, max_cells=130
    )
    assert patterns == set(range(12))


def test_varying_cover_retries_factoring_after_predicate_removal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = row_operations._prepare_cover(
        formula.parse('"a" in extras and "g" in dependency_groups')
    )
    store = engine.Memo()
    rows = row_operations._decompose_rows(
        formula.parse('"g" in dependency_groups'), store
    )
    attempts: list[tuple[int, bool]] = []
    original = row_operations._independent_cover

    def factor(
        candidate: row_operations._CoverInput,
        candidate_rows: Sequence[row_operations.Row],
        max_cells: int,
        candidate_store: engine.Memo,
    ) -> formula.Formula | None:
        """Observe the real factoring attempts and their admission results."""
        result = original(candidate, candidate_rows, max_cells, candidate_store)
        attempts.append((len(candidate.atoms), result is None))
        return result

    monkeypatch.setattr(row_operations, "_independent_cover", factor)
    result = row_operations._varying_row_cover(
        source, rows, 100_000, store, start=0, patterns=set()
    )
    assert result is not None
    assert MarkerSet._wrap(result).to_marker_string() == '"a" in extras'
    assert attempts == [(2, True), (1, False)]


def test_prepared_lookup_is_released_before_split_regions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Lookup(dict[formula.Atom, int]):
        """Allow weak observation of the real uncached mask lookup."""

    references: list[weakref.ReferenceType[Lookup]] = []
    original_compile = engine._compile_cell_truth_masks
    original_split = row_operations._split_row_patterns

    def compile_masks(space: engine.CellSpace, size: int) -> engine.MaskTable:
        truth, full = original_compile(space, size)
        lookup = Lookup(truth)
        references.append(weakref.ref(lookup))
        return lookup, full

    def split(
        columns: row_operations._RowTruth, existing: int, max_cells: int
    ) -> set[int] | None:
        gc.collect()
        assert references
        assert all(reference() is None for reference in references)
        return original_split(columns, existing, max_cells)

    monkeypatch.setattr(engine, "_compile_cell_truth_masks", compile_masks)
    monkeypatch.setattr(row_operations, "_split_row_patterns", split)
    source = MarkerSet.from_marker('"a" in extras')
    within = MarkerSet.from_marker('"a" in extras or "b" in extras')
    assert source.simplify(within=within).equivalent_within(source, within)


def test_later_prepared_row_keeps_unselected_prefix_patterns() -> None:
    within = MarkerSet.from_marker(
        '(sys_platform == "linux" and python_version == "3.11" and python_full_version < "3.11.2.dev0") or '
        '(sys_platform == "linux" and python_version == "3.11" and python_full_version >= "3.11.2.dev0") or '
        '(sys_platform == "win32" and python_version == "3.11")'
    )
    source = MarkerSet.from_marker(
        'sys_platform == "linux" and python_full_version >= "3.11.2.dev0"'
    )
    result = source.simplify(within=within)
    assert result.equivalent_within(source, within)
    for platform in ("linux", "win32"):
        for version in ("3.11.0", "3.11.1", "3.11.2.dev0", "3.11.2", "3.11.3"):
            environment = {"sys_platform": platform, "python_full_version": version}
            assert result.evaluate(environment) == source.evaluate(environment)


def test_prepared_columns_are_released_before_later_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live: set[int] = set()
    calls = []

    class Columns(tuple[int, ...]):
        """Observe the lifetime of the real source-column values."""

        __slots__ = ()

        def __new__(cls, values: tuple[int, ...]) -> Self:
            result = super().__new__(cls, values)
            live.add(id(result))
            return result

        def __del__(self) -> None:
            live.remove(id(self))

    def tracked(
        row: row_operations._RowTruth | None,
    ) -> row_operations._RowTruth | None:
        """Wrap actual column values without replacing their row semantics."""
        if row is None:
            return None
        return row_operations._RowTruth(Columns(row.columns), row.within, row.size)

    original_prepared = row_operations._prepared_row_columns
    original_full = row_operations._row_pattern_columns

    def prepared_columns(
        prepared: row_operations._PreparedRow, max_cells: int
    ) -> row_operations._RowTruth | None:
        return tracked(original_prepared(prepared, max_cells))

    def full_columns(
        atoms: tuple[formula.Atom, ...],
        row: row_operations.Row,
        max_cells: int,
        store: engine.Memo,
    ) -> row_operations._RowTruth | None:
        gc.collect()
        assert not live
        calls.append(row)
        return tracked(original_full(atoms, row, max_cells, store))

    monkeypatch.setattr(row_operations, "_prepared_row_columns", prepared_columns)
    monkeypatch.setattr(row_operations, "_row_pattern_columns", full_columns)
    source = MarkerSet.from_marker(
        'sys_platform == "linux" and python_full_version >= "3.11.2.dev0"'
    )
    within = MarkerSet.from_marker(
        '(sys_platform == "win32" and python_version == "3.11") or '
        '(sys_platform == "linux" and python_version == "3.11" and python_full_version < "3.11.2.dev0") or '
        '(sys_platform == "linux" and python_version == "3.11" and python_full_version >= "3.11.2.dev0")'
    )
    assert source.simplify(within=within).equivalent_within(source, within)
    assert len(calls) == 2
    gc.collect()
    assert not live


def test_public_cover_consumes_the_prepared_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []
    original_prepared = row_operations._prepared_row_columns
    original_full = row_operations._row_pattern_columns

    def prepared_columns(
        prepared: row_operations._PreparedRow, max_cells: int
    ) -> row_operations._RowTruth | None:
        calls.append("prepared")
        return original_prepared(prepared, max_cells)

    def full_columns(
        atoms: tuple[formula.Atom, ...],
        row: row_operations.Row,
        max_cells: int,
        store: engine.Memo,
    ) -> row_operations._RowTruth | None:
        calls.append("full")
        return original_full(atoms, row, max_cells, store)

    monkeypatch.setattr(row_operations, "_prepared_row_columns", prepared_columns)
    monkeypatch.setattr(row_operations, "_row_pattern_columns", full_columns)
    source = MarkerSet.from_marker('python_full_version >= "3.11.2"')
    within = MarkerSet.from_marker('python_version == "3.11"')
    result = source.simplify(within=within)
    assert calls == ["prepared"]
    assert not result.evaluate({"python_full_version": "3.11.1"})
    assert result.evaluate({"python_full_version": "3.11.2"})


def test_work_refusal_in_prepared_setup_restores_the_outer_meter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = formula.parse('python_full_version >= "3.11.2"')
    universe = formula.parse('python_version == "3.11"')
    calls: list[tuple[int, int]] = []
    original = row_operations._prepared_row_columns

    def columns(
        prepared: row_operations._PreparedRow, max_cells: int
    ) -> row_operations._RowTruth | None:
        assert work.meter.remaining is not None
        calls.append((work.meter.remaining, prepared.setup_units))
        return original(prepared, max_cells)

    monkeypatch.setattr(row_operations, "_prepared_row_columns", columns)
    row_operations.simplify_within(source, universe, 100_000, 1_000_000)
    assert len(calls) == 1
    remaining, setup = calls[0]
    limit = 1_000_000 - remaining + setup - 1
    with work.budget(123, fresh=True):
        with pytest.raises(engine.IntractableMarkerSet, match="work exceeds"):
            row_operations.simplify_within(source, universe, 100_000, limit)
        assert len(calls) == 2
        assert work.meter.remaining == 123
