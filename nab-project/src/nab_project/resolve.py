"""Resolve a project's dependencies for the environments it targets.

The host hands in one :class:`~nab_provider.targets.model.ResolveTarget` per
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

Project planning lives in :mod:`nab_project.project_input.plan` and the
search in :mod:`nab_project._resolve.engine`. This module owns their
fetch lifetime and assembles the lock input.
"""

from __future__ import annotations

__lazy_modules__ = (
    "asyncio",
    "collections",
    "concurrent.futures",
    "nab_project",
    "nab_project._resolve.cache",
    "nab_project._resolve.engine",
    "nab_project._resolve.port",
    "nab_project.inputs",
    "nab_project.lockfile",
    "nab_project.project_input.plan",
    "nab_provider.provider",
    "nab_provider.requirements.pep508",
    "nab_provider.targets.markers",
    "nab_provider.targets.model",
    "nab_provider.targets.selectors",
    "packaging.markers",
    "pathlib",
    "tempfile",
)

import asyncio
import logging
import tempfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import (
    AbstractContextManager,
    ExitStack,
    contextmanager,
    nullcontext,
)
from pathlib import Path
from typing import TYPE_CHECKING

from packaging.markers import Marker

from nab_provider.provider import ListingFilterCache
from nab_provider.requirements.pep508 import parse_requirement
from nab_provider.targets.markers import DependencyMarkerEvaluator
from nab_provider.targets.selectors import (
    UNBOUNDABLE_MARKER_VARIABLES,
    environment_declaration,
    marker_variables,
)
from nab_provider.value import FACTORY

from ._compat import override
from ._resolve.cache import resolve_cache_scope
from ._resolve.engine import (
    EngineSettings,
    EnvSignature,
    ProgressSink,
    ResolveResult,
    TargetResult,
    env_signature,
    resolve_with_micro_narrowing,
)
from ._resolve.port import ProjectFetchPort
from .build_policy import builds_remote_sdists
from .fetch.coordinator import DEFAULT_MAX_CONCURRENCY, FetchCoordinator
from .fetch.indexes import index_cache_floors, index_routes
from .inputs import ResolveInputs
from .lockfile.model import LockInput, TargetLock
from .project_input.document import InputFormat
from .project_input.plan import ResolveFork, plan_project_inputs

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping, Sequence

    from packaging.requirements import Requirement
    from packaging.version import Version

    from nab_index.cache import OnDiskCache
    from nab_index.http.transport import AsyncHttpTransport
    from nab_provider.fetch_port import PrefetchSettings
    from nab_provider.provider import ResolutionStrategy
    from nab_provider.requirements.inputs import MarkerHolds
    from nab_provider.targets.model import (
        ResolveTarget,
    )

    from .lockfile.preferences import SavedPreferences
    from .project_input.prepared import PreparedProjectInput


__all__ = [
    "ProgressSink",
    "ProjectFetchPort",
    "ResolveBatch",
    "ResolveResult",
    "TargetResult",
    "build_lock_input",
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
    project_document: Mapping[str, object] | None = None,
    prepared_metadata: OnDiskCache | None = None,
    prepare_local_builds: bool = False,
) -> ResolveResult:
    """Resolve the project at ``path`` for each of ``targets``.

    ``targets`` are the environments the host chose to resolve for and
    ``inputs`` the settings it read out of the project.
    Supply a parsed or generated ``project_document`` to use its declarations
    without reading ``path``. Keep the document unchanged during resolution.
    A prepared ``project_input`` takes precedence and checks its source files.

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
        plan = plan_project_inputs(
            path,
            inputs,
            targets,
            groups=groups,
            extras=extras,
            build_requirements=build_requirements,
            input_format=input_format,
            project_input=project_input,
            project_document=project_document,
        )
        inputs = plan.inputs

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
            forks=plan.forks,
            base_requirements=plan.base_requirements,
            resolution_strategy=resolution_strategy,
            lock_preferences=lock_preferences,
            reconcile_build_variants=reconcile_build_variants,
            progress=progress,
            release_refused_wheels=not isinstance(transport, ResolveBatch),
            include_dependency_requirements=include_dependency_requirements,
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
    :func:`~nab_provider.targets.markers.dependency_marker_holds` semantics.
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
        settings = EngineSettings(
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

        return resolve_with_micro_narrowing(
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
    requested_targets = result.requested_targets
    if requested_targets is not None and not result.success:
        requested_targets = tuple(declaring)

    return LockInput(
        workspace_version_overrides=inputs.local_workspace_versions,
        uv_packages=inputs.uv_packages,
        workspace_members=inputs.workspace_root_members,
        targets=targets,
        requested_targets=requested_targets,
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
    :func:`~nab_provider.targets.selectors.environment_declaration`).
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
