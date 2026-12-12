"""Read and evaluate the environment values used by marker formulas."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_markersets._algebra.formula",
    "nab_markersets.python_versions",
    "packaging.markers",
)

from enum import Enum, auto
from typing import TYPE_CHECKING, Final, overload

from packaging.markers import UndefinedEnvironmentName
from packaging.utils import canonicalize_name

from ..python_versions import validate_python_environment
from .formula import (
    AXIS_CONTAINS,
    AXIS_SET,
    AndNode,
    AtomLeaf,
    BoolConst,
    NotNode,
    collect_atoms,
    compares_versions,
    guard_version_digits,
    substitute_values,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from collections.abc import Set as AbstractSet
    from typing import Literal, TypeAlias

    from .formula import Atom, Formula

    MarkerValue: TypeAlias = "str | AbstractSet[str]"
    MarkerEnvironment: TypeAlias = "Mapping[str, MarkerValue]"


class _Missing(Enum):
    """A marker variable the caller left unspecified."""

    VALUE = auto()


MISSING: Final = _Missing.VALUE


def _repair_full_version(env: MarkerEnvironment) -> MarkerEnvironment:
    """Repair a legacy CPython full version with a bare local suffix."""
    full = env.get("python_full_version")
    if isinstance(full, str) and full.endswith("+"):
        return {**env, "python_full_version": f"{full}local"}
    return env


def _version_variable(env: MarkerEnvironment) -> str:
    """Read the full version when deriving a Python minor."""
    full_version = "python_full_version"
    return full_version if full_version in env else "python_version"


def prepare_environment(node: Formula, env: MarkerEnvironment) -> MarkerEnvironment:
    """Prepare values for evaluation or restriction and check version limits."""
    prepared = _repair_full_version(env)
    for atom in collect_atoms(node):
        if atom.kind == AXIS_SET or not compares_versions(atom.variable):
            continue

        key = _version_variable(prepared) if atom.derive_mm else atom.variable
        value = prepared.get(key, MISSING)
        if value is not MISSING:
            guard_version_digits((atom.literal, str(value)))

    validate_python_environment(prepared)
    return prepared


def _as_name_set(value: str | Iterable[str]) -> frozenset[str]:
    """Normalize a membership value, treating a non-empty string as one name."""
    if isinstance(value, str):
        return frozenset({canonicalize_name(value)}) if value else frozenset()
    return frozenset(canonicalize_name(name) for name in value)


@overload
def _evaluate_atom(
    atom: Atom, env: MarkerEnvironment, *, partial: Literal[False] = False
) -> bool: ...


@overload
def _evaluate_atom(
    atom: Atom, env: MarkerEnvironment, *, partial: Literal[True]
) -> bool | None: ...


def _evaluate_atom(
    atom: Atom, env: MarkerEnvironment, *, partial: bool = False
) -> bool | None:
    """Apply the atom with strict or partial environment lookup."""
    kind = atom.kind
    if kind == AXIS_SET:
        key = atom.origin
    else:
        key = _version_variable(env) if atom.derive_mm else atom.variable

    if partial:
        value = env.get(key, MISSING)
        if value is MISSING:
            return None
    else:
        try:
            value = env[key]
        except KeyError:
            raise UndefinedEnvironmentName(key) from None

    if kind == AXIS_SET:
        return atom.holds(_as_name_set(value))
    if kind == AXIS_CONTAINS:
        return atom.holds(atom.literal in value)
    return atom.holds(value)


def restrict_value(atom: Atom, env: MarkerEnvironment) -> bool | None:
    """Return the atom's truth, or None if its variable is absent."""
    return _evaluate_atom(atom, env, partial=True)


def restrict_tree(node: Formula, env: MarkerEnvironment) -> Formula:
    """Substitute the variables the environment provides."""
    return substitute_values(node, lambda atom: _evaluate_atom(atom, env, partial=True))


def evaluate_tree(node: Formula, env: MarkerEnvironment) -> bool:
    """Evaluate a formula against a full environment."""
    if isinstance(node, BoolConst):
        return node.value
    if isinstance(node, AtomLeaf):
        return _evaluate_atom(node.atom, env)
    if isinstance(node, NotNode):
        return not evaluate_tree(node.child, env)
    if isinstance(node, AndNode):
        return all(evaluate_tree(child, env) for child in node.children)
    return any(evaluate_tree(child, env) for child in node.children)
