"""Check direct collection and fresh results for atomic formulas."""

from __future__ import annotations

import pytest

from nab_markersets._algebra import formula
from nab_markersets._algebra import operations as engine


@pytest.mark.parametrize(
    "node",
    [formula.TRUE, formula.FALSE, formula.parse('sys_platform == "linux"')],
    ids=["true", "false", "atom"],
)
def test_atomic_collection_avoids_tree_dispatch(
    monkeypatch: pytest.MonkeyPatch, node: formula.Formula
) -> None:
    calls: list[formula.Formula] = []
    original = engine._walk

    def walk(tree: formula.Formula, atoms: list[formula.Atom]) -> None:
        calls.append(tree)
        original(tree, atoms)

    monkeypatch.setattr(engine, "_walk", walk)
    expected = [node.atom] if isinstance(node, formula.AtomLeaf) else []
    assert engine.collect_atoms(node) == expected
    assert calls == []


@pytest.mark.parametrize(
    "node",
    [formula.TRUE, formula.FALSE, formula.parse('sys_platform == "linux"')],
    ids=["true", "false", "atom"],
)
def test_atomic_collection_returns_a_fresh_list(node: formula.Formula) -> None:
    extra = engine.collect_atoms(formula.parse('os_name == "posix"'))[0]
    first = engine.collect_atoms(node)
    expected = first.copy()
    first.append(extra)

    second = engine.collect_atoms(node)
    assert second == expected
    assert second is not first


def test_compound_collection_keeps_order_and_occurrences() -> None:
    left = formula.parse('sys_platform == "linux"')
    right = formula.parse('os_name == "posix"')
    assert isinstance(left, formula.AtomLeaf)
    assert isinstance(right, formula.AtomLeaf)
    node = formula.AndNode(
        (
            formula.TRUE,
            left,
            formula.NotNode(right),
            formula.OrNode((left, formula.FALSE, right)),
        )
    )

    assert engine.collect_atoms(node) == [left.atom, right.atom, left.atom, right.atom]
