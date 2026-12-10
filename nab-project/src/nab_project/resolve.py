"""Resolve a project's dependencies for the environments it targets.

The host hands in one :class:`~nab_provider.target.ResolveTarget` per
environment, whether it read a matrix declaring many or a bare project
declaring none.  Each gets a single-environment resolve against a shared
:class:`~nab_project.fetch.coordinator.FetchCoordinator`, so a package's listing is
read once across them, a version's wheel metadata once per wheel they
pick, and an sdist's ``PKG-INFO`` once per archive URL.

A declared conflict, matrix or not, is where a resolve produces more than
one result for an environment.  Directly co-selecting two members of an
exclusive set forks: each member gets its own resolve and its pins carry a
membership clause, so one lock serves both.  A selection that reaches two
members only transitively (an umbrella extra or group) has no fork to
carry the second, so it is refused.

This module reads the project, plans the forks and assembles the lock
input; the search lives in :mod:`nab_project._resolve.engine`.
"""

from __future__ import annotations

__lazy_modules__ = (
    "asyncio",
    "collections",
    "concurrent.futures",
    "itertools",
    "nab_project",
    "nab_project._resolve.cache",
    "nab_project._resolve.engine",
    "nab_project._resolve.port",
    "nab_project.conflicts",
    "nab_project.inputs",
    "nab_project.lockfile",
    "nab_project.project_input.workspace",
    "nab_provider.errors",
    "nab_provider.marker_holds",
    "nab_provider.pep508",
    "nab_provider.provider",
    "nab_provider.requirements_file",
    "nab_provider.target",
    "nab_resolver.errors",
    "packaging.markers",
    "packaging.ranges",
    "packaging.utils",
    "pathlib",
    "tempfile",
)

import asyncio
import itertools
import logging
import tempfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import (
    AbstractContextManager,
    ExitStack,
    contextmanager,
    nullcontext,
    suppress,
)
from pathlib import Path
from typing import TYPE_CHECKING, Final

from packaging.markers import Marker
from packaging.ranges import VersionRange
from packaging.utils import canonicalize_name

from nab_candidates.records import HashableRecord, Record
from nab_provider.errors import ConfigError
from nab_provider.marker_holds import DependencyMarkerEvaluator, dependency_marker_holds
from nab_provider.pep508 import parse_requirement
from nab_provider.provider import ListingFilterCache
from nab_provider.requirements_file import (
    InvalidProjectRequirementError,
    expand_extra_requirements,
    expand_group_includes,
    expand_self_extras,
    iter_group_requirements,
    self_extra_markers,
)
from nab_provider.target import (
    UNBOUNDABLE_MARKER_VARIABLES,
    MicroBoundaries,
    NonIntervalMarkerError,
    ResolveTarget,
    environment_declaration,
    marker_variables,
    micro_boundaries,
)
from nab_provider.value import FACTORY, FactoryDefault, factory_value
from nab_resolver.errors import ResolutionError

from ._compat import override
from ._resolve.cache import resolve_cache_scope
from ._resolve.engine import (
    EnvSignature,
    InstallContexts,
    ProgressSink,
    ResolveFork,
    ResolveResult,
    TargetResult,
    _EngineSettings,
    _resolve_with_micro_narrowing,
    env_signature,
)
from ._resolve.port import ProjectFetchPort
from .build_policy import builds_remote_sdists
from .conflicts import (
    ConflictFork,
    ConflictKind,
    ConflictSelectionError,
    ConflictSet,
    conflict_forks,
    validate_conflict_exclusions,
    validate_conflict_minimums,
)
from .fetch.coordinator import DEFAULT_MAX_CONCURRENCY, FetchCoordinator
from .fetch.indexes import index_cache_floors, index_routes
from .inputs import ResolveInputs
from .lockfile.model import LockInput, TargetLock
from .project_input import pyproject as pyproject_files
from .project_input.document import InputFormat, read_input_document
from .project_input.workspace import workspace_document

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping, Sequence

    from packaging.requirements import Requirement
    from packaging.version import Version

    from nab_index.cache import OnDiskCache
    from nab_index.http.transport import AsyncHttpTransport
    from nab_provider.fetch_port import PrefetchSettings
    from nab_provider.provider import ResolutionStrategy
    from nab_provider.resolver_inputs import MarkerHolds

    from .lockfile.preferences import SavedPreferences
    from .project_input.prepared import PreparedProjectInput


__all__ = [
    "InstallContexts",
    "ProgressSink",
    "ProjectFetchPort",
    "ResolveBatch",
    "ResolveFork",
    "ResolveResult",
    "TargetResult",
    "active_group_names",
    "build_lock_input",
    "inputs_for_build_requirements",
    "plan_project_inputs",
    "resolve_for_targets",
    "resolve_with_coordinator",
]


_logger = logging.getLogger(__name__)


class ResolveBatch(AbstractContextManager["ResolveBatch"]):
    """Share index data between sequential resolutions on one HTTP backend.

    Keep one coordinator open while its routing and build policy are compatible.
    Switching policy or leaving the batch closes its transport and worker.
    """

    def __init__(self, transport_factory: Callable[[], AsyncHttpTransport]) -> None:
        """Create transports on demand, after validating a plan's inputs."""
        self.transport_factory = transport_factory
        self._stack = ExitStack()
        self._active: tuple[tuple[object, ...], FetchCoordinator] | None = None

    def close(self) -> None:
        """Release the active index and its transport."""
        self._active = None
        self._stack.close()

    @override
    def __exit__(self, *args: object) -> None:
        """Close the active coordinator even if a later plan failed."""
        self.close()

    def coordinator(
        self,
        scope: tuple[object, ...],
        factory: Callable[[AsyncHttpTransport], FetchCoordinator],
    ) -> FetchCoordinator:
        """Reuse the active fetcher while all its source and build settings match."""
        if self._active is not None and self._active[0] == scope:
            return self._active[1]

        self.close()
        transport = self.transport_factory()
        try:
            context = factory(transport)
        except BaseException:
            _close_transport(transport)
            raise

        coordinator = self._stack.enter_context(context)
        self._active = (scope, coordinator)
        return coordinator


def _close_transport(transport: AsyncHttpTransport) -> None:
    """Close an unclaimed transport outside any event loop on this thread."""
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(asyncio.run, transport.aclose()).result()


def resolve_for_targets(  # noqa: PLR0913 - the knobs of a project resolve
    path: Path,
    transport: AsyncHttpTransport | ResolveBatch,
    *,
    targets: Sequence[ResolveTarget],
    inputs: ResolveInputs | None = None,
    input_format: InputFormat = InputFormat.PROJECT,
    cache_dir: Path | None = None,
    offline: bool = False,
    groups: Sequence[str] = (),
    extras: Sequence[str] = (),
    build_requirements: bool = False,
    include_dependency_requirements: bool = False,
    resolution_strategy: ResolutionStrategy | None = None,
    lock_preferences: SavedPreferences | None = None,
    reconcile_build_variants: bool = False,
    progress: ProgressSink | None = None,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    prefetch_settings: PrefetchSettings | None = None,
    build_transport_factory: Callable[[], AsyncHttpTransport] | None = None,
    project_input: PreparedProjectInput | None = None,
    prepared_metadata: OnDiskCache | None = None,
    prepare_local_builds: bool = False,
) -> ResolveResult:
    """Resolve the project at ``path`` for each of ``targets``.

    ``targets`` are the environments the host chose to resolve for and
    ``inputs`` the settings it read out of the project.
    This call owns a supplied transport and closes it even when preparation fails.
    Pass a ResolveBatch to share fetches across sequential calls on one backend.
    ``cache_dir`` and ``offline`` are runtime overrides from the CLI.
    ``prefetch_settings`` overrides the transport's recommended metadata windows.
    ``build_transport_factory`` creates fresh clients for build dependencies;
    omitting it selects urllib3 for those fetches.

    ``groups`` and ``extras`` name PEP 735 groups and
    ``[project.optional-dependencies]`` keys to fold in;
    ``resolution_strategy`` overrides ``inputs.resolution`` when set.

    ``include_dependency_requirements`` retains active declarations on each
    successful target's lock. Roots and constraints remain separate.

    ``reconcile_build_variants`` tries shared version preferences for builds
    with identical markers before a pylock writer checks their selections.

    ``build_requirements`` resolves ``[build-system].requires`` instead of
    the project's dependencies; neither ``groups`` nor ``extras`` mean
    anything there, so passing either raises.

    A target that cannot be resolved is a failed :class:`TargetResult`,
    not an exception, so a matrix reports every failed target, not only
    the first.  Everything else (an unreadable pyproject, a conflicting
    selection, an unsupported source) raises.
    """
    try:
        inputs = ResolveInputs() if inputs is None else inputs
        if build_requirements:
            _validate_build_selection(groups, extras)
            inputs = inputs_for_build_requirements(inputs)

        forks, base_requirements = plan_project_inputs(
            path,
            inputs,
            targets,
            groups=groups,
            extras=extras,
            build_requirements=build_requirements,
            input_format=input_format,
            project_input=project_input,
        )

        routes = index_routes(inputs)
        floors = index_cache_floors(inputs)

        def make_coordinator(client: AsyncHttpTransport) -> FetchCoordinator:
            return FetchCoordinator(
                client,
                indexes=list(inputs.indexes),
                cache_dir=cache_dir,
                offline=offline,
                start_on_demand=True,
                cache_file_filters=not isinstance(transport, ResolveBatch),
                index_routes=routes,
                index_cache_floors=floors,
                on_fetch=progress.on_fetch if progress is not None else None,
                build_config=inputs,
                build_transport_factory=build_transport_factory,
                max_concurrency=max_concurrency,
                prefetch_settings=prefetch_settings,
                prepared_metadata=prepared_metadata,
                prepare_local_builds=prepare_local_builds,
            )

        coordinator_context: AbstractContextManager[FetchCoordinator]
        if isinstance(transport, ResolveBatch):
            # Index evidence follows its route and freshness policy. A remote
            # or local backend build can resolve its own dependencies.
            scope = (
                inputs.indexes,
                routes,
                floors,
                cache_dir,
                offline,
                max_concurrency,
                prefetch_settings,
                prepared_metadata,
                prepare_local_builds,
                progress,
                (inputs, build_transport_factory)
                if inputs.local_sources or builds_remote_sdists(inputs)
                else None,
            )
            coordinator_context = nullcontext(
                transport.coordinator(scope, make_coordinator)
            )
        else:
            coordinator_context = make_coordinator(transport)
    except BaseException:
        # The caller may already be running an event loop on this thread.
        if not isinstance(transport, ResolveBatch):
            _close_transport(transport)
        raise

    with coordinator_context as coordinator:
        return resolve_with_coordinator(
            coordinator,
            targets,
            inputs=inputs,
            cache_dir=cache_dir,
            forks=forks,
            base_requirements=base_requirements,
            resolution_strategy=resolution_strategy,
            lock_preferences=lock_preferences,
            reconcile_build_variants=reconcile_build_variants,
            progress=progress,
            release_refused_wheels=not isinstance(transport, ResolveBatch),
            include_dependency_requirements=include_dependency_requirements,
        )


def _validate_build_selection(groups: Sequence[str], extras: Sequence[str]) -> None:
    """Reject group or extra selection for build requirements."""
    if groups or extras:
        msg = "a build-requirements resolve has no groups or extras to select"
        raise ValueError(msg)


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
) -> tuple[list[ResolveFork], list[Requirement] | None]:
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
    return _plan_forks(
        path, tables, inputs, targets, extras=tuple(extras), groups=effective_groups
    )


def resolve_with_coordinator(  # noqa: PLR0913 - the knobs of a bare resolve
    coordinator: ProjectFetchPort,
    targets: Sequence[ResolveTarget],
    requirements: Sequence[Requirement] = (),
    *,
    inputs: ResolveInputs | None = None,
    cache_dir: Path | None = None,
    forks: Sequence[ResolveFork] | None = None,
    base_requirements: Sequence[Requirement] | None = None,
    resolution_strategy: ResolutionStrategy | None = None,
    lock_preferences: SavedPreferences | None = None,
    align_across_targets: bool = True,
    reconcile_build_variants: bool = False,
    preferences: Mapping[str, Version] | None = None,
    progress: ProgressSink | None = None,
    marker_holds: MarkerHolds | None = None,
    release_refused_wheels: bool = False,
    include_dependency_requirements: bool = False,
    lookahead_versions: int | None = None,
) -> ResolveResult:
    """Resolve ``targets`` against an already-open coordinator.

    ``lookahead_versions`` overrides its initial candidate-prefetch window.

    ``include_dependency_requirements`` retains active declarations on each
    successful target's lock. Roots and constraints remain separate.

    With ``forks`` every target is resolved once per fork, each fork's
    ``selection`` stamped onto the target; without them the resolve runs
    once per target against ``requirements``.

    ``align_across_targets`` threads each target's pins forward as
    preferences for the next, so a package the matrix does not force
    apart keeps one version across targets.  ``preferences`` seeds that,
    e.g. from a previous lock.

    ``reconcile_build_variants`` also revisits indistinguishable builds with
    the versions already selected and their componentwise oldest combination.
    It does not exhaustively search for a common solution. Each trial uses
    the target's normal provider checks; the lock writer still validates it.

    ``lock_preferences`` selects an explicit checked-model policy: try applicable
    prior versions unchanged, then fall back to ordinary version preferences.
    It cannot be combined with ``preferences``. Current provider checks run
    in either path.

    ``base_requirements`` are the no-member requirements (the project
    deps plus any non-conflicting selection).  When given, a final base
    pass resolves them per target; pass it only when conflict forks ran.

    ``marker_holds`` decides whether a root requirement's marker holds for
    a target's environment. Without one, roots use
    :func:`~nab_provider.marker_holds.dependency_marker_holds` semantics.
    A host with its own marker machinery passes that instead and keeps
    ``nab_markersets`` off the engine's path.

    ``release_refused_wheels`` drops the URL, hashes and sidecar
    declaration of every wheel a target's tags refuse.  The records come
    from ``coordinator`` and outlive the resolve, so pass it only when
    nothing else reads them.  A matrix keeps the payload either way: one
    target's refusal is another target's candidate.
    """
    if preferences is not None and lock_preferences is not None:
        message = "pass preferences or lock_preferences, not both"
        raise ValueError(message)
    if lookahead_versions is None:
        lookahead_versions = coordinator.prefetch_settings.lookahead_versions
    inputs = ResolveInputs() if inputs is None else inputs
    with (
        _source_root(cache_dir, inputs) as source_root,
        resolve_cache_scope(cache_dir) as cache,
    ):
        settings = _EngineSettings(
            coordinator=coordinator,
            inputs=inputs,
            source_root=source_root,
            align=align_across_targets,
            reconcile_build_variants=reconcile_build_variants,
            resolution=(
                resolution_strategy
                if resolution_strategy is not None
                else inputs.resolution
            ),
            marker_holds=(
                DependencyMarkerEvaluator() if marker_holds is None else marker_holds
            ),
            progress=progress,
            include_dependency_requirements=include_dependency_requirements,
            lookahead_versions=lookahead_versions,
            listing_filter_cache=ListingFilterCache(
                len({target.python_full_version for target in targets}),
                target_count=len(targets),
            ),
            release_refused_wheels=release_refused_wheels and len(targets) == 1,
            # Preference keys propose a trial; their versions are checked live.
            preferred_names=(
                set(lock_preferences.known_packages)
                if lock_preferences is not None
                else FACTORY
            ),
            lock_preferences=lock_preferences,
        )

        fork_list = (
            list(forks) if forks is not None else [ResolveFork((), tuple(requirements))]
        )
        if (
            cache_dir is not None
            and len(inputs.local_sources) > 1
            and len(fork_list) == 1
            and not fork_list[0].selection
            and coordinator.can_prepare_build_metadata
        ):
            from ._build.preparation import plan_build_input_preparation  # noqa: PLC0415 - optional local-build path

            cache.preparation = plan_build_input_preparation(
                inputs, fork_list[0].requirements, cache_dir
            )
        constraints = [parse_requirement(text) for text in inputs.constraints]

        return _resolve_with_micro_narrowing(
            list(targets),
            fork_list,
            constraints,
            settings,
            preferences,
            base_requirements,
        )


@contextmanager
def _source_root(
    cache_dir: Path | None, inputs: ResolveInputs
) -> Generator[Path | None, None, None]:
    """Yield the directory a declared VCS or archive source materialises under.

    With caching off there is no cache root, but the source still has to be
    materialised to read its version and dependencies, so the run gets a
    temporary directory.
    """
    if cache_dir is not None or not (inputs.vcs_sources or inputs.archive_sources):
        yield cache_dir
        return

    with tempfile.TemporaryDirectory(
        prefix="nab-sources-", ignore_cleanup_errors=True
    ) as scratch:
        yield Path(scratch)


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


def build_lock_input(
    result: ResolveResult,
    *,
    inputs: ResolveInputs | None = None,
    extras: Sequence[str] = (),
    dependency_groups: Sequence[str] = (),
    created_by: str = "nab",
) -> LockInput:
    """Assemble the lock input from a finished resolve.

    Every target that resolved contributes its pins, its forward
    dependency edges, and the environment it declares (see
    :func:`_declared_environments`).  A target that failed contributes
    nothing.

    ``extras`` and ``dependency_groups`` are this run's selection;
    ``default-groups``, the conflicts and ``base-group`` are project
    policy and come from ``inputs``.
    """
    inputs = ResolveInputs() if inputs is None else inputs
    targets: dict[str, TargetLock] = {}
    consulted: defaultdict[EnvSignature, set[Marker]] = defaultdict(set)
    declaring: list[ResolveTarget] = []
    for tr in result.target_results:
        if tr.lock is None:
            continue

        targets[tr.target.label] = tr.lock

        declaring.append(tr.target)
        consulted[env_signature(tr.target)] |= tr.consulted

    declarations = _declared_environments(declaring, consulted)
    return LockInput(
        workspace_version_overrides=inputs.local_workspace_versions,
        uv_packages=inputs.uv_packages,
        workspace_members=inputs.workspace_root_members,
        targets=targets,
        env_base_names=dict(result.env_base_names),
        target_environments=declarations,
        environments=[Marker(text) for text in dict.fromkeys(declarations.values())],
        requires_python=inputs.requires_python,
        created_by=created_by,
        extras=tuple(extras),
        dependency_groups=tuple(dependency_groups),
        default_groups=inputs.default_groups,
        conflicts=inputs.conflicts,
        base_group=inputs.base_group,
        build_group=inputs.build_group,
    )


def _declared_environments(
    declaring: Sequence[ResolveTarget],
    consulted: Mapping[EnvSignature, set[Marker]],
) -> dict[str, str]:
    """Collect the PEP 751 environment declaration for each target label.

    Every dependency whose marker was False on a target was dropped there,
    so an installer answering one of those markers differently needs a
    different package set.  Each declaration is built from the markers that
    target's resolve read (see
    :func:`~nab_provider.target.environment_declaration`).
    """
    # A matrix consults the same marker on every target it expands to.
    texts = {str(marker) for markers in consulted.values() for marker in markers}
    variables: set[str] = set()
    for text in texts:
        variables |= marker_variables(text)

    unboundable = sorted(variables & UNBOUNDABLE_MARKER_VARIABLES)
    if unboundable:
        _logger.warning(
            "A marker in this resolve consults %s, which names the resolving"
            " machine's kernel build; the lockfile cannot declare it, so an"
            " installer whose value differs will still accept this lock and"
            " miss the dependencies that marker selects.",
            ", ".join(unboundable),
        )

    for target in declaring:
        if target.implementation == "cpython":
            continue
        consulted_names: set[str] = set()
        for marker in consulted[env_signature(target)]:
            consulted_names |= marker_variables(str(marker))
        if "implementation_version" in consulted_names:
            _logger.warning(
                "A marker in this resolve consults implementation_version on a"
                " non-CPython target; the value nab uses there is the Python"
                " level, not the interpreter's release, so the lockfile leaves"
                " that axis open and an installer whose value differs will"
                " still accept this lock and miss the dependencies that marker"
                " selects."
            )
            break

    return {
        target.label: environment_declaration(target, consulted[env_signature(target)])
        for target in declaring
    }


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
    """Read every table the resolve needs off one parse of ``path``.

    The document is not returned, so the resolve holds the tables it reads
    rather than the whole file.
    """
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
    if overrides := inputs.local_workspace_versions:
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
    """Return the group names active by configuration rather than by selection."""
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
    the plan forked; see :func:`resolve_with_coordinator`.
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
    # Forks of an extra-based conflict share a group selection, so the
    # group-pair scan runs once per distinct one.
    scanned_group_selections: set[tuple[str, ...]] = set()
    for fork in plan:
        if inputs.conflicts:
            _check_conflict_exclusions(
                inputs.conflicts,
                tables,
                fork.active_extras,
                (*fork.active_groups, *fork.active_configured),
                targets,
            )

        if (
            len(fork.active_groups) > 1
            and fork.active_groups not in scanned_group_selections
        ):
            scanned_group_selections.add(fork.active_groups)
            _check_group_disjointness(
                _group_requirements_by_group(
                    tables.groups, fork.active_groups, path, project=tables
                ),
                targets,
            )

        project, carried = _carried_by(
            fork, inputs, project_requirements, build_requirements
        )
        forks.append(
            ResolveFork(
                selection=fork.selection,
                requirements=tuple(
                    _fork_requirements(
                        path, tables, fork, project=project, selectors=carried
                    )
                ),
                contexts=InstallContexts(
                    project=project,
                    selectors=_selector_requirements(
                        path, tables, fork, contexts=carried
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
            path, tables, base_fork, project=base_project, selectors=base_carried
        )
    return forks, base_requirements


def _selector_requirements(
    path: Path,
    tables: _ProjectTables,
    fork: ConflictFork,
    *,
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

    per_group = _group_requirements_by_group(
        tables.groups, fork.active_groups, path, project=tables
    )
    for group, requirements in per_group.items():
        member = (ConflictKind.GROUP.value, str(canonicalize_name(group)))
        selectors[member] = tuple(requirements)
    return selectors


def _fork_requirements(
    path: Path,
    tables: _ProjectTables,
    fork: ConflictFork,
    *,
    project: Sequence[Requirement],
    selectors: Mapping[str, tuple[Requirement, ...]],
) -> list[Requirement]:
    """Fold one fork's contexts, groups and extras into one requirement list.

    ``project`` and ``selectors`` are the configured contexts this fork
    carries, empty where a declared conflict put one in another fork.
    """
    requirements = list(project)
    for group_requirements in selectors.values():
        requirements.extend(group_requirements)
    requirements.extend(
        _group_requirements(tables.groups, fork.active_groups, path, project=tables)
    )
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

    A bare-minor target's ``python_full_version`` is the synthesized
    ``{minor}.0`` floor, so a self reference gated on ``python_full_version
    >= "3.10.4"`` answers for the whole minor from that floor and a member
    reached only above the boundary is never seen.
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

    The self-extra closure is walked without an environment, so it carries
    markers from branches this target never reaches; one that cannot tile the
    minor is skipped rather than raised on.  A marker a resolve does consult
    still raises, from the micro-narrowing loop.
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

    A member behind a marker-gated self reference is active only where that
    marker holds, so the closure is expanded per environment (see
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
    """Name the offending tuple, when there is more than one to name."""
    if len(targets) == 1:
        return exc
    return ConflictSelectionError(f"{exc} (tuple {target.label})")


def _group_package_ranges(
    requirements: list[Requirement], environment: Mapping[str, str]
) -> tuple[dict[str, VersionRange], dict[str, list[str]]]:
    """Fold one group's direct requirements into per-package ranges.

    Filter markers, canonicalise names, and intersect ranges as in
    :func:`nab_provider.resolver_inputs.build_resolver_inputs`. Skip URL
    requirements and retain requirement strings for conflict messages.
    """
    ranges: dict[str, VersionRange] = {}
    sources: dict[str, list[str]] = defaultdict(list)
    for req in requirements:
        if req.marker is not None and not dependency_marker_holds(
            req.marker, environment
        ):
            continue
        if req.url is not None:
            continue
        name = str(canonicalize_name(req.name))
        # A bare requirement enters without arbitrary-string admission, so
        # subset and equality checks stay consistent with algebra-derived
        # full-bounded terms. The accumulator identity keeps admission, so
        # === literals survive their first intersection.
        previous = ranges.get(name, VersionRange.full())
        term = (
            req.specifier.to_range()
            if req.specifier
            else VersionRange.full(admit_arbitrary=False)
        )
        ranges[name] = previous & term
        sources[name].append(str(req))
    return ranges, sources


class _SelfEmptyGroup(HashableRecord):
    """One group whose own requirements on a package leave no version."""

    __slots__ = __match_args__ = ("group", "package", "reqs")

    group: Final[str]
    package: Final[str]
    reqs: Final[str]

    def __init__(self, group: str, package: str, reqs: str) -> None:
        self.group = group
        self.package = package
        self.reqs = reqs


class _GroupConflict(HashableRecord):
    """One direct group-vs-group conflict on a single package.

    Group names are stored sorted so the conflict has a stable identity.
    """

    __slots__ = __match_args__ = (
        "left_group",
        "right_group",
        "package",
        "left_req",
        "right_req",
    )

    left_group: Final[str]
    right_group: Final[str]
    package: Final[str]
    left_req: Final[str]
    right_req: Final[str]

    def __init__(
        self,
        left_group: str,
        right_group: str,
        package: str,
        left_req: str,
        right_req: str,
    ) -> None:
        self.left_group = left_group
        self.right_group = right_group
        self.package = package
        self.left_req = left_req
        self.right_req = right_req


def _find_group_conflicts(
    per_group: Mapping[str, list[Requirement]],
    environment: Mapping[str, str],
) -> tuple[list[_SelfEmptyGroup], list[_GroupConflict]]:
    """Find contradictions within and between groups on this environment."""
    self_empty: list[_SelfEmptyGroup] = []

    # Index satisfiable ranges by package so only groups that share one are paired.
    # Group order keeps the two names in each diagnostic stable.
    requirers: defaultdict[str, list[tuple[str, VersionRange, list[str]]]] = (
        defaultdict(list)
    )
    for group in sorted(per_group):
        ranges, sources = _group_package_ranges(per_group[group], environment)
        for package, package_range in ranges.items():
            if package_range.is_empty:
                self_empty.append(
                    _SelfEmptyGroup(group, package, ", ".join(sources[package]))
                )
                continue
            requirers[package].append((group, package_range, sources[package]))

    conflicts: list[_GroupConflict] = []
    for package, group_ranges in requirers.items():
        for left, right in itertools.combinations(group_ranges, 2):
            left_group, left_range, left_sources = left
            right_group, right_range, right_sources = right
            if (left_range & right_range).is_empty:
                conflicts.append(
                    _GroupConflict(
                        left_group=left_group,
                        right_group=right_group,
                        package=package,
                        left_req=", ".join(left_sources),
                        right_req=", ".join(right_sources),
                    )
                )

    return self_empty, conflicts


def _tuple_scope(labels: set[str], targets: Sequence[ResolveTarget]) -> str:
    """Name the tuples a finding holds on, when there is more than one."""
    if len(targets) == 1:
        return ""
    return f" for tuple(s) {', '.join(sorted(labels))}"


def _check_group_disjointness(
    per_group: Mapping[str, list[Requirement]],
    targets: Sequence[ResolveTarget],
) -> None:
    """Raise on a group that cannot hold on its own, or on a conflicting pair.

    A finding is reported when it holds on any target.
    """
    self_empty: dict[_SelfEmptyGroup, set[str]] = defaultdict(set)
    affected: dict[_GroupConflict, set[str]] = defaultdict(set)
    for target in targets:
        empty_groups, conflicts = _find_group_conflicts(per_group, target.marker_env)
        for empty in empty_groups:
            self_empty[empty].add(target.label)
        for conflict in conflicts:
            affected[conflict].add(target.label)

    if not self_empty and not affected:
        return

    clauses: list[str] = []
    for empty in sorted(self_empty, key=lambda e: (e.group, e.package)):
        where = _tuple_scope(self_empty[empty], targets)
        clauses.append(
            f"Dependency group {empty.group!r} has conflicting requirements on"
            f" {empty.package!r}{where}: {empty.reqs}."
        )

    for conflict in sorted(
        affected,
        key=lambda c: (c.left_group, c.right_group, c.package),
    ):
        where = _tuple_scope(affected[conflict], targets)
        clauses.append(
            f"Dependency groups {conflict.left_group!r} and"
            f" {conflict.right_group!r} conflict on {conflict.package!r}{where}:"
            f" group {conflict.left_group!r} requires {conflict.left_req} but group"
            f" {conflict.right_group!r} requires {conflict.right_req}."
        )

    raise ResolutionError("; ".join(clauses))
