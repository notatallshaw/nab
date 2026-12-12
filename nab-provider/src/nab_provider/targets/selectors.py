"""Describe the target environment and marker bounds recorded in locks."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_markersets.markersets",
    "nab_provider.targets.boundaries",
    "packaging.version",
)

from bisect import bisect_right
from functools import lru_cache
from typing import TYPE_CHECKING

from packaging.markers import Marker
from packaging.version import Version

from nab_markersets.markersets import variable_names

from ..requirements.pep508 import MARKER_COMPARISON
from .boundaries import (
    NonIntervalMarkerError,
    clause_parts,
    minor_version_boundaries,
    patch_bounds,
    scanned_version_variables,
    slice_bounds,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from .model import ResolveTarget

__all__ = [
    "PEP508_MARKER_VARIABLES",
    "UNBOUNDABLE_MARKER_VARIABLES",
    "declared_range_marker",
    "environment_declaration",
    "marker_variables",
    "unboundable_variables",
]


# Every environment variable PEP 508 defines.  A lock declares the target's
# value for each one the resolve consulted, so the set has to be the spec's.
PEP508_MARKER_VARIABLES: frozenset[str] = frozenset(
    {
        "implementation_name",
        "implementation_version",
        "os_name",
        "platform_machine",
        "platform_python_implementation",
        "platform_release",
        "platform_system",
        "platform_version",
        "python_full_version",
        "python_version",
        "sys_platform",
    }
)

# ``platform_release`` and ``platform_version`` name one machine's kernel
# build (``6.18.33-microsoft-standard-WSL2``), so a lock cannot bound them:
# declaring the resolving machine's value would refuse every other machine,
# and omitting it leaves the axis open.  A marker that consults one is
# reported to the user rather than declared.
UNBOUNDABLE_MARKER_VARIABLES: frozenset[str] = frozenset(
    {"platform_release", "platform_version"}
)


def unboundable_variables(target: ResolveTarget) -> frozenset[str]:
    """Return the variables the lock cannot bound for ``target``.

    Always the kernel axes.  On a non-CPython target ``implementation_version``
    joins them: :func:`declared_environment` sets it to the target's Python
    level, but a released PyPy reports its own release (7.3.x) there, so a
    clause bounded on the synthetic value would refuse the very interpreter
    the lock was resolved for.  CPython's ``implementation_version`` is its
    Python micro, so it stays declarable by constraint.
    """
    if target.implementation == "cpython":
        return UNBOUNDABLE_MARKER_VARIABLES
    return UNBOUNDABLE_MARKER_VARIABLES | {"implementation_version"}


# Declared whether or not a marker consults them: these are the axes the
# package set was chosen for, so a lock that leaves them open is one any
# environment would accept.
_ALWAYS_DECLARED: tuple[str, ...] = (
    "python_version",
    "sys_platform",
    "platform_machine",
)

# A minor interval uses its slice bounds for these axes. An explicit patch
# target uses its full version for both on CPython.
_BY_CONSTRAINT = ("python_full_version", "implementation_version")


@lru_cache(maxsize=8192)
def marker_variables(marker_text: str) -> frozenset[str]:
    """Return the PEP 508 environment variables ``marker_text`` names.

    Parses the marker and reads the variables its operands name, keeping
    only the PEP 508 environment variables: the set variables ``extra`` /
    ``extras`` / ``dependency_groups`` are not lock-environment axes (a lock
    cannot pin them), so they drop out.  A quoted name on the right of a
    variable comparison (``sys_platform == "python_version"``) is a value the
    marker compares against, not a variable it reads, and is not returned; but
    packaging reads the right operand of a literal-only comparison
    (``"3.9" == "python_version"``) as an environment key, so that name is
    returned.  The result is an
    over-approximation of semantic support: a tautology such as
    ``python_version >= "0"`` still reports ``python_version``.
    Over-declaring narrows the lock, which is the safe direction to be
    wrong in.

    Every call site passes a serialised :class:`Marker`; an input that is not
    a valid marker raises :class:`InvalidMarker`.

    Memoised on the text, which a matrix lock asks for again on every
    target.  The keys are marker texts out of resolved metadata, so the
    distinct texts one resolve sees stay well short of ``maxsize``.
    """
    return variable_names(marker_text) & PEP508_MARKER_VARIABLES


def environment_declaration(target: ResolveTarget, consulted: Iterable[Marker]) -> str:
    """Render the PEP 751 ``environments`` marker for ``target``.

    Declares :data:`_ALWAYS_DECLARED`, ``implementation_name`` when the
    target names a non-default interpreter (see
    :attr:`ResolveTarget.declares_implementation`), and every variable the
    ``consulted`` markers named.  The resolve dropped every dependency whose
    marker was False here, so a lock that let an installer answer one of
    those variables differently would miss deps; the declaration refuses it.

    Most variables are declared by value (a ``platform_system`` marker pins
    the OS). An explicit patch target declares its full version. A minor target
    uses its :attr:`~ResolveTarget.micro_clauses` when a consulted marker splits
    the minor, or a plain ``python_version`` row when unsplit. A host target
    declares the interval containing its interpreter when one exists. On CPython a
    consulted ``implementation_version`` uses the same bounds.

    The variables :func:`unboundable_variables` names are dropped: the kernel
    axes always, and ``implementation_version`` on a non-CPython target (its
    value there represents the Python language level). An installer may miss
    dependencies whose markers check one of these axes.
    """
    texts = sorted({str(marker) for marker in consulted})
    variables: set[str] = set()
    for text in texts:
        variables |= marker_variables(text)

    always = list(_ALWAYS_DECLARED)
    if target.declares_implementation:
        always.append("implementation_name")
    by_value = variables - set(always) - unboundable_variables(target)
    names = [*always, *sorted(by_value - set(_BY_CONSTRAINT))]

    clauses = [f'{name} == "{target.marker_env[name]}"' for name in names]

    bounds = target.micro_clauses
    consulted_version = not by_value.isdisjoint(_BY_CONSTRAINT)
    if target.concrete_micro:
        bounds = patch_bounds(target, exclude_local_builds=consulted_version)
    elif target.host_faithful and consulted_version:
        bounds = _host_patch_bounds(target, texts)
    clauses.extend(bounds)
    if "implementation_version" in variables and target.implementation == "cpython":
        clauses.extend(
            clause.replace("python_full_version", "implementation_version")
            for clause in bounds
        )
    if consulted_version and (target.concrete_micro or target.host_faithful):
        lexical = _version_membership_bounds(target, texts)
        clauses.extend(sorted(lexical.difference(clauses)))
    return " and ".join(clauses)


def _version_membership_bounds(target: ResolveTarget, texts: Sequence[str]) -> set[str]:
    """Require the installer's version text to give the same membership answers."""
    variables = scanned_version_variables(target)
    bounds: set[str] = set()
    for text in texts:
        if " in " not in text:
            continue
        for atom in MARKER_COMPARISON.finditer(text):
            lhs, op, rhs = clause_parts(atom)
            if op not in {"in", "not in"}:
                continue
            if lhs.startswith(('"', "'")):
                # Packaging reads the right operand as an environment key here.
                rhs = rhs.strip("\"'")
                variable = rhs
            else:
                variable = lhs
            if variable not in variables:
                continue

            test = Marker(f"{lhs} in {rhs}")
            membership = "in" if test.evaluate_prepared(target.marker_env) else "not in"
            bounds.add(f"{lhs} {membership} {rhs}")
    return bounds


def _host_patch_bounds(target: ResolveTarget, texts: Sequence[str]) -> tuple[str, ...]:
    """Find the host interval or pin its build when the comparison requires it."""
    try:
        points = sorted(minor_version_boundaries(target, texts).versions)
    except NonIntervalMarkerError:
        return patch_bounds(target, exclude_local_builds=True)

    if not points:
        return ()

    floor = Version(f"{target.python_version}.0.dev0")
    index = bisect_right(points, Version(target.python_full_version))
    low = points[index - 1] if index else floor
    high = points[index] if index < len(points) else None
    return slice_bounds(low, high, floor)


def declared_range_marker(target: ResolveTarget) -> str:
    """Render the environment a target resolved for, on its whole declared range.

    Pins every boundable environment axis to the target's value. A minor
    interval leaves the micro release open, so python_version pins the whole
    minor; a whole target (host, or a python-patches micro pin) adds the
    concrete python_full_version it resolved at.
    """
    skip = UNBOUNDABLE_MARKER_VARIABLES | set(_BY_CONSTRAINT)
    clauses = [
        f'{name} == "{value}"'
        for name, value in sorted(target.marker_env.items())
        if name not in skip
    ]
    if not target.is_minor_interval:
        clauses.append(f'python_full_version == "{target.python_full_version}"')
    return " and ".join(clauses)
