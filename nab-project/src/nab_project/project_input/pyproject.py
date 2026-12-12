"""Read dependency declarations from a parsed pyproject.toml."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_provider.requirements.expand",
    "nab_provider.requirements.project",
    "packaging.utils",
)

from typing import TYPE_CHECKING

from packaging.utils import canonicalize_name

from nab_provider.requirements.expand import expand_project_requirements
from nab_provider.requirements.project import (
    InvalidProjectRequirementError,
    parse_requirements,
    require_string_list,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from packaging.requirements import Requirement

__all__ = [
    "InvalidProjectTableError",
    "MissingProjectTableError",
    "build_system_requires",
    "dependency_groups",
    "expand_group_extras",
    "is_group_extra_reference",
    "project_dependencies",
    "project_dynamic_fields",
    "project_name",
    "project_optional_dependencies",
]


class InvalidProjectTableError(TypeError):
    """A pyproject.toml field declared as a table contains another type."""


class MissingProjectTableError(KeyError):
    """The root project file has no ``[project]`` table."""


def _project_table(document: Mapping[str, object]) -> Mapping[str, object]:
    """Return the ``[project]`` table of an already-parsed pyproject.

    An absent ``[project]`` reads as an empty mapping (a workspace-root
    pyproject without its own distribution).  One that is not a table raises
    :class:`InvalidProjectTableError`.
    """
    project = document.get("project", {})
    if not isinstance(project, dict):
        msg = f"[project] must be a table, got {type(project).__name__}"
        raise InvalidProjectTableError(msg)
    return project


def _dynamic_fields(project: Mapping[str, object]) -> list[str]:
    return require_string_list(project.get("dynamic", []), "[project].dynamic")


def project_dynamic_fields(document: Mapping[str, object]) -> list[str]:
    """Return the fields the project's build backend may supply or extend."""
    return _dynamic_fields(_project_table(document))


def project_dependencies(document: Mapping[str, object]) -> list[Requirement]:
    """Read [project].dependencies from a parsed pyproject.

    PEP 621 makes the key optional, so an absent ``dependencies`` reads as an
    empty list. A missing ``[project]`` raises :class:`MissingProjectTableError`;
    one that is not a table raises :class:`InvalidProjectTableError`. A malformed
    dependency or a dynamic list raises :class:`InvalidProjectRequirementError`.
    """
    project_key = "project"
    if project_key not in document:
        raise MissingProjectTableError(project_key)

    project = _project_table(document)
    source = "[project].dependencies"
    if "dependencies" in _dynamic_fields(project):
        msg = (
            "[project].dependencies is declared dynamic. The build backend may add "
            "requirements beyond those listed in pyproject.toml."
        )
        raise InvalidProjectRequirementError(msg)

    dep_strings = require_string_list(project.get("dependencies", []), source)
    return parse_requirements(dep_strings, source)


def build_system_requires(
    document: Mapping[str, object], path: Path
) -> list[Requirement]:
    """Read [build-system].requires from a parsed pyproject (PEP 518).

    ``path`` names the file in the errors.  There is no fallback to the PEP
    517 default backend: pinning an implied ``setuptools`` would lock a build
    requirement the project never asked for.  An absent ``[build-system]`` and
    a table without the mandatory ``requires`` key both raise
    :class:`InvalidProjectRequirementError`; a ``[build-system]`` that is not
    a table raises :class:`InvalidProjectTableError`.

    Only the static list is read; what ``get_requires_for_build_wheel`` adds is
    known only once the backend runs.
    """
    if "build-system" not in document:
        msg = (
            f"{path} declares no [build-system], so it has no build"
            " requirements to lock"
        )
        raise InvalidProjectRequirementError(msg)

    table = document["build-system"]
    if not isinstance(table, dict):
        msg = f"[build-system] must be a table, got {type(table).__name__}"
        raise InvalidProjectTableError(msg)

    source = "[build-system].requires"
    if "requires" not in table:
        msg = f"{source} is required by PEP 518 and {path} does not declare it"
        raise InvalidProjectRequirementError(msg)

    return parse_requirements(require_string_list(table["requires"], source), source)


def project_name(document: Mapping[str, object]) -> str | None:
    """Read [project].name from a parsed pyproject.

    ``None`` when the file has no ``[project]`` table or no ``name`` key (a
    workspace-root pyproject without its own distribution).
    """
    name = _project_table(document).get("name")
    return name if isinstance(name, str) else None


def project_optional_dependencies(
    document: Mapping[str, object],
    *,
    require_static: bool = True,
) -> Mapping[str, object]:
    """Read [project.optional-dependencies] from a parsed pyproject.

    The table contains raw TOML values. The provider checks the requirement
    lists when expanding extras. An absent table reads as an empty dict.
    """
    project = _project_table(document)
    if require_static and "optional-dependencies" in _dynamic_fields(project):
        msg = (
            "[project.optional-dependencies] is declared dynamic. The build backend "
            "may add extras or dependencies beyond those listed in pyproject.toml."
        )
        raise InvalidProjectRequirementError(msg)

    raw = project.get("optional-dependencies", {})
    if not isinstance(raw, dict):
        msg = (
            f"[project.optional-dependencies] must be a table, got {type(raw).__name__}"
        )
        raise InvalidProjectTableError(msg)
    return raw


def dependency_groups(document: Mapping[str, object]) -> Mapping[str, object]:
    """Read [dependency-groups] from a parsed pyproject (PEP 735).

    Group bodies are validated when selected. An absent table reads as an empty dict.
    """
    raw = document.get("dependency-groups", {})
    if not isinstance(raw, dict):
        msg = f"[dependency-groups] must be a table, got {type(raw).__name__}"
        raise InvalidProjectTableError(msg)
    return raw


def is_group_extra_reference(requirement: Requirement, name: str | None) -> bool:
    """Identify an unqualified dependency on the current project's extras."""
    return (
        name is not None
        and bool(requirement.extras)
        and not requirement.specifier
        and requirement.url is None
        and canonicalize_name(requirement.name) == canonicalize_name(name)
    )


def expand_group_extras(
    requirements: Sequence[Requirement],
    name: str | None,
    optional: Mapping[str, object] | None,
) -> list[Requirement]:
    """Resolve unqualified references to the current project's extras locally."""
    expanded = []
    for requirement in requirements:
        if name is not None and is_group_extra_reference(requirement, name):
            expanded.extend(
                expand_project_requirements([requirement], {name: optional})
            )
        else:
            expanded.append(requirement)
    return expanded
