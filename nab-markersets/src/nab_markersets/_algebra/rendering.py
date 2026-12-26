"""Render marker formulas, including complements that the syntax can express."""

from __future__ import annotations

__lazy_modules__ = ("nab_markersets.errors",)

from typing import TYPE_CHECKING

from packaging.specifiers import InvalidSpecifier, Specifier

from ..errors import UnserializableMarkerSet
from .formula import (
    AXIS_CONTAINS,
    AXIS_SET,
    FALSE,
    TRUE,
    AndNode,
    AtomLeaf,
    BoolConst,
    NotNode,
    OrNode,
    compares_versions,
    make_and,
    make_or,
    requires_versions,
)

if TYPE_CHECKING:
    from .formula import Atom, Formula


def _builds_specifier(op: str, literal: str) -> bool:
    try:
        Specifier(f"{op}{literal}")
    except InvalidSpecifier:
        return False
    return True


def _complement_version(atom: Atom, op: str, var: str) -> Formula:
    """Return the negation of a version atom, or refuse when nothing spells it."""
    # Excluded middle holds for an unswapped ==/!= on a pure-version axis alone.
    # An ordered comparison has the prerelease hole, a twin may hold a
    # non-version, and a swapped literal is the specifier bound.
    if op in ("==", "!=") and requires_versions(var) and not atom.swapped:
        return AtomLeaf(atom.replaced(op="!=" if op == "==" else "=="))

    msg = f"no marker string spells the complement of {_render_atom(atom)}"
    raise UnserializableMarkerSet(msg)


def _flip_string_op(atom: Atom, flipped: str) -> Formula:
    """Return ``atom`` under ``flipped``, refusing if that leaves the string table.

    The atom reaches the string table only while its literal builds no specifier
    under its own operator, and an equality specifier accepts a wildcard and a
    local version where an ordered one does not, so the flipped atom can
    dispatch as a version and denote something else.
    """
    if compares_versions(atom.variable) and _builds_specifier(flipped, atom.literal):
        msg = f"no marker string spells the complement of {_render_atom(atom)}"
        raise UnserializableMarkerSet(msg)
    return AtomLeaf(atom.replaced(op=flipped))


def _complement_string(atom: Atom, op: str) -> Formula:
    """Complement an atom packaging reads through the string operator table.

    That table folds ``<`` and ``>`` to false and ``<=`` and ``>=`` to equality,
    so no ordered comparison complements to another ordered comparison.

    A swapped atom on a version-dispatch variable does not reach the table at
    all: packaging builds its specifier from the environment value, so the atom
    compares as a version wherever that value parses as one, and the table's
    reading holds only on the rest.
    """
    if atom.swapped and compares_versions(atom.variable):
        msg = f"no marker string spells the complement of {_render_atom(atom)}"
        raise UnserializableMarkerSet(msg)
    if op in ("==", ">=", "<="):
        return _flip_string_op(atom, "!=")
    if op == "!=":
        return _flip_string_op(atom, "==")
    if op == "in":
        return _flip_string_op(atom, "not in")
    if op == "not in":
        return _flip_string_op(atom, "in")

    # Only < and > are left, and the table reads both as false.
    return TRUE


def _complement_leaf(atom: Atom) -> Formula:
    if atom.kind in (AXIS_SET, AXIS_CONTAINS):
        return AtomLeaf(atom.replaced(positive=not atom.positive))

    op, var = atom.op, atom.variable
    if compares_versions(var) and _builds_specifier(op, atom.literal):
        return _complement_version(atom, op, var)
    return _complement_string(atom, op)


def to_nnf(node: Formula) -> Formula:
    """Push complements down to the leaves (negation normal form).

    A leaf and a constant are already in normal form. A tree can also normalise
    to a constant, because complementing an atom the string operator table
    folds to false yields one.
    """
    if isinstance(node, AndNode):
        return make_and(to_nnf(child) for child in node.children)
    if isinstance(node, OrNode):
        return make_or(to_nnf(child) for child in node.children)
    if isinstance(node, NotNode):
        return complement(node.child)

    return node


def complement(node: Formula) -> Formula:
    """Negate a formula, reducing complements to individual atoms or constants."""
    if isinstance(node, AtomLeaf):
        return _complement_leaf(node.atom)
    if isinstance(node, AndNode):
        return make_or(complement(child) for child in node.children)
    if isinstance(node, OrNode):
        return make_and(complement(child) for child in node.children)
    if isinstance(node, NotNode):
        return to_nnf(node.child)

    return FALSE if node.value else TRUE


def _quote(literal: str) -> str:
    """Quote a literal for a marker string.

    A PEP 508 literal cannot contain its own delimiter.
    """
    if '"' not in literal:
        return f'"{literal}"'
    if "'" not in literal:
        return f"'{literal}'"

    # The grammar admits no literal holding both quote styles.
    msg = f"literal {literal!r} has no marker-string quoting"  # pragma: no cover
    raise UnserializableMarkerSet(msg)  # pragma: no cover


def _membership_operator(atom: Atom) -> str:
    """Choose the marker operator for a membership predicate."""
    if atom.kind == AXIS_SET and atom.origin == "extra":
        return "==" if atom.positive else "!="
    return "in" if atom.positive else "not in"


def canonical_marker_atom(atom: Atom) -> Atom:
    """Use the operator that rendering and reparsing the predicate requires."""
    if atom.kind not in (AXIS_SET, AXIS_CONTAINS):
        return atom

    op = _membership_operator(atom)
    return atom if atom.op == op else atom.replaced(op=op)


def _render_atom(atom: Atom) -> str:
    if atom.kind in (AXIS_SET, AXIS_CONTAINS):
        op = _membership_operator(atom)
        if atom.kind == AXIS_SET and atom.origin == "extra":
            return f"extra {op} {_quote(atom.literal)}"
        return f"{_quote(atom.literal)} {op} {atom.origin}"
    if atom.swapped:
        return f"{_quote(atom.literal)} {atom.op} {atom.origin}"
    return f"{atom.origin} {atom.op} {_quote(atom.literal)}"


def _paren(node: Formula) -> str:
    if isinstance(node, AtomLeaf):
        return _render_atom(node.atom)
    return f"({serialize(node)})"


def serialize(node: Formula) -> str:
    """Render a negation-normal-form tree to a marker string."""
    if isinstance(node, AtomLeaf):
        return _render_atom(node.atom)
    if isinstance(node, AndNode):
        return " and ".join(_paren(child) for child in node.children)
    if isinstance(node, OrNode):
        return " or ".join(_paren(child) for child in node.children)

    msg = "a bare constant has no marker-atom spelling"  # pragma: no cover
    raise RuntimeError(msg)  # pragma: no cover


def describe(node: Formula) -> str:
    """Describe a set using the same syntax as its original marker.

    Give a plain description when the set is constant or the tree cannot be
    rendered as marker text.
    """
    try:
        nnf = to_nnf(node)
        if isinstance(nnf, BoolConst):
            return "universe" if nnf.value else "empty"

        return serialize(nnf)
    except UnserializableMarkerSet:
        return "unrepresentable"
    except RecursionError:
        # Both normalization and rendering walk the tree recursively.
        return "too deeply nested"
