"""The resolve step ``nab lock`` and ``nab download`` share.

Group and extra selection, the transport a run fetches over, the
project config load, and the resolve itself with the ladder that maps
its failures to exit codes.

Only those two command modules import this, which is what keeps the
resolver and the lockfile readers off ``nab cache`` and ``nab config``.
"""

from __future__ import annotations

__lazy_modules__ = (
    "functools",
    "gc",
    "nab._run",
    "nab.config.model",
    "nab.output",
    "nab_project.lockfile.errors",
    "nab_project.project_input.pyproject",
    "nab_project.project_input.workspace",
    "nab_project.resolve",
    "nab_provider.errors",
    "nab_provider.provider",
    "nab_provider.requirements.project",
    "nab_provider.targets.boundaries",
    "nab_provider.targets.environment",
    "nab_provider.targets.markers",
    "nab_resolver.diagnostics",
    "nab_resolver.errors",
    "sys",
    "tomli",
)

import gc
import sys
from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING

import tomli

from nab_index.http.transport import (
    DeferredHttpTransport,
    prefetch_settings_for_backend,
)
from nab_project.lockfile.errors import MissingSdistError
from nab_project.project_input.document import InputFormat
from nab_project.project_input.errors import InputChangedError, ScriptMetadataError
from nab_project.project_input.pyproject import (
    InvalidProjectTableError,
    MissingProjectTableError,
    dependency_groups,
    project_optional_dependencies,
)
from nab_project.project_input.workspace import WorkspaceDiscoveryError
from nab_project.resolve import ResolveBatch, resolve_for_targets
from nab_project.toml_io import load_path
from nab_provider.errors import (
    IndexAccessError,
    MetadataHashMismatchError,
    SdistHashMismatchError,
    WheelHashMismatchError,
)
from nab_provider.provider import (
    InvalidUploadTimeError,
    MetadataError,
    MissingExtraError,
    SiblingMetadataDivergenceError,
    SourceNameMismatchError,
)
from nab_provider.requirements.project import InvalidProjectRequirementError
from nab_provider.sources.vcs_admission import UnsupportedVcsError
from nab_provider.targets.boundaries import (
    NonIntervalMarkerError,
)
from nab_provider.targets.environment import (
    UnevaluableMarkerError,
)
from nab_provider.targets.markers import (
    IntractableMarkerError,
)
from nab_resolver.diagnostics import DiagnosticMessage, Suggestion
from nab_resolver.errors import ResolutionError

from . import _entry
from ._run import require_pyproject_file
from .config.model import (
    ConfigError,
    NabProjectConfig,
    plan_targets,
    read_pyproject_config,
)
from .output import Verbosity, printer

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping
    from datetime import datetime
    from pathlib import Path

    from nab_index.http.transport import AsyncHttpTransport
    from nab_project.inputs import ResolveInputs
    from nab_project.lockfile.preferences import SavedPreferences
    from nab_project.project_input.prepared import PreparedProjectInput
    from nab_project.resolve import ResolveResult
    from nab_provider.requirements.declarations import DependencyDeclaration
    from nab_provider.targets.model import ResolveTarget

    from .config.ladder import Layer
    from .output import ProgressReporter


def resolve_project_selection(
    path: Path,
    *,
    groups: tuple[str, ...] = (),
    all_groups: bool = False,
    extras: tuple[str, ...] = (),
    all_extras: bool = False,
    project_document: Mapping[str, object] | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Validate and expand group and extra selections from one project read."""
    document = project_document
    selected: list[tuple[str, ...]] = []
    for name, options, include_all, reader in (
        ("groups", groups, all_groups, dependency_groups),
        ("extras", extras, all_extras, project_optional_dependencies),
    ):
        if include_all and options:
            printer().error(f"--all-{name} and --{name} are mutually exclusive")
            raise SystemExit(1)
        if not (include_all or options):
            selected.append(())
            continue

        if document is None:
            document = _load_selection_document_or_exit(path)

        try:
            defined = reader(document)
        except (TypeError, InvalidProjectRequirementError) as e:
            printer().error(e, prefix=f"in {path}: ")
            raise SystemExit(1) from None

        selected.append(
            tuple(defined) if include_all else tuple(dict.fromkeys(options))
        )

    selected_groups, selected_extras = selected
    return selected_groups, selected_extras


def _load_selection_document_or_exit(path: Path) -> Mapping[str, object]:
    document = require_pyproject_file(path)
    if document is not None:
        return document

    # The input guard defers read and parse diagnostics to its caller.
    try:
        return load_path(path)
    except OSError as e:
        printer().error(f"cannot read {path}: {e}")
        raise SystemExit(1) from None
    except (UnicodeDecodeError, tomli.TOMLDecodeError) as e:
        printer().error(f"{path} is not valid TOML: {e}")
        raise SystemExit(1) from None


def _make_urllib3_transport() -> AsyncHttpTransport:
    """Return a urllib3 transport, importing urllib3 and truststore to build it."""
    from nab_index.http.urllib3 import (  # noqa: PLC0415
        Urllib3AsyncTransport,
    )

    return Urllib3AsyncTransport()


def make_transport(backend: str) -> AsyncHttpTransport:
    """Return the transport for ``backend``.

    Optional transports are imported only when selected.
    """
    if backend not in {"httpx", "httpx2"}:
        return _make_urllib3_transport()

    try:
        if backend == "httpx":
            from nab_index.http.httpx import (  # noqa: PLC0415 - optional dependency
                HttpxAsyncTransport,
            )

            return HttpxAsyncTransport()

        from nab_index.http.httpx2 import (  # noqa: PLC0415 - optional dependency
            Httpx2AsyncTransport,
        )

        return Httpx2AsyncTransport()
    except Exception as exc:
        printer().error(_transport_error(backend, exc))
        raise SystemExit(1) from exc


def _transport_error(backend: str, exc: Exception) -> DiagnosticMessage:
    """Keep initialization errors and missing optional dependencies distinct."""
    missing = exc.name if isinstance(exc, ModuleNotFoundError) else None
    if missing not in {backend, "h2"}:
        return DiagnosticMessage(f"cannot initialize {backend} transport: {exc}")

    message = (
        f"{backend} is not installed"
        if missing == backend
        else f"{backend} is installed without HTTP/2 support"
    )
    hint = f"install 'nab[{backend}]' in the environment that runs Nab"
    return DiagnosticMessage(message, suggestions=(Suggestion(hint),))


def make_resolve_transport(backend: str) -> AsyncHttpTransport:
    """Defer the default client; initialize optional backends before resolution.

    Missing optional dependencies exit the CLI, so those clients must be built on
    the main thread. Cached resolutions need no default HTTP client.
    """
    if backend == "urllib3":
        return DeferredHttpTransport(
            _make_urllib3_transport, prefetch_settings_for_backend("urllib3")
        )

    return make_transport(backend)


def load_config_or_exit(
    path: Path,
    *,
    discover_workspace: bool = True,
    anchor: datetime | None = None,
    cli_overrides: Mapping[str, object] | None = None,
    input_format: InputFormat = InputFormat.PROJECT,
    project_input: PreparedProjectInput | None = None,
    project_document: Mapping[str, object] | None = None,
    plan_settings: Layer | None = None,
) -> NabProjectConfig:
    if project_document is None:
        project_document = require_pyproject_file(path, input_format=input_format)

    try:
        return read_pyproject_config(
            path,
            discover_workspace=discover_workspace,
            anchor=anchor,
            cli_overrides=cli_overrides,
            input_format=input_format,
            project_input=project_input,
            project_document=project_document,
            plan_settings=plan_settings,
        )
    except (ConfigError, InputChangedError) as exc:
        printer().error(exc)
        raise SystemExit(1) from None
    except WorkspaceDiscoveryError as exc:
        printer().error(exc, prefix="workspace discovery error: ")
        raise SystemExit(1) from None


def plan_targets_or_exit(config: NabProjectConfig) -> tuple[ResolveTarget, ...]:
    """Plan and validate targets before consulting a saved lock or opening a transport.

    ``nab lock --reproduce`` would otherwise report a stale lock and print a
    refresh command carrying the value that was refused.
    """
    try:
        return plan_targets(config)
    except ConfigError as exc:
        printer().error(exc)
        raise SystemExit(1) from None


@contextmanager
def _collector_paused() -> Generator[None, None, None]:
    """Pause collection during a standalone resolve and promote its allocations."""
    if not _entry.process_owns_collector:
        yield
        return

    gc.disable()
    try:
        yield
    finally:
        # Move the resolve graph out of generation zero before collection resumes.
        if hasattr(gc, "freeze"):
            gc.freeze()
            gc.unfreeze()
        gc.enable()


def resolve_or_exit(  # noqa: PLR0913 - one argument per resolve_for_targets keyword
    path: Path,
    *,
    inputs: ResolveInputs,
    targets: tuple[ResolveTarget, ...],
    cache_dir: Path | None,
    offline: bool,
    transport: AsyncHttpTransport | ResolveBatch,
    failure_prefix: str,
    http_backend: str = "urllib3",
    groups: tuple[str, ...] = (),
    extras: tuple[str, ...] = (),
    build_requirements: bool = False,
    input_format: InputFormat = InputFormat.PROJECT,
    lock_preferences: SavedPreferences | None = None,
    reconcile_build_variants: bool = False,
    include_dependency_requirements: bool = False,
    progress: ProgressReporter | None = None,
    max_concurrency: int,
    project_input: PreparedProjectInput | None = None,
    project_document: Mapping[str, object] | None = None,
) -> ResolveResult:
    """Run the resolver and map known user-facing failures to process exits.

    A returned result is always fully successful: a target that did not
    resolve is reported (one line for a single environment, a per-tuple
    block for a matrix) and the process exits 1.

    ``progress`` renders the live resolve line while ``resolve_for_targets``
    runs; it is cleared before any summary or error is written, so the two
    never collide.
    """
    try:
        try:
            with _collector_paused():
                result = resolve_for_targets(
                    path,
                    transport,
                    targets=targets,
                    inputs=inputs,
                    lock_preferences=lock_preferences,
                    reconcile_build_variants=reconcile_build_variants,
                    include_dependency_requirements=include_dependency_requirements
                    or printer().verbosity >= Verbosity.DEBUG,
                    build_transport_factory=(
                        transport.transport_factory
                        if isinstance(transport, ResolveBatch)
                        else partial(make_transport, http_backend)
                    ),
                    prepare_local_builds=(
                        http_backend == "urllib3"
                        and not isinstance(transport, ResolveBatch)
                    ),
                    cache_dir=cache_dir,
                    offline=offline,
                    groups=groups,
                    extras=extras,
                    build_requirements=build_requirements,
                    input_format=input_format,
                    progress=progress,
                    max_concurrency=max_concurrency,
                    project_input=project_input,
                    project_document=project_document,
                )
        finally:
            if progress is not None:
                progress.clear()
    except ResolutionError as e:
        printer().error(e, prefix="resolution failed: ")
        sys.exit(1)
    except (
        ScriptMetadataError,
        InputChangedError,
        UnsupportedVcsError,
        MissingExtraError,
        SiblingMetadataDivergenceError,
        SourceNameMismatchError,
        NonIntervalMarkerError,
        UnevaluableMarkerError,
        IntractableMarkerError,
        MissingSdistError,
        MetadataError,
        MetadataHashMismatchError,
        SdistHashMismatchError,
        WheelHashMismatchError,
        NotImplementedError,
        IndexAccessError,
    ) as e:
        printer().error(e, prefix=f"{failure_prefix}: ")
        sys.exit(1)
    except MissingProjectTableError:
        printer().error(f"{path} has no [project] table")
        sys.exit(1)
    except InvalidProjectTableError as e:
        printer().error(e, prefix=f"in {path}: ")
        sys.exit(1)
    except (
        InvalidUploadTimeError,
        InvalidProjectRequirementError,
        LookupError,
        ConfigError,
    ) as e:
        printer().error(e)
        sys.exit(1)

    if not result.success:
        _report_failures(result)
        sys.exit(1)

    if printer().verbosity >= Verbosity.DEBUG:
        _report_dependency_requirements(result)

    return result


def _report_dependency_requirements(result: ResolveResult) -> None:
    """Show each target's active parent declarations at debug verbosity."""
    for target_result in result.target_results:
        if target_result.lock is None:
            continue
        declarations = target_result.lock.dependency_requirements
        if declarations is None:
            continue
        declarations = target_result.dependency_requirements()
        for parent in sorted(declarations):
            prefix = (
                f"{target_result.target.label}: {parent}=={target_result.pins[parent]}"
            )
            for child in sorted(declarations[parent]):
                for requirement in declarations[parent][child]:
                    text = _declaration_message(requirement)
                    printer().stderr_line(
                        f"{prefix} requires {text}\n",
                    )


def _declaration_message(requirement: DependencyDeclaration) -> str:
    """Show the requirement and the selected parent extras that contributed it."""
    if requirement.required_without_parent_extras:
        return requirement.requirement_text
    sources = ", ".join(
        f"{requirement.parent_name}[{extra}]"
        for extra in requirement.required_for_parent_extras
    )
    return f"{requirement.requirement_text} (via {sources})"


def _report_failures(result: ResolveResult) -> None:
    """Report the targets that did not resolve.

    A resolve with one target has one error, and it is the run's error.  A
    resolve with several (a matrix's tuples, or a conflict fork's members,
    which fork in specific mode too) has one error per target, and the pins
    that did resolve are as informative as the failures, so each target gets
    a labelled block under the same ``error: resolution failed:`` line.
    """
    if len(result.target_results) <= 1:
        first = next(tr.error for tr in result.every_result if tr.error is not None)
        printer().error(first, prefix="resolution failed: ")
        return

    blocks: list[str] = []
    for tr in result.target_results:
        label = tr.target.label
        if not tr.success:
            blocks.append(f"# {label}: FAILED")
            blocks.extend(_error_lines(tr.error))
            continue
        blocks.append(f"# {label}")
        blocks.extend(f"{name}=={tr.pins[name]}" for name in sorted(tr.pins))

    # Surface base-pass failures so a successful tuple set does not
    # mask a missing base attribution.
    for br in result.base_results:
        if br.success:
            continue
        blocks.append(f"# base/{br.target.label}: FAILED")
        blocks.extend(_error_lines(br.error))

    printer().error("resolution failed:\n" + "\n".join(blocks))


def _error_lines(error: ResolutionError | None) -> list[str]:
    """Render a failed target's error as commented block lines."""
    if error is None:
        return []

    report = f"{type(error).__name__}: {printer().format_message(error)}"
    return [f"#   {line}" for line in report.splitlines()]
