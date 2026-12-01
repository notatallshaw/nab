"""Read a project's declarations off disk.

These readers parse TOML, so they sit here rather than beside the pure
requirement algebra in :mod:`nab_provider.requirements_file`.

Every table has a reader named for it, taking an already-parsed document
(``build_system_requires`` also takes the path, which names the file in its
errors), and a ``read_pyproject_*`` wrapper that parses the file for it.  A
caller reading several tables of one file parses it once and passes the
document to each, since a wrapper per table parses the file per table.
"""

from __future__ import annotations

__lazy_modules__ = (
    "nab_project",
    "nab_provider.requirements_file",
    "packaging.utils",
)

from typing import TYPE_CHECKING

from packaging.utils import canonicalize_name

from nab_provider.requirements_file import (
    InvalidProjectRequirementError,
    InvalidProjectTableError,
    expand_project_requirements,
    parse_requirements,
    require_string_list,
)

from . import toml_io

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from packaging.requirements import Requirement

__all__ = [
    "MissingProjectTableError",
    "build_system_requires",
    "dependency_groups",
    "expand_group_extras",
    "is_group_extra_reference",
    "project_dependencies",
    "project_dynamic_fields",
    "project_name",
    "project_optional_dependencies",
    "read_pyproject_build_requires",
    "read_pyproject_dependencies",
    "read_pyproject_groups",
    "read_pyproject_name",
    "read_pyproject_optional_dependencies",
]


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


def project_dynamic_fields(document: Mapping[str, object]) -> list[str]:
    """Return the fields the project's build backend may supply or extend."""
    return require_string_list(
        _project_table(document).get("dynamic", []), "[project].dynamic"
    )


def project_dependencies(document: Mapping[str, object]) -> list[Requirement]:
    """Read [project].dependencies from a parsed pyproject.

    PEP 621 makes the key optional, so an absent ``dependencies`` reads as an
    empty list. A missing ``[project]`` raises :class:`MissingProjectTableError`;
    one that is not a table raises :class:`InvalidProjectTableError`. A malformed
    dependency or a dynamic list raises :class:`InvalidProjectRequirementError`.
    """
    try:
        project = document["project"]
    except KeyError as exc:
        raise MissingProjectTableError(*exc.args) from exc
    if not isinstance(project, dict):
        msg = f"[project] must be a table, got {type(project).__name__}"
        raise InvalidProjectTableError(msg)

    source = "[project].dependencies"
    if "dependencies" in project_dynamic_fields(document):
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
    if require_static and "optional-dependencies" in project_dynamic_fields(document):
        msg = (
            "[project.optional-dependencies] is declared dynamic. The build backend "
            "may add extras or dependencies beyond those listed in pyproject.toml."
        )
        raise InvalidProjectRequirementError(msg)

    raw = _project_table(document).get("optional-dependencies", {})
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


def read_pyproject_dependencies(path: Path) -> list[Requirement]:
    """Parse ``path`` and read [project].dependencies from it."""
    return project_dependencies(toml_io.load_path(path))


def read_pyproject_build_requires(path: Path) -> list[Requirement]:
    """Parse ``path`` and read [build-system].requires from it."""
    return build_system_requires(toml_io.load_path(path), path)


def read_pyproject_name(path: Path) -> str | None:
    """Parse ``path`` and read [project].name from it."""
    return project_name(toml_io.load_path(path))


def read_pyproject_optional_dependencies(path: Path) -> Mapping[str, object]:
    """Parse ``path`` and read [project.optional-dependencies] from it."""
    return project_optional_dependencies(toml_io.load_path(path))


def read_pyproject_groups(path: Path) -> Mapping[str, object]:
    """Parse ``path`` and read [dependency-groups] from it."""
    return dependency_groups(toml_io.load_path(path))
