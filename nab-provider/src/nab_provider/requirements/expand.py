"""Read dependencies and dependency groups from pyproject.toml files."""

from __future__ import annotations

__lazy_modules__ = (
    "collections",
    "collections.abc",
    "nab_markersets.markersets",
    "nab_provider.requirements.pep508",
    "nab_provider.requirements.project",
    "nab_provider.targets.markers",
    "packaging.errors",
    "packaging.specifiers",
    "packaging.utils",
)

from collections import deque
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from packaging.dependency_groups import DependencyGroupResolver
from packaging.errors import ExceptionGroup
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

from nab_markersets.markersets import (
    intersect_markers,
)

from ..targets.markers import (
    dependency_marker_holds,
    intractable_as_error,
    marker_set,
    marker_uses_extra,
)
from .pep508 import NESTED_MARKER_MESSAGE, parse_requirement
from .project import (
    InvalidProjectRequirementError,
    parse_project_requirement,
    parse_requirements,
    require_string_list,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import CodeType

    from packaging.markers import Marker
    from packaging.requirements import Requirement

__all__ = [
    "expand_extra_requirements",
    "expand_group_includes",
    "expand_project_requirements",
    "expand_self_extras",
    "iter_group_requirements",
    "resolve_groups_to_requirements",
    "self_extra_markers",
]

_GROUP_LOADER_FILE = DependencyGroupResolver.resolve.__code__.co_filename


def _canonicalize_optional_deps(
    optional_deps: Mapping[str, object],
) -> dict[str, list[str]]:
    """Map each extra name to its requirements under PEP 685 normalization."""
    canonical: dict[str, list[str]] = {}
    for name, reqs in optional_deps.items():
        source = f"[project.optional-dependencies] extra {name!r}"
        canonical.setdefault(canonicalize_name(name), []).extend(
            require_string_list(reqs, source)
        )
    return canonical


def expand_self_extras(
    optional_deps: Mapping[str, object],
    project_name: str | None,
    selected: Sequence[str],
    environment: Mapping[str, str] | None = None,
) -> list[str]:
    """Return ``selected`` plus every extra reachable through self-references.

    For example, an ``all`` extra containing ``pkg[fast]`` activates the
    ``fast`` extra and any extras it references. With an environment,
    follow a reference only if its marker holds with ``extra`` bound to
    the extra containing that reference. With no environment, follow
    every reference so callers can evaluate markers for each target.

    With a project name, return the normalized selections in input order
    and append reachable extras in breadth-first order without duplicates.
    With no project name, return the input list as given.
    :func:`expand_extra_requirements` reports unknown extras when reading
    their requirements.
    """
    if project_name is None:
        return list(selected)

    canonical_project = canonicalize_name(project_name)
    canonical_deps = _canonicalize_optional_deps(optional_deps)
    out: list[str] = []
    seen: set[str] = set()
    worklist: deque[str] = deque(map(canonicalize_name, selected))
    while worklist:
        extra = worklist.popleft()
        if extra in seen:
            continue
        seen.add(extra)
        out.append(extra)
        for req in _self_references(canonical_deps, canonical_project, extra):
            if (
                environment is not None
                and req.marker is not None
                and not dependency_marker_holds(
                    req.marker, {**environment, "extra": frozenset({extra})}
                )
            ):
                continue
            worklist.extend(
                canonicalize_name(sub)
                for sub in sorted(req.extras)
                if canonicalize_name(sub) not in seen
            )
    return out


def _self_references(
    canonical_deps: Mapping[str, Sequence[str]],
    canonical_project: str,
    extra: str,
) -> Iterator[Requirement]:
    """Yield requirements in ``extra`` that refer to the project itself.

    Skip invalid requirements while discovering reachable extras. The
    requirement reader reports invalid syntax when it expands the extras.
    """
    for req_str in canonical_deps.get(extra, ()):
        try:
            req = parse_requirement(req_str)
        except (ValueError, TypeError):
            continue
        if canonicalize_name(req.name) == canonical_project:
            yield req


def self_extra_markers(
    optional_deps: Mapping[str, object],
    project_name: str | None,
    selected: Sequence[str],
) -> list[Marker]:
    """Return the markers on self-references reachable from ``selected``.

    The closure is walked without an environment, so the result holds every
    clause :func:`expand_self_extras` could read under any environment.
    """
    if project_name is None:
        return []

    canonical_project = canonicalize_name(project_name)
    canonical_deps = _canonicalize_optional_deps(optional_deps)
    return [
        req.marker
        for extra in expand_self_extras(optional_deps, project_name, selected)
        for req in _self_references(canonical_deps, canonical_project, extra)
        if req.marker is not None
    ]


def _environment_residual(marker: Marker, extra: str) -> str | bool:
    """Bind an extra's activation marker to that extra.

    Return a boolean when the binding decides the whole marker. Otherwise
    return a marker string for the remaining target variables. For example,
    ``sys_platform == extra`` still depends on the target platform.
    """
    with intractable_as_error():
        residual = marker_set(marker).restrict({"extra": frozenset({extra})})

        if residual.is_empty():
            return False

        text = residual.to_marker_string()

    return True if text is None else text


def expand_extra_requirements(
    optional_deps: Mapping[str, object],
    project_name: str | None,
    selected: Sequence[str],
    *,
    bind_extra_markers: bool = False,
) -> list[Requirement]:
    """Flatten ``selected`` extras to requirements, propagating self-ref markers.

    Flattens each selected extra over the self-reference closure
    :func:`expand_self_extras` walks, carrying a self-reference's PEP 508
    marker onto the requirements it pulls in.  With
    ``all = ["pkg[fast]; python_version < '3.10'"]`` and ``fast =
    ["dep"]``, selecting ``all`` yields ``dep; python_version < '3.10'``
    so the requirement applies only to the matching targets.

    Each activation path is walked separately, so a dep reachable through
    two markers is required under their disjunction.  Unknown extras
    raise ``LookupError``. With ``bind_extra_markers``, reduce each dependency marker
    against the extra that selected it, retaining its environment conditions.
    """
    if not selected:
        return []

    canonical_project = (
        canonicalize_name(project_name) if project_name is not None else None
    )
    canonical_deps = _canonicalize_optional_deps(optional_deps)
    out: list[Requirement] = []
    visited: set[tuple[str, frozenset[str]]] = set()
    worklist: deque[tuple[str, frozenset[str]]] = deque(
        (canonicalize_name(s), frozenset()) for s in selected
    )
    while worklist:
        extra, gates = worklist.popleft()
        if (extra, gates) in visited:
            continue
        visited.add((extra, gates))
        if extra not in canonical_deps:
            msg = (
                f"extra {extra!r} is not declared in"
                f" [project.optional-dependencies]; defined: {sorted(canonical_deps)!r}"
            )
            raise LookupError(msg)
        children = (
            _project_extra_requirements(
                canonical_deps, project_name or "project", extra, gates
            )
            if bind_extra_markers
            else [
                (req, gates)
                for req in parse_requirements(
                    canonical_deps[extra],
                    f"[project.optional-dependencies] extra {extra!r}",
                )
            ]
        )
        for req, conditions in children:
            if canonical_project is not None and (
                canonicalize_name(req.name) == canonical_project
            ):
                worklist.extend(_self_ref_edges(req, extra, conditions))
                continue
            if conditions:
                req.marker = intersect_markers(req.marker, *conditions)
            out.append(req)
    return out


def _self_ref_edges(
    req: Requirement, extra: str, gates: frozenset[str]
) -> list[tuple[str, frozenset[str]]]:
    """Worklist entries for the extras a self-reference activates.

    The self-ref's own marker is reduced against the walked ``extra``: a
    contradiction means it does not activate (no entries), a tautology
    propagates the inherited conditions unchanged, and an environment
    residual is added to the conditions carried onto the reached extras.
    """
    edge = gates
    if req.marker is not None:
        residual = _environment_residual(req.marker, extra)
        if residual is False:
            return []
        if isinstance(residual, str):
            edge = gates | {residual}
    return [(canonicalize_name(sub), edge) for sub in sorted(req.extras)]


def expand_project_requirements(
    requirements: Sequence[Requirement],
    projects: Mapping[str, Mapping[str, object] | None],
) -> list[Requirement]:
    """Replace references to supplied projects with their selected extra dependencies.

    The projects themselves are installed separately. Conditions on local references
    also apply to the dependencies of their extras across project boundaries.
    A ``None`` table means the build backend determines that project's extras.
    """
    local = {
        canonicalize_name(name): None
        if optional is None
        else _canonicalize_optional_deps(optional)
        for name, optional in projects.items()
    }
    pending = deque((requirement, frozenset[str]()) for requirement in requirements)
    visited: set[tuple[str, str, frozenset[str]]] = set()
    result: list[Requirement] = []
    while pending:
        requirement, gates = pending.popleft()
        name = canonicalize_name(requirement.name)
        if name not in local:
            # Keep the caller's parsed requirements unchanged.
            emitted = parse_requirement(str(requirement))
            if gates:
                emitted.marker = intersect_markers(emitted.marker, *gates)
            result.append(emitted)
            continue
        if requirement.url is not None:
            msg = f"local project {name!r} also has a direct URL requirement"
            raise InvalidProjectRequirementError(msg)
        if requirement.marker is not None:
            gates = gates | {str(requirement.marker)}
        optional = local[name]
        for extra in sorted({canonicalize_name(extra) for extra in requirement.extras}):
            if optional is None:
                msg = (
                    f"The build backend may extend the {extra!r} extra of {name!r} "
                    "because [project.optional-dependencies] is declared dynamic."
                )
                raise InvalidProjectRequirementError(msg)
            key = (name, extra, gates)
            if key in visited:
                continue
            visited.add(key)
            pending.extend(_project_extra_requirements(optional, name, extra, gates))
    return result


def _project_extra_requirements(
    optional: Mapping[str, Sequence[str]],
    name: str,
    extra: str,
    gates: frozenset[str],
) -> list[tuple[Requirement, frozenset[str]]]:
    """Reduce extra markers while carrying environment conditions onto children."""
    if extra not in optional:
        msg = f"project {name!r} has no extra {extra!r}"
        raise LookupError(msg)
    result = []
    for child in parse_requirements(optional[extra], f"{name}[{extra}]"):
        edge = gates
        if child.marker is not None and marker_uses_extra(child.marker):
            residual = _environment_residual(child.marker, extra)
            if residual is False:
                continue
            if isinstance(residual, str):
                edge = edge | {residual}
            child.marker = None
        result.append((child, edge))
    return result


def expand_group_includes(
    groups: Mapping[str, object],
    selected: Sequence[str],
) -> list[str]:
    """Return ``selected`` plus every group reached through ``include-group``.

    PEP 735 lets one group pull in another with
    ``{include-group = "other"}``. Conflict checks consider every group
    reached by following those includes. Group names use the same PEP 503
    normalization as the requirements loader.

    Unknown or cyclic includes are tolerated here;
    :func:`resolve_groups_to_requirements` raises on them when the
    requirements themselves are loaded.  A group whose value is not a
    list is skipped, and the loader reports it when that group is
    selected.
    """
    if not selected:
        return []

    canonical_groups: dict[str, list[object]] = {}
    for name, entries in groups.items():
        # str is a Sequence, so a bare string would expand into characters.
        if isinstance(entries, str) or not isinstance(entries, Sequence):
            continue
        canonical_groups.setdefault(canonicalize_name(name), []).extend(entries)

    out: list[str] = []
    seen: set[str] = set()
    worklist = deque(map(canonicalize_name, selected))
    while worklist:
        group = worklist.popleft()
        if group in seen:
            continue
        seen.add(group)
        out.append(group)
        for entry in canonical_groups.get(group, ()):
            if isinstance(entry, Mapping):
                include = entry.get("include-group")
                # A malformed (non-string) include is left for the group
                # loader to report when the requirements are read.
                if isinstance(include, str):
                    worklist.append(canonicalize_name(include))
    return out


def _too_deep_error(exc: RecursionError) -> InvalidProjectRequirementError:
    """Distinguish repeated include frames from recursive requirement parsing."""
    # Include traversal can exhaust the stack inside a non-recursive ABC check.
    seen: set[CodeType] = set()
    tb = exc.__traceback__
    while tb is not None:
        code = tb.tb_frame.f_code
        if code.co_filename != _GROUP_LOADER_FILE:
            if code in seen:
                msg = (
                    "invalid requirement in [dependency-groups]: "
                    f"{NESTED_MARKER_MESSAGE}"
                )
                return InvalidProjectRequirementError(msg)
            seen.add(code)
        tb = tb.tb_next

    msg = (
        "invalid [dependency-groups]: "
        "include-group chain is nested too deeply to resolve"
    )
    return InvalidProjectRequirementError(msg)


def _independent_group_inputs(
    resolver: DependencyGroupResolver, selected: Sequence[str]
) -> list[tuple[str, list[Requirement | str]]]:
    """Keep each parsed requirement once and snapshot repeats for later parsing."""
    seen: set[int] = set()
    resolved: list[tuple[str, list[Requirement | str]]] = []
    for name in selected:
        requirements: list[Requirement | str] = []
        for requirement in resolver.resolve(name):
            identity = id(requirement)
            if identity in seen:
                # Includes share objects. Snapshot each repeat before yielding
                # any requirement to a caller that may change it.
                requirements.append(str(requirement))
                continue

            seen.add(identity)
            if len(requirement.specifier) > 1:
                # Preserve the clause order and deduplication of a round trip.
                requirement.specifier = SpecifierSet(str(requirement.specifier))
            requirements.append(requirement)
        resolved.append((name, requirements))

    return resolved


def iter_group_requirements(
    groups: Mapping[str, object],
    selected: Sequence[str],
) -> Iterator[tuple[str, list[Requirement]]]:
    """Yield each selected group's name and requirements in selection order."""
    if not selected:
        return

    try:
        # Packaging validates raw group bodies when resolve() first needs them.
        resolver = DependencyGroupResolver(
            groups,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        )
        resolved = _independent_group_inputs(resolver, selected)
    except RecursionError as exc:
        raise _too_deep_error(exc) from exc
    except ExceptionGroup as group:
        detail = "; ".join(str(e) for e in group.exceptions)
        if all(isinstance(e, LookupError) for e in group.exceptions):
            raise LookupError(detail) from group
        msg = f"invalid [dependency-groups]: {detail}"
        raise InvalidProjectRequirementError(msg) from group
    except ValueError as exc:  # pragma: no cover - interpreter digit limit
        # Rendering a compound specifier can convert its versions before reparsing.
        msg = f"invalid requirement in [dependency-groups]: {exc}"
        raise InvalidProjectRequirementError(msg) from exc

    for name, requirements in resolved:
        yield (
            name,
            [
                parse_project_requirement(requirement, "[dependency-groups]")
                for requirement in requirements
            ],
        )


def resolve_groups_to_requirements(
    groups: Mapping[str, object],
    selected: Sequence[str],
) -> list[Requirement]:
    """Combine the requirements of the selected PEP 735 groups in order.

    Unknown groups raise LookupError. Invalid group data or excessive nesting
    raises InvalidProjectRequirementError.
    """
    return [
        requirement
        for _, requirements in iter_group_requirements(groups, selected)
        for requirement in requirements
    ]
