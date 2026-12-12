"""Typed marker formulas and their translation from packaging's parser."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_markersets._algebra.samples",
    "nab_markersets._compat",
    "nab_markersets.errors",
    "nab_markersets.marker_syntax",
)

import re
import threading
import weakref
from functools import lru_cache
from typing import TYPE_CHECKING, cast, final

from packaging._parser import Value, Variable
from packaging.markers import Marker, UndefinedComparison
from packaging.specifiers import InvalidSpecifier, Specifier
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from .._compat import get_int_max_str_digits
from ..errors import IntractableMarkerSet
from ..marker_syntax import NATIVE_MARKER_STR, marker_terms
from .samples import substrings, version_neighbors

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence
    from collections.abc import Set as AbstractSet
    from typing import TypeAlias

    from packaging._parser import MarkerAtom, MarkerList, Op

    # The walkers read the parser's recursive node types without mutating them.
    MarkerOperand: TypeAlias = "Variable | Value"
    MarkerComparison: TypeAlias = "tuple[MarkerOperand, Op, MarkerOperand]"
    MarkerNode: TypeAlias = "MarkerAtom | MarkerList | str"
    NodeKey: TypeAlias = "tuple[object, ...]"
    AxisValue: TypeAlias = "str | AbstractSet[str] | bool"


# Axis kinds. Atoms on one axis share a partition and are constant on each cell.
AXIS_VALUE = "value"
AXIS_SET = "set"
AXIS_CONTAINS = "contains"

DOMAIN_VERSION = "version"
DOMAIN_STRING = "string"
DOMAIN_TWIN = "version_or_string"
DOMAIN_SET = "set"

# Every variable in packaging's marker grammar, typed to a domain. The twins
# dispatch as versions yet may hold an arbitrary string, so they also carry the
# string fall-through.
DOMAIN_REGISTRY: dict[str, str] = {
    "implementation_name": DOMAIN_STRING,
    "implementation_version": DOMAIN_TWIN,
    "os_name": DOMAIN_STRING,
    "platform_machine": DOMAIN_STRING,
    "platform_python_implementation": DOMAIN_STRING,
    "platform_release": DOMAIN_TWIN,
    "platform_system": DOMAIN_STRING,
    "platform_version": DOMAIN_STRING,
    "python_full_version": DOMAIN_VERSION,
    "python_version": DOMAIN_VERSION,
    "sys_platform": DOMAIN_STRING,
    "extra": DOMAIN_SET,
    "extras": DOMAIN_SET,
    "dependency_groups": DOMAIN_SET,
}


MEMBERSHIP_OPERATORS = frozenset({"in", "not in"})
_ORDERED_UNDEFINED = frozenset({"~=", "==="})


def comparison_domain(variable: str) -> str:
    """Return a variable's domain, twins collapsed onto version."""
    kind = DOMAIN_REGISTRY[variable]
    return DOMAIN_VERSION if kind == DOMAIN_TWIN else kind


def compares_versions(variable: str) -> bool:
    """Whether a variable dispatches as a version, twins included."""
    return DOMAIN_REGISTRY[variable] in (DOMAIN_VERSION, DOMAIN_TWIN)


def requires_versions(variable: str) -> bool:
    """Whether a variable's domain is version-only, no string fall-through."""
    return DOMAIN_REGISTRY[variable] == DOMAIN_VERSION


@lru_cache(maxsize=8192)
def _apply_memoised(lhs: str, op: str, rhs: str, key: str, _limit: int) -> bool:
    """Bounded memo behind :func:`_apply`; ``_limit`` only widens the cache key."""
    if op in MEMBERSHIP_OPERATORS:
        return (lhs in rhs) == (op == "in")

    if key and compares_versions(key):
        try:
            spec = Specifier(f"{op}{rhs}")
        except InvalidSpecifier:
            # Version-valued fields can fall back to string comparison.
            pass
        else:
            return spec.contains(lhs, prereleases=True)

    # Inclusive string comparisons accept only equality.
    if op in ("==", "<=", ">="):
        return lhs == rhs
    if op == "!=":
        return lhs != rhs
    if op in ("<", ">"):
        return False

    msg = f"Undefined {op!r} on {lhs!r} and {rhs!r}."
    raise UndefinedComparison(msg)


def _apply(lhs: str, op: str, rhs: str, key: str) -> bool:
    """Evaluate ``op`` on two literals under ``key``'s domain, memoised.

    The int-string limit joins the cache key: a version key parses its operands,
    so a literal that compares under one limit raises under another.
    """
    return _apply_memoised(lhs, op, rhs, key, get_int_max_str_digits())


# --------------------------------------------------------------------- version util


def _parses_version(text: str) -> bool:
    try:
        Version(text.removesuffix(".*"))
    except InvalidVersion:
        return False
    return True


def major_minor(full: str) -> str:
    """A1: ``python_version`` is the major.minor truncation of the full version."""
    try:
        release = Version(full).release
    except InvalidVersion:
        return full
    major = release[0]
    minor = release[1] if len(release) > 1 else 0
    return f"{major}.{minor}"


_DIGIT_RUN = re.compile(r"\d+")


# ---------------------------------------------------------------------------- atoms


# Weak references drop entries with collected atoms. The lock prevents
# two threads from minting rival atoms for one key, which the algebra
# would read as two leaves.
_INTERNED: weakref.WeakValueDictionary[
    tuple[str, str, str, str, str, bool, bool, bool], Atom
] = weakref.WeakValueDictionary()
_INTERN_LOCK = threading.Lock()


@final
class Atom:
    """A normalised leaf whose ``holds`` gives its denotation on one point.

    Interned on its fields, so two equal atoms are one object and equality is
    identity. The lazily minted version pool is the only mutation, and a pure
    function of those same fields, so sharing is sound.
    """

    __slots__ = (
        "__weakref__",
        "_pool_entries",
        "derive_mm",
        "kind",
        "literal",
        "op",
        "origin",
        "positive",
        "swapped",
        "variable",
    )

    kind: str
    variable: str  # axis variable (python_version lowers to python_full_version)
    origin: str  # the variable as written
    op: str
    literal: str
    swapped: bool
    positive: bool
    derive_mm: bool  # A1: evaluate on the major.minor of the point

    _pool_entries: tuple[tuple[Version, str], ...] | None

    def __new__(
        cls,
        kind: str,
        variable: str,
        origin: str,
        op: str,
        literal: str,
        *,
        swapped: bool = False,
        positive: bool = True,
        derive_mm: bool = False,
    ) -> Atom:
        """Return the interned atom for these fields, building one if none is live."""
        key = (kind, variable, origin, op, literal, swapped, positive, derive_mm)
        with _INTERN_LOCK:
            interned = _INTERNED.get(key)
            if interned is not None:
                return interned

            self = super().__new__(cls)
            self.kind = kind
            self.variable = variable
            self.origin = origin
            self.op = op
            self.literal = literal
            self.swapped = swapped
            self.positive = positive
            self.derive_mm = derive_mm
            self._pool_entries = None

            _INTERNED[key] = self
            return self

    def replaced(self, *, op: str | None = None, positive: bool | None = None) -> Atom:
        """Return the atom with ``op`` or ``positive`` swapped out, for complements."""
        return Atom(
            self.kind,
            self.variable,
            self.origin,
            self.op if op is None else op,
            self.literal,
            swapped=self.swapped,
            positive=self.positive if positive is None else positive,
            derive_mm=self.derive_mm,
        )

    def axis(self) -> tuple[str, ...]:
        """Return the axis this atom partitions and is constant on.

        A substring test on a string variable joins that variable's value axis,
        so both readings of the variable are decided on one point. On a
        version-dispatch variable it keeps a boolean axis of its own, one per
        literal, because the values that embed a literal are not enumerable
        from the literals alone.
        """
        if self.kind == AXIS_VALUE:
            return (AXIS_VALUE, self.variable)
        if self.kind == AXIS_SET:
            return (AXIS_SET, self.variable)
        if DOMAIN_REGISTRY[self.variable] == DOMAIN_STRING:
            return (AXIS_VALUE, self.variable)

        # in / not in on the same (variable, literal) share one boolean axis.
        return (AXIS_CONTAINS, self.variable, self.literal)

    def holds(self, point: AxisValue) -> bool:
        """Return the atom's truth on one point of its axis.

        A contains atom is handed the variable's value on a value axis and its
        own truth on a boolean one, so it reads whichever it is given.
        """
        if self.kind == AXIS_VALUE:
            return _holds_value(self, str(point))

        present = point if isinstance(point, bool) else self.literal in point
        return present if self.positive else not present

    def pool_entries(self) -> tuple[tuple[Version, str], ...]:
        """Return the version-pool points this atom's literal seeds, minted once."""
        entries = self._pool_entries
        if entries is None:
            texts = list(version_neighbors(self.literal))
            if self.op in MEMBERSHIP_OPERATORS:
                for sub in substrings(self.literal):
                    if _parses_version(sub):
                        texts.extend(version_neighbors(sub))
            entries = tuple((Version(text), text) for text in texts)
            self._pool_entries = entries
        return entries


def _holds_value(atom: Atom, text: str) -> bool:
    """Whether ``atom`` holds where its variable takes ``text``.

    ``derive_mm`` truncates the point to major.minor first, for the
    ``python_version`` reading of a full version, and ``swapped`` puts the
    literal on the left, which packaging's operator table is not symmetric in.
    """
    op, literal = atom.op, atom.literal
    if atom.derive_mm:
        mm = major_minor(text)
        if atom.swapped:
            return _apply(literal, op, mm, key="python_version")
        return _apply(mm, op, literal, key="python_version")
    if atom.swapped:
        return _apply(literal, op, text, key=atom.variable)
    return _apply(text, op, literal, key=atom.variable)


# --------------------------------------------------------------------- the op-tree

# Two trees with the same ``key()`` have the same shape and atoms, so a decision
# recorded under one key serves the other. Budgeted callers can check
# ``cached_key`` before paying to walk the tree.


class BoolConst:
    """A TRUE or FALSE constant."""

    __slots__ = ("cached_key", "value")

    def __init__(self, *, value: bool) -> None:
        self.value = value
        self.cached_key: NodeKey | None = None

    def key(self) -> NodeKey:
        """Structural key."""
        if self.cached_key is None:
            self.cached_key = ("c", self.value)
        return self.cached_key


class AtomLeaf:
    """A single atom."""

    __slots__ = ("atom", "cached_key")

    def __init__(self, atom: Atom) -> None:
        self.atom = atom
        self.cached_key: NodeKey | None = None

    def key(self) -> NodeKey:
        """Structural key."""
        if self.cached_key is None:
            self.cached_key = ("a", self.atom)
        return self.cached_key


class AndNode:
    """A conjunction of two or more non-constant formulas."""

    __slots__ = ("cached_key", "children")

    def __init__(self, children: tuple[Formula, ...]) -> None:
        self.children = children
        self.cached_key: NodeKey | None = None

    def key(self) -> NodeKey:
        """Structural key."""
        if self.cached_key is None:
            self.cached_key = ("&", tuple(child.key() for child in self.children))
        return self.cached_key


class OrNode:
    """A disjunction of two or more non-constant formulas."""

    __slots__ = ("cached_key", "children")

    def __init__(self, children: tuple[Formula, ...]) -> None:
        self.children = children
        self.cached_key: NodeKey | None = None

    def key(self) -> NodeKey:
        """Structural key."""
        if self.cached_key is None:
            self.cached_key = ("|", tuple(child.key() for child in self.children))
        return self.cached_key


class NotNode:
    """A structural complement."""

    __slots__ = ("cached_key", "child")

    def __init__(self, child: Formula) -> None:
        self.child = child
        self.cached_key: NodeKey | None = None

    def key(self) -> NodeKey:
        """Structural key."""
        if self.cached_key is None:
            self.cached_key = ("n", self.child.key())
        return self.cached_key


Formula = BoolConst | AtomLeaf | AndNode | OrNode | NotNode

TRUE = BoolConst(value=True)
FALSE = BoolConst(value=False)


def make_and(children: Iterable[Formula]) -> Formula:
    """Build a conjunction, folding identities and FALSE."""
    flat: list[Formula] = []
    for child in children:
        if isinstance(child, BoolConst):
            if not child.value:
                return FALSE
            continue
        if isinstance(child, AndNode):
            flat.extend(child.children)
        else:
            flat.append(child)
    if not flat:
        return TRUE
    if len(flat) == 1:
        return flat[0]
    return AndNode(tuple(flat))


def make_or(children: Iterable[Formula]) -> Formula:
    """Build a disjunction, folding identities and TRUE."""
    flat: list[Formula] = []
    for child in children:
        if isinstance(child, BoolConst):
            if child.value:
                return TRUE
            continue
        if isinstance(child, OrNode):
            flat.extend(child.children)
        else:
            flat.append(child)
    if not flat:
        return FALSE
    if len(flat) == 1:
        return flat[0]
    return OrNode(tuple(flat))


def make_not(node: Formula) -> Formula:
    """Complement a formula, folding double negation and constants."""
    if isinstance(node, BoolConst):
        return FALSE if node.value else TRUE
    if isinstance(node, NotNode):
        return node.child
    return NotNode(node)


# ------------------------------------------------------------------- construction


def parse_syntax(source: object) -> Sequence[MarkerNode] | None:
    """Parse a marker with packaging; None for an empty marker."""
    if type(source) is Marker:
        if Marker.__str__ is NATIVE_MARKER_STR:
            return marker_terms(source)

        source = str(source)
    elif not isinstance(source, str):
        kind = type(source)
        msg = (
            "expected str or packaging.markers.Marker, got "
            f"{kind.__module__}.{kind.__qualname__}"
        )
        raise TypeError(msg)
    if not source.strip():
        return None

    return marker_terms(Marker(source))


def parse(source: str | Marker) -> Formula:
    """Parse a marker into the normalised op-tree."""
    parsed = parse_syntax(source)
    return TRUE if parsed is None else convert_syntax(parsed)


def parse_with_variables(
    source: str | Marker,
) -> tuple[Formula, frozenset[str]]:
    """Convert a marker and collect names from its original parsed syntax."""
    parsed = parse_syntax(source)
    if parsed is None:
        return TRUE, frozenset[str]()

    tree = convert_syntax(parsed)
    names: set[str] = set()
    _collect_variables(parsed, names)
    return tree, frozenset(names)


def variable_names(source: str | Marker) -> frozenset[str]:
    """Return every marker variable ``source`` names, as parsed.

    Builds no atoms, so a marker the algebra rejects still yields its names.
    """
    parsed = parse_syntax(source)
    if parsed is None:
        return frozenset()

    names: set[str] = set()
    _collect_variables(parsed, names)
    return frozenset(names)


def syntax_comparisons(node: Sequence[MarkerNode]) -> Iterator[MarkerComparison]:
    """Walk comparison tuples from packaging's parsed marker."""
    for item in node:
        if isinstance(item, str):
            continue
        if isinstance(item, list):
            yield from syntax_comparisons(item)
            continue

        yield item


def _collect_variables(node: Sequence[MarkerNode], names: set[str]) -> None:
    for lhs, _op, rhs in syntax_comparisons(node):
        if isinstance(lhs, Variable):
            names.add(lhs.value)
        if isinstance(rhs, Variable):
            names.add(rhs.value)
        elif not isinstance(lhs, Variable) and rhs.value in DOMAIN_REGISTRY:
            # packaging reads a literal-vs-literal right operand as an environment key.
            names.add(rhs.value)


def convert_syntax(node: Sequence[MarkerNode]) -> Formula:
    or_groups: list[list[Formula]] = [[]]
    for item in node:
        if item == "or":
            or_groups.append([])
        elif item == "and":
            continue
        elif isinstance(item, list):
            or_groups[-1].append(convert_syntax(item))
        else:
            # "and" and "or" are the only strings the grammar emits.
            or_groups[-1].append(_convert_atom(cast("MarkerComparison", item)))
    return make_or(make_and(group) for group in or_groups)


def _convert_atom(item: MarkerComparison) -> Formula:
    """Return the atom or constant one parsed comparison denotes.

    Which operand is the variable decides the atom; a comparison of two
    literals has no variable and folds to a constant.
    """
    lhs, op_node, rhs = item
    op = op_node.serialize()
    if isinstance(lhs, Variable):
        # packaging compares against the right variable's name, not its value.
        return _make_atom(lhs.value, op, rhs.value, swapped=False)
    if isinstance(rhs, Variable):
        return _make_atom(rhs.value, op, lhs.value, swapped=True)

    # packaging reads the right operand as an environment key, so a quoted
    # literal naming a known variable routes like a swapped atom, and one naming
    # none folds through the string operator table where packaging would raise
    # UndefinedEnvironmentName.
    if rhs.value in DOMAIN_REGISTRY:
        return _make_atom(rhs.value, op, lhs.value, swapped=True)
    return BoolConst(value=_apply(lhs.value, op, rhs.value, key=""))


def _make_atom(variable: str, op: str, literal: str, *, swapped: bool) -> Formula:
    if comparison_domain(variable) == DOMAIN_SET:
        return _make_set_atom(variable, op, literal, swapped=swapped)
    if variable == "python_version":
        return _make_python_version_atom(op, literal, swapped=swapped)
    if op in MEMBERSHIP_OPERATORS:
        return _make_membership_atom(variable, op, literal, swapped=swapped)

    # A version axis here seeds single-segment pool points, so the probe is one.
    _reject_undefined_operator(variable, op, literal, swapped=swapped, probe="0")
    if op == "===":
        msg = f"{op!r} is undefined on {variable!r} with literal {literal!r}"
        raise UndefinedComparison(msg)
    return AtomLeaf(Atom(AXIS_VALUE, variable, variable, op, literal, swapped=swapped))


def _make_python_version_atom(op: str, literal: str, *, swapped: bool) -> Formula:
    if op in MEMBERSHIP_OPERATORS and swapped:
        return _make_membership_atom("python_version", op, literal, swapped=swapped)
    if op == "~=" and swapped:
        # A swapped ~= makes the environment value the specifier bound, so its
        # true region is a same-major band with no pool point at its floor.
        msg = f"{op!r} is undefined on 'python_version' with literal {literal!r}"
        raise UndefinedComparison(msg)

    # A1 lowers onto major.minor, so the probe carries two segments.
    _reject_undefined_operator(
        "python_version", op, literal, swapped=swapped, probe="1.0"
    )
    # A1: lower onto python_full_version.
    return AtomLeaf(
        Atom(
            AXIS_VALUE,
            "python_full_version",
            "python_version",
            op,
            literal,
            swapped=swapped,
            derive_mm=True,
        )
    )


def _make_membership_atom(
    variable: str, op: str, literal: str, *, swapped: bool
) -> Formula:
    if swapped:
        # "literal" in variable: the opaque contains direction.
        return AtomLeaf(
            Atom(AXIS_CONTAINS, variable, variable, op, literal, positive=op == "in")
        )
    # variable in "literal": the exact substring direction.
    return AtomLeaf(Atom(AXIS_VALUE, variable, variable, op, literal, swapped=False))


def _make_set_atom(variable: str, op: str, literal: str, *, swapped: bool) -> Formula:
    name = canonicalize_name(literal)  # PEP 685 normalisation.
    if variable == "extra":
        if op == "==":
            positive = True
        elif op == "!=":
            positive = False
        else:
            return FALSE  # every other operator on extra is constant False.
    elif op in MEMBERSHIP_OPERATORS and swapped:
        positive = op == "in"
    else:
        return FALSE  # every other form on a set variable is constant False.
    return AtomLeaf(Atom(AXIS_SET, variable, variable, op, name, positive=positive))


def guard_version_literals(variable: str, literals: Sequence[str]) -> None:
    """Check numeric limits on variables that use version comparisons."""
    if compares_versions(variable):
        guard_version_digits(literals)


def guard_version_digits(literals: Sequence[str]) -> None:
    """Refuse numeric components that exceed the interpreter's parsing limit."""
    limit = get_int_max_str_digits()
    if limit and any(
        len(run.group()) > limit
        for literal in literals
        for run in _DIGIT_RUN.finditer(literal)
    ):
        msg = f"version literal numeric component exceeds the {limit}-digit parse limit"
        raise IntractableMarkerSet(msg)


def guard_version_sample_precision(literals: Sequence[str]) -> None:
    """Reserve one digit so neighbour minting cannot overflow the parse limit.

    Minting increments a numeric component, so a run at the limit width rolls
    one digit past it: this rejects at the limit, where
    :func:`guard_version_literals` rejects past it.
    """
    limit = get_int_max_str_digits()
    if limit and any(
        len(run.group()) >= limit
        for literal in literals
        for run in _DIGIT_RUN.finditer(literal)
    ):
        msg = (
            "version literal numeric component leaves no headroom under the "
            f"{limit}-digit parse limit"
        )
        raise IntractableMarkerSet(msg)


def _reject_undefined_operator(
    variable: str, op: str, literal: str, *, swapped: bool, probe: str
) -> None:
    """Raise if ``op`` is undefined on ``literal``, tested against ``probe``."""
    if op not in _ORDERED_UNDEFINED:
        return

    guard_version_literals(variable, (literal,))
    try:
        if swapped:
            _apply(literal, op, probe, key=variable)
        else:
            _apply(probe, op, literal, key=variable)
    except UndefinedComparison as exc:
        msg = f"{op!r} is undefined on {variable!r} with literal {literal!r}"
        raise UndefinedComparison(msg) from exc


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


def membership_literals_of(node: Formula) -> frozenset[tuple[str, str]]:
    """Return the ``(variable, canonical name)`` set-memberships a tree tests."""
    return frozenset(
        (atom.origin, atom.literal)
        for atom in collect_atoms(node)
        if atom.kind == AXIS_SET
    )


def map_leaves(node: Formula, replace: Callable[[AtomLeaf], Formula]) -> Formula:
    """Substitute predicates and fold the resulting boolean tree."""
    if isinstance(node, BoolConst):
        return node
    if isinstance(node, AtomLeaf):
        return replace(node)
    if isinstance(node, NotNode):
        return make_not(map_leaves(node.child, replace))
    if isinstance(node, AndNode):
        return make_and(map_leaves(child, replace) for child in node.children)
    return make_or(map_leaves(child, replace) for child in node.children)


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
    return map_leaves(node, _cpython_version_leaf)


def substitute_values(node: Formula, lookup: Callable[[Atom], bool | None]) -> Formula:
    """Keep predicates whose truth is unknown and substitute the rest."""

    def replace(leaf: AtomLeaf) -> Formula:
        value = lookup(leaf.atom)
        if value is None:
            return leaf
        return TRUE if value else FALSE

    return map_leaves(node, replace)
