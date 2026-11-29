"""Import dependency declarations without installing or executing their projects."""

from __future__ import annotations

import posixpath
import re
from functools import cache
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import urlsplit

from packaging.utils import canonicalize_name

from nab_index.archive_files import source_relative_path
from nab_provider.requirements_file import (
    expand_project_requirements,
    parse_requirements,
    require_string_list,
    resolve_groups_to_requirements,
)

from . import toml_io
from .pyproject_files import (
    build_system_requires,
    dependency_groups,
    project_dependencies,
    project_dynamic_fields,
    project_name,
    project_optional_dependencies,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping
    from pathlib import Path

    from packaging.requirements import Requirement

__all__ = [
    "DependencyDeclarations",
    "dependency_input_declarations",
    "dependency_input_requirements",
    "input_table",
]

# A hash inside a URL is part of the requirement.
_REQUIREMENT_COMMENT = re.compile(r"(?:^|\s)#")
_INCLUDE_DIRECTIVE = re.compile(
    r"^(?:(?P<long>--(?:requirement|constraint))(?:\s+|=|$)|(?P<short>-[rc])\s*)(?P<path>.*)$"
)


def input_table(value: object, where: str) -> dict[str, object]:
    """Validate a TOML table before interpreting its declarations."""
    if not toml_io.is_table(value):
        msg = f"{where} must be a table"
        raise ValueError(msg)
    return value


class _Project(NamedTuple):
    path: str
    extras: tuple[str, ...]
    groups: tuple[str, ...]
    dependencies: bool
    build_requirements: bool


def _projects(declaration: Mapping[str, object]) -> list[_Project]:
    """Parse independently selected dependency categories from source projects."""
    root = {
        key: value
        for key, value in declaration.items()
        if key not in {"projects", "requirements-files", "constraint-files"}
    }
    if "projects" in declaration:
        if root:
            msg = "choose root project requirements or list the selected projects"
            raise ValueError(msg)
        value = declaration["projects"]
    else:
        # A files-only import does not need a pyproject.toml.
        if not root and (
            "requirements-files" in declaration or "constraint-files" in declaration
        ):
            return []

        value = [root]

    if not isinstance(value, list):
        msg = "dependency input projects must be an array"
        raise TypeError(msg)
    result = []
    for entry in value:
        table = input_table(entry, "dependency input project")
        unknown = table.keys() - {
            "path",
            "extras",
            "groups",
            "dependencies",
            "build-requirements",
        }
        if unknown:
            msg = f"unknown dependency input project keys: {sorted(unknown)}"
            raise ValueError(msg)
        path = table.get("path", ".")
        if not isinstance(path, str):
            msg = "dependency input project path must be a string"
            raise TypeError(msg)
        extras = tuple(require_string_list(table.get("extras", []), "input extras"))
        groups = tuple(require_string_list(table.get("groups", []), "input groups"))
        build = table.get("build-requirements", False)
        # Selecting a category does not also select unrelated runtime requirements.
        dependencies = table.get("dependencies", not (extras or groups or build))
        if not isinstance(dependencies, bool) or not isinstance(build, bool):
            msg = "input dependencies and build-requirements must be booleans"
            raise TypeError(msg)
        result.append(
            _Project(
                source_relative_path(path),
                extras,
                groups,
                dependencies,
                build,
            )
        )
    return result


class _Include(NamedTuple):
    path: str
    constraint: bool


def _file_entries(
    path: str, read: Callable[[str], str]
) -> Iterator[Requirement | _Include]:
    """Yield requirements and relative include directives from one input."""
    for line in read(path).splitlines():
        text = _REQUIREMENT_COMMENT.split(line, maxsplit=1)[0].strip()
        if not text:
            continue

        include = _INCLUDE_DIRECTIVE.fullmatch(text)
        if include is None:
            yield from parse_requirements([text], path)
            continue

        directive = include["long"] or include["short"]
        relative = include["path"].strip()
        if not relative:
            msg = f"{path}: {directive} needs a file name"
            raise ValueError(msg)

        relative = posixpath.normpath(str(PurePosixPath(path).parent / relative))
        yield _Include(
            source_relative_path(relative), directive in {"-c", "--constraint"}
        )


def _requirements_files(
    paths: Iterable[_Include], read: Callable[[str], str]
) -> Iterator[tuple[Requirement, bool]]:
    """Read each file once and keep a bound separate from an install request."""
    read_once = cache(read)
    completed: set[_Include] = set()
    for root in paths:
        if root in completed:
            continue

        # Each directive specifies how its file is read, even inside a -c file.
        # Keep parent iterators so the line after an include is still visited.
        active = {root.path: (root.constraint, _file_entries(root.path, read_once))}
        while active:
            path = next(reversed(active))
            constraint, entries = active[path]
            entry = next(entries, None)
            if entry is None:
                active.popitem()
                completed.add(_Include(path, constraint))
            elif not isinstance(entry, _Include):
                yield entry, constraint
            elif entry.path in active:
                msg = f"cyclic requirements file include: {(*active, entry.path)}"
                raise ValueError(msg)
            elif entry not in completed:
                active[entry.path] = (
                    entry.constraint,
                    _file_entries(entry.path, read_once),
                )


def _provided_project(
    document: Mapping[str, object],
    path: str,
    optional: dict[str, Mapping[str, object] | None],
) -> str:
    """Record extras only for a project the caller supplies separately."""
    name = project_name(document)
    if name is None:
        msg = f"{path} must declare its project name"
        raise ValueError(msg)
    name = canonicalize_name(name)
    if name in optional:
        msg = f"duplicate imported project {name!r}"
        raise ValueError(msg)
    # A different input can request this project's extras later.
    if "optional-dependencies" in project_dynamic_fields(document):
        optional[name] = None
    else:
        optional[name] = project_optional_dependencies(document, require_static=False)
    return name


class DependencyDeclarations(NamedTuple):
    """Selected roots and the constraints that apply if their packages are reached."""

    requirements: tuple[str, ...]
    constraints: tuple[str, ...]


def dependency_input_declarations(
    declaration: Mapping[str, object],
    read: Callable[[str], str],
    *,
    root: Path,
) -> DependencyDeclarations:
    """Read selected dependency declarations from source projects.

    ``read`` binds one local tree or hash-verified source archive. Configuration
    from imported projects is ignored; selected dynamic dependencies are refused.
    """
    projects = _projects(declaration)
    optional: dict[str, Mapping[str, object] | None] = {}
    roots: list[Requirement] = []
    for project in projects:
        path = str(PurePosixPath(project.path) / "pyproject.toml")
        document = toml_io.loads(read(path))
        if project.dependencies or project.extras:
            name = _provided_project(document, path, optional)
            if project.extras:
                roots.extend(
                    parse_requirements([f"{name}[{','.join(project.extras)}]"], path)
                )
        if project.dependencies:
            roots.extend(project_dependencies(document))
        if project.build_requirements:
            roots.extend(build_system_requires(document, root / path))
        roots.extend(
            resolve_groups_to_requirements(dependency_groups(document), project.groups)
        )

    files = [
        _Include(source_relative_path(path), constraint)
        for key, constraint in (
            ("requirements-files", False),
            ("constraint-files", True),
        )
        for path in require_string_list(declaration.get(key, []), f"input {key}")
    ]
    constraints: list[Requirement] = []
    for requirement, as_constraint in _requirements_files(files, read):
        if as_constraint:
            constraints.append(requirement)
        else:
            roots.append(requirement)

    result = expand_project_requirements(roots, optional)
    for requirement in (*result, *constraints):
        if requirement.url is not None and urlsplit(requirement.url).scheme in {
            "",
            "file",
        }:
            msg = (
                "dependency inputs cannot rebind local direct references; "
                "declare them as explicit project sources"
            )
            raise ValueError(msg)

    return DependencyDeclarations(
        tuple(sorted({str(req) for req in result})),
        tuple(sorted({str(req) for req in constraints})),
    )


def dependency_input_requirements(
    declaration: Mapping[str, object], read: Callable[[str], str], *, root: Path
) -> list[str]:
    """Read roots for callers that cannot apply imported constraints."""
    declarations = dependency_input_declarations(declaration, read, root=root)
    if declarations.constraints:
        msg = (
            "this input contains constraints. "
            "Use dependency_input_declarations to retain them."
        )
        raise ValueError(msg)

    return list(declarations.requirements)
