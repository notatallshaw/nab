"""Check scalar-vector assembly, cache misses and generic reduction boundaries."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from nab_markersets._algebra import formula, partitions
from nab_markersets._algebra import operations as engine
from nab_markersets._compat import override
from nab_markersets.markersets import MarkerSet

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator


def _version_atoms() -> list[formula.Atom]:
    """Use two ordered value predicates on the implementation-version axis."""
    return formula.collect_atoms(
        formula.parse('implementation_version >= "1" and implementation_version < "3"')
    )


def test_scalar_vectors_reuse_false_and_true_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    atoms = _version_atoms()
    calls: list[tuple[formula.Atom, formula.AxisValue]] = []
    original = formula.Atom.holds

    def holds(atom: formula.Atom, point: formula.AxisValue) -> bool:
        calls.append((atom, point))
        return original(atom, point)

    monkeypatch.setattr(formula.Atom, "holds", holds)
    store = engine.Memo()
    points = ("0", "2", "4")
    expected = [(False, True), (True, True), (True, False)]
    assert [
        partitions._scalar_truth_vector(atoms, point, store) for point in points
    ] == expected
    assert len(calls) == 6
    assert len(store.truths) == 6
    assert [
        partitions._scalar_truth_vector(atoms, point, store) for point in points
    ] == expected
    assert len(calls) == 6

    other = engine.Memo()
    assert [
        partitions._scalar_truth_vector(atoms, point, other) for point in points
    ] == expected
    assert len(calls) == 12


@pytest.mark.parametrize("reverse_atoms", [False, True])
@pytest.mark.parametrize("reverse_points", [False, True])
def test_scalar_reductions_keep_column_order_and_first_representatives(
    *, reverse_atoms: bool, reverse_points: bool
) -> None:
    atoms = _version_atoms()
    points = ["4", "0", "2", "0.0"]
    expected = [
        partitions.Cell("4", (True, False)),
        partitions.Cell("0", (False, True)),
        partitions.Cell("2", (True, True)),
    ]
    if reverse_points:
        points.reverse()
        expected = [
            partitions.Cell("0.0", (False, True)),
            partitions.Cell("2", (True, True)),
            partitions.Cell("4", (True, False)),
        ]
    if reverse_atoms:
        atoms.reverse()
        expected = [
            partitions.Cell(cell.point, tuple(reversed(cell.vector)))
            for cell in expected
        ]
    assert (
        partitions._reduce_cells(points, atoms, 1000, engine.Memo(), value_points=True)
        == expected
    )
    assert partitions._reduce_cells(points, atoms, 1000, engine.Memo()) == expected


@pytest.mark.parametrize("container", [list, tuple, iter])
def test_value_point_iterables_keep_the_work_cap(
    monkeypatch: pytest.MonkeyPatch,
    container: Callable[[list[str]], Iterable[str]],
) -> None:
    points = ["0", "2", "4"]
    atoms = _version_atoms()
    expected = partitions._reduce_cells(points, atoms, 1000, engine.Memo())
    assert (
        partitions._reduce_cells(
            container(points), atoms, 1000, engine.Memo(), value_points=True
        )
        == expected
    )
    calls = []
    original = partitions._scalar_truth_vector

    def vector(
        predicates: Iterable[formula.Atom],
        point: partitions.CellPoint,
        store: engine.Memo,
    ) -> tuple[bool, ...]:
        calls.append(point)
        return original(tuple(predicates), point, store)

    monkeypatch.setattr(partitions, "_scalar_truth_vector", vector)
    with pytest.raises(engine.IntractableMarkerSet, match="axis work 3x2"):
        partitions._reduce_cells(
            container(points), atoms, 5, engine.Memo(), value_points=True
        )
    assert calls == []


def test_list_subclasses_are_materialized_before_the_work_cap() -> None:
    class AdditionalPointList(list[str]):
        """Yield one more real point than the underlying list stores."""

        @override
        def __iter__(self) -> Iterator[str]:
            yield from super().__iter__()
            yield "4"

    points = AdditionalPointList(["0", "2"])
    with pytest.raises(engine.IntractableMarkerSet, match="axis work 3x2"):
        partitions._reduce_cells(
            points, _version_atoms(), 5, engine.Memo(), value_points=True
        )


def test_only_multiple_value_predicates_use_scalar_assembly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[partitions.CellPoint] = []
    generic_calls: list[partitions.CellPoint] = []
    original = partitions._scalar_truth_vector
    original_truth = partitions._truth

    def vector(
        atoms: Iterable[formula.Atom], point: partitions.CellPoint, store: engine.Memo
    ) -> tuple[bool, ...]:
        calls.append(point)
        return original(tuple(atoms), point, store)

    def truth(
        atom: formula.Atom, point: partitions.CellPoint, store: engine.Memo
    ) -> bool:
        generic_calls.append(point)
        return original_truth(atom, point, store)

    monkeypatch.setattr(partitions, "_scalar_truth_vector", vector)
    monkeypatch.setattr(partitions, "_truth", truth)
    store = engine.Memo()
    atoms = _version_atoms()
    partitions.partition_value_axis("implementation_version", atoms, 1000, store)
    assert calls
    assert generic_calls == []
    calls.clear()
    partitions.partition_value_axis("implementation_version", atoms[:1], 1000, store)
    assert calls == []

    mixed = formula.collect_atoms(
        formula.parse('os_name == "posix" and "x" in os_name')
    )
    assert {atom.kind for atom in mixed} == {formula.AXIS_VALUE, formula.AXIS_CONTAINS}
    partitions.partition_value_axis("os_name", mixed, 1000, store)
    members = formula.collect_atoms(
        formula.parse('"a" in extras and "b" not in extras')
    )
    partitions.build_partition((formula.AXIS_SET, "extras"), members, 1000, store)
    contains = formula.collect_atoms(formula.parse('"x" in platform_release'))
    partitions.partition_boolean_axis(contains, 1000, store)
    assert calls == []
    assert generic_calls


def test_scalar_reduction_stops_after_all_truth_vectors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    atoms = formula.collect_atoms(
        formula.parse('sys_platform in "ab" and sys_platform in "ac"')
    )
    points = ["x", "b", "c", "a", "trailing"]
    observed: list[partitions.CellPoint] = []
    original = partitions._scalar_truth_vector

    def vector(
        predicates: Iterable[formula.Atom],
        point: partitions.CellPoint,
        store: engine.Memo,
    ) -> tuple[bool, ...]:
        observed.append(point)
        return original(tuple(predicates), point, store)

    monkeypatch.setattr(partitions, "_scalar_truth_vector", vector)
    cells = partitions._reduce_cells(
        points, atoms, 1000, engine.Memo(), value_points=True
    )
    assert cells == [
        partitions.Cell("x", (False, False)),
        partitions.Cell("b", (True, False)),
        partitions.Cell("c", (False, True)),
        partitions.Cell("a", (True, True)),
    ]
    assert observed == points[:4]


def test_generic_point_reduction_keeps_per_atom_conversion() -> None:
    reads = 0

    class Point(str):
        """Count string conversions when reducing a generic sequence of points."""

        __slots__ = ()

        @override
        def __str__(self) -> str:
            nonlocal reads
            reads += 1
            return super().__str__()

    point = Point("2")
    atoms = _version_atoms()
    result = partitions._reduce_cells([point], atoms, 1000, engine.Memo())
    assert result == [partitions.Cell(point, (True, True))]
    assert reads == 4


def test_public_scalar_decisions_preserve_witnesses() -> None:
    marker = MarkerSet.from_marker(
        'implementation_version >= "1" and implementation_version < "3"'
    )
    witness = marker.witness()
    assert witness is not None
    assert marker.evaluate(witness)
    assert not marker.evaluate({"implementation_version": "0"})
    assert not marker.evaluate({"implementation_version": "4"})
