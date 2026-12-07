"""Decide marker formulas and find witnesses over bounded domain partitions.

A marker parses into a normalised op-tree over typed atoms. A decision
partitions each axis the tree names into cells on which every atom is constant
and evaluates the tree over their bounded product.
"""

from __future__ import annotations

__lazy_modules__ = (
    "itertools",
    "math",
    "nab_markersets._algebra.environment",
    "nab_markersets._algebra.formula",
    "nab_markersets._algebra.partitions",
    "nab_markersets._compat",
    "nab_markersets.errors",
    "nab_markersets.python_versions",
)

import threading
from itertools import islice, product
from math import prod
from typing import TYPE_CHECKING, NamedTuple

from packaging.version import InvalidVersion

from .._compat import get_int_max_str_digits
from ..errors import IntractableMarkerSet
from ..python_versions import validate_python_environment
from . import environment as marker_env
from . import partitions as domain_partitions
from .formula import (
    AXIS_SET,
    AndNode,
    Atom,
    AtomLeaf,
    BoolConst,
    NotNode,
    collect_atoms,
    major_minor,
)

if TYPE_CHECKING:
    from collections.abc import (
        Iterable,
        Iterator,
        Mapping,
        Sequence,
    )
    from typing import TypeAlias

    from packaging.version import Version

    from .formula import Formula, NodeKey
    from .partitions import Axis, Cell
    from .rows import Row, RowWork

    PartitionKey: TypeAlias = "tuple[Axis, tuple[Atom, ...], int]"
    MaskKey: TypeAlias = (
        "tuple[tuple[tuple[Axis, tuple[Atom, ...], int], ...], int, int]"
    )
    MaskTable: TypeAlias = "tuple[dict[Atom, int], int]"


_WITNESS_PROBE_MIN_PRODUCT_CELLS = 64
_WITNESS_PROBE_MAX_CELLS = 4
_MASK_CACHE_MIN_CELLS = 64
_MASK_CACHE_MAX_UNITS = 16_384
_MASK_CACHE_BITS_PER_UNIT = 64
# Key/table tuple fields and dictionary entries receive a fixed reference allowance.
_MASK_CACHE_FIXED_UNITS = 14


# -------------------------------------------------------- domain-partition cells


class _Decision(NamedTuple):
    """An emptiness verdict and the cell work charged for reaching it."""

    empty: bool
    units: int


class Memo:
    """The results and preparation that related decisions reuse.

    A decision makes its own unless the caller passes one to share; see
    :class:`~nab_markersets.markersets.DecisionStore`.
    """

    __slots__ = (
        "_int_limit",
        "decisions",
        "gap_remaining",
        "gaps",
        "mask_remaining",
        "masks",
        "partitions",
        "pool_remaining",
        "pools",
        "row_work",
        "rows",
        "truths",
        "version_pool_seen",
        "versions",
    )

    def __init__(self) -> None:
        self.decisions: dict[tuple[NodeKey, int], _Decision] = {}
        self.gaps: dict[tuple[str, str], str | None] | None = None
        self.gap_remaining = domain_partitions.VERSION_GAP_MAX_UNITS
        self.version_pool_seen = False
        self.masks: dict[MaskKey, MaskTable] | None = None
        self.mask_remaining = _MASK_CACHE_MAX_UNITS
        self.partitions: dict[PartitionKey, list[Cell]] = {}
        self.pools: dict[frozenset[str], tuple[str, ...]] | None = None
        self.pool_remaining = domain_partitions.VERSION_POOL_MAX_UNITS
        self.rows: dict[NodeKey, list[Row]] = {}
        self.row_work: RowWork | None = None
        self.truths: dict[tuple[Atom, str], bool] = {}
        self.versions: dict[str, Version | None] = {}
        self._int_limit = get_int_max_str_digits()

    def for_current_parser(self) -> Memo:
        """Refresh this store if the integer parsing limit has changed."""
        if self._int_limit != get_int_max_str_digits():
            # The caller keeps the same store and any subclass state.
            Memo.__init__(self)
        return self


class _WorkMeter(threading.local):
    """Per-thread remaining logical work, or None for unmetered operations."""

    # Slots on threading.local subclasses would share this field between threads.
    remaining: int | None = None


work_meter = _WorkMeter()


def charge_work(units: int) -> None:
    """Charge logical work to the current bounded operation, if any."""
    remaining = work_meter.remaining
    if remaining is None:
        return

    remaining -= units
    work_meter.remaining = remaining
    if remaining < 0:
        msg = "marker operation work exceeds max_work"
        raise IntractableMarkerSet(msg)


def partition_axis(
    axis: Axis, atoms: Sequence[Atom], max_cells: int, store: Memo
) -> list[Cell]:
    """Partition one axis's domain into cells on which every atom is constant.

    Atoms are keyed in order: a :class:`Cell` vector lines up positionally with them.
    """
    key = (axis, tuple(atoms), max_cells)
    cached = store.partitions.get(key)
    if cached is None:
        cached = domain_partitions.build_partition(axis, atoms, max_cells, store)
        store.partitions[key] = cached
    return cached


def _guarded_product_size(sizes: Iterable[int], max_cells: int) -> int:
    """Multiply per-axis cell counts, raising past the guard."""
    total = 1
    for size in sizes:
        total *= size
        if total > max_cells:
            msg = f"cell product exceeds max_cells={max_cells}"
            raise IntractableMarkerSet(msg)
    return total


def atoms_by_axis(atoms: list[Atom]) -> dict[tuple[str, ...], list[Atom]]:
    """Group the distinct atoms by axis, keeping encounter order."""
    grouped: dict[tuple[str, ...], list[Atom]] = {}
    seen: dict[tuple[str, ...], set[Atom]] = {}
    for atom in atoms:
        axis = atom.axis()
        known = seen.setdefault(axis, set())
        if atom not in known:
            known.add(atom)
            grouped.setdefault(axis, []).append(atom)
    return grouped


# ------------------------------------------------------------------- decisions


def _eval_cell(node: Formula, truth: Mapping[Atom, bool]) -> bool:
    if isinstance(node, BoolConst):
        return node.value
    if isinstance(node, AtomLeaf):
        return truth[node.atom]
    if isinstance(node, NotNode):
        return not _eval_cell(node.child, truth)
    if isinstance(node, AndNode):
        return all(_eval_cell(child, truth) for child in node.children)
    return any(_eval_cell(child, truth) for child in node.children)


class CellSpace(NamedTuple):
    """One decision's axes, their atoms and cells, and the work charged."""

    axes: list[tuple[str, ...]]
    atomlists: list[list[Atom]]
    partitions: list[list[Cell]]
    units: int
    max_cells: int


def _cell_partitions(
    axes: Sequence[Axis],
    atomlists: Sequence[Sequence[Atom]],
    leaf_count: int,
    max_cells: int,
    store: Memo,
) -> tuple[list[list[Cell]], int]:
    """Return partitions and work, deferring cold sets past the product guard."""
    partitions: list[list[Cell]] = []
    deferred: dict[int, tuple[PartitionKey, list[str]]] | None = None
    for axis, axis_atoms in zip(axes, atomlists, strict=True):
        if axis[0] == AXIS_SET:
            key = (axis, tuple(axis_atoms), max_cells)
            cached = store.partitions.get(key)
            if cached is None:
                names = domain_partitions.checked_set_names(axis_atoms, max_cells)
                if deferred is None:
                    deferred = {}
                # Keep the checked names for construction after the product guard.
                deferred[len(partitions)] = (key, names)
                partitions.append([])
                continue
            partitions.append(cached)
        else:
            partitions.append(partition_axis(axis, axis_atoms, max_cells, store))

    # Repeated atoms inflate the per-cell walk without inflating the cell
    # product, so the guard counts leaf occurrences too.
    sizes = [len(part) for part in partitions]
    if deferred is not None:
        for index, (_, names) in deferred.items():
            # Distinct mentioned names give distinct membership vectors.
            sizes[index] = 1 << len(names)
    units = _guarded_product_size((*sizes, leaf_count), max_cells)

    if deferred is not None:
        for index, (key, names) in deferred.items():
            cells = domain_partitions.partition_set_axis(
                names, key[1], max_cells, store
            )
            store.partitions[key] = cells
            partitions[index] = cells

    return partitions, units


def cell_space(node: Formula, max_cells: int, store: Memo) -> CellSpace:
    """Partition each axis a tree mentions and charge the enumeration it implies."""
    atoms = collect_atoms(node)
    grouped = atoms_by_axis(atoms)
    axes = list(grouped)
    atomlists = [grouped[axis] for axis in axes]
    if not axes:
        return CellSpace(axes, atomlists, [], 0, max_cells)

    partitions, units = _cell_partitions(axes, atomlists, len(atoms), max_cells, store)
    charge_work(units)
    return CellSpace(axes, atomlists, partitions, units, max_cells)


def _enumerate_cells(
    node: Formula, space: CellSpace
) -> Iterator[dict[tuple[str, ...], Cell]]:
    """Yield the cells of ``space`` on which the tree holds."""
    for combo in product(*space.partitions):
        truth: dict[Atom, bool] = {
            atom: value
            for atoms, cell in zip(space.atomlists, combo, strict=True)
            for atom, value in zip(atoms, cell.vector, strict=True)
        }
        if _eval_cell(node, truth):
            yield dict(zip(space.axes, combo, strict=True))


def _decide_empty(node: Formula, max_cells: int, store: Memo) -> _Decision:
    """Decide emptiness, returning the verdict with the work charged for it."""
    space = cell_space(node, max_cells, store)
    size = prod(len(partition) for partition in space.partitions)

    # A quick witness can avoid building masks for a large product.
    if size >= _WITNESS_PROBE_MIN_PRODUCT_CELLS and _has_early_witness(node, space):
        return _Decision(empty=False, units=space.units)

    if size < _MASK_CACHE_MIN_CELLS:
        truth, full = _compile_cell_truth_masks(space, size)
    else:
        truth, full = cell_truth_masks(space, size, store=store)

    return _Decision(not eval_mask(node, truth, full), space.units)


def _has_early_witness(node: Formula, space: CellSpace) -> bool:
    """Look for a quick witness before building a large product's truth masks."""
    for combo in islice(product(*space.partitions), _WITNESS_PROBE_MAX_CELLS):
        truth = {
            atom: value
            for atoms, cell in zip(space.atomlists, combo, strict=True)
            for atom, value in zip(atoms, cell.vector, strict=True)
        }
        if _eval_cell(node, truth):
            return True
    return False


def _compile_cell_truth_masks(space: CellSpace, size: int) -> MaskTable:
    """Encode atom truths over the Cartesian cell product, one bit per cell."""
    full = (1 << size) - 1
    truth: dict[Atom, int] = {}
    stride = size
    for atoms, cells in zip(space.atomlists, space.partitions, strict=True):
        period = stride
        stride //= len(cells)
        run = (1 << stride) - 1
        # The quotient repeats this axis's period across preceding axes.
        repeat = full // ((1 << period) - 1)
        for column, atom in enumerate(atoms):
            pattern = 0
            for index, cell in enumerate(cells):
                if cell.vector[column]:
                    pattern |= run << (index * stride)
            truth[atom] = pattern * repeat
    return truth, full


def _mask_cache_key(space: CellSpace, size: int) -> MaskKey:
    """Identify an admitted partition's ordered axes and predicate columns."""
    layout = tuple(
        (axis, tuple(atoms), len(cells))
        for axis, atoms, cells in zip(
            space.axes, space.atomlists, space.partitions, strict=True
        )
    )
    return layout, size, space.max_cells


def _remember_masks(store: Memo, key: MaskKey, table: MaskTable) -> None:
    """Bound cache-owned container references and mask bits for this operation."""
    layout, size, max_cells = key
    truth, full = table
    units = (
        _MASK_CACHE_FIXED_UNITS
        + len(layout)
        + sum(3 + len(axis) + len(atoms) for axis, atoms, _ in layout)
        + 2 * len(truth)
    )
    if units > store.mask_remaining:
        return

    # A unit covers one reference or up to 64 integer payload bits, not bytes.
    units += sum(
        max(
            1,
            (mask.bit_length() + _MASK_CACHE_BITS_PER_UNIT - 1)
            // _MASK_CACHE_BITS_PER_UNIT,
        )
        for mask in truth.values()
    )
    units += sum(
        max(
            1,
            (value.bit_length() + _MASK_CACHE_BITS_PER_UNIT - 1)
            // _MASK_CACHE_BITS_PER_UNIT,
        )
        for value in (
            full,
            size,
            max_cells,
            *(cells for _, _, cells in layout),
        )
    )
    if units > store.mask_remaining:
        return

    if store.masks is None:
        store.masks = {}
    store.masks[key] = table
    store.mask_remaining -= units


def cell_truth_masks(
    space: CellSpace, size: int, *, store: Memo | None = None
) -> MaskTable:
    """Reuse predicates in the operation store that prepared this space."""
    if (
        store is None
        or size < _MASK_CACHE_MIN_CELLS
        or (store.masks is None and store.mask_remaining == 0)
    ):
        return _compile_cell_truth_masks(space, size)

    key = _mask_cache_key(space, size)
    if store.masks is not None:
        cached = store.masks.get(key)
        if cached is not None:
            return cached

    table = _compile_cell_truth_masks(space, size)
    _remember_masks(store, key, table)
    return table


def eval_mask(node: Formula, truth: Mapping[Atom, int], full: int) -> int:
    """Return the cells on which a formula holds, bounded by ``full``."""
    if isinstance(node, BoolConst):
        return full if node.value else 0
    if isinstance(node, AtomLeaf):
        return truth[node.atom]
    if isinstance(node, NotNode):
        return full ^ eval_mask(node.child, truth, full)
    if isinstance(node, AndNode):
        result = full
        for child in node.children:
            result &= eval_mask(child, truth, full)
            if not result:
                break
    else:
        result = 0
        for child in node.children:
            result |= eval_mask(child, truth, full)
            if result == full:
                break
    return result


def is_empty(node: Formula, max_cells: int, store: Memo | None = None) -> bool:
    """Whether a tree denotes the empty set.

    A verdict ``store`` holds is reused and charged again, so the work budget
    does not depend on the memo.
    """
    if store is None:
        one_off = Memo()
        one_off.mask_remaining = 0
        return _decide_empty(node, max_cells, one_off).empty

    store.for_current_parser()
    key = (node.key(), max_cells)
    decided = store.decisions.get(key)
    if decided is None:
        decided = store.decisions[key] = _decide_empty(node, max_cells, store)
    else:
        charge_work(decided.units)

    return decided.empty


def witness(
    node: Formula, max_cells: int, store: Memo | None = None
) -> dict[str, str | frozenset[str]] | None:
    """Return an environment satisfying a tree, or ``None`` when none is found.

    Each candidate is evaluated against the tree before it is returned, so a
    result is never wrong; ``None`` is weaker than empty, because the search
    reads the same cells the decisions do.
    """
    memo = Memo() if store is None else store.for_current_parser()
    for cell in _enumerate_cells(node, cell_space(node, max_cells, memo)):
        env = _materialize(cell)
        try:
            validate_python_environment(env)
        except InvalidVersion:
            continue
        if marker_env.evaluate_tree(node, env):
            return env
    return None


def _materialize(
    cell: Mapping[tuple[str, ...], Cell],
) -> dict[str, str | frozenset[str]]:
    """Turn one cell into the environment :func:`witness` returns."""
    env: dict[str, str | frozenset[str]] = {}
    contains: dict[str, list[tuple[str, bool]]] = {}
    for axis, piece in cell.items():
        if isinstance(piece.point, bool):
            contains.setdefault(axis[1], []).append((axis[2], piece.point))
        else:
            env[axis[1]] = piece.point

    for variable, items in contains.items():
        if variable in env:
            continue
        if variable == "python_version" and "python_full_version" in env:
            env[variable] = major_minor(str(env["python_full_version"]))
            continue
        env[variable] = "".join(sorted(lit for lit, present in items if present))
    if "python_full_version" in env and "python_version" not in env:
        env["python_version"] = major_minor(str(env["python_full_version"]))
    return env
