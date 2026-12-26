"""Construct bounded clause sets and factor membership predicates."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_markersets._algebra.formula",
    "nab_markersets._algebra.rendering",
    "nab_markersets._algebra.work",
    "nab_markersets.errors",
)

from typing import TYPE_CHECKING

from packaging._parser import Value, Variable

from ..errors import IntractableMarkerSet
from . import rendering, work
from .formula import (
    AXIS_SET,
    DOMAIN_REGISTRY,
    DOMAIN_SET,
    FALSE,
    MEMBERSHIP_OPERATORS,
    AndNode,
    AtomLeaf,
    BoolConst,
    OrNode,
    convert_syntax,
    make_and,
    make_or,
    parse,
    parse_syntax,
    syntax_comparisons,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from typing import TypeAlias

    from .formula import Atom, Formula, MarkerNode

    AtomKey: TypeAlias = tuple[str, str, str, bool, bool, str, str, bool]
    ClauseKey: TypeAlias = tuple[AtomKey, ...]


# Two clauses can share only atoms common to the whole disjunction.
_MIN_CLAUSES_FOR_SUBGROUP = 3


def atom_key(atom: Atom) -> AtomKey:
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


def clause_key(clause: frozenset[Atom]) -> ClauseKey:
    return tuple(atom_key(atom) for atom in sorted(clause, key=atom_key))


def _check_dnf_references(references: int, maximum: int) -> None:
    """Refuse an expanded clause allocation beyond its owned literal budget."""
    if references > maximum:
        msg = f"DNF literal references exceed max_literal_references={maximum}"
        raise IntractableMarkerSet(msg)


def to_clauses(
    node: Formula,
    max_cells: int,
    *,
    max_literal_references: int | None = None,
) -> list[frozenset[Atom]]:
    """Distribute a formula into a disjunction of atom-set clauses (DNF).

    Distributing AND over OR can multiply the number of clauses. Refuse
    products larger than ``max_cells`` before allocating them. A plain OR
    chain incurs no product. When supplied, ``max_literal_references``
    also bounds the expanded references to atoms.
    """
    if isinstance(node, AtomLeaf):
        if max_literal_references is not None:
            _check_dnf_references(1, max_literal_references)
        return [frozenset((node.atom,))]

    if isinstance(node, OrNode):
        clauses: list[frozenset[Atom]] = []
        references = 0
        for child in node.children:
            child_clauses = to_clauses(
                child, max_cells, max_literal_references=max_literal_references
            )
            if max_literal_references is not None:
                references += sum(map(len, child_clauses))
                _check_dnf_references(references, max_literal_references)

            clauses.extend(child_clauses)
        return clauses

    if isinstance(node, AndNode):
        return _distribute_and(node, max_cells, max_literal_references)
    if isinstance(node, BoolConst):
        return [frozenset()] if node.value else []

    return to_clauses(
        rendering.complement(node.child),
        max_cells,
        max_literal_references=max_literal_references,
    )


def _distribute_and(
    node: AndNode, max_cells: int, max_literal_references: int | None
) -> list[frozenset[Atom]]:
    """Combine one child at a time, checking the product before each allocation."""
    product: list[frozenset[Atom]] = [frozenset()]
    for child in node.children:
        child_clauses = to_clauses(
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


def clause_formula(clause: Iterable[Atom]) -> Formula:
    """Build a clause in the stable atom order used by decision keys."""
    return make_and(AtomLeaf(atom) for atom in sorted(clause, key=atom_key))


def disjunction(clauses: Iterable[frozenset[Atom]]) -> Formula:
    return make_or(clause_formula(clause) for clause in clauses)


def dedupe_clauses(clauses: list[frozenset[Atom]]) -> list[frozenset[Atom]]:
    seen: set[frozenset[Atom]] = set()
    out: list[frozenset[Atom]] = []
    for clause in clauses:
        if clause not in seen:
            seen.add(clause)
            out.append(clause)
    return out


def canonical_clauses(clauses: list[frozenset[Atom]]) -> tuple[ClauseKey, ...]:
    return tuple(sorted(clause_key(clause) for clause in clauses))


def _common_atoms(clauses: Sequence[frozenset[Atom]]) -> frozenset[Atom]:
    """Intersect the atoms in a nonempty disjunction."""
    first, *others = clauses
    return first.intersection(*others)


def factor_clauses(clauses: Sequence[frozenset[Atom]]) -> Formula:
    """Factor shared atoms and render the clauses in stable order."""
    if not clauses:
        return FALSE

    if len(clauses) >= _MIN_CLAUSES_FOR_SUBGROUP:
        return _factor_repeated_atoms(clauses)

    common = _common_atoms(clauses)
    residual = sorted((clause - common for clause in clauses), key=clause_key)
    lead = [AtomLeaf(atom) for atom in sorted(common, key=atom_key)]
    return make_and([*lead, disjunction(residual)])


def _membership_clauses(node: Formula) -> list[frozenset[Atom]] | None:
    """Read a single set variable's DNF without distributing any terms."""
    terms = node.children if isinstance(node, OrNode) else (node,)
    variable: str | None = None
    clauses = []
    for term in terms:
        children = term.children if isinstance(term, AndNode) else (term,)
        work.charge_work(len(children))
        atoms = []
        for child in children:
            if not isinstance(child, AtomLeaf) or child.atom.kind != AXIS_SET:
                return None

            atom = child.atom
            if variable is None:
                variable = atom.origin
            elif variable != atom.origin:
                return None

            atoms.append(rendering.canonical_marker_atom(atom))
        clauses.append(frozenset(atoms))
    return clauses


def _factor_repeated_atoms(clauses: Sequence[frozenset[Atom]]) -> Formula:
    """Factor predicates shared by a subset of clauses without distributing them."""
    if not clauses:
        return FALSE

    # Price repeated scans and ordering before allocating recursive partitions.
    work.charge_work(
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
        return clause_formula(common)

    counts: dict[Atom, int] = {}
    for clause in residual:
        for atom in clause:
            counts[atom] = counts.get(atom, 0) + 1

    # A stable tiebreak keeps serialization independent of set iteration order.
    pivot = max(counts, key=lambda atom: (counts[atom], atom_key(atom)))
    if counts[pivot] == 1:
        tail = disjunction(sorted(residual, key=clause_key))
    else:
        with_pivot = [clause - {pivot} for clause in residual if pivot in clause]
        without_pivot = [clause for clause in residual if pivot not in clause]
        tail = make_or(
            (
                make_and((AtomLeaf(pivot), _factor_repeated_atoms(with_pivot))),
                _factor_repeated_atoms(without_pivot),
            )
        )

    return make_and((clause_formula(common), tail))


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
    work.charge_formula_work(rebuilt)

    # A shorter serialized marker can still expand into a larger DNF.
    expanded = to_clauses(
        rebuilt,
        len(clauses),
        max_literal_references=sum(map(len, clauses)),
    )
    roundtrip = _membership_clauses(disjunction(expanded))
    return roundtrip is not None and set(roundtrip) == set(clauses)


def _factor_membership_text(text: str) -> str:
    """Admit raw syntax, then accept only a shorter certified factorization."""
    work.charge_work(len(text))
    parsed = parse_syntax(text)
    if parsed is None or not _membership_syntax_supported(parsed):
        return text

    # Normalization may discard unsupported predicates, so admission comes first.
    source = convert_syntax(parsed)
    work.charge_formula_work(source)
    clauses = _membership_clauses(source)
    if clauses is None:
        return text

    candidate = _factor_repeated_atoms(clauses)
    work.charge_formula_work(candidate)
    rendered = rendering.serialize(candidate)
    if len(rendered.encode()) >= len(text.encode()):
        return text

    return rendered if _membership_roundtrip_matches(rendered, clauses) else text


def factor_membership_marker(text: str, max_work: int) -> str:
    """Share the caller's work budget or restore a budget owned by this call."""
    # Even short markers refused at syntax admission use this entry point.
    if work.meter.remaining is not None:
        return _factor_membership_text(text)

    work.meter.remaining = max_work
    try:
        return _factor_membership_text(text)
    finally:
        work.meter.remaining = None
