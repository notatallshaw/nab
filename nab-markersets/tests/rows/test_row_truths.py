"""Check bounded string truths during row restriction and equivalence."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import pytest
from packaging.markers import UndefinedComparison

from nab_markersets._algebra import environment as marker_env
from nab_markersets._algebra import formula, partitions, work
from nab_markersets._algebra import operations as engine
from nab_markersets._algebra import rows as row_operations
from nab_markersets._compat import override

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    RowComparison = Callable[
        [
            formula.Formula,
            Sequence[row_operations.Row],
            Sequence[formula.Formula],
            int,
            engine.Memo,
        ],
        bool,
    ]


def _row_walks(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[formula.Formula, engine.Memo]]:
    """Observe row-tree restrictions and their supplied stores."""
    original = row_operations._restrict_row_tree
    calls: list[tuple[formula.Formula, engine.Memo]] = []

    def restrict(
        node: formula.Formula, pins: marker_env.MarkerEnvironment, memo: engine.Memo
    ) -> formula.Formula:
        calls.append((node, memo))
        return original(node, pins, memo)

    monkeypatch.setattr(row_operations, "_restrict_row_tree", restrict)
    return calls


def _atom(text: str) -> formula.Atom:
    """Read one real predicate without preparing its scalar partition."""
    leaf = formula.parse(text)
    assert isinstance(leaf, formula.AtomLeaf)
    return leaf.atom


def _holds_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[formula.Atom, formula.AxisValue]]:
    """Observe evaluations while retaining the actual predicate semantics."""
    calls: list[tuple[formula.Atom, formula.AxisValue]] = []
    original = formula.Atom.holds

    def holds(atom: formula.Atom, point: formula.AxisValue) -> bool:
        calls.append((atom, point))
        return original(atom, point)

    monkeypatch.setattr(formula.Atom, "holds", holds)
    return calls


@pytest.mark.parametrize("point", ["linux", "win32"])
def test_restriction_reuses_true_and_false_scalar_truths(
    monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    atom = _atom('sys_platform == "linux"')
    store = engine.Memo()
    expected = formula.TRUE if point == "linux" else formula.FALSE
    calls = _holds_calls(monkeypatch)
    for _ in range(2):
        assert (
            row_operations._restrict_cover_atom(atom, {"sys_platform": point}, store)
            is expected
        )
    assert calls == [(atom, point)]


def test_keys_distinguish_predicate_and_pin() -> None:
    linux = _atom('sys_platform == "linux"')
    other = _atom('sys_platform != "linux"')
    store = engine.Memo()
    assert (
        row_operations._restrict_row_value(linux, {"sys_platform": "linux"}, store)
        is True
    )
    assert (
        row_operations._restrict_row_value(linux, {"sys_platform": "win32"}, store)
        is False
    )
    assert (
        row_operations._restrict_row_value(other, {"sys_platform": "linux"}, store)
        is False
    )


def test_existing_partition_truth_survives_closed_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    atom = _atom('sys_platform == "linux"')
    store = engine.Memo()
    assert partitions._truth(atom, "win32", store) is False
    calls = _holds_calls(monkeypatch)
    monkeypatch.setattr(row_operations, "_ROW_TRUTH_INSERTION_MAX_ENTRIES", 0)
    monkeypatch.setattr(row_operations, "_ROW_TRUTH_INSERTION_MAX_COMBINED_CHARS", 0)
    assert (
        row_operations._restrict_row_value(atom, {"sys_platform": "win32"}, store)
        is False
    )
    assert calls == []


def test_misses_stop_at_entry_limit_and_existing_hits_remain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(row_operations, "_ROW_TRUTH_INSERTION_MAX_ENTRIES", 1)
    atom = _atom('sys_platform == "linux"')
    store = engine.Memo()
    calls = _holds_calls(monkeypatch)
    for point in ("linux", "win32", "win32", "linux"):
        row_operations._restrict_row_value(atom, {"sys_platform": point}, store)
    assert calls == [(atom, "linux"), (atom, "win32"), (atom, "win32")]
    assert len(store.truths) == 1


@pytest.mark.parametrize(("point", "evaluations"), [("x", 1), ("xx", 2)])
def test_operand_character_limit_counts_literal_and_pin(
    monkeypatch: pytest.MonkeyPatch, point: str, evaluations: int
) -> None:
    monkeypatch.setattr(row_operations, "_ROW_TRUTH_INSERTION_MAX_COMBINED_CHARS", 6)
    atom = _atom('sys_platform == "linux"')
    store = engine.Memo()
    calls = _holds_calls(monkeypatch)
    for _ in range(2):
        assert (
            row_operations._restrict_row_value(atom, {"sys_platform": point}, store)
            is False
        )
    assert len(calls) == evaluations


def test_unresolved_leaves_keep_their_identity() -> None:
    leaf = formula.parse('sys_platform == "linux"')
    store = engine.Memo()
    assert row_operations._restrict_row_tree(leaf, {}, store) is leaf
    assert store.truths == {}


@pytest.mark.parametrize(
    ("text", "environment"),
    [
        ('sys_platform == "linux"', {}),
        ('sys_platform == "linux"', {"sys_platform": "linux"}),
        ('sys_platform == "linux"', {"sys_platform": "win32"}),
        ('"lin" in sys_platform', {"sys_platform": "linux"}),
        ('"linux" == sys_platform', {"sys_platform": "linux"}),
        ('python_version == "3.11"', {"python_full_version": "3.11.2"}),
        ('python_version == "3.11"', {"python_version": "3.12"}),
        ('"3" in python_version', {"python_full_version": "3.11"}),
        ('implementation_version >= "3.11"', {"implementation_version": "3.12"}),
        ('"x" in os_name', {"os_name": "posix"}),
        ('"x" in platform_release', {"platform_release": "x1"}),
        ('"a" in extras', {"extras": {"a"}}),
        ('"a" not in extras', {"extras": {"a"}}),
        ('"docs" in dependency_groups', {"dependency_groups": {"docs"}}),
    ],
)
def test_row_restriction_matches_generic_domains(
    text: str, environment: marker_env.MarkerEnvironment
) -> None:
    leaf = formula.parse(text)
    assert isinstance(leaf, formula.AtomLeaf)

    expected = marker_env.restrict_tree(leaf, environment).key()
    store = engine.Memo()
    actual = row_operations._restrict_row_tree(leaf, environment, store)

    assert actual.key() == expected
    # A cover can run first or reuse truths from an earlier row restriction.
    for memo in (engine.Memo(), store):
        cover = row_operations._restrict_cover_atom(leaf.atom, environment, memo)
        assert cover.key() == expected


def test_non_string_values_are_read_again() -> None:
    class Pin(set[str]):
        """Expose a changed environment value on the next restriction."""

        value = "linux"

        @override
        def __str__(self) -> str:
            return self.value

    pin = Pin()
    atom = _atom('sys_platform == "linux"')
    store = engine.Memo()
    assert (
        row_operations._restrict_row_value(atom, {"sys_platform": pin}, store) is True
    )
    pin.value = "win32"
    assert (
        row_operations._restrict_row_value(atom, {"sys_platform": pin}, store) is False
    )
    assert store.truths == {}


def test_failed_comparison_is_not_remembered(monkeypatch: pytest.MonkeyPatch) -> None:
    atom = formula.Atom(
        formula.AXIS_VALUE, "sys_platform", "sys_platform", "~=", "linux"
    )
    store = engine.Memo()
    calls = _holds_calls(monkeypatch)
    for _ in range(2):
        with pytest.raises(UndefinedComparison):
            row_operations._restrict_row_value(atom, {"sys_platform": "linux"}, store)
    assert len(calls) == 2
    assert store.truths == {}


@pytest.mark.skipif(
    not hasattr(sys, "set_int_max_str_digits"), reason="No runtime digit limit"
)
def test_version_restriction_still_reads_current_digit_limit() -> None:
    original = sys.get_int_max_str_digits()
    atom = _atom('python_full_version == "1.0"')
    point = "1." + "7" * 700
    store = engine.Memo()
    try:
        sys.set_int_max_str_digits(0)
        assert partitions._truth(atom, point, store) is False
        sys.set_int_max_str_digits(640)
        with pytest.raises(ValueError, match="limit"):
            row_operations._restrict_row_value(
                atom, {"python_full_version": point}, store
            )
    finally:
        sys.set_int_max_str_digits(original)


@pytest.mark.parametrize("varying", [False, True])
def test_row_helpers_share_truths_without_changing_work(
    monkeypatch: pytest.MonkeyPatch, *, varying: bool
) -> None:
    atom = _atom('sys_platform == "linux"')
    row = row_operations.Row({"sys_platform": "linux"}, formula.TRUE)
    operation = (
        row_operations._row_pattern_columns
        if varying
        else row_operations._fixed_row_pattern
    )
    store = engine.Memo()
    calls = _holds_calls(monkeypatch)
    remaining = []
    results = []
    for _ in range(2):
        with work.budget(100_000):
            results.append(operation((atom,), row, 1000, store))
            remaining.append(work.meter.remaining)
    assert results[0] == results[1]
    assert remaining[0] == remaining[1]
    assert calls == [(atom, "linux")]


def test_row_tree_preserves_negation_and_compounds() -> None:
    node = formula.make_or(
        (
            formula.make_not(
                formula.parse(
                    'sys_platform == "linux" and python_full_version < "3.12"'
                )
            ),
            formula.parse('os_name == "nt"'),
        )
    )
    for pins in (
        {},
        {"sys_platform": "linux"},
        {"sys_platform": "win32", "os_name": "nt"},
    ):
        assert (
            row_operations._restrict_row_tree(node, pins, engine.Memo()).key()
            == marker_env.restrict_tree(node, pins).key()
        )


def test_cache_lifetime_belongs_to_the_supplied_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    atom = _atom('sys_platform == "linux"')
    calls = _holds_calls(monkeypatch)
    for _ in range(2):
        store = engine.Memo()
        assert (
            row_operations._restrict_row_value(atom, {"sys_platform": "linux"}, store)
            is True
        )
    assert calls == [(atom, "linux"), (atom, "linux")]


def test_string_subclasses_keep_their_conversion_semantics() -> None:
    class Pin(str):
        """Return a changed value while retaining the same string key."""

        __slots__ = ("value",)

        def __init__(self, _text: str) -> None:
            self.value = "linux"

        @override
        def __str__(self) -> str:
            return self.value

    pin = Pin("linux")
    atom = _atom('sys_platform == "linux"')
    store = engine.Memo()
    assert (
        row_operations._restrict_row_value(atom, {"sys_platform": pin}, store) is True
    )
    pin.value = "win32"
    assert (
        row_operations._restrict_row_value(atom, {"sys_platform": pin}, store) is False
    )
    assert store.truths == {}


@pytest.mark.parametrize(
    "operation",
    [
        row_operations._rows_equivalent,
        row_operations._rows_within,
        row_operations._rows_cover,
    ],
)
def test_row_comparisons_use_the_shared_string_truths(
    monkeypatch: pytest.MonkeyPatch, operation: RowComparison
) -> None:
    store = engine.Memo()
    source = formula.parse('sys_platform == "linux"')
    row = row_operations.Row({"sys_platform": "linux"}, formula.TRUE)
    calls = _row_walks(monkeypatch)

    with work.budget(100_000):
        assert operation(source, [row], [formula.TRUE], 1000, store)
        assert calls == [(source, store)]


def test_equivalence_prepares_both_sides_with_the_same_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = engine.Memo()
    left = formula.parse('sys_platform == "linux"')
    right = formula.parse('sys_platform != "win32"')
    universe = formula.parse('sys_platform == "linux"')
    row_operations._decompose_rows(universe, store)
    calls = _row_walks(monkeypatch)

    with work.budget(100_000):
        assert row_operations.equivalent_within_rows(left, right, universe, 1000, store)
        assert calls == [(right, store), (left, store)]


def test_universe_decomposition_shares_the_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = engine.Memo()
    universe = formula.parse('sys_platform == "linux"')
    calls = _row_walks(monkeypatch)

    with work.budget(100_000):
        assert row_operations._decompose_rows(universe, store)
        assert [memo for _node, memo in calls] == [store]


def test_greedy_source_restriction_uses_the_row_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = engine.Memo()
    source = formula.parse('sys_platform == "linux"')
    assert isinstance(source, formula.AtomLeaf)
    row = row_operations.Row({"sys_platform": "linux"}, formula.TRUE)
    calls = _row_walks(monkeypatch)

    with work.budget(100_000):
        assert (
            row_operations._simplify_greedy(source, [row], 1000, store) is formula.TRUE
        )
        assert any(
            isinstance(node, formula.AtomLeaf)
            and node.atom is source.atom
            and memo is store
            for node, memo in calls
        )


@pytest.mark.parametrize("value", [False, True])
def test_row_restriction_preserves_constants(*, value: bool) -> None:
    node = formula.TRUE if value else formula.FALSE
    assert row_operations._restrict_row_tree(node, {}, engine.Memo()) is node
