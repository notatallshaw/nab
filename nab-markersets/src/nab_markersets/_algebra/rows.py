"""Compare and simplify marker formulas within pinned environment rows."""

from __future__ import annotations

__lazy_modules__ = (
    "math",
    "nab_markersets._algebra.clauses",
    "nab_markersets._algebra.environment",
    "nab_markersets._algebra.formula",
    "nab_markersets._algebra.operations",
    "nab_markersets._algebra.rendering",
    "nab_markersets._algebra.work",
    "nab_markersets.errors",
)

from enum import Enum, auto
from math import prod
from typing import TYPE_CHECKING, NamedTuple

from ..errors import IntractableMarkerSet, UnserializableMarkerSet
from . import clauses as clause_forms
from . import environment as marker_env
from . import operations, rendering, work
from .formula import (
    AXIS_SET,
    AXIS_VALUE,
    DOMAIN_REGISTRY,
    DOMAIN_STRING,
    FALSE,
    TRUE,
    AndNode,
    Atom,
    AtomLeaf,
    BoolConst,
    OrNode,
    collect_atoms,
    comparison_domain,
    make_and,
    make_not,
    map_leaves,
    substitute_values,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from collections.abc import Set as AbstractSet

    from .environment import MarkerEnvironment
    from .formula import Formula, NodeKey


_PATTERN_BITS_PER_UNIT = 64
# Reserve slots for buffer roots, result records and loop temporaries.
_PATTERN_BUFFER_FIXED_UNITS = 64
_CACHED_ROW_WORK_MAX_BITS = 64
_ROW_TRUTH_INSERTION_MAX_ENTRIES = 1024
_ROW_TRUTH_INSERTION_MAX_COMBINED_CHARS = 256


class RowWork(NamedTuple):
    """One key already owned by prepared rows and its raw cost, when known."""

    key: NodeKey
    units: int | None


# --------------------------------------------------------------------- restrict


def _restrict_row_value(
    atom: Atom, env: MarkerEnvironment, store: operations.Memo
) -> bool | None:
    """Read a row predicate through cached truths for string pins."""
    if (
        atom.kind == AXIS_VALUE
        and not atom.derive_mm
        and DOMAIN_REGISTRY[atom.variable] == DOMAIN_STRING
    ):
        value = env.get(atom.variable, marker_env.MISSING)
        if value is marker_env.MISSING:
            return None
        if type(value) is str:
            key = (atom, value)
            resolved = store.truths.get(key)
            if resolved is None:
                resolved = atom.holds(value)
                if (
                    len(store.truths) < _ROW_TRUTH_INSERTION_MAX_ENTRIES
                    and len(value) + len(atom.literal)
                    <= _ROW_TRUTH_INSERTION_MAX_COMBINED_CHARS
                ):
                    store.truths[key] = resolved
            return resolved
    return marker_env.restrict_value(atom, env)


def _restrict_cover_atom(
    atom: Atom, env: MarkerEnvironment, store: operations.Memo
) -> AtomLeaf | BoolConst:
    """Restrict a cover predicate, wrapping unresolved atoms."""
    resolved = _restrict_row_value(atom, env, store)
    if resolved is None:
        return AtomLeaf(atom)
    return TRUE if resolved else FALSE


def _restrict_row_tree(
    node: Formula, env: MarkerEnvironment, store: operations.Memo
) -> Formula:
    """Restrict a row tree through its operation-owned string truths."""
    return substitute_values(node, lambda atom: _restrict_row_value(atom, env, store))


# ------------------------------------------------------------------- simplify


class Row(NamedTuple):
    """One universe row: its entailed pins and residual bound."""

    pins: dict[str, str]
    bound: Formula


def _row_pins(disjunct: Formula) -> dict[str, str]:
    """Return the exact-string equality pins a universe row entails.

    Only an unswapped top-level ``==`` on a :data:`DOMAIN_STRING` variable
    pins: version-dispatch ``==`` is PEP 440 equality, so
    ``platform_release == "5.10"`` still admits ``"5.10.0"``.
    """
    if isinstance(disjunct, AtomLeaf):
        conjuncts: tuple[Formula, ...] = (disjunct,)
    elif isinstance(disjunct, AndNode):
        conjuncts = disjunct.children
    else:
        conjuncts = ()
    pins: dict[str, str] = {}
    for child in conjuncts:
        if not isinstance(child, AtomLeaf):
            continue
        atom = child.atom
        if (
            atom.kind == AXIS_VALUE
            and atom.op == "=="
            and not atom.swapped
            and comparison_domain(atom.variable) == DOMAIN_STRING
        ):
            pins[atom.variable] = atom.literal
    return pins


def _universe_disjuncts(universe: Formula) -> tuple[Formula, ...]:
    """Return a universe's top-level disjuncts, in NNF where it has one.

    NNF exposes the disjuncts a complement hides, but a version complement has
    no NNF. The rows are only a split of the universe, so the tree itself
    stands in for one, split on whatever top-level ``or`` it carries: any split
    of a union is sound, and the pins a top-level conjunct entails do not
    depend on the normal form.
    """
    try:
        node = rendering.to_nnf(universe)
    except UnserializableMarkerSet:
        node = universe
    return node.children if isinstance(node, OrNode) else (node,)


def _decompose_rows(
    universe: Formula, store: operations.Memo, *, raw_work: int | None = None
) -> list[Row]:
    """Split a universe into pinned rows, retaining one owned raw traversal cost."""
    key = universe.key()
    rows = store.rows.get(key)
    units = (
        raw_work
        if raw_work is not None and raw_work.bit_length() <= _CACHED_ROW_WORK_MAX_BITS
        else None
    )
    if rows is None:
        rows = []
        for disjunct in _universe_disjuncts(universe):
            pins = _row_pins(disjunct)
            rows.append(Row(pins, _restrict_row_tree(disjunct, pins, store)))
        store.rows[key] = rows
        store.row_work = RowWork(key, units)
    elif units is not None:
        record = store.row_work
        if record is not None and record.key is key and record.units is None:
            store.row_work = RowWork(key, units)
    return rows


def _rows_equivalent(
    left: Formula,
    rows: Sequence[Row],
    right_by_row: Sequence[Formula],
    max_cells: int,
    store: operations.Memo,
) -> bool:
    """Whether ``left`` agrees with the already-restricted right on every row.

    Apply the row's pins before complementing so each decision stays within
    that row's domain.
    """
    for row, right in zip(rows, right_by_row, strict=True):
        left_r = _restrict_row_tree(left, row.pins, store)
        if isinstance(left_r, BoolConst) and left_r is right:
            # Retain the zero-work decision and negative-budget refusal.
            operations.is_empty(FALSE, max_cells, store)
            work.charge_work(0)
            continue
        if not operations.is_empty(
            make_and((left_r, row.bound, make_not(right))), max_cells, store
        ):
            return False
        if not operations.is_empty(
            make_and((right, row.bound, make_not(left_r))), max_cells, store
        ):
            return False
    return True


def universe_is_empty(
    universe: Formula, max_cells: int, store: operations.Memo | None = None
) -> bool:
    """Whether a universe admits no environment: every top-level disjunct is empty."""
    shared = operations.Memo() if store is None else store.for_current_parser()
    return all(
        operations.is_empty(disjunct, max_cells, shared)
        for disjunct in _universe_disjuncts(universe)
    )


def equivalent_within_rows(
    left: Formula,
    right: Formula,
    universe: Formula,
    max_cells: int,
    store: operations.Memo | None = None,
    *,
    max_work: int | None = None,
) -> bool:
    """Compare original trees per row, sharing an existing work budget if present."""
    shared = operations.Memo() if store is None else store.for_current_parser()
    with work.budget(max_work):
        left_work = work.charge_formula_work(left)
        right_work = work.charge_formula_work(right)
        if work.meter.remaining is None:
            work.charge_formula_work(universe)
            universe_units = None
        else:
            universe_units = _charge_universe_work(universe, shared)
        rows = _decompose_rows(universe, shared, raw_work=universe_units)
        if all(
            isinstance(row.bound, BoolConst) and not row.bound.value for row in rows
        ):
            return True

        result = _independent_rows_equivalent(
            left, right, rows, left_work.nodes + right_work.nodes, max_cells, shared
        )
        if result is not None:
            return result

        right_by_row = [_restrict_row_tree(right, row.pins, shared) for row in rows]
        return _rows_equivalent(left, rows, right_by_row, max_cells, shared)


def _rows_within(
    left: Formula,
    rows: Sequence[Row],
    right_by_row: Sequence[Formula],
    max_cells: int,
    store: operations.Memo,
) -> bool:
    """Whether ``left`` stays inside the already-restricted right on every row."""
    for row, right in zip(rows, right_by_row, strict=True):
        left_r = _restrict_row_tree(left, row.pins, store)
        if not operations.is_empty(
            make_and((left_r, row.bound, make_not(right))), max_cells, store
        ):
            return False
    return True


def _rows_cover(
    left: Formula,
    rows: Sequence[Row],
    right_by_row: Sequence[Formula],
    max_cells: int,
    store: operations.Memo,
) -> bool:
    """Whether ``left`` still reaches everything the already-restricted right does."""
    for row, right in zip(rows, right_by_row, strict=True):
        left_r = _restrict_row_tree(left, row.pins, store)
        if not operations.is_empty(
            make_and((right, row.bound, make_not(left_r))), max_cells, store
        ):
            return False
    return True


def _drop_clauses(
    clauses: list[frozenset[Atom]],
    rows: Sequence[Row],
    original_by_row: Sequence[Formula],
    max_cells: int,
    store: operations.Memo,
) -> list[frozenset[Atom]]:
    """Drop every clause the rest of the disjunction already covers.

    Removing one only narrows the candidate, so only the cover direction can
    break.
    """
    kept = list(clauses)
    for clause in sorted(clauses, key=clause_forms.clause_key):
        trial: list[frozenset[Atom]] = [other for other in kept if other != clause]
        if _rows_cover(
            clause_forms.disjunction(trial), rows, original_by_row, max_cells, store
        ):
            kept = trial
    return kept


def _drop_atoms(
    clauses: list[frozenset[Atom]],
    rows: Sequence[Row],
    original_by_row: Sequence[Formula],
    max_cells: int,
    store: operations.Memo,
) -> list[frozenset[Atom]]:
    """Drop every atom its clause does not need to stay within the original.

    Removing one only widens that clause, so only that clause can reach past
    the original. The others are unchanged and already within, so testing the
    widened clause alone is enough.
    """
    working = [set(clause) for clause in clauses]
    for clause in working:
        for atom in sorted(clause, key=clause_forms.atom_key):
            clause.discard(atom)
            widened = clause_forms.clause_formula(frozenset(clause))
            if not _rows_within(widened, rows, original_by_row, max_cells, store):
                clause.add(atom)
    return [frozenset(clause) for clause in working]


class _RowPattern(NamedTuple):
    """Source-predicate truth bits and emptiness for one eligible row."""

    nonempty: bool
    bits: int


class _RowStatus(Enum):
    """Distinguish varying predicates from a refused row admission."""

    VARYING = auto()
    OVER_CAP = auto()


class _CoverCube(NamedTuple):
    """A retained conjunction and the observed patterns it covers."""

    atoms: frozenset[Atom]
    mask: int


class _CoverInput(NamedTuple):
    """An NNF tree, its ordered predicates and its evaluation leaf count."""

    tree: Formula
    atoms: tuple[Atom, ...]
    leaf_count: int


class _RowTruth(NamedTuple):
    """Source columns and the residual universe for one admitted row."""

    columns: tuple[int, ...]
    within: int
    size: int


class _PreparedRow:
    """A varying row's temporary lookup and charges for this cover attempt."""

    __slots__ = (
        "evaluation_units",
        "masks",
        "restricted",
        "setup_units",
        "size",
        "within",
    )

    def __init__(
        self,
        *,
        restricted: Sequence[Formula],
        masks: operations.MaskTable,
        within: int,
        size: int,
        setup_units: int,
        evaluation_units: int,
    ) -> None:
        self.restricted = restricted
        self.masks = masks
        self.within = within
        self.size = size

        self.setup_units = setup_units
        self.evaluation_units = evaluation_units


def _prepare_cover(node: Formula) -> _CoverInput:
    """Collect canonical predicates and price their traversal and ordering."""
    leaves = collect_atoms(node)
    work.charge_work(len(leaves))
    unique = set(leaves)
    work.charge_work(len(unique) * max(1, len(unique).bit_length()))
    replacements = {}
    for atom in unique:
        canonical = rendering.canonical_marker_atom(atom)
        if canonical is not atom:
            replacements[atom] = canonical
    if replacements:
        node = map_leaves(
            node, lambda leaf: AtomLeaf(replacements.get(leaf.atom, leaf.atom))
        )
        unique = {replacements.get(atom, atom) for atom in unique}
    return _CoverInput(
        node, tuple(sorted(unique, key=clause_forms.atom_key)), len(leaves)
    )


def _charge_universe_work(universe: Formula, store: operations.Memo) -> int:
    """Price a raw universe traversal inside the active work budget."""
    record = store.row_work
    if record is not None:
        # Reading the cached key avoids traversing an uncharged formula.
        key = universe.cached_key
        if record.key is key and record.units is not None:
            work.charge_work(record.units)
            return record.units
    return work.charge_formula_work(universe).units


def _restrict_row_atoms(
    atoms: Sequence[Atom], row: Row, store: operations.Memo
) -> tuple[list[AtomLeaf | BoolConst], list[Atom], list[Atom]]:
    """Restrict the source atoms and collect the predicates the row still needs."""
    work.charge_work(len(atoms) + 1)
    restricted = [_restrict_cover_atom(atom, row.pins, store) for atom in atoms]
    residual = [node.atom for node in restricted if isinstance(node, AtomLeaf)]
    return restricted, residual, collect_atoms(row.bound)


def _row_cell_space(
    partition_atoms: Iterable[Atom], max_cells: int, store: operations.Memo
) -> operations.CellSpace | None:
    """Try the row's cell limit and propagate an exhausted shared work budget."""
    try:
        return operations.cell_space(
            make_and(AtomLeaf(atom) for atom in partition_atoms), max_cells, store
        )
    except IntractableMarkerSet:
        remaining = work.meter.remaining
        if remaining is not None and remaining < 0:
            raise
        return None


def _row_masks(
    bound: Formula,
    bound_atoms: list[Atom],
    space: operations.CellSpace,
    count: int,
    store: operations.Memo,
) -> tuple[operations.MaskTable, int]:
    """Compile predicate masks and evaluate the residual bound."""
    masks = operations.cell_truth_masks(space, count, store=store)
    truth, full = masks
    work.charge_work(count * (len(bound_atoms) + 1))
    return masks, operations.eval_mask(bound, truth, full)


def _fixed_row_pattern(
    atoms: Sequence[Atom], row: Row, max_cells: int, store: operations.Memo
) -> _RowPattern | _RowStatus | _PreparedRow:
    """Return a fixed pattern, a prepared varying row, or a row status."""
    restricted, residual, bound_atoms = _restrict_row_atoms(atoms, row, store)
    bound_axes = {atom.axis() for atom in bound_atoms}
    if any(atom.axis() not in bound_axes for atom in residual):
        return _RowStatus.VARYING

    partition_atoms = dict.fromkeys((*residual, *bound_atoms))
    space = _row_cell_space(partition_atoms, max_cells, store)
    if space is None:
        return _RowStatus.OVER_CAP

    count = prod(map(len, space.partitions))
    masks, within = _row_masks(row.bound, bound_atoms, space, count, store)
    if not within:
        return _RowPattern(nonempty=False, bits=0)

    truth, full = masks
    pattern = 0
    for index, node in enumerate(restricted):
        work.charge_work(count)
        value = operations.eval_mask(node, truth, full) & within
        if value == within:
            pattern |= 1 << index
        elif value:
            setup = (
                len(atoms)
                + 1
                + len(residual)
                + len(bound_atoms)
                + len(partition_atoms)
                + space.units
            )
            evaluation = count * (len(bound_atoms) + 1 + len(restricted))
            return _PreparedRow(
                restricted=restricted,
                masks=masks,
                within=within,
                size=count,
                setup_units=setup,
                evaluation_units=evaluation,
            )
    return _RowPattern(nonempty=True, bits=pattern)


def _cube_mask(atoms: Iterable[Atom], truth: Mapping[Atom, int], full: int) -> int:
    """Intersect the predicates retained in a source-atom cube."""
    covered = full
    for atom in atoms:
        covered &= truth[atom]
    return covered


def _grow_cover_cube(
    atoms: Sequence[Atom],
    truth: Mapping[Atom, int],
    full: int,
    forbidden: int,
    point: int,
) -> _CoverCube:
    """Drop predicates while the cube avoids every forbidden observed pattern."""
    size = full.bit_length()
    work.charge_work(size * (len(atoms) + 1))
    # Every satisfied NNF clause is contained in the initial cube.
    cube = [atom for atom in atoms if truth[atom] & point]
    covered = _cube_mask(cube, truth, full)
    for atom in tuple(cube):
        work.charge_work(size * (len(cube) + 1))
        trial = [other for other in cube if other != atom]
        widened = _cube_mask(trial, truth, full)
        if not widened & forbidden:
            cube = trial
            covered = widened
    return _CoverCube(frozenset(cube), covered)


def _remove_covered_cubes(cubes: Sequence[_CoverCube], full: int) -> list[_CoverCube]:
    """Remove a cube only while the other retained cubes cover all its patterns."""
    size = full.bit_length()
    work.charge_work(size * (len(cubes) + 1) * max(1, len(cubes).bit_length()))
    kept = sorted(cubes, key=lambda cube: clause_forms.clause_key(cube.atoms))
    for cube in tuple(kept):
        work.charge_work(size * (len(kept) + 1))
        others = 0
        for other in kept:
            if other is not cube:
                others |= other.mask
        if not cube.mask & ~others:
            kept.remove(cube)
    return kept


def _pattern_truth_columns(
    atoms: Sequence[Atom], patterns: Sequence[int]
) -> dict[Atom, int]:
    """Transpose observed predicate bits into columns for the mask evaluator."""
    work.charge_work(len(patterns) * len(atoms))
    truth = dict.fromkeys(atoms, 0)
    for index, pattern in enumerate(patterns):
        for position, atom in enumerate(atoms):
            if pattern & (1 << position):
                truth[atom] |= 1 << index
    return truth


def _cover_patterns(
    source: _CoverInput, patterns: AbstractSet[int]
) -> list[_CoverCube]:
    """Extract irredundant cubes over the observed predicate patterns."""
    atoms = source.atoms
    size = len(patterns)
    work.charge_work(size * max(1, size.bit_length()))
    truth = _pattern_truth_columns(atoms, sorted(patterns))
    full = (1 << size) - 1
    work.charge_work(size * (source.leaf_count + 1))
    selected = operations.eval_mask(source.tree, truth, full)

    cubes: list[_CoverCube] = []
    required = selected
    while required:
        cube = _grow_cover_cube(
            atoms, truth, full, full ^ selected, required & -required
        )
        cubes.append(cube)
        required &= full ^ cube.mask
    kept = _remove_covered_cubes(cubes, full)
    work.charge_work(size * (sum(len(cube.atoms) for cube in kept) + 1))
    return kept


def _project_patterns(
    patterns: AbstractSet[int] | Sequence[int],
    atoms: Sequence[Atom],
    retained: Sequence[Atom],
) -> set[int]:
    """Project every observed pattern onto the predicates a cover retains."""
    work.charge_work(len(patterns) * (len(atoms) + len(retained) + 1))
    positions = {atom: index for index, atom in enumerate(atoms)}
    columns = [positions[atom] for atom in retained]
    projected = set()
    for pattern in patterns:
        compact = 0
        for index, position in enumerate(columns):
            if pattern & (1 << position):
                compact |= 1 << index
        projected.add(compact)
    return projected


def _stabilize_cover(source: _CoverInput, patterns: AbstractSet[int]) -> Formula:
    """Extract a stable cover by projecting away discarded predicate columns."""
    while True:
        cubes = _cover_patterns(source, patterns)
        result = clause_forms.factor_clauses([cube.atoms for cube in cubes])
        refined = _prepare_cover(result)
        if not refined.atoms or len(refined.atoms) == len(source.atoms):
            return result
        patterns = _project_patterns(patterns, source.atoms, refined.atoms)
        source = refined


def _row_cover(
    source: _CoverInput, rows: Sequence[Row], max_cells: int, store: operations.Memo
) -> Formula | None:
    """Build a stable cover by projecting out predicates the cover no longer uses."""
    if isinstance(source.tree, BoolConst):
        return source.tree

    patterns: set[int] = set()
    for index, row in enumerate(rows):
        pattern = _fixed_row_pattern(source.atoms, row, max_cells, store)
        if pattern is _RowStatus.OVER_CAP:
            break
        if pattern is _RowStatus.VARYING:
            return _varying_row_cover(
                source, rows, max_cells, store, start=index, patterns=patterns
            )
        if isinstance(pattern, _PreparedRow):
            columns = _prepared_row_columns(pattern, max_cells)
            # The split budget excludes the prepared lookup.
            del pattern
            if columns is None or not _add_row_patterns(
                columns, patterns, atom_count=len(source.atoms), max_cells=max_cells
            ):
                break
            del columns
            return _varying_row_cover(
                source, rows, max_cells, store, start=index + 1, patterns=patterns
            )
        if pattern.nonempty:
            patterns.add(pattern.bits)
            if len(patterns) * len(source.atoms) > max_cells:
                break
    else:
        return _stabilize_cover(source, patterns)
    return None


def _set_axis_work_fits(atoms: list[Atom], max_cells: int) -> bool:
    """Reject set axes whose required column work already exceeds the cap."""
    work.charge_work(len(atoms))
    for axis, predicates in operations.atoms_by_axis(atoms).items():
        if axis[0] == AXIS_SET:
            names = {atom.literal for atom in predicates}
            if (1 << len(names)) * len(predicates) > max_cells:
                return False
    return True


def _row_pattern_columns(
    atoms: Sequence[Atom],
    row: Row,
    max_cells: int,
    store: operations.Memo,
    *,
    max_buffer_units: int | None = None,
) -> _RowTruth | None:
    """Compile a row's source columns and release its temporary lookup map."""
    restricted, residual, bound_atoms = _restrict_row_atoms(atoms, row, store)
    work.charge_work(len(residual) + len(bound_atoms))
    partition_atoms = list(dict.fromkeys((*residual, *bound_atoms)))
    if not _set_axis_work_fits(partition_atoms, max_cells):
        return None

    space = _row_cell_space(partition_atoms, max_cells, store)
    if space is None:
        return None

    count = prod(map(len, space.partitions))
    if count * (len(atoms) + 1) > max_cells:
        return None
    # The partition lookup survives while source columns and residual masks form.
    if (
        max_buffer_units is not None
        and 2 * len(partition_atoms)
        + (len(partition_atoms) + len(atoms) + 3) * _integer_payload_units(count)
        > max_buffer_units
    ):
        return None

    (truth, full), within = _row_masks(row.bound, bound_atoms, space, count, store)
    if not within:
        return _RowTruth((), 0, count)

    work.charge_work(count * len(restricted))
    columns = tuple(operations.eval_mask(node, truth, full) for node in restricted)
    return _RowTruth(columns, within, count)


def _prepared_row_columns(prepared: _PreparedRow, max_cells: int) -> _RowTruth | None:
    """Build prepared columns with the full preparation work charge."""
    work.charge_work(prepared.setup_units)
    if prepared.size * (len(prepared.restricted) + 1) > max_cells:
        return None

    work.charge_work(prepared.evaluation_units)
    truth, full = prepared.masks
    columns = tuple(
        operations.eval_mask(node, truth, full) for node in prepared.restricted
    )
    return _RowTruth(columns, prepared.within, prepared.size)


def _pattern_buffer_units(
    *, columns: int, cell_units: int, prefix_units: int, regions: int, existing: int
) -> int:
    """Price additional container slots and 64-bit integer payload units."""
    # Old regions and doubled output need at most three records per input.
    records = 3 * regions * (3 + cell_units + prefix_units)
    sets = (existing + 2 * regions) * (1 + prefix_units)
    temporaries = (columns + 6) * cell_units + 3 * prefix_units
    return _PATTERN_BUFFER_FIXED_UNITS + columns + records + sets + temporaries


def _split_row_patterns(
    row: _RowTruth, existing: int, max_cells: int
) -> set[int] | None:
    """Enumerate every source truth pattern, including source-false witnesses."""
    if not row.within:
        return set()

    cell_units = max(1, (row.size + _PATTERN_BITS_PER_UNIT) // _PATTERN_BITS_PER_UNIT)
    prefix_units = max(
        1, (len(row.columns) + _PATTERN_BITS_PER_UNIT - 1) // _PATTERN_BITS_PER_UNIT
    )
    minimum = _pattern_buffer_units(
        columns=len(row.columns),
        cell_units=cell_units,
        prefix_units=prefix_units,
        regions=1,
        existing=existing,
    )
    if minimum > max_cells:
        return None

    # Each region holds cells that agree on the source columns seen so far.
    regions = [(0, row.within)]
    for position, column_mask in enumerate(row.columns):
        units = _pattern_buffer_units(
            columns=len(row.columns),
            cell_units=cell_units,
            prefix_units=prefix_units,
            regions=len(regions),
            existing=existing,
        )
        if units > max_cells:
            return None
        work.charge_work(
            row.size
            + len(regions) * (2 * cell_units + 2 * prefix_units + 3)
            + prefix_units
        )

        bit = 1 << position
        complement = ~column_mask
        refined = []
        for prefix, cells in regions:
            true_cells = cells & column_mask
            false_cells = cells & complement
            if true_cells:
                refined.append((prefix | bit, true_cells))
            if false_cells:
                refined.append((prefix, false_cells))
        regions = refined

    work.charge_work(len(regions) * (len(row.columns) + prefix_units + 1))
    return {prefix for prefix, _ in regions}


def _add_row_patterns(
    columns: _RowTruth, patterns: set[int], *, atom_count: int, max_cells: int
) -> bool:
    """Add one row's observed patterns within the aggregate predicate cap."""
    observed = _split_row_patterns(columns, len(patterns), max_cells)
    if observed is None:
        return False
    patterns.update(observed)
    return len(patterns) * atom_count <= max_cells


def _varying_row_cover(
    source: _CoverInput,
    rows: Sequence[Row],
    max_cells: int,
    store: operations.Memo,
    *,
    start: int,
    patterns: set[int],
) -> Formula | None:
    """Extend the accumulated patterns with all remaining rows."""
    independent = _independent_cover(source, rows, max_cells, store)
    if independent is not None:
        return independent
    if not _extend_row_patterns(
        source.atoms, rows, max_cells, store, start=start, patterns=patterns
    ):
        return None
    result = _stabilize_cover(source, patterns)
    refined = _prepare_cover(result)
    if refined.atoms != source.atoms:
        independent = _independent_cover(refined, rows, max_cells, store)
        if independent is not None:
            return independent
    return result


def _simplify_greedy(
    nnf: Formula,
    rows: Sequence[Row],
    max_cells: int,
    store: operations.Memo,
) -> Formula:
    """Remove an NNF tree's clauses and atoms to a fixpoint over the universe's rows."""
    clauses = clause_forms.dedupe_clauses(clause_forms.to_clauses(nnf, max_cells))
    original = clause_forms.disjunction(clauses)
    original_by_row = [_restrict_row_tree(original, row.pins, store) for row in rows]
    while True:
        before = clause_forms.canonical_clauses(clauses)
        clauses = _drop_clauses(clauses, rows, original_by_row, max_cells, store)
        clauses = clause_forms.dedupe_clauses(
            _drop_atoms(clauses, rows, original_by_row, max_cells, store)
        )
        if clause_forms.canonical_clauses(clauses) == before:
            break
    return clause_forms.factor_clauses(clauses)


def simplify_within(
    node: Formula,
    universe: Formula,
    max_cells: int,
    max_work: int,
    store: operations.Memo | None = None,
) -> Formula:
    """Return a tree equivalent to ``node`` on every point of ``universe``.

    Admitted row truth patterns allow a direct cover.
    Other inputs use greedy clause and atom removal.
    Neither path guarantees the smallest tree.

    ``max_cells`` bounds each decision and the direct truth-table payload.
    ``max_work`` covers the direct attempt and greedy fallback together.
    """
    shared = operations.Memo() if store is None else store.for_current_parser()
    with work.budget(max_work, fresh=True):
        work.charge_formula_work(node)
        universe_work = _charge_universe_work(universe, shared)
        source = _prepare_cover(rendering.to_nnf(node))
        rows = (
            ()
            if isinstance(source.tree, BoolConst)
            else _decompose_rows(universe, shared, raw_work=universe_work)
        )
        direct = _row_cover(source, rows, max_cells, shared)
        if direct is not None:
            return direct

        greedy = _simplify_greedy(source.tree, rows, max_cells, shared)
        refined = _prepare_cover(greedy)
        if len(refined.atoms) < len(source.atoms):
            direct = _row_cover(refined, rows, max_cells, shared)
            if direct is not None:
                return direct
        return greedy


class _FreeSetAxis(NamedTuple):
    """Predicates on a free set axis and the remaining row predicates."""

    members: tuple[Atom, ...]
    others: tuple[Atom, ...]


def _free_set_axis(atoms: Sequence[Atom], rows: Sequence[Row]) -> _FreeSetAxis | None:
    """Find a set domain whose observations can vary independently in every row."""
    work.charge_work(len(atoms) + len(rows))
    members = tuple(atom for atom in atoms if atom.kind == AXIS_SET)
    axes = {atom.axis() for atom in members}
    if len(axes) != 1:
        return None
    variable = next(iter(axes))[1]
    for row in rows:
        work.charge_formula_work(row.bound)
        bound_atoms = collect_atoms(row.bound)
        work.charge_work(len(row.pins) + len(bound_atoms))
        if variable in row.pins or any(
            atom.variable == variable for atom in bound_atoms
        ):
            return None
    return _FreeSetAxis(members, tuple(atom for atom in atoms if atom.kind != AXIS_SET))


def _extend_row_patterns(
    atoms: Sequence[Atom],
    rows: Sequence[Row],
    max_cells: int,
    store: operations.Memo,
    *,
    start: int,
    patterns: set[int],
) -> bool:
    """Retain all admitted observations, including those making the source false."""
    for index in range(start, len(rows)):
        columns = _row_pattern_columns(atoms, rows[index], max_cells, store)
        if columns is None:
            return False
        if not _add_row_patterns(
            columns, patterns, atom_count=len(atoms), max_cells=max_cells
        ):
            return False
        del columns
    return True


def _integer_payload_units(bits: int) -> int:
    """Price integer payloads, including the carry bit while building a full mask."""
    return max(1, (bits + _PATTERN_BITS_PER_UNIT) // _PATTERN_BITS_PER_UNIT)


def _independent_cover_units(
    axis: _FreeSetAxis, names: int, assignments: int, scalar_patterns: int
) -> int:
    """Bound pattern, sort and column buffers in slots plus integer payload units."""
    members, others = len(axis.members), len(axis.others)
    prefix = _integer_payload_units(members)
    mask = _integer_payload_units(assignments)
    return (
        _PATTERN_BUFFER_FIXED_UNITS
        + members
        + others
        + names * (4 + prefix)
        + assignments * (4 + 2 * prefix)
        + scalar_patterns * (4 + 2 * _integer_payload_units(others))
        + 2 * (members + others)
        + (members + 3) * mask
        + (others + 3) * _integer_payload_units(scalar_patterns)
    )


def _membership_patterns(
    axis: _FreeSetAxis, scalar_patterns: int, max_cells: int
) -> list[int] | None:
    """Enumerate realizable assignments, keeping opposite tests of one name linked."""
    count = _set_assignment_count(axis.members, max_cells)
    if count is None:
        return None
    names = count.bit_length() - 1
    if _independent_cover_units(axis, names, count, scalar_patterns) > max_cells:
        return None
    work.charge_work(count * (len(axis.members) + max(1, count.bit_length())))
    groups: dict[str, int] = {}
    negative = 0
    for index, atom in enumerate(axis.members):
        groups[atom.literal] = groups.get(atom.literal, 0) | (1 << index)
        if not atom.positive:
            negative |= 1 << index
    patterns: list[int] = [negative]
    for mask in groups.values():
        patterns += [pattern ^ mask for pattern in patterns]
    patterns.sort()
    return patterns


def _set_assignment_count(atoms: Sequence[Atom], max_cells: int) -> int | None:
    """Admit the powerset's column count before allocating positioned integers."""
    work.charge_work(len(atoms))
    names = {atom.literal for atom in atoms}
    if len(names) >= max_cells.bit_length():
        return None
    count = 1 << len(names)
    return count if count * (len(atoms) + 1) <= max_cells else None


def _cofactor_cover(
    node: Formula, patterns: AbstractSet[int] | Sequence[int], atoms: Sequence[Atom]
) -> Formula:
    """Normalize a cofactor over every observation of its retained domain."""
    source = _prepare_cover(node)
    if isinstance(source.tree, BoolConst):
        return source.tree
    return _stabilize_cover(source, _project_patterns(patterns, atoms, source.atoms))


class _CofactorWitness(NamedTuple):
    """A shared nonzero membership function and a scalar assignment selecting it."""

    members: int
    scalar: int


def _common_membership_cofactor(
    source: _CoverInput,
    axis: _FreeSetAxis,
    scalar_patterns: AbstractSet[int],
    member_patterns: Sequence[int],
) -> _CofactorWitness | None:
    """Recognize AND separability by comparing every nonzero cofactor."""
    count = len(member_patterns)
    truth = _pattern_truth_columns(axis.members, member_patterns)
    full = (1 << count) - 1
    selected_members = 0
    representative_scalar = 0
    for pattern in scalar_patterns:
        work.charge_work(count * (source.leaf_count + len(axis.others) + 1))
        truth.update(
            (atom, full if pattern & (1 << index) else 0)
            for index, atom in enumerate(axis.others)
        )
        selected = operations.eval_mask(source.tree, truth, full)
        if selected:
            if selected_members and selected_members != selected:
                return None
            selected_members = selected
            representative_scalar = pattern
    return _CofactorWitness(selected_members, representative_scalar)


def _substitute_pattern(node: Formula, atoms: Sequence[Atom], pattern: int) -> Formula:
    """Read each predicate's truth from its bit in the observation pattern."""
    values = {atom: bool(pattern & (1 << index)) for index, atom in enumerate(atoms)}
    return substitute_values(node, values.get)


def _independent_cover(
    source: _CoverInput, rows: Sequence[Row], max_cells: int, store: operations.Memo
) -> Formula | None:
    """Factor f(m,s) when every nonzero membership cofactor is the same function."""
    axis = _free_set_axis(source.atoms, rows)
    if axis is None:
        return None

    scalar_patterns: set[int] = set()
    if not _extend_row_patterns(
        axis.others, rows, max_cells, store, start=0, patterns=scalar_patterns
    ):
        return None
    member_patterns = _membership_patterns(axis, len(scalar_patterns), max_cells)
    if member_patterns is None:
        return None
    witness = _common_membership_cofactor(
        source, axis, scalar_patterns, member_patterns
    )
    if witness is None:
        return None
    if not witness.members:
        return FALSE
    representative_member = member_patterns[
        (witness.members & -witness.members).bit_length() - 1
    ]
    work.charge_work(2 * (source.leaf_count + len(source.atoms)))
    member_tree = _substitute_pattern(source.tree, axis.others, witness.scalar)
    scalar_tree = _substitute_pattern(source.tree, axis.members, representative_member)
    return make_and(
        (
            _cofactor_cover(member_tree, member_patterns, axis.members),
            _cofactor_cover(scalar_tree, scalar_patterns, axis.others),
        )
    )


def _comparison_member_units(axis: _FreeSetAxis, member_cells: int) -> int:
    """Reserve tables and lookup masks; recursive evaluation uses the work bound."""
    member_count, other_count = len(axis.members), len(axis.others)
    return (
        _PATTERN_BUFFER_FIXED_UNITS
        + 4 * (member_count + other_count)
        + (2 * member_count + 5) * _integer_payload_units(member_cells)
    )


class _ComparisonBuffers(NamedTuple):
    """Admitted set cells and scalar-column payload allowance for one comparison."""

    member_cells: int
    scalar_units: int


def _comparison_buffers(
    axis: _FreeSetAxis, max_cells: int
) -> _ComparisonBuffers | None:
    """Reserve the free set table and lookup before preparing scalar row columns."""
    cells = _set_assignment_count(axis.members, max_cells)
    if cells is None:
        return None
    scalar_units = max_cells - _comparison_member_units(axis, cells)
    return _ComparisonBuffers(cells, scalar_units) if scalar_units >= 0 else None


def _membership_columns(atoms: Sequence[Atom], size: int) -> _RowTruth:
    """Build predicate columns for the admitted powerset of a free set axis."""
    work.charge_work(size * (len(atoms) + 1))
    full = (1 << size) - 1
    positions: dict[str, int] = {}
    columns = []
    for atom in atoms:
        position = positions.setdefault(atom.literal, len(positions))
        # In subset order, the name is absent for one run, then present for one.
        width = 1 << position
        present = ((1 << width) - 1) << width
        period = 2 * width
        while period < size:
            present |= present << period
            period *= 2
        columns.append(present if atom.positive else full ^ present)
    return _RowTruth(tuple(columns), full, size)


def _independent_rows_equivalent(
    left: Formula,
    right: Formula,
    rows: Sequence[Row],
    node_count: int,
    max_cells: int,
    store: operations.Memo,
) -> bool | None:
    """Compare original formulas on complete independent set and row domains."""
    atoms = tuple(dict.fromkeys((*collect_atoms(left), *collect_atoms(right))))
    axis = _free_set_axis(atoms, rows)
    if axis is None:
        return None
    buffers = _comparison_buffers(axis, max_cells)
    if buffers is None:
        return None
    membership: _RowTruth | None = None
    for row in rows:
        if isinstance(row.bound, BoolConst) and not row.bound.value:
            continue
        columns = _row_pattern_columns(
            axis.others, row, max_cells, store, max_buffer_units=buffers.scalar_units
        )
        if columns is None:
            return None
        if not columns.within:
            continue
        if membership is None:
            membership = _membership_columns(axis.members, buffers.member_cells)
        if not _compare_independent_row(
            left, right, axis, membership, columns, node_count
        ):
            return False
        del columns
    return True


def _compare_independent_row(
    left: Formula,
    right: Formula,
    axis: _FreeSetAxis,
    membership: _RowTruth,
    columns: _RowTruth,
    node_count: int,
) -> bool:
    """Evaluate both original trees for every admitted scalar and set assignment."""
    work.charge_work(len(axis.members) + len(axis.others))
    truth = dict(zip(axis.members, membership.columns, strict=True))
    full = membership.within
    remaining = columns.within
    while remaining:
        work.charge_work(
            membership.size * (node_count + len(axis.others) + 1)
            + columns.size * (len(axis.others) + 1)
        )
        point = remaining & -remaining
        remaining ^= point
        truth.update(
            (atom, full if value & point else 0)
            for atom, value in zip(axis.others, columns.columns, strict=True)
        )
        if operations.eval_mask(left, truth, full) != operations.eval_mask(
            right, truth, full
        ):
            return False
    return True
