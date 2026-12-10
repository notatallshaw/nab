"""Plan project requirements and the installation contexts each fork carries."""

from __future__ import annotations

__lazy_modules__ = (
    "copy",
    "nab_project.conflicts",
    "nab_project.project_input.workspace",
    "nab_provider.marker_holds",
    "nab_provider.pep508",
    "nab_provider.requirements_file",
    "nab_provider.target",
    "packaging.utils",
)

from contextlib import suppress
from copy import copy
from typing import TYPE_CHECKING, NamedTuple

from packaging.utils import canonicalize_name

from nab_candidates.records import Record
from nab_provider.errors import ConfigError
from nab_provider.marker_holds import dependency_marker_holds
from nab_provider.pep508 import parse_requirement
from nab_provider.requirements_file import (
    InvalidProjectRequirementError,
    expand_extra_requirements,
    expand_group_includes,
    expand_self_extras,
    iter_group_requirements,
    self_extra_markers,
)
from nab_provider.target import (
    MicroBoundaries,
    NonIntervalMarkerError,
    micro_boundaries,
)
from nab_provider.value import FACTORY, FactoryDefault, factory_value

from ..conflicts import (
    ConflictFork,
    ConflictKind,
    ConflictSelectionError,
    conflict_forks,
    validate_conflict_exclusions,
    validate_conflict_minimums,
)
from . import pyproject as pyproject_files
from .document import InputFormat, read_input_document
from .group_conflicts import check_group_disjointness
from .workspace import workspace_document

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from packaging.markers import Marker
    from packaging.requirements import Requirement

    from nab_provider.target import ResolveTarget

    from ..conflicts import ConflictSet
    from ..inputs import ResolveInputs
    from .prepared import PreparedProjectInput

__all__ = [
    "InstallContexts",
    "ProjectPlan",
    "ResolveFork",
    "active_group_names",
    "complete_project_requirements",
    "inputs_for_build_requirements",
    "plan_project_inputs",
]


class InstallContexts(Record):
    """A fork's requirements, split back into the contexts PEP 751 installs.

    ``project`` is the project's own dependencies, empty in a fork a
    declared conflict excluded them from.  ``selectors`` holds one
    requirement list per active extra and group, keyed by its
    ``(kind, name)`` member, the fork's own ``selection`` included.

    ``name_project`` is set when ``[tool.nab].base-group`` names the
    project's own dependencies.  The name has to mean the same thing in
    every lock it appears in, so the roots are walked even with nothing
    selected.
    """

    __slots__ = __match_args__ = ("project", "selectors", "name_project")

    project: tuple[Requirement, ...]
    selectors: Mapping[tuple[str, str], tuple[Requirement, ...]]
    name_project: bool

    def __init__(
        self,
        *,
        project: tuple[Requirement, ...] = (),
        selectors: Mapping[tuple[str, str], tuple[Requirement, ...]]
        | FactoryDefault = FACTORY,
        name_project: bool = False,
    ) -> None:
        """Retain project and selector roots for the lock's installation contexts."""
        self.project = project
        self.selectors = factory_value(selectors, dict)
        self.name_project = name_project


class ResolveFork(Record):
    """A conflict fork's resolver input: a selection and its requirements.

    ``selection`` is the conflicting members active in this fork, empty
    for an unforked resolve; ``requirements`` are the configured contexts
    this fork carries plus the groups and extras the selection activates.
    Each fork runs against every target with its ``selection`` stamped on,
    so the pins land under a distinct label.

    ``contexts`` is that same requirement list split into the install
    contexts the lock has to distinguish, ``None`` for a caller resolving
    a bare requirement list with no project to split.
    """

    __slots__ = __match_args__ = ("selection", "requirements", "contexts")

    selection: tuple[tuple[str, str], ...]
    requirements: tuple[Requirement, ...]
    contexts: InstallContexts | None

    def __init__(
        self,
        selection: tuple[tuple[str, str], ...],
        requirements: tuple[Requirement, ...],
        contexts: InstallContexts | None = None,
    ) -> None:
        """Keep the conflict selection and the roots that apply to it."""
        self.selection = selection
        self.requirements = requirements
        self.contexts = contexts


def _validate_build_selection(groups: Sequence[str], extras: Sequence[str]) -> None:
    """Reject group or extra selection for build requirements."""
    if groups or extras:
        msg = "a build-requirements resolve has no groups or extras to select"
        raise ValueError(msg)


class ProjectPlan(NamedTuple):
    """The effective project inputs and roots for a solve or a saved-lock check."""

    inputs: ResolveInputs
    forks: list[ResolveFork]
    base_requirements: list[Requirement] | None


def plan_project_inputs(
    path: Path,
    inputs: ResolveInputs,
    targets: Sequence[ResolveTarget],
    *,
    groups: Sequence[str] = (),
    extras: Sequence[str] = (),
    build_requirements: bool = False,
    input_format: InputFormat = InputFormat.PROJECT,
    project_input: PreparedProjectInput | None = None,
) -> ProjectPlan:
    """Plan the same project contexts for resolution and saved-solution checks."""
    if input_format is InputFormat.SCRIPT and (
        groups
        or extras
        or build_requirements
        or inputs.default_groups
        or inputs.base_group is not None
        or inputs.build_group is not None
        or inputs.conflicts
    ):
        message = "script inputs have no project groups, extras or build requirements"
        raise InvalidProjectRequirementError(message)
    if build_requirements:
        _validate_build_selection(groups, extras)
        inputs = inputs_for_build_requirements(inputs)
    tables = _project_tables(
        path,
        require_static_extras=bool(extras),
        workspace_members=inputs.workspace_root_members,
        version_overrides=inputs.local_workspace_versions,
        build_group=inputs.build_group,
        build_requirements=build_requirements,
        input_format=input_format,
        project_input=project_input,
    )
    effective_groups = active_group_names(
        groups, inputs.default_groups, inputs.base_group, inputs.build_group
    )
    forks, base = _plan_forks(
        path, tables, inputs, targets, extras=tuple(extras), groups=effective_groups
    )
    return ProjectPlan(inputs, forks, base)


def active_group_names(
    groups: Sequence[str],
    default_groups: Sequence[str],
    base_group: str | None,
    build_group: str | None = None,
) -> tuple[str, ...]:
    """Return the ``[dependency-groups]`` names this run activates, in order.

    Configured defaults already have roots. Explicit groups must be declared.
    """
    configured = {
        canonicalize_name(name)
        for name in (base_group, build_group)
        if name is not None
    }
    policy = tuple(
        name for name in default_groups if canonicalize_name(name) not in configured
    )
    return tuple(dict.fromkeys((*groups, *policy)))


class _ProjectTables(Record):
    """The pyproject tables a resolve reads, read once."""

    __slots__ = __match_args__ = (
        "dependencies",
        "groups",
        "optional",
        "project_name",
        "build_requires",
        "dynamic_extras",
    )

    dependencies: list[Requirement]
    groups: Mapping[str, object]
    optional: Mapping[str, object]
    project_name: str | None
    dynamic_extras: bool
    build_requires: list[Requirement]
    """``[build-system].requires``, read only when ``[tool.nab].build-group``
    names a group for them.  A ``--build-requirements`` resolve carries them
    in ``dependencies`` instead and leaves this empty."""

    def __init__(
        self,
        dependencies: list[Requirement],
        groups: Mapping[str, object],
        optional: Mapping[str, object],
        project_name: str | None,
        build_requires: list[Requirement] | FactoryDefault = FACTORY,
        *,
        dynamic_extras: bool = False,
    ) -> None:
        self.dependencies = dependencies
        self.groups = groups
        self.optional = optional
        self.project_name = project_name
        self.build_requires = factory_value(build_requires, list)
        self.dynamic_extras = dynamic_extras


def _carried_by(
    fork: ConflictFork,
    inputs: ResolveInputs,
    project: tuple[Requirement, ...],
    build: tuple[Requirement, ...],
) -> tuple[tuple[Requirement, ...], dict[str, tuple[Requirement, ...]]]:
    """Select the project requirements and named build group carried by this fork."""
    if (
        inputs.base_group is not None
        and inputs.base_group not in fork.active_configured
    ):
        project = ()

    selectors = {}
    if inputs.build_group is not None and inputs.build_group in fork.active_configured:
        selectors[inputs.build_group] = build
    return project, selectors


def _project_tables(
    path: Path,
    *,
    require_static_extras: bool,
    workspace_members: Sequence[str],
    version_overrides: frozenset[str] | None,
    build_group: str | None,
    build_requirements: bool,
    input_format: InputFormat = InputFormat.PROJECT,
    project_input: PreparedProjectInput | None = None,
) -> _ProjectTables:
    """Read the selected requirement tables from one parse of ``path``."""
    document = read_input_document(
        path, input_format=input_format, project_input=project_input
    )
    if build_requirements:
        return _tables_for_build_requires(document, path)
    if version_overrides is not None:
        document = workspace_document(document, version_overrides)
    return _ProjectTables(
        dependencies=(
            [parse_requirement(name) for name in workspace_members]
            if workspace_members and "project" not in document
            else pyproject_files.project_dependencies(document)
        ),
        groups=pyproject_files.dependency_groups(document),
        optional=pyproject_files.project_optional_dependencies(
            document, require_static=require_static_extras
        ),
        project_name=pyproject_files.project_name(document),
        dynamic_extras="optional-dependencies"
        in pyproject_files.project_dynamic_fields(document),
        build_requires=(
            pyproject_files.build_system_requires(document, path)
            if build_group is not None
            else []
        ),
    )


def complete_project_requirements(
    path: Path,
    document: Mapping[str, object],
    inputs: ResolveInputs,
    targets: Sequence[ResolveTarget],
    *,
    groups: tuple[str, ...],
    extras: tuple[str, ...],
    dependencies: bool,
    build_requirements: bool,
) -> list[Requirement]:
    """Return the unconditional installation roots for one complete environment."""
    overrides = inputs.local_workspace_versions
    if overrides is not None:
        document = workspace_document(document, overrides)
    roots = (
        pyproject_files.project_dependencies(document)
        if dependencies and "project" in document
        else []
    )
    if build_requirements:
        roots.extend(pyproject_files.build_system_requires(document, path))

    # Bind each requested extra before its name disappears from the install context.
    name = pyproject_files.project_name(document)
    optional = pyproject_files.project_optional_dependencies(
        document, require_static=bool(extras)
    )
    bound: dict[str, object] = {
        canonicalize_name(key): value for key, value in optional.items()
    }
    for extra in extras:
        selected = expand_extra_requirements(
            optional, name, [extra], bind_extra_markers=True
        )
        bound[canonicalize_name(extra)] = [str(req) for req in selected]

    tables = _ProjectTables(
        roots,
        pyproject_files.dependency_groups(document),
        bound,
        name,
        dynamic_extras="optional-dependencies"
        in pyproject_files.project_dynamic_fields(document),
    )
    forks, _ = _plan_forks(path, tables, inputs, targets, extras=extras, groups=groups)
    if len(forks) > 1:
        msg = (
            "this plan selects mutually exclusive dependencies; use separate lock plans"
        )
        raise ValueError(msg)

    return list(forks[0].requirements)


def _tables_for_build_requires(
    document: Mapping[str, object], path: Path
) -> _ProjectTables:
    """Read ``document`` as a project whose dependencies are its build requirements.

    ``[build-system].requires`` is one flat list, so the group and extra
    tables are empty, and the project name with them: it is read only to
    expand self-referencing extras.  ``path`` names the file in the errors.
    """
    return _ProjectTables(
        dependencies=pyproject_files.build_system_requires(document, path),
        groups={},
        optional={},
        project_name=None,
    )


def inputs_for_build_requirements(inputs: ResolveInputs) -> ResolveInputs:
    """Return ``inputs`` with the settings a build-requirements lock cannot use.

    ``default-groups``, ``base-group`` and the conflicts over groups and
    extras describe a selection ``[build-system].requires`` does not have,
    and ``build-group``'s roots already are the build requirements.
    """
    return inputs.replace(
        conflicts=(),
        default_groups=(),
        base_group=None,
        build_group=None,
        workspace_version_overrides=None,
        workspace_root_members=(),
    )


def _configured_group_names(inputs: ResolveInputs) -> tuple[str, ...]:
    """Return the configured base and build group names."""
    return tuple(
        name for name in (inputs.base_group, inputs.build_group) if name is not None
    )


def _plan_forks(
    path: Path,
    tables: _ProjectTables,
    inputs: ResolveInputs,
    targets: Sequence[ResolveTarget],
    *,
    extras: tuple[str, ...],
    groups: tuple[str, ...],
) -> tuple[list[ResolveFork], list[Requirement] | None]:
    """Plan the resolves a selection needs, plus their base pass.

    An engaged conflict forks: one resolve per choice of member, each
    carrying its own requirements.  A fork can only carry a member the
    selection named directly, so the exclusion check below still refuses a
    selection that reaches two members without naming either.

    The second element is the no-member requirement list, needed only when
    the plan forked; see :func:`~nab_project.resolve.resolve_with_coordinator`.
    """
    configured = _configured_group_names(inputs)
    project_requirements = tuple(tables.dependencies)
    build_requirements = tuple(tables.build_requires)
    if inputs.conflicts:
        _validate_conflict_members_exist(
            inputs.conflicts, tables.optional, tables.groups, configured
        )
        _check_conflict_minimums(
            inputs.conflicts,
            tables,
            extras,
            [*expand_group_includes(tables.groups, groups), *configured],
            targets,
        )

    plan = conflict_forks(extras, groups, inputs.conflicts, configured)
    forks: list[ResolveFork] = []
    # Forks of an extra conflict can share groups. Reuse their parsed
    # requirements for disjointness, the solver roots and the install contexts.
    group_selections: dict[tuple[str, ...], dict[str, list[Requirement]]] = {}
    for fork in plan:
        if inputs.conflicts:
            _check_conflict_exclusions(
                inputs.conflicts,
                tables,
                fork.active_extras,
                (*fork.active_groups, *fork.active_configured),
                targets,
            )

        per_group = group_selections.get(fork.active_groups)
        if per_group is None:
            per_group = _group_requirements_by_group(
                tables.groups, fork.active_groups, path, project=tables
            )
            if len(fork.active_groups) > 1:
                check_group_disjointness(per_group, targets)
            group_selections[fork.active_groups] = per_group

        project, carried = _carried_by(
            fork, inputs, project_requirements, build_requirements
        )
        # Keep each fork's mutable requirements independent of its contexts.
        group_roots = [
            copy(requirement)
            for group in fork.active_groups
            for requirement in per_group[group]
        ]
        forks.append(
            ResolveFork(
                selection=fork.selection,
                requirements=tuple(
                    _fork_requirements(
                        path,
                        tables,
                        fork,
                        project=project,
                        selectors=carried,
                        group_roots=group_roots,
                    )
                ),
                contexts=InstallContexts(
                    project=project,
                    selectors=_selector_requirements(
                        path, tables, fork, per_group=per_group, contexts=carried
                    ),
                    name_project=inputs.base_group is not None,
                ),
            )
        )

    # With more than one fork the lock writer needs the no-member pins too.
    base_requirements = None
    if len(plan) > 1:
        base_fork = _base_fork(plan[0])
        base_project, base_carried = _carried_by(
            base_fork, inputs, project_requirements, build_requirements
        )
        base_requirements = _fork_requirements(
            path,
            tables,
            base_fork,
            project=base_project,
            selectors=base_carried,
            group_roots=_group_requirements(
                tables.groups, base_fork.active_groups, path, project=tables
            ),
        )
    return forks, base_requirements


def _selector_requirements(
    path: Path,
    tables: _ProjectTables,
    fork: ConflictFork,
    *,
    per_group: Mapping[str, list[Requirement]],
    contexts: Mapping[str, tuple[Requirement, ...]],
) -> dict[tuple[str, str], tuple[Requirement, ...]]:
    """Split a fork's active extras and groups into one requirement list each.

    The lock writer records the selectors that reach each package, so a
    package two active selections share has to name both or an install of
    one alone misses it.  The fork's own ``selection`` is a selector like
    any other.

    A group named in ``default-groups`` is included, since PEP 751 seeds
    ``dependency_groups`` from it when the installer selects none.

    A configured context is a selector no run selects, and only the fork
    that walked it gets one.
    """
    selectors = {
        (ConflictKind.GROUP.value, name): requirements
        for name, requirements in contexts.items()
    }
    for extra in fork.active_extras:
        member = (ConflictKind.EXTRA.value, str(canonicalize_name(extra)))
        selectors[member] = tuple(_extra_requirements(tables, [extra], path))

    for group, requirements in per_group.items():
        member = (ConflictKind.GROUP.value, str(canonicalize_name(group)))
        selectors[member] = tuple(copy(requirement) for requirement in requirements)
    return selectors


def _fork_requirements(
    path: Path,
    tables: _ProjectTables,
    fork: ConflictFork,
    *,
    project: Sequence[Requirement],
    selectors: Mapping[str, tuple[Requirement, ...]],
    group_roots: Sequence[Requirement],
) -> list[Requirement]:
    """Fold one fork's contexts, groups and extras into one requirement list.

    ``project`` and ``selectors`` are the configured contexts this fork
    carries, empty where a declared conflict put one in another fork.
    """
    requirements = list(project)
    for group_requirements in selectors.values():
        requirements.extend(group_requirements)
    requirements.extend(group_roots)
    requirements.extend(_extra_requirements(tables, fork.active_extras, path))
    return requirements


def _base_fork(reference: ConflictFork) -> ConflictFork:
    """Return the no-member fork: a reference fork minus its chosen members.

    Every fork shares the same non-conflicting base selection, so any
    fork's active sets minus its own chosen members recover it.
    """
    chosen = set(reference.selection)
    rest_extras = tuple(
        e
        for e in reference.active_extras
        if (ConflictKind.EXTRA.value, e) not in chosen
    )
    rest_groups = tuple(
        g
        for g in reference.active_groups
        if (ConflictKind.GROUP.value, g) not in chosen
    )
    rest_configured = tuple(
        g
        for g in reference.active_configured
        if (ConflictKind.GROUP.value, g) not in chosen
    )
    return ConflictFork(
        selection=(),
        active_extras=rest_extras,
        active_groups=rest_groups,
        active_configured=rest_configured,
    )


def _group_requirements(
    groups: Mapping[str, object],
    selected: Sequence[str],
    path: Path,
    *,
    project: _ProjectTables | None = None,
) -> list[Requirement]:
    """Combine all selected groups in selection order."""
    per_group = _group_requirements_by_group(groups, selected, path, project=project)
    return [requirement for group in selected for requirement in per_group[group]]


def _group_requirements_by_group(
    groups: Mapping[str, object],
    selected: Sequence[str],
    path: Path,
    *,
    project: _ProjectTables | None = None,
) -> dict[str, list[Requirement]]:
    """Read all selected groups from the same dependency table."""
    if selected and not groups:
        msg = (
            "groups requested but [dependency-groups] is missing from"
            f" {path}: {sorted(selected)!r}"
        )
        raise LookupError(msg)

    requirements = iter_group_requirements(groups, selected)
    if project is None:
        return dict(requirements)

    optional = None if project.dynamic_extras else project.optional
    return {
        group: pyproject_files.expand_group_extras(
            roots, project.project_name, optional
        )
        for group, roots in requirements
    }


def _extra_requirements(
    tables: _ProjectTables, selected: Sequence[str], path: Path
) -> list[Requirement]:
    """Flatten ``selected`` extras to requirements.

    A self-reference (``{project_name}[a, b]`` inside an extra) is walked
    transitively, and its PEP 508 marker is carried onto the
    requirements it reaches (see
    :func:`~nab_provider.requirements_file.expand_extra_requirements`).
    """
    if not selected:
        return []
    if not tables.optional:
        msg = (
            "extras requested but [project.optional-dependencies] is"
            f" missing from {path}: {sorted(selected)!r}"
        )
        raise LookupError(msg)
    return expand_extra_requirements(
        tables.optional, tables.project_name, selected, bind_extra_markers=True
    )


def _validate_conflict_members_exist(
    conflicts: Sequence[ConflictSet],
    optional: Mapping[str, object],
    groups: Mapping[str, object],
    configured_groups: Sequence[str] = (),
) -> None:
    """Raise when a declared conflict names an extra/group the project lacks.

    A member naming an undeclared extra or group can never match, so
    the conflict would be silently inert.  Names compare canonicalised,
    as ``conflicts`` stores them.
    """
    known_extras = {canonicalize_name(name) for name in optional}
    known_groups = {canonicalize_name(name) for name in groups} | {
        canonicalize_name(name) for name in configured_groups
    }
    unknown: list[str] = []
    for conflict_set in conflicts:
        for member in conflict_set.members:
            known = known_extras if member.kind is ConflictKind.EXTRA else known_groups
            if member.name not in known:
                unknown.append(str(member))
    if unknown:
        joined = ", ".join(unknown)
        msg = (
            f"[tool.nab].conflicts names {joined}, which the project does not"
            " declare in [project.optional-dependencies] or [dependency-groups],"
            " and which is not [tool.nab].base-group or [tool.nab].build-group"
        )
        raise ConfigError(msg)


def _conflict_check_targets(
    tables: _ProjectTables,
    selected_extras: Sequence[str],
    targets: Sequence[ResolveTarget],
    group_refs: Sequence[Requirement],
) -> list[ResolveTarget]:
    """Return ``targets`` split at the micro boundaries a self-ref marker cuts.

    A target covering one Python minor starts at its ``.0`` floor. Splitting
    at each boundary includes members reached only on later patch versions,
    such as a self reference with ``python_full_version >= "3.10.4"``.
    """
    extras = list(selected_extras)
    extras.extend(extra for req in group_refs for extra in sorted(req.extras))
    markers = self_extra_markers(tables.optional, tables.project_name, extras)
    markers.extend(req.marker for req in group_refs if req.marker is not None)
    return [
        sliced
        for target in targets
        for sliced in _tileable_boundaries(target, markers).slices(target)
    ]


def _group_extra_references(
    tables: _ProjectTables, groups: Sequence[str]
) -> list[Requirement]:
    """Read selected groups' extra aliases, before evaluating their markers."""
    declared = {canonicalize_name(name) for name in tables.groups}
    selected = [name for name in groups if canonicalize_name(name) in declared]
    return [
        requirement
        for _, roots in iter_group_requirements(tables.groups, selected)
        for requirement in roots
        if pyproject_files.is_group_extra_reference(requirement, tables.project_name)
    ]


def _conflict_active_extras(
    tables: _ProjectTables,
    selected: Sequence[str],
    group_refs: Sequence[Requirement],
    target: ResolveTarget,
) -> list[str]:
    """Include extras enabled by the selected groups in this environment."""
    extras = list(selected)
    for requirement in group_refs:
        if requirement.marker is None or dependency_marker_holds(
            requirement.marker, target.marker_env
        ):
            extras.extend(sorted(requirement.extras))

    return expand_self_extras(
        tables.optional, tables.project_name, extras, target.marker_env
    )


def _tileable_boundaries(
    target: ResolveTarget, markers: Sequence[Marker]
) -> MicroBoundaries:
    """Return the boundaries the tileable ``markers`` cut ``target``'s minor at.

    The self-extra closure includes markers from branches the target may never
    reach. Skip markers that cannot partition the minor during planning.
    Resolution raises if it reaches one of those markers.
    """
    boundaries = MicroBoundaries()
    for marker in markers:
        with suppress(NonIntervalMarkerError):
            boundaries = boundaries.merge(micro_boundaries(target, [marker]))
    return boundaries


def _check_conflict_minimums(
    conflicts: Sequence[ConflictSet],
    tables: _ProjectTables,
    selected_extras: Sequence[str],
    active_groups: Sequence[str],
    planned: Sequence[ResolveTarget],
) -> None:
    """Run the require-one minimums check per target, marker-aware.

    A self reference activates its member only where the marker holds,
    so expand the closure per environment (see
    :func:`_conflict_check_targets`).  An environment on which no member is
    active fails even when another environment satisfies the policy.
    """
    group_refs = _group_extra_references(tables, active_groups)
    targets = _conflict_check_targets(tables, selected_extras, planned, group_refs)
    for target in targets:
        active_extras = _conflict_active_extras(
            tables, selected_extras, group_refs, target
        )
        try:
            validate_conflict_minimums(conflicts, active_extras, active_groups)
        except ConflictSelectionError as exc:
            raise _named_for_target(exc, target, targets) from exc


def _check_conflict_exclusions(
    conflicts: Sequence[ConflictSet],
    tables: _ProjectTables,
    active_extras: Sequence[str],
    active_groups: Sequence[str],
    planned: Sequence[ResolveTarget],
) -> None:
    """Run the at-most-one exclusion check per target, marker-aware.

    The closure is expanded per environment (see
    :func:`_conflict_check_targets`), so members reached under disjoint
    markers pass and two that co-activate on one environment fail.

    Each fork holds at most one member of an engaged set, so this catches
    only co-selection an umbrella extra or group reaches transitively:
    ``conflict_forks`` cannot assign a member the selection did not name to
    a fork, and leaves it in the shared base where two of them meet.
    """
    expanded_groups = expand_group_includes(tables.groups, active_groups)
    group_refs = _group_extra_references(tables, active_groups)
    targets = _conflict_check_targets(tables, active_extras, planned, group_refs)
    for target in targets:
        expanded_extras = _conflict_active_extras(
            tables, active_extras, group_refs, target
        )
        try:
            validate_conflict_exclusions(conflicts, expanded_extras, expanded_groups)
        except ConflictSelectionError as exc:
            raise _named_for_target(exc, target, targets) from exc


def _named_for_target(
    exc: ConflictSelectionError,
    target: ResolveTarget,
    targets: Sequence[ResolveTarget],
) -> ConflictSelectionError:
    """Append the affected target label when the plan has multiple targets."""
    if len(targets) == 1:
        return exc
    return ConflictSelectionError(f"{exc} (tuple {target.label})")
