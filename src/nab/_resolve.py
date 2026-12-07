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
    "nab_provider.requirements_file",
    "nab_provider.target",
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

from nab_index.http.transport import prefetch_settings_for_backend
from nab_project.lockfile.errors import MissingHashError, MissingSdistError
from nab_project.project_input.document import InputFormat
from nab_project.project_input.errors import InputChangedError, ScriptMetadataError
from nab_project.project_input.pyproject import (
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
    UnsupportedVcsError,
)
from nab_provider.requirements_file import (
    InvalidProjectRequirementError,
    InvalidProjectTableError,
)
from nab_provider.target import (
    IntractableMarkerError,
    NonIntervalMarkerError,
    UnevaluableMarkerError,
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
    from collections.abc import Callable, Generator, Mapping
    from datetime import datetime
    from pathlib import Path

    from nab_index.http.transport import AsyncHttpTransport, HttpResponse
    from nab_project.lockfile.preferences import SavedPreferences
    from nab_project.project_input.prepared import PreparedProjectInput
    from nab_project.resolve import ResolveResult
    from nab_provider.declarations import DependencyDeclaration
    from nab_provider.provider import ResolutionStrategy

    from .config.ladder import Layer
    from .output import ProgressReporter


def _read_selection_table_or_exit(
    path: Path,
    reader: Callable[[Mapping[str, object]], Mapping[str, object]],
) -> Mapping[str, object]:
    """Read the table a selection flag expands over, exiting 1 on a bad file.

    ``nab download`` selects groups and extras before it loads the config, so
    this read can be the first to touch the pyproject and runs the path guards
    itself rather than relying on the config load having run.
    """
    require_pyproject_file(path)

    try:
        return reader(load_path(path))
    except OSError as e:
        printer().error(f"cannot read {path}: {e}")
        raise SystemExit(1) from None
    except (UnicodeDecodeError, tomli.TOMLDecodeError) as e:
        printer().error(f"{path} is not valid TOML: {e}")
        raise SystemExit(1) from None
    except (TypeError, InvalidProjectRequirementError) as e:
        printer().error(e, prefix=f"in {path}: ")
        raise SystemExit(1) from None


def resolve_group_selection(
    path: Path,
    *,
    groups: tuple[str, ...],
    all_groups: bool,
) -> tuple[str, ...]:
    """Return selected groups in declaration or CLI order, without duplicates.

    ``all_groups`` selects every declared group and cannot be combined with
    ``groups``.
    """
    if all_groups and groups:
        printer().error("--all-groups and --groups are mutually exclusive")
        sys.exit(1)
    if not (all_groups or groups):
        return ()

    defined = _read_selection_table_or_exit(path, dependency_groups)
    return tuple(defined.keys()) if all_groups else tuple(dict.fromkeys(groups))


def resolve_extra_selection(
    path: Path,
    *,
    extras: tuple[str, ...],
    all_extras: bool,
) -> tuple[str, ...]:
    """Return the canonical, deduplicated extras selection for this run."""
    if all_extras and extras:
        printer().error("--all-extras and --extras are mutually exclusive")
        sys.exit(1)
    if not (all_extras or extras):
        return ()

    defined = _read_selection_table_or_exit(path, project_optional_dependencies)
    return tuple(defined.keys()) if all_extras else tuple(dict.fromkeys(extras))


def _make_urllib3_transport() -> AsyncHttpTransport:
    """Return a urllib3 transport, importing urllib3 and truststore to build it."""
    from nab_index.http.urllib3 import (  # noqa: PLC0415
        Urllib3AsyncTransport,
    )

    return Urllib3AsyncTransport()


def _make_transport(backend: str) -> AsyncHttpTransport:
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


class _DeferredUrllib3Transport:
    """Transport that builds a urllib3 transport on the first request.

    Building one imports urllib3 and truststore, which a resolve answered
    entirely from the cache never needs.
    """

    def __init__(self) -> None:
        self._transport: AsyncHttpTransport | None = None
        self.prefetch_settings = prefetch_settings_for_backend("urllib3")

    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> HttpResponse:
        if self._transport is None:
            self._transport = _make_urllib3_transport()
        return await self._transport.get(url, headers=headers)

    async def aclose(self) -> None:
        if self._transport is not None:
            await self._transport.aclose()

    def close_without_loop(self) -> bool:
        """Close synchronously when the default transport was never needed."""
        return self._transport is None


def _make_resolve_transport(backend: str) -> AsyncHttpTransport:
    """Defer the default client; initialize optional backends before resolution.

    Missing optional dependencies exit the CLI, so those clients must be built on
    the main thread. Cached resolutions need no default HTTP client.
    """
    if backend == "urllib3":
        return _DeferredUrllib3Transport()
    return _make_transport(backend)


def _load_config(
    path: Path,
    *,
    discover_workspace: bool = True,
    anchor: datetime | None = None,
    cli_overrides: Mapping[str, object] | None = None,
    input_format: InputFormat = InputFormat.PROJECT,
    project_input: PreparedProjectInput | None = None,
    plan_settings: Layer | None = None,
) -> NabProjectConfig:
    require_pyproject_file(path, input_format=input_format)

    try:
        return read_pyproject_config(
            path,
            discover_workspace=discover_workspace,
            anchor=anchor,
            cli_overrides=cli_overrides,
            input_format=input_format,
            project_input=project_input,
            plan_settings=plan_settings,
        )
    except (ConfigError, InputChangedError) as exc:
        printer().error(exc)
        raise SystemExit(1) from None
    except WorkspaceDiscoveryError as exc:
        printer().error(exc, prefix="workspace discovery error: ")
        raise SystemExit(1) from None


def _check_targets_or_exit(config: NabProjectConfig) -> None:
    """Exit 1 when the declaration admits no target, before anything else reads it.

    ``nab lock --reproduce`` would otherwise report a stale lock and print a
    refresh command carrying the value that was refused.
    """
    try:
        plan_targets(config)
    except ConfigError as exc:
        printer().error(exc)
        sys.exit(1)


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


def _resolve(  # noqa: PLR0913, PLR0912, C901 - one wrapper per resolve_for_targets kwarg / exit-mapped error
    path: Path,
    *,
    config: NabProjectConfig,
    cache_dir: Path | None,
    offline: bool,
    transport: AsyncHttpTransport | ResolveBatch,
    failure_prefix: str,
    http_backend: str = "urllib3",
    groups: tuple[str, ...] = (),
    extras: tuple[str, ...] = (),
    build_requirements: bool = False,
    input_format: InputFormat = InputFormat.PROJECT,
    resolution_strategy: ResolutionStrategy | None = None,
    lock_preferences: SavedPreferences | None = None,
    reconcile_build_variants: bool = False,
    include_dependency_requirements: bool = False,
    progress: ProgressReporter | None = None,
    max_concurrency: int,
    project_input: PreparedProjectInput | None = None,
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
            targets = plan_targets(config)
            with _collector_paused():
                result = resolve_for_targets(
                    path,
                    transport,
                    targets=targets,
                    inputs=config.resolve_inputs(),
                    lock_preferences=lock_preferences,
                    reconcile_build_variants=reconcile_build_variants,
                    include_dependency_requirements=include_dependency_requirements
                    or printer().verbosity >= Verbosity.DEBUG,
                    build_transport_factory=(
                        transport.transport_factory
                        if isinstance(transport, ResolveBatch)
                        else partial(_make_transport, http_backend)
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
                    resolution_strategy=resolution_strategy,
                    progress=progress,
                    max_concurrency=max_concurrency,
                    project_input=project_input,
                )
        finally:
            if progress is not None:
                progress.clear()
    except ResolutionError as e:
        printer().error(f"resolution failed: {_error_text(e)}")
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
    ) as e:
        printer().error(e, prefix=f"{failure_prefix}: ")
        sys.exit(1)
    except InvalidUploadTimeError as e:
        printer().error(e)
        sys.exit(1)
    except MissingProjectTableError:
        printer().error(f"{path} has no [project] table")
        sys.exit(1)
    except InvalidProjectTableError as e:
        printer().error(e, prefix=f"in {path}: ")
        sys.exit(1)
    except InvalidProjectRequirementError as e:
        printer().error(e)
        sys.exit(1)
    except LookupError as e:
        printer().error(e)
        sys.exit(1)
    except (
        MissingHashError,
        MissingSdistError,
        MetadataError,
        MetadataHashMismatchError,
        SdistHashMismatchError,
        WheelHashMismatchError,
    ) as e:
        printer().error(e, prefix=f"{failure_prefix}: ")
        sys.exit(1)
    except NotImplementedError as e:
        printer().error(e, prefix=f"{failure_prefix}: ")
        sys.exit(1)
    except ConfigError as e:
        printer().error(e)
        sys.exit(1)
    except IndexAccessError as e:
        printer().error(e, prefix=f"{failure_prefix}: ")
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
        printer().error(f"resolution failed: {_error_text(first)}")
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
    text = f"{type(error).__name__}: {_error_text(error)}" if error is not None else ""
    return [f"#   {line}" for line in text.splitlines()]


def _error_text(error: ResolutionError) -> str:
    """Render a structured error, retaining legacy hosts' verbose report fallback."""
    if (
        printer().verbosity >= Verbosity.VERBOSE
        and error.verbose_message is not None
        and isinstance(error.args[0], str)
    ):
        return error.verbose_message
    return printer().format_message(error)
