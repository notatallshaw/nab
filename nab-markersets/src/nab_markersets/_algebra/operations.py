"""Decide and simplify marker formulas over bounded domain partitions.

A marker parses into a normalised op-tree over typed atoms. A decision
partitions each axis the tree names into cells on which every atom is constant
and evaluates the tree over their bounded product.
"""

from __future__ import annotations

__lazy_modules__ = (
    "itertools",
    "math",
    "nab_markersets._algebra.formula",
    "nab_markersets._algebra.partitions",
    "nab_markersets._algebra.rendering",
    "nab_markersets._compat",
    "nab_markersets.errors",
    "nab_markersets.python_versions",
)

import threading
from enum import Enum, auto
from itertools import islice, product
from math import prod
from typing import TYPE_CHECKING, Final, Literal, NamedTuple, cast

from packaging._parser import Value, Variable
from packaging.markers import (
    UndefinedEnvironmentName,
)
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion

from .._compat import get_int_max_str_digits
from ..errors import IntractableMarkerSet, UnserializableMarkerSet
from ..python_versions import validate_python_environment
from . import partitions as domain_partitions
from . import rendering
from .formula import (
    AXIS_CONTAINS,
    AXIS_SET,
    AXIS_VALUE,
    DOMAIN_REGISTRY,
    DOMAIN_SET,
    DOMAIN_STRING,
    FALSE,
    MEMBERSHIP_OPERATORS,
    TRUE,
    AndNode,
    Atom,
    AtomLeaf,
    BoolConst,
    NotNode,
    OrNode,
    comparison_domain,
    convert_syntax,
    guard_version_literals,
    major_minor,
    make_and,
    make_not,
    make_or,
    parse,
    parse_syntax,
    syntax_comparisons,
)

if TYPE_CHECKING:
    from collections.abc import (
        Callable,
        Iterable,
        Iterator,
        Mapping,
        Sequence,
    )
    from collections.abc import Set as AbstractSet
    from typing import TypeAlias

    from packaging.version import Version

    from .formula import Formula, MarkerNode, NodeKey
    from .partitions import Axis, Cell

    MarkerValue: TypeAlias = "str | AbstractSet[str]"
    MarkerEnvironment: TypeAlias = "Mapping[str, MarkerValue]"

    PartitionKey: TypeAlias = "tuple[Axis, tuple[Atom, ...], int]"
    AtomKey: TypeAlias = "tuple[str, str, str, bool, bool, str, str, bool]"
    ClauseKey: TypeAlias = "tuple[AtomKey, ...]"
    MaskKey: TypeAlias = (
        "tuple[tuple[tuple[Axis, tuple[Atom, ...], int], ...], int, int]"
    )
    MaskTable: TypeAlias = "tuple[dict[Atom, int], int]"


# Two clauses can share only atoms common to the whole disjunction.
_MIN_CLAUSES_FOR_SUBGROUP = 3
_WITNESS_PROBE_MIN_PRODUCT_CELLS = 64
_WITNESS_PROBE_MAX_CELLS = 4
_PATTERN_BITS_PER_UNIT = 64
# Reserve slots for buffer roots, result records and loop temporaries.
_PATTERN_BUFFER_FIXED_UNITS = 64
_MASK_CACHE_MIN_CELLS = 64
_MASK_CACHE_MAX_UNITS = 16_384
_MASK_CACHE_BITS_PER_UNIT = 64
# Key/table tuple fields and dictionary entries receive a fixed reference allowance.
_MASK_CACHE_FIXED_UNITS = 14


class _Missing(Enum):
    """A marker variable that the caller left unspecified."""

    VALUE = auto()


_MISSING: Final = _Missing.VALUE

_ROW_TRUTH_INSERTION_MAX_ENTRIES = 1024
_ROW_TRUTH_INSERTION_MAX_COMBINED_CHARS = 256


# -------------------------------------------------------- domain-partition cells


class _Decision(NamedTuple):
    """An emptiness verdict and the cell work charged for reaching it."""

    empty: bool
    units: int


_CACHED_ROW_WORK_MAX_BITS = 64


class _RowWork(NamedTuple):
    """One key already owned by prepared rows and its raw cost, when known."""

    key: NodeKey
    units: int | None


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
        self.rows: dict[NodeKey, list[_Row]] = {}
        self.row_work: _RowWork | None = None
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


_work_meter = _WorkMeter()


def charge_work(units: int) -> None:
    """Charge logical work to the current bounded operation, if any."""
    remaining = _work_meter.remaining
    if remaining is None:
        return

    remaining -= units
    _work_meter.remaining = remaining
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


# ------------------------------------------------------------------- evaluation


def prepare_environment(env: MarkerEnvironment) -> MarkerEnvironment:
    """Repair legacy CPython full versions for evaluation and restriction."""
    full = env.get("python_full_version")
    if full is None or full == "":
        return env
    if isinstance(full, str) and full.endswith("+"):
        return {**env, "python_full_version": f"{full}local"}
    return env


def _as_name_set(value: str | Iterable[str]) -> frozenset[str]:
    """Normalise a set-variable value: a non-empty str is one PEP 685 name."""
    if isinstance(value, str):
        return frozenset({canonicalize_name(value)}) if value else frozenset()
    return frozenset(canonicalize_name(name) for name in value)


def _require(env: MarkerEnvironment, key: str) -> MarkerValue:
    """Look a referenced variable up, matching packaging's missing-key contract."""
    try:
        return env[key]
    except KeyError:
        raise UndefinedEnvironmentName(key) from None


def _evaluate_atom(atom: Atom, env: MarkerEnvironment) -> bool:
    """Evaluate one atom against a full environment (extras are sets)."""
    if atom.kind == AXIS_VALUE:
        if atom.derive_mm and "python_full_version" not in env:
            # A1 lowers onto python_full_version; fall back to the written key.
            return atom.holds(_require(env, "python_version"))
        return atom.holds(_require(env, atom.variable))
    if atom.kind == AXIS_SET:
        return atom.holds(_as_name_set(_require(env, atom.origin)))
    names = _require(env, atom.variable)
    return atom.holds(atom.literal in names)


# --------------------------------------------------------------------- walking


def _walk(node: Formula, out: list[Atom]) -> None:
    if isinstance(node, AtomLeaf):
        out.append(node.atom)
    elif isinstance(node, NotNode):
        _walk(node.child, out)
    elif isinstance(node, (AndNode, OrNode)):
        for child in node.children:
            _walk(child, out)


def collect_atoms(node: Formula) -> list[Atom]:
    """Every atom mentioned by a tree, in encounter order."""
    if isinstance(node, AtomLeaf):
        return [node.atom]
    if isinstance(node, BoolConst):
        return []

    out: list[Atom] = []
    _walk(node, out)
    return out


def reject_oversized_literals(node: Formula, env: MarkerEnvironment) -> None:
    """Raise the bounded guard for an oversized literal or env value in a tree."""
    for atom in collect_atoms(node):
        if atom.kind == AXIS_SET:
            continue
        value = _atom_env_value(atom, env)
        if value is not _MISSING:
            guard_version_literals(atom.variable, (atom.literal, str(value)))


def membership_literals_of(node: Formula) -> frozenset[tuple[str, str]]:
    """Return the ``(variable, canonical name)`` set-memberships a tree tests."""
    return frozenset(
        (atom.origin, atom.literal)
        for atom in collect_atoms(node)
        if atom.kind == AXIS_SET
    )


def _atoms_by_axis(atoms: list[Atom]) -> dict[tuple[str, ...], list[Atom]]:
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


class _CellSpace(NamedTuple):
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


def _cell_space(node: Formula, max_cells: int, store: Memo) -> _CellSpace:
    """Partition each axis a tree mentions and charge the enumeration it implies."""
    atoms = collect_atoms(node)
    grouped = _atoms_by_axis(atoms)
    axes = list(grouped)
    atomlists = [grouped[axis] for axis in axes]
    if not axes:
        return _CellSpace(axes, atomlists, [], 0, max_cells)

    partitions, units = _cell_partitions(axes, atomlists, len(atoms), max_cells, store)
    charge_work(units)
    return _CellSpace(axes, atomlists, partitions, units, max_cells)


def _enumerate_cells(
    node: Formula, space: _CellSpace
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
    space = _cell_space(node, max_cells, store)
    size = prod(len(partition) for partition in space.partitions)

    # A quick witness can avoid building masks for a large product.
    if size >= _WITNESS_PROBE_MIN_PRODUCT_CELLS and _has_early_witness(node, space):
        return _Decision(empty=False, units=space.units)

    if size < _MASK_CACHE_MIN_CELLS:
        truth, full = _compile_cell_truth_masks(space, size)
    else:
        truth, full = _cell_truth_masks(space, size, store=store)

    return _Decision(not _eval_mask(node, truth, full), space.units)


def _has_early_witness(node: Formula, space: _CellSpace) -> bool:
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


def _compile_cell_truth_masks(space: _CellSpace, size: int) -> MaskTable:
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


def _mask_cache_key(space: _CellSpace, size: int) -> MaskKey:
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


def _cell_truth_masks(
    space: _CellSpace, size: int, *, store: Memo | None = None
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


def _eval_mask(node: Formula, truth: Mapping[Atom, int], full: int) -> int:
    """Return the cells on which a formula holds, bounded by ``full``."""
    if isinstance(node, BoolConst):
        return full if node.value else 0
    if isinstance(node, AtomLeaf):
        return truth[node.atom]
    if isinstance(node, NotNode):
        return full ^ _eval_mask(node.child, truth, full)
    if isinstance(node, AndNode):
        result = full
        for child in node.children:
            result &= _eval_mask(child, truth, full)
            if not result:
                break
    else:
        result = 0
        for child in node.children:
            result |= _eval_mask(child, truth, full)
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
    for cell in _enumerate_cells(node, _cell_space(node, max_cells, memo)):
        env = _materialize(cell)
        try:
            validate_python_environment(env)
        except InvalidVersion:
            continue
        if evaluate_tree(node, env):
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


# --------------------------------------------------------------------- restrict


def _atom_env_value(
    atom: Atom, env: MarkerEnvironment
) -> MarkerValue | Literal[_Missing.VALUE]:
    """Return the env value the atom reads, or ``_MISSING`` when unprovided."""
    if atom.derive_mm:
        for key in ("python_full_version", "python_version"):
            if key in env:
                return env[key]
        return _MISSING
    key = atom.origin if atom.kind == AXIS_SET else atom.variable
    return env.get(key, _MISSING)


def _restrict_value(atom: Atom, env: MarkerEnvironment) -> bool | None:
    """Return the atom's truth under ``env``, or ``None`` when unprovided."""
    value = _atom_env_value(atom, env)
    if value is _MISSING:
        return None
    if atom.kind == AXIS_SET:
        return atom.holds(_as_name_set(value))
    if atom.kind == AXIS_CONTAINS:
        return atom.holds(atom.literal in value)
    return atom.holds(value)


def _restrict_row_value(atom: Atom, env: MarkerEnvironment, store: Memo) -> bool | None:
    """Read a row predicate through cached truths for string pins."""
    if (
        atom.kind == AXIS_VALUE
        and not atom.derive_mm
        and DOMAIN_REGISTRY[atom.variable] == DOMAIN_STRING
    ):
        value = env.get(atom.variable, _MISSING)
        if value is _MISSING:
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
    return _restrict_value(atom, env)


def _restrict_cover_atom(atom: Atom, env: MarkerEnvironment, store: Memo) -> Formula:
    """Restrict a cover predicate, wrapping unresolved atoms."""
    resolved = _restrict_row_value(atom, env, store)
    if resolved is None:
        return AtomLeaf(atom)
    return TRUE if resolved else FALSE


def _map_leaves(node: Formula, replace: Callable[[AtomLeaf], Formula]) -> Formula:
    """Substitute predicates and fold the resulting boolean tree."""
    if isinstance(node, BoolConst):
        return node
    if isinstance(node, AtomLeaf):
        return replace(node)
    if isinstance(node, NotNode):
        return make_not(_map_leaves(node.child, replace))
    if isinstance(node, AndNode):
        return make_and(_map_leaves(child, replace) for child in node.children)
    return make_or(_map_leaves(child, replace) for child in node.children)


def _cpython_version_leaf(leaf: AtomLeaf) -> Formula:
    """Bind an implementation version predicate to CPython's version axis."""
    atom = leaf.atom
    if atom.variable != "implementation_version":
        return leaf

    return AtomLeaf(
        Atom(
            atom.kind,
            "python_full_version",
            "python_full_version",
            atom.op,
            atom.literal,
            swapped=atom.swapped,
            positive=atom.positive,
        )
    )


def with_cpython_implementation_version(node: Formula) -> Formula:
    """Evaluate implementation-version predicates on the full Python version."""
    return _map_leaves(node, _cpython_version_leaf)


def _substitute_values(node: Formula, lookup: Callable[[Atom], bool | None]) -> Formula:
    """Keep predicates whose truth is unknown and substitute the rest."""

    def replace(leaf: AtomLeaf) -> Formula:
        value = lookup(leaf.atom)
        if value is None:
            return leaf
        return TRUE if value else FALSE

    return _map_leaves(node, replace)


def restrict_tree(node: Formula, env: MarkerEnvironment) -> Formula:
    """Substitute the variables ``env`` provides, leaving the rest."""
    return _substitute_values(node, lambda atom: _restrict_value(atom, env))


def _restrict_row_tree(node: Formula, env: MarkerEnvironment, store: Memo) -> Formula:
    """Restrict a row tree through its operation-owned string truths."""
    return _substitute_values(node, lambda atom: _restrict_row_value(atom, env, store))


# ------------------------------------------------------------------- evaluate


def evaluate_tree(node: Formula, env: MarkerEnvironment) -> bool:
    """Evaluate a tree against a full environment (extras are sets)."""
    if isinstance(node, BoolConst):
        return node.value
    if isinstance(node, AtomLeaf):
        return _evaluate_atom(node.atom, env)
    if isinstance(node, NotNode):
        return not evaluate_tree(node.child, env)
    if isinstance(node, AndNode):
        return all(evaluate_tree(child, env) for child in node.children)
    return any(evaluate_tree(child, env) for child in node.children)


# ------------------------------------------------------------------- simplify


def _atom_key(atom: Atom) -> AtomKey:
    """Total order over atoms, so a factored serialisation is stable."""
    return (
        atom.origin,
        atom.op,
        atom.literal,
        atom.swapped,
        atom.positive,
        atom.kind,
        atom.variable,
        atom.derive_mm,
    )


def _clause_key(clause: frozenset[Atom]) -> ClauseKey:
    return tuple(_atom_key(atom) for atom in sorted(clause, key=_atom_key))


def _check_dnf_references(references: int, maximum: int) -> None:
    """Refuse an expanded clause allocation beyond its owned literal budget."""
    if references > maximum:
        msg = f"DNF literal references exceed max_literal_references={maximum}"
        raise IntractableMarkerSet(msg)


def _to_clauses(
    node: Formula,
    max_cells: int,
    *,
    max_literal_references: int | None = None,
) -> list[frozenset[Atom]]:
    """Distribute an NNF tree into a disjunction of atom-set clauses (DNF).

    An AND of ORs expands multiplicatively, so that product is held to
    ``max_cells`` and a pathological non-DNF input raises
    :class:`IntractableMarkerSet`. A plain OR chain is not counted.
    ``max_literal_references`` also bounds the expanded atom references when supplied.
    """
    if isinstance(node, BoolConst):
        return [frozenset()] if node.value else []
    if isinstance(node, AtomLeaf):
        if max_literal_references is not None:
            _check_dnf_references(1, max_literal_references)
        return [frozenset((node.atom,))]
    if isinstance(node, OrNode):
        clauses: list[frozenset[Atom]] = []
        references = 0
        for child in node.children:
            child_clauses = _to_clauses(
                child, max_cells, max_literal_references=max_literal_references
            )
            if max_literal_references is not None:
                references += sum(map(len, child_clauses))
                _check_dnf_references(references, max_literal_references)

            clauses.extend(child_clauses)
        return clauses

    and_node = cast("AndNode", node)
    product: list[frozenset[Atom]] = [frozenset()]
    for child in and_node.children:
        child_clauses = _to_clauses(
            child, max_cells, max_literal_references=max_literal_references
        )

        # Refuse the temporary product before unions can remove duplicate atoms.
        if len(product) * len(child_clauses) > max_cells:
            msg = f"DNF clause count exceeds max_cells={max_cells}"
            raise IntractableMarkerSet(msg)
        if max_literal_references is not None:
            left_references = sum(map(len, product))
            right_references = sum(map(len, child_clauses))
            references = (
                len(child_clauses) * left_references + len(product) * right_references
            )
            _check_dnf_references(references, max_literal_references)

        product = [left | right for left in product for right in child_clauses]
    return product


def _clause_formula(clause: Iterable[Atom]) -> Formula:
    """Build a clause in the stable atom order used by decision keys."""
    return make_and(AtomLeaf(atom) for atom in sorted(clause, key=_atom_key))


def _disjunction(clauses: Iterable[frozenset[Atom]]) -> Formula:
    return make_or(_clause_formula(clause) for clause in clauses)


class _Row(NamedTuple):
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
    universe: Formula, store: Memo, *, raw_work: int | None = None
) -> list[_Row]:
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
            rows.append(_Row(pins, _restrict_row_tree(disjunct, pins, store)))
        store.rows[key] = rows
        store.row_work = _RowWork(key, units)
    elif units is not None:
        record = store.row_work
        if record is not None and record.key is key and record.units is None:
            store.row_work = _RowWork(key, units)
    return rows


def _rows_equivalent(
    left: Formula,
    rows: Sequence[_Row],
    right_by_row: Sequence[Formula],
    max_cells: int,
    store: Memo,
) -> bool:
    """Whether ``left`` agrees with the already-restricted right on every row.

    Apply the row's pins before complementing so each decision stays within
    that row's domain.
    """
    for row, right in zip(rows, right_by_row, strict=True):
        left_r = _restrict_row_tree(left, row.pins, store)
        if isinstance(left_r, BoolConst) and left_r is right:
            # Retain the zero-work decision and negative-budget refusal.
            is_empty(FALSE, max_cells, store)
            charge_work(0)
            continue
        if not is_empty(
            make_and((left_r, row.bound, make_not(right))), max_cells, store
        ):
            return False
        if not is_empty(
            make_and((right, row.bound, make_not(left_r))), max_cells, store
        ):
            return False
    return True


def universe_is_empty(
    universe: Formula, max_cells: int, store: Memo | None = None
) -> bool:
    """Whether a universe admits no environment: every top-level disjunct is empty."""
    shared = Memo() if store is None else store.for_current_parser()
    return all(
        is_empty(disjunct, max_cells, shared)
        for disjunct in _universe_disjuncts(universe)
    )


def equivalent_within_rows(
    left: Formula,
    right: Formula,
    universe: Formula,
    max_cells: int,
    store: Memo | None = None,
    *,
    max_work: int | None = None,
) -> bool:
    """Compare original trees per row, sharing an existing work budget if present."""
    shared = Memo() if store is None else store.for_current_parser()
    previous_work = _work_meter.remaining
    if previous_work is None:
        _work_meter.remaining = max_work
    try:
        left_work = _charge_formula_work(left)
        right_work = _charge_formula_work(right)
        if _work_meter.remaining is None:
            _charge_formula_work(universe)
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
    finally:
        if previous_work is None:
            _work_meter.remaining = previous_work


def _dedupe(clauses: list[frozenset[Atom]]) -> list[frozenset[Atom]]:
    seen: set[frozenset[Atom]] = set()
    out: list[frozenset[Atom]] = []
    for clause in clauses:
        if clause not in seen:
            seen.add(clause)
            out.append(clause)
    return out


def _rows_within(
    left: Formula,
    rows: Sequence[_Row],
    right_by_row: Sequence[Formula],
    max_cells: int,
    store: Memo,
) -> bool:
    """Whether ``left`` stays inside the already-restricted right on every row."""
    for row, right in zip(rows, right_by_row, strict=True):
        left_r = _restrict_row_tree(left, row.pins, store)
        if not is_empty(
            make_and((left_r, row.bound, make_not(right))), max_cells, store
        ):
            return False
    return True


def _rows_cover(
    left: Formula,
    rows: Sequence[_Row],
    right_by_row: Sequence[Formula],
    max_cells: int,
    store: Memo,
) -> bool:
    """Whether ``left`` still reaches everything the already-restricted right does."""
    for row, right in zip(rows, right_by_row, strict=True):
        left_r = _restrict_row_tree(left, row.pins, store)
        if not is_empty(
            make_and((right, row.bound, make_not(left_r))), max_cells, store
        ):
            return False
    return True


def _drop_clauses(
    clauses: list[frozenset[Atom]],
    rows: Sequence[_Row],
    original_by_row: Sequence[Formula],
    max_cells: int,
    store: Memo,
) -> list[frozenset[Atom]]:
    """Drop every clause the rest of the disjunction already covers.

    Removing one only narrows the candidate, so only the cover direction can
    break.
    """
    kept = list(clauses)
    for clause in sorted(clauses, key=_clause_key):
        trial: list[frozenset[Atom]] = [other for other in kept if other != clause]
        if _rows_cover(_disjunction(trial), rows, original_by_row, max_cells, store):
            kept = trial
    return kept


def _drop_atoms(
    clauses: list[frozenset[Atom]],
    rows: Sequence[_Row],
    original_by_row: Sequence[Formula],
    max_cells: int,
    store: Memo,
) -> list[frozenset[Atom]]:
    """Drop every atom its clause does not need to stay within the original.

    Removing one only widens that clause, so only that clause can reach past
    the original. The others are unchanged and already within, so testing the
    widened clause alone is enough.
    """
    working = [set(clause) for clause in clauses]
    for clause in working:
        for atom in sorted(clause, key=_atom_key):
            clause.discard(atom)
            widened = _clause_formula(frozenset(clause))
            if not _rows_within(widened, rows, original_by_row, max_cells, store):
                clause.add(atom)
    return [frozenset(clause) for clause in working]


def _canonical(clauses: list[frozenset[Atom]]) -> tuple[ClauseKey, ...]:
    return tuple(sorted(_clause_key(clause) for clause in clauses))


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
        masks: MaskTable,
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


def _canonical_cover_atom(atom: Atom) -> Atom:
    """Match the operator encoding that serializing and reparsing a predicate uses."""
    if atom.kind == AXIS_SET and atom.origin == "extra":
        op = "==" if atom.positive else "!="
    elif atom.kind in (AXIS_SET, AXIS_CONTAINS):
        op = "in" if atom.positive else "not in"
    else:
        return atom
    return atom if atom.op == op else atom.replaced(op=op)


def _prepare_cover(node: Formula) -> _CoverInput:
    """Collect canonical predicates and price their traversal and ordering."""
    leaves = collect_atoms(node)
    charge_work(len(leaves))
    unique = set(leaves)
    charge_work(len(unique) * max(1, len(unique).bit_length()))
    replacements = {}
    for atom in unique:
        canonical = _canonical_cover_atom(atom)
        if canonical is not atom:
            replacements[atom] = canonical
    if replacements:
        node = _map_leaves(
            node, lambda leaf: AtomLeaf(replacements.get(leaf.atom, leaf.atom))
        )
        unique = {replacements.get(atom, atom) for atom in unique}
    return _CoverInput(node, tuple(sorted(unique, key=_atom_key)), len(leaves))


class _FormulaWork(NamedTuple):
    """Node count for comparison and total work charged for the raw traversal."""

    nodes: int
    units: int


def _charge_formula_work(node: Formula) -> _FormulaWork:
    """Count the work for each node before visiting its children."""
    nodes = 0
    payload_units = 0
    pending = [node]
    while pending:
        charge_work(1)
        current = pending.pop()
        nodes += 1
        if isinstance(current, AtomLeaf):
            atom = current.atom
            size = (
                len(atom.origin)
                + len(atom.op)
                + len(atom.literal)
                + len(atom.kind)
                + len(atom.variable)
            )
            charge_work(size)
            payload_units += size
        elif isinstance(current, NotNode):
            pending.append(current.child)
        elif isinstance(current, (AndNode, OrNode)):
            size = len(current.children)
            charge_work(size)
            payload_units += size
            pending.extend(current.children)
    return _FormulaWork(nodes, nodes + payload_units)


def _charge_universe_work(universe: Formula, store: Memo) -> int:
    """Price a raw universe traversal inside the active work budget."""
    record = store.row_work
    if record is not None:
        key = universe._key  # noqa: SLF001 - key() can traverse an uncharged tree.
        if record.key is key and record.units is not None:
            charge_work(record.units)
            return record.units
    return _charge_formula_work(universe).units


def _fixed_row_pattern(
    atoms: Sequence[Atom], row: _Row, max_cells: int, store: Memo
) -> _RowPattern | _RowStatus | _PreparedRow:
    """Return a fixed pattern, a prepared varying row, or a row status."""
    charge_work(len(atoms) + 1)
    restricted = [_restrict_cover_atom(atom, row.pins, store) for atom in atoms]
    residual = [atom for node in restricted for atom in collect_atoms(node)]
    bound_atoms = collect_atoms(row.bound)
    bound_axes = {atom.axis() for atom in bound_atoms}
    if any(atom.axis() not in bound_axes for atom in residual):
        return _RowStatus.VARYING

    partition_atoms = dict.fromkeys((*residual, *bound_atoms))
    try:
        space = _cell_space(
            make_and(AtomLeaf(atom) for atom in partition_atoms), max_cells, store
        )
    except IntractableMarkerSet:
        remaining = _work_meter.remaining
        if remaining is not None and remaining < 0:
            raise
        return _RowStatus.OVER_CAP
    count = prod(map(len, space.partitions))
    if count < _MASK_CACHE_MIN_CELLS:
        truth, full = _compile_cell_truth_masks(space, count)
    else:
        truth, full = _cell_truth_masks(space, count, store=store)
    charge_work(count * (len(bound_atoms) + 1))
    within = _eval_mask(row.bound, truth, full)
    if not within:
        return _RowPattern(nonempty=False, bits=0)

    pattern = 0
    for index, node in enumerate(restricted):
        charge_work(count)
        value = _eval_mask(node, truth, full) & within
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
                masks=(truth, full),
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
    charge_work(size * (len(atoms) + 1))
    # Every satisfied NNF clause is contained in the initial cube.
    cube = [atom for atom in atoms if truth[atom] & point]
    covered = _cube_mask(cube, truth, full)
    for atom in tuple(cube):
        charge_work(size * (len(cube) + 1))
        trial = [other for other in cube if other != atom]
        widened = _cube_mask(trial, truth, full)
        if not widened & forbidden:
            cube = trial
            covered = widened
    return _CoverCube(frozenset(cube), covered)


def _remove_covered_cubes(cubes: Sequence[_CoverCube], full: int) -> list[_CoverCube]:
    """Remove a cube only while the other retained cubes cover all its patterns."""
    size = full.bit_length()
    charge_work(size * (len(cubes) + 1) * max(1, len(cubes).bit_length()))
    kept = sorted(cubes, key=lambda cube: _clause_key(cube.atoms))
    for cube in tuple(kept):
        charge_work(size * (len(kept) + 1))
        others = 0
        for other in kept:
            if other is not cube:
                others |= other.mask
        if not cube.mask & ~others:
            kept.remove(cube)
    return kept


def _common_atoms(clauses: Sequence[frozenset[Atom]]) -> frozenset[Atom]:
    """Intersect the atoms in a nonempty disjunction."""
    first, *others = clauses
    return first.intersection(*others)


def _factor_clauses(clauses: Sequence[frozenset[Atom]]) -> Formula:
    """Factor shared atoms and render the clauses in stable order."""
    if not clauses:
        return FALSE

    if len(clauses) >= _MIN_CLAUSES_FOR_SUBGROUP:
        return _factor_repeated_atoms(clauses)

    common = _common_atoms(clauses)
    residual = sorted((clause - common for clause in clauses), key=_clause_key)
    lead = [AtomLeaf(atom) for atom in sorted(common, key=_atom_key)]
    return make_and([*lead, _disjunction(residual)])


def _membership_clauses(node: Formula) -> list[frozenset[Atom]] | None:
    """Read a single set variable's DNF without distributing any terms."""
    terms = node.children if isinstance(node, OrNode) else (node,)
    variable: str | None = None
    clauses = []
    for term in terms:
        children = term.children if isinstance(term, AndNode) else (term,)
        charge_work(len(children))
        atoms = []
        for child in children:
            if not isinstance(child, AtomLeaf) or child.atom.kind != AXIS_SET:
                return None

            atom = child.atom
            if variable is None:
                variable = atom.origin
            elif variable != atom.origin:
                return None

            atoms.append(_canonical_cover_atom(atom))
        clauses.append(frozenset(atoms))
    return clauses


def _factor_repeated_atoms(clauses: Sequence[frozenset[Atom]]) -> Formula:
    """Factor predicates shared by a subset of clauses without distributing them."""
    if not clauses:
        return FALSE

    # Price repeated scans and ordering before allocating recursive partitions.
    charge_work(
        sum(
            1 + len(atom.literal) + len(atom.origin)
            for clause in clauses
            for atom in clause
        )
        * max(1, len(clauses).bit_length())
    )

    common = _common_atoms(clauses)
    residual = [clause - common for clause in clauses]
    # An empty residual means the common clause covers this whole disjunction.
    if any(not clause for clause in residual):
        return _clause_formula(common)

    counts: dict[Atom, int] = {}
    for clause in residual:
        for atom in clause:
            counts[atom] = counts.get(atom, 0) + 1

    # A stable tiebreak keeps serialization independent of set iteration order.
    pivot = max(counts, key=lambda atom: (counts[atom], _atom_key(atom)))
    if counts[pivot] == 1:
        tail = _disjunction(sorted(residual, key=_clause_key))
    else:
        with_pivot = [clause - {pivot} for clause in residual if pivot in clause]
        without_pivot = [clause for clause in residual if pivot not in clause]
        tail = make_or(
            (
                make_and((AtomLeaf(pivot), _factor_repeated_atoms(with_pivot))),
                _factor_repeated_atoms(without_pivot),
            )
        )

    return make_and((_clause_formula(common), tail))


def _membership_syntax_supported(parsed: Sequence[MarkerNode]) -> bool:
    """Admit only total membership predicates before algebraic normalization."""
    observed_variable: str | None = None
    for left, op, right in syntax_comparisons(parsed):
        if isinstance(left, Variable) and isinstance(right, Value):
            variable, swapped = left.value, False
        elif isinstance(left, Value) and isinstance(right, Variable):
            variable, swapped = right.value, True
        else:
            return False

        if observed_variable is None:
            observed_variable = variable
        elif observed_variable != variable:
            return False

        # Equality is total for legacy extra; plural axes require literal membership.
        if variable == "extra":
            if op.serialize() not in {"==", "!="}:
                return False
        elif (
            DOMAIN_REGISTRY.get(variable) != DOMAIN_SET
            or not swapped
            or op.serialize() not in MEMBERSHIP_OPERATORS
        ):
            return False
    return observed_variable is not None


def _membership_roundtrip_matches(
    rendered: str, clauses: Sequence[frozenset[Atom]]
) -> bool:
    """Certify serialized clauses within the original allocation bounds."""
    rebuilt = parse(rendered)
    _charge_formula_work(rebuilt)

    # A shorter serialized marker can still expand into a larger DNF.
    expanded = _to_clauses(
        rebuilt,
        len(clauses),
        max_literal_references=sum(map(len, clauses)),
    )
    roundtrip = _membership_clauses(_disjunction(expanded))
    return roundtrip is not None and set(roundtrip) == set(clauses)


def _factor_membership_text(text: str) -> str:
    """Admit raw syntax, then accept only a shorter certified factorization."""
    charge_work(len(text))
    parsed = parse_syntax(text)
    if parsed is None or not _membership_syntax_supported(parsed):
        return text

    # Normalization may discard unsupported predicates, so admission comes first.
    source = convert_syntax(parsed)
    _charge_formula_work(source)
    clauses = _membership_clauses(source)
    if clauses is None:
        return text

    candidate = _factor_repeated_atoms(clauses)
    _charge_formula_work(candidate)
    rendered = rendering.serialize(candidate)
    if len(rendered.encode()) >= len(text.encode()):
        return text

    return rendered if _membership_roundtrip_matches(rendered, clauses) else text


def factor_membership_marker(text: str, max_work: int) -> str:
    """Share the caller's work budget or restore a budget owned by this call."""
    previous_work = _work_meter.remaining
    if previous_work is None:
        _work_meter.remaining = max_work

    try:
        return _factor_membership_text(text)
    finally:
        if previous_work is None:
            _work_meter.remaining = previous_work


def _pattern_truth_columns(
    atoms: Sequence[Atom], patterns: Sequence[int]
) -> dict[Atom, int]:
    """Transpose observed predicate bits into columns for the mask evaluator."""
    charge_work(len(patterns) * len(atoms))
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
    charge_work(size * max(1, size.bit_length()))
    truth = _pattern_truth_columns(atoms, sorted(patterns))
    full = (1 << size) - 1
    charge_work(size * (source.leaf_count + 1))
    selected = _eval_mask(source.tree, truth, full)

    cubes: list[_CoverCube] = []
    required = selected
    while required:
        cube = _grow_cover_cube(
            atoms, truth, full, full ^ selected, required & -required
        )
        cubes.append(cube)
        required &= full ^ cube.mask
    kept = _remove_covered_cubes(cubes, full)
    charge_work(size * (sum(len(cube.atoms) for cube in kept) + 1))
    return kept


def _project_patterns(
    patterns: AbstractSet[int] | Sequence[int],
    atoms: Sequence[Atom],
    retained: Sequence[Atom],
) -> set[int]:
    """Project every observed pattern onto the predicates a cover retains."""
    charge_work(len(patterns) * (len(atoms) + len(retained) + 1))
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
        result = _factor_clauses([cube.atoms for cube in cubes])
        refined = _prepare_cover(result)
        if not refined.atoms or len(refined.atoms) == len(source.atoms):
            return result
        patterns = _project_patterns(patterns, source.atoms, refined.atoms)
        source = refined


def _row_cover(
    source: _CoverInput, rows: Sequence[_Row], max_cells: int, store: Memo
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
    charge_work(len(atoms))
    for axis, predicates in _atoms_by_axis(atoms).items():
        if axis[0] == AXIS_SET:
            names = {atom.literal for atom in predicates}
            if (1 << len(names)) * len(predicates) > max_cells:
                return False
    return True


def _row_pattern_columns(
    atoms: Sequence[Atom],
    row: _Row,
    max_cells: int,
    store: Memo,
    *,
    max_buffer_units: int | None = None,
) -> _RowTruth | None:
    """Compile a row's source columns and release its temporary lookup map."""
    charge_work(len(atoms) + 1)
    restricted = [_restrict_cover_atom(atom, row.pins, store) for atom in atoms]
    residual = [atom for node in restricted for atom in collect_atoms(node)]
    bound_atoms = collect_atoms(row.bound)
    charge_work(len(residual) + len(bound_atoms))
    partition_atoms = list(dict.fromkeys((*residual, *bound_atoms)))
    if not _set_axis_work_fits(partition_atoms, max_cells):
        return None
    try:
        space = _cell_space(
            make_and(AtomLeaf(atom) for atom in partition_atoms), max_cells, store
        )
    except IntractableMarkerSet:
        remaining = _work_meter.remaining
        if remaining is not None and remaining < 0:
            raise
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
    if count < _MASK_CACHE_MIN_CELLS:
        truth, full = _compile_cell_truth_masks(space, count)
    else:
        truth, full = _cell_truth_masks(space, count, store=store)
    charge_work(count * (len(bound_atoms) + 1))
    within = _eval_mask(row.bound, truth, full)
    if not within:
        return _RowTruth((), 0, count)
    charge_work(count * len(restricted))
    columns = tuple(_eval_mask(node, truth, full) for node in restricted)
    return _RowTruth(columns, within, count)


def _prepared_row_columns(prepared: _PreparedRow, max_cells: int) -> _RowTruth | None:
    """Build prepared columns with the full preparation work charge."""
    charge_work(prepared.setup_units)
    if prepared.size * (len(prepared.restricted) + 1) > max_cells:
        return None
    charge_work(prepared.evaluation_units)
    truth, full = prepared.masks
    columns = tuple(_eval_mask(node, truth, full) for node in prepared.restricted)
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
        charge_work(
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

    charge_work(len(regions) * (len(row.columns) + prefix_units + 1))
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
    rows: Sequence[_Row],
    max_cells: int,
    store: Memo,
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
    rows: Sequence[_Row],
    max_cells: int,
    store: Memo,
) -> Formula:
    """Remove an NNF tree's clauses and atoms to a fixpoint over the universe's rows."""
    clauses = _dedupe(_to_clauses(nnf, max_cells))
    original = _disjunction(clauses)
    original_by_row = [_restrict_row_tree(original, row.pins, store) for row in rows]
    while True:
        before = _canonical(clauses)
        clauses = _drop_clauses(clauses, rows, original_by_row, max_cells, store)
        clauses = _dedupe(_drop_atoms(clauses, rows, original_by_row, max_cells, store))
        if _canonical(clauses) == before:
            break
    return _factor_clauses(clauses)


def simplify_within(
    node: Formula,
    universe: Formula,
    max_cells: int,
    max_work: int,
    store: Memo | None = None,
) -> Formula:
    """Return a tree equivalent to ``node`` on every point of ``universe``.

    Admitted row truth patterns allow a direct cover.
    Other inputs use greedy clause and atom removal.
    Neither path guarantees the smallest tree.

    ``max_cells`` bounds each decision and the direct truth-table payload.
    ``max_work`` covers the direct attempt and greedy fallback together.
    """
    shared = Memo() if store is None else store.for_current_parser()
    previous_work = _work_meter.remaining
    _work_meter.remaining = max_work
    try:
        _charge_formula_work(node)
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
    finally:
        _work_meter.remaining = previous_work


class _FreeSetAxis(NamedTuple):
    """Predicates on a free set axis and the remaining row predicates."""

    members: tuple[Atom, ...]
    others: tuple[Atom, ...]


def _free_set_axis(atoms: Sequence[Atom], rows: Sequence[_Row]) -> _FreeSetAxis | None:
    """Find a set domain whose observations can vary independently in every row."""
    charge_work(len(atoms) + len(rows))
    members = tuple(atom for atom in atoms if atom.kind == AXIS_SET)
    axes = {atom.axis() for atom in members}
    if len(axes) != 1:
        return None
    variable = next(iter(axes))[1]
    for row in rows:
        _charge_formula_work(row.bound)
        bound_atoms = collect_atoms(row.bound)
        charge_work(len(row.pins) + len(bound_atoms))
        if variable in row.pins or any(
            atom.variable == variable for atom in bound_atoms
        ):
            return None
    return _FreeSetAxis(members, tuple(atom for atom in atoms if atom.kind != AXIS_SET))


def _extend_row_patterns(
    atoms: Sequence[Atom],
    rows: Sequence[_Row],
    max_cells: int,
    store: Memo,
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
    charge_work(count * (len(axis.members) + max(1, count.bit_length())))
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
    charge_work(len(atoms))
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
        charge_work(count * (source.leaf_count + len(axis.others) + 1))
        truth.update(
            (atom, full if pattern & (1 << index) else 0)
            for index, atom in enumerate(axis.others)
        )
        selected = _eval_mask(source.tree, truth, full)
        if selected:
            if selected_members and selected_members != selected:
                return None
            selected_members = selected
            representative_scalar = pattern
    return _CofactorWitness(selected_members, representative_scalar)


def _substitute_pattern(node: Formula, atoms: Sequence[Atom], pattern: int) -> Formula:
    """Read each predicate's truth from its bit in the observation pattern."""
    values = {atom: bool(pattern & (1 << index)) for index, atom in enumerate(atoms)}
    return _substitute_values(node, values.get)


def _independent_cover(
    source: _CoverInput, rows: Sequence[_Row], max_cells: int, store: Memo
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
    charge_work(2 * (source.leaf_count + len(source.atoms)))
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
    charge_work(size * (len(atoms) + 1))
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
    rows: Sequence[_Row],
    node_count: int,
    max_cells: int,
    store: Memo,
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
    charge_work(len(axis.members) + len(axis.others))
    truth = dict(zip(axis.members, membership.columns, strict=True))
    full = membership.within
    remaining = columns.within
    while remaining:
        charge_work(
            membership.size * (node_count + len(axis.others) + 1)
            + columns.size * (len(axis.others) + 1)
        )
        point = remaining & -remaining
        remaining ^= point
        truth.update(
            (atom, full if value & point else 0)
            for atom, value in zip(axis.others, columns.columns, strict=True)
        )
        if _eval_mask(left, truth, full) != _eval_mask(right, truth, full):
            return False
    return True
