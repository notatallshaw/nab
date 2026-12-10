"""Python version rules for target declarations and Requires-Python."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_markersets.python_versions",
    "packaging.specifiers",
    "packaging.version",
)

from typing import TYPE_CHECKING

from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion, Version

from nab_markersets.python_versions import validate_python_version

if TYPE_CHECKING:
    from collections.abc import Mapping

    from packaging.specifiers import Specifier

__all__ = [
    "apply_python_axis_overlay",
    "names_a_micro",
    "python_axis_environment",
]


# PEP 508 ``python_version`` is the ``major.minor`` pair;
# ``python_full_version`` is the full ``major.minor.micro`` release.
PYTHON_VERSION_PARTS = 2
PYTHON_FULL_VERSION_PARTS = 3


def python_axis_environment(python_version: str) -> dict[str, str]:
    """Map an explicit Python version to its PEP 508 marker keys.

    ``python_version`` is padded to two components and
    ``python_full_version`` to three so patch-precision markers evaluate
    the same here as in the universal matrix. Raises ``InvalidVersion``
    if the input is not a supported Python version.
    """
    try:
        validate_python_version(python_version)
        parsed = Version(python_version)
    except InvalidVersion as exc:
        msg = f"python_version {python_version!r} is not a valid version: {exc}"
        raise InvalidVersion(msg) from exc
    release = parsed.release
    minor = ".".join(str(part) for part in (*release, 0)[:PYTHON_VERSION_PARTS])
    if len(release) >= PYTHON_FULL_VERSION_PARTS:
        full = python_version
    else:
        # Qualifiers live outside the release tuple.
        padded = ".".join(
            str(part) for part in (*release, 0, 0)[:PYTHON_FULL_VERSION_PARTS]
        )
        suffix = str(parsed)[len(parsed.base_version) :]
        full = f"{padded}{suffix}"
    return {"python_version": minor, "python_full_version": full}


def apply_python_axis_overlay(
    environment: dict[str, str], overlay: Mapping[str, str]
) -> None:
    """Merge ``overlay`` into ``environment``, keeping the python axis in sync.

    When the overlay moves only ``python_version`` (or only
    ``python_full_version``) the untouched key would keep the host patch
    level and the two would describe different interpreters. Re-derive both
    from whichever axis key the overlay supplies (``python_full_version``
    wins when both are present), so an overlay of ``python_version`` ``3.8``
    yields ``python_full_version`` ``3.8.0`` like the universal matrix.

    Changing the language version on CPython, or switching to CPython, sets
    ``implementation_version`` to the resulting ``python_full_version``.
    Other implementations retain their previous implementation version. An
    explicit ``implementation_version`` always takes precedence. A patch-level
    ``python_version`` such as ``3.10.5`` normalizes to major.minor.
    """
    source = overlay.get("python_full_version", overlay.get("python_version"))
    axis = python_axis_environment(source) if source is not None else None
    previous_implementation = environment.get("implementation_name")
    environment.update(overlay)

    if axis is not None:
        environment.update(axis)
    elif environment.get("implementation_name") == previous_implementation:
        return

    # The selected implementation decides whether its version follows Python.
    if (
        environment.get("implementation_name") == "cpython"
        and "implementation_version" not in overlay
        and "python_full_version" in environment
    ):
        environment["implementation_version"] = environment["python_full_version"]


def _language_minor(version: Version) -> str:
    """Return ``version`` as an epoch-preserving ``major.minor`` string.

    ``3.13.7`` and ``3.13rc1`` both give ``3.13``; a version written with
    only a major (``3``) gives ``3.0``.  The epoch survives because
    ``1!3.13`` and ``3.13`` name different languages.
    """
    release = version.release
    minor = release[1] if len(release) >= PYTHON_VERSION_PARTS else 0
    epoch = f"{version.epoch}!" if version.epoch else ""
    return f"{epoch}{release[0]}.{minor}"


def names_a_micro(version: Version) -> bool:
    """Whether ``version`` names a point inside a minor rather than the minor.

    ``3.13.7`` and ``3.13.0`` specify individual releases. ``3.13rc1``
    specifies a prerelease, while ``3.13`` and ``3`` specify a minor.
    """
    return (
        len(version.release) > PYTHON_VERSION_PARTS
        or version.pre is not None
        or version.post is not None
        or version.dev is not None
        or version.local is not None
    )


def _arbitrary_at_the_minor(raw: str) -> str:
    """Rewrite a ``===`` version, which names one interpreter build.

    A version PEP 440 cannot parse is kept as written.  ``===`` compares by
    string, so it goes on matching nothing.
    """
    try:
        named = Version(raw)
    except InvalidVersion:
        return f"==={raw}"
    return f"=={_language_minor(named)}"


def _prefix_at_the_minor(operator: str, raw: str) -> str | None:
    """Rewrite an ``==``/``!=`` prefix match to the minor its prefix names.

    ``== "3.*"`` carries no minor of its own and already matches whole
    major.minor values, so it is kept as written.  A prefix reaching past
    the minor names micros of it, so it reads like the point clause of the
    same operator: ``== "3.13.4.*"`` still admits 3.13, while
    ``!= "3.13.0.*"`` leaves the rest of the minor and drops.
    """
    prefix = Version(raw.removesuffix(".*"))
    if len(prefix.release) < PYTHON_VERSION_PARTS:
        return f"{operator}{raw}"
    if operator == "!=" and names_a_micro(prefix):
        return None
    return f"{operator}{_language_minor(prefix)}"


def _bound_at_the_minor(operator: str, version: Version, minor: str) -> str:
    """Rewrite an ordered clause to bound whole minors.

    A bound anywhere inside a minor still leaves micros of that minor on its
    admitted side, so ``> "3.13.9"`` becomes ``>= "3.13"``.  Only an upper
    bound at or below the minor's ``.0`` floor excludes the minor outright.
    """
    if operator in {">", ">="}:
        return f">={minor}"
    floor = Version(minor)
    admits_a_micro = version > floor if operator == "<" else version >= floor
    return f"<={minor}" if admits_a_micro else f"<{minor}"


def _language_level_clause(clause: Specifier) -> str | None:
    """Rewrite one ``Requires-Python`` clause to name language versions.

    Returns ``None`` for a clause that constrains only micros, which says
    nothing about any minor and so drops out of the set.
    """
    operator, raw = clause.operator, clause.version
    if operator == "===":
        return _arbitrary_at_the_minor(raw)
    if raw.endswith(".*"):
        return _prefix_at_the_minor(operator, raw)

    version = Version(raw)
    minor = _language_minor(version)
    if operator in {">", ">=", "<", "<="}:
        return _bound_at_the_minor(operator, version, minor)
    if operator == "!=":
        return None if names_a_micro(version) else f"!={minor}"

    # ~= "3.13.4" is >= "3.13.4", == "3.13.*": exactly the 3.13 minor.
    if operator == "~=" and len(version.release) > PYTHON_VERSION_PARTS:
        return f"=={minor}"

    # ~= "3.13" and == "3.13" already say what they mean about the minor.
    return f"{operator}{minor}"


def language_level(spec: SpecifierSet) -> SpecifierSet:
    """Reduce a ``Requires-Python`` specifier to language (major.minor) level.

    ``Requires-Python`` states which Python language a distribution runs on,
    so nab reads it at that granularity: ``>= "3.13.2"`` supports the 3.13
    language, and a micro segment neither adds a version nor takes one away.
    The result is compared against a target's ``python_version``, which is
    itself a bare ``major.minor``.

    A version no ``int()`` can hold raises :class:`ValueError` here, as
    comparing against the raw specifier does.
    """
    clauses = (_language_level_clause(clause) for clause in spec)
    return SpecifierSet(",".join(clause for clause in clauses if clause is not None))


def check_python_patch(minor: str, full: str) -> None:
    """Require a patch pin to identify an interpreter of the declared minor."""
    try:
        validate_python_version(minor, variable="python_version")
        validate_python_version(full)
        patch_minor = _language_minor(Version(full))
        declared_minor = _language_minor(Version(minor))
    except ValueError as exc:
        msg = f"python-patches expects version strings, got {minor!r}: {full!r}: {exc}"
        raise ValueError(msg) from exc

    if patch_minor != declared_minor:
        msg = f"python-patches value {full!r} is not a patch release of {minor!r}"
        raise ValueError(msg)
