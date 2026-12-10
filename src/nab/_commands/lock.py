"""``nab lock`` subcommand and its lockfile-emission helpers.

Wires :func:`resolve_for_targets` to the writers in
:mod:`nab_project.lockfile`, plus the per-target emission shapes a matrix
needs (a templated file per target, multi-block stdout).

The helpers this shares with :mod:`nab._commands.download` live in
:mod:`nab._run` and :mod:`nab._resolve`, and the run's printer in
:mod:`nab.output`; everything else is imported from the module that
defines it.
"""

from __future__ import annotations

__lazy_modules__ = (
    "collections",
    "datetime",
    "errno",
    "nab._cli.parse",
    "nab._commands._legacy_groups",
    "nab._commands._lock_inputs",
    "nab._resolve",
    "nab._run",
    "nab._version",
    "nab.config.lock_plans",
    "nab.config.model",
    "nab.flagtypes",
    "nab.output",
    "nab_index.atomic",
    "nab_project",
    "nab_project.lockfile.builder",
    "nab_project.lockfile.check",
    "nab_project.lockfile.disjointness",
    "nab_project.lockfile.errors",
    "nab_project.lockfile.model",
    "nab_project.lockfile.policy",
    "nab_project.lockfile.preferences",
    "nab_project.lockfile.pylock",
    "nab_project.lockfile.requirements",
    "nab_project.lockfile.validate",
    "nab_project.paths",
    "nab_project.project_input.plan",
    "nab_project.project_input.pyproject",
    "nab_project.project_input.sources",
    "nab_project.resolve",
    "nab_provider.requirements.expand",
    "nab_provider.requirements.project",
    "nab_provider.targets.environment",
    "nab_provider.targets.markers",
    "nab_provider.targets.model",
    "nab_resolver.diagnostics",
    "os",
    "packaging.pylock",
    "packaging.utils",
    "stat",
    "string",
)

import contextlib
import errno
import os
import shlex
import stat
import sys
from collections import deque
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from string import Formatter
from typing import TYPE_CHECKING, NamedTuple, NoReturn, TypeVar

import tomli
from packaging.pylock import is_valid_pylock_path
from packaging.utils import InvalidName, canonicalize_name

from nab_candidates.records import Record, replace_record
from nab_index.atomic import create_staging_file, default_file_mode
from nab_project import toml_io
from nab_project.lockfile.builder import read_lockfile_anchor
from nab_project.lockfile.check import can_reuse_saved_lock, check_saved_lock
from nab_project.lockfile.disjointness import DisjointnessError
from nab_project.lockfile.errors import (
    DivergentBaseDependencyError,
    LockValidationError,
    MissingHashError,
)
from nab_project.lockfile.evidence import snapshot_inputs
from nab_project.lockfile.model import (
    LockInput,
    Provenance,
    TargetLock,
    drop_workspace_pins,
    format_package_count,
    package_metadata_override_records,
    summarize_lock,
)
from nab_project.lockfile.policy import LockPolicy
from nab_project.lockfile.preferences import (
    read_lock_preferences,
    read_lockfile_packages,
)
from nab_project.lockfile.pylock import (
    render_lock,
    write_lock,
)
from nab_project.lockfile.requirements import (
    write_requirements_with_hashes,
    write_requirements_without_hashes,
)
from nab_project.lockfile.validate import (
    InvalidLockfileError,
    LockfileSyntaxError,
    RootRequirement,
    check_locked,
)
from nab_project.paths import PathState, path_state, realpath
from nab_project.project_input.document import InputFormat, read_input_document
from nab_project.project_input.errors import InputChangedError, ScriptMetadataError
from nab_project.project_input.plan import (
    active_group_names,
    inputs_for_build_requirements,
)
from nab_project.project_input.pyproject import (
    InvalidProjectTableError,
    build_system_requires,
    project_dependencies,
    project_optional_dependencies,
)
from nab_project.project_input.pyproject import (
    dependency_groups as input_dependency_groups,
)
from nab_project.project_input.pyproject import project_name as input_project_name
from nab_project.resolve import build_lock_input
from nab_provider.errors import IndexAccessError, SdistHashMismatchError
from nab_provider.policy import ResolutionStrategy
from nab_provider.requirements.expand import (
    expand_extra_requirements,
    iter_group_requirements,
)
from nab_provider.requirements.project import InvalidProjectRequirementError
from nab_provider.targets.environment import (
    UnevaluableMarkerError,
)
from nab_provider.targets.markers import (
    IntractableMarkerError,
)
from nab_resolver.diagnostics import DiagnosticMessage, Suggestion

from .._cli.parse import is_option, option_tokens
from .._resolve import (
    check_targets_or_exit,
    load_config_or_exit,
    make_resolve_transport,
    resolve_extra_selection,
    resolve_group_selection,
    resolve_or_exit,
)
from .._run import (
    ConfigLadder,
    check_project_overrides_or_exit,
    check_script_options,
    collect_cli_overrides,
    config_override_arguments,
    exit_config_error,
    layered_run_settings,
    layered_run_settings_or_exit,
    lock_anchor,
    project_config_overrides,
    read_config_ladder,
    reject_python_flag_in_universal,
    require_pyproject_file,
    resolve_cache_dir,
    select_input,
)
from .._version import __version__
from ..config.errors import SourceConfigError
from ..config.hooks import resolve_anchor
from ..config.model import NabProjectConfig, ResolveMode, plan_targets
from ..flagtypes import (  # noqa: TC001 - get_type_hints resolves these at runtime
    BuildPolicyFlag,
    DecisionOrderFlag,
    DistPolicyFlag,
    HttpBackend,
    ImplementationFlag,
    LockFormat,
    LockPolicyFlag,
    MatrixOrderFlag,
    MetadataPolicyFlag,
    ModeFlag,
    ResolutionFlag,
)
from ..output import ProgressReporter, Verbosity, printer
from ._legacy_groups import legacy_group_warnings
from ._registry_lock import RegistryLockReplay

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Mapping, Sequence

    from nab_project.inputs import ResolveInputs
    from nab_project.lockfile.evidence import InputSnapshot
    from nab_project.lockfile.preferences import SavedPreferences
    from nab_project.project_input.prepared import PreparedProjectInput
    from nab_provider.targets.model import ResolveTarget

    from .._run import RunSettings
    from ..config.ladder import EffectiveValue, Layer
    from ..config.lock_plans import LockPlan
    from ._lock_inputs import LockPlanBatch, PlanOutputs


_DEFAULT_PROJECT_PATH = Path("pyproject.toml")
_NATIVE_FORMATS = frozenset(("pdm", "poetry", "uv"))
_PROJECT_LOCK_FORMATS = _NATIVE_FORMATS | {"pylock"}

TUPLE_TEMPLATE_VARS = ("{python_version}", "{platform_id}", "{selection}")
_EmitResult = TypeVar("_EmitResult")


def _is_stdout(output: Path | None) -> bool:
    return output is not None and str(output) == "-"


def _emit_or_exit(emit: Callable[[], _EmitResult]) -> _EmitResult:
    """Run an emit step, mapping a write nab cannot complete to a clean exit.

    A lock is written as strict UTF-8, so text carrying a surrogate from an
    undecodable path or argument fails at the encode, not at the filesystem.
    """
    try:
        return emit()
    except (OSError, UnicodeEncodeError) as e:
        printer().error(f"cannot write output: {e}")
        raise SystemExit(1) from None


def _print_lock(text: str) -> None:
    """Write rendered lock text to stdout, refusing text that is not valid UTF-8.

    ``sys.stdout`` uses ``errors="surrogateescape"`` under the C and C.UTF-8
    locales, where a lone surrogate would go out as a raw byte instead of
    failing.
    """
    text.encode("utf-8")
    printer().data(text)


def lock(  # noqa: PLR0913 - one keyword per flag is the public surface
    path: Path = _DEFAULT_PROJECT_PATH,
    *,
    script: Path | None = None,
    plan: str | None = None,
    all_plans: bool = False,
    output: Path | None = None,
    format: LockFormat | None = None,  # noqa: A002 - shadows builtin by convention
    http_backend: HttpBackend | None = None,
    setting: tuple[str, ...] = (),
    cache_dir: Path | None = None,
    cache: bool | None = None,
    offline: bool | None = None,
    python: str | None = None,
    groups: tuple[str, ...] = (),
    all_groups: bool | None = None,
    extras: tuple[str, ...] = (),
    all_extras: bool | None = None,
    build_requirements: bool | None = None,
    workspace_discovery: bool | None = None,
    no_emit_workspace: bool | None = None,
    project_resolution: ResolutionFlag | None = None,
    project_mode: ModeFlag | None = None,
    project_requires_python: str | None = None,
    project_uploaded_prior_to: str | None = None,
    project_dist_policy: DistPolicyFlag | None = None,
    project_metadata_policy: MetadataPolicyFlag | None = None,
    project_assume_universal_deps: bool | None = None,
    project_assume_consistent_metadata: bool | None = None,
    project_cache_built_metadata: bool | None = None,
    project_allow_zip_sdists: bool | None = None,
    project_build_policy: BuildPolicyFlag | None = None,
    project_build_requires_depth: int | None = None,
    project_decision_order: DecisionOrderFlag | None = None,
    project_constraint: tuple[str, ...] = (),
    project_default_group: tuple[str, ...] = (),
    project_base_group: str | None = None,
    project_build_group: str | None = None,
    project_matrix_python: str | None = None,
    project_matrix_platforms: tuple[str, ...] = (),
    project_matrix_implementations: tuple[str, ...] = (),
    project_matrix_free_threaded: tuple[str, ...] = (),
    project_matrix_python_order: MatrixOrderFlag | None = None,
    project_matrix_python_patches: tuple[str, ...] = (),
    project_environment_python: str | None = None,
    project_environment_platform: tuple[str, ...] = (),
    project_environment_implementation: ImplementationFlag | None = None,
    upgrade: bool = False,
    upgrade_package: tuple[str, ...] = (),
    locked: bool = False,
    reproduce: bool = False,
    lock_policy: LockPolicyFlag | None = None,
) -> None:
    """Resolve dependencies and emit a lockfile or pin list.

    ``pylock`` is the default format. ``requirements`` adds ``--hash`` lines to
    index pins. For one target, project output defaults to ``pylock.toml`` or
    ``requirements.txt``. A script writes ``pylock.<stem>.toml`` or
    ``<script>.requirements.txt`` beside the script. ``--output -`` writes stdout.

    Groups and extras select project requirements. ``--build-requirements``
    instead locks the static ``[build-system].requires`` list and cannot be
    combined with either selection. Its default output is ``pylock.build.toml``
    or ``build-requirements.txt``.

    ``--no-emit-workspace`` omits workspace member pins from the output while
    still using them during resolution. Use it for hashed requirements, then
    install those members separately from pip's ``--require-hashes`` run.

    With multiple targets, both requirements formats print to stdout by
    default. To write one file per target, use an output template containing
    ``{python_version}``, ``{platform_id}``, or ``{selection}``. Use pylock
    when those values cannot distinguish the targets.

    ``--python X.Y`` targets that Python on this machine. It is the short
    form of ``--project-environment-python`` and is not valid in universal
    mode. ``--upgrade`` resets a relative upload cutoff to the current time.

    ``--locked`` checks the saved solution without resolving or writing.
    ``--reproduce`` resolves afresh and checks that the output is identical.
    """
    if upgrade_package:
        if locked or reproduce:
            printer().error(
                "--upgrade-package cannot be combined with --locked or --reproduce."
            )
            raise SystemExit(1)
        try:
            upgrade_package = tuple(
                canonicalize_name(name, validate=True) for name in upgrade_package
            )
        except InvalidName as exc:
            printer().error(exc, prefix="--upgrade-package: ")
            raise SystemExit(1) from None

    path, input_format = select_input(path, script)
    require_pyproject_file(path, input_format=input_format)

    overrides = collect_cli_overrides(
        cli_resolution=project_resolution,
        cli_offline=offline,
        cli_cache_dir=cache_dir,
        cli_http_backend=http_backend,
        cli_settings=setting,
        cli_plan=plan,
        cli_format=format,
        cli_cache=cache,
        cli_groups=groups,
        cli_all_groups=all_groups,
        cli_extras=extras,
        cli_all_extras=all_extras,
        cli_workspace_discovery=workspace_discovery,
        cli_build_requirements=build_requirements,
        cli_no_emit_workspace=no_emit_workspace,
        cli_lock_policy=lock_policy,
        cli_mode=project_mode,
        cli_requires_python=project_requires_python,
        cli_uploaded_prior_to=project_uploaded_prior_to,
        cli_dist_policy=project_dist_policy,
        cli_metadata_policy=project_metadata_policy,
        cli_assume_universal_deps=project_assume_universal_deps,
        cli_assume_consistent_metadata=project_assume_consistent_metadata,
        cli_cache_built_metadata=project_cache_built_metadata,
        cli_allow_zip_sdists=project_allow_zip_sdists,
        cli_build_policy=project_build_policy,
        cli_build_requires_depth=project_build_requires_depth,
        cli_decision_order=project_decision_order,
        cli_constraint=project_constraint,
        cli_default_group=project_default_group,
        cli_base_group=project_base_group,
        cli_build_group=project_build_group,
        cli_matrix_python=project_matrix_python,
        cli_matrix_platforms=project_matrix_platforms,
        cli_matrix_implementations=project_matrix_implementations,
        cli_matrix_free_threaded=project_matrix_free_threaded,
        cli_matrix_python_order=project_matrix_python_order,
        cli_matrix_python_patches=project_matrix_python_patches,
        cli_python=python,
        cli_environment_python=project_environment_python,
        cli_environment_platform=project_environment_platform,
        cli_environment_implementation=project_environment_implementation,
    )
    if all_plans and "plan" in overrides:
        printer().error("choose a single lock plan or use --all-plans")
        raise SystemExit(1)
    ladder = _checked_ladder(
        read_config_ladder(path, overrides, input_format=input_format)
    )
    settings = layered_run_settings(ladder)
    selected_plan = settings.plan
    if input_format is InputFormat.SCRIPT and (selected_plan is not None or all_plans):
        printer().error("lock plans require a project, not a script")
        raise SystemExit(1)
    if all_plans and (not ladder["plans"].value or output is not None):
        printer().error("--all-plans needs declared plans and cannot use --output")
        raise SystemExit(1)

    plans = _selected_plans(path, ladder, selected_plan, all_plans=all_plans)
    actions = _LockActions(python, upgrade, locked, reproduce, upgrade_package)
    with contextlib.ExitStack() as stack:
        batch = None
        if len(plans) > 1:
            from ._lock_inputs import LockPlanBatch  # noqa: PLC0415 - batch locks only

            batch = LockPlanBatch(
                plans,
                ladder["format"],
                stack,
                lambda: make_resolve_transport(settings.http_backend),
                ProgressReporter(printer()),
            )

        for declaration in plans or (None,):
            _lock_one(
                path,
                overrides,
                actions,
                output=output,
                input_format=input_format,
                plan=declaration,
                initial_ladder=ladder,
                batch=batch,
            )


def _warn_legacy_groups(
    path: Path,
    format_name: str,
    batch: LockPlanBatch | None,
    *,
    enabled: bool,
) -> None:
    """Warn once for each tool whose settings the user chose to import."""
    if not enabled:
        return

    if batch is not None:
        if format_name in batch.warned_legacy_formats:
            return
        batch.warned_legacy_formats.add(format_name)

    try:
        document = read_input_document(path)
    except (OSError, UnicodeError, tomli.TOMLDecodeError):
        # Leave any project read failure to the regular input path.
        return

    for warning in legacy_group_warnings(document, format_name):
        printer().warning(warning)


def _selected_plans(
    path: Path,
    ladder: dict[str, EffectiveValue],
    selected: str | None,
    *,
    all_plans: bool,
) -> tuple[LockPlan, ...]:
    """Validate the requested declarations before starting a batch."""
    if not all_plans and selected is None:
        return ()

    from ..config.lock_plans import read_lock_plans  # noqa: PLC0415 - named plans only

    try:
        return read_lock_plans(
            path,
            ladder["plans"].value,
            ladder["input-sources"].value,
            ladder["format"],
            selected=None if all_plans else selected,
        )
    except (OSError, ValueError, TypeError) as exc:
        printer().error(exc, prefix="input error: ")
        raise SystemExit(1) from None


def _checked_ladder(ladder: ConfigLadder) -> dict[str, EffectiveValue]:
    """Require a valid configuration before selecting named declarations."""
    if isinstance(ladder, SourceConfigError):
        exit_config_error(ladder)
    return ladder


class _LockActions(NamedTuple):
    """Invocation controls shared by the lock plans in one command."""

    python: str | None
    upgrade: bool
    locked: bool
    reproduce: bool
    upgrade_packages: tuple[str, ...]


class _LockConfiguration(NamedTuple):
    """Effective declarations and source policy for one selected plan."""

    ladder: dict[str, EffectiveValue]
    project_input: PreparedProjectInput | None
    plan: LockPlan | None
    output: Path | None

    def anchored_settings(self, path: Path, anchor: datetime) -> Layer | None:
        """Resolve relative cutoffs against the saved lock's timestamp."""
        if self.plan is None:
            return None
        with resolve_anchor(anchor):
            return self.plan.settings_layer(path)


def _prepare_lock_configuration(
    path: Path,
    overrides: Mapping[str, object],
    *,
    output: Path | None,
    plan: LockPlan | None,
    ladder: dict[str, EffectiveValue],
    peers: PlanOutputs | None = None,
) -> _LockConfiguration:
    """Prepare configured sources before entering the ordinary resolution phases."""
    if plan is None:
        return _LockConfiguration(ladder, None, None, output)

    # Ordinary locks do not load archive or plan readers.
    from nab_project.project_input.sources import DependencySourceReader  # noqa: PLC0415

    from ._lock_inputs import prepare_lock_input  # noqa: PLC0415 - named plans only

    # Named locks always install their declared selection.
    selection = {
        "groups",
        "all-groups",
        "extras",
        "all-extras",
        "build-requirements",
        "default-groups",
        "base-group",
        "build-group",
    }
    if changed := selection.intersection(overrides):
        msg = (
            f"cannot override a lock plan's selection ({', '.join(sorted(changed))}); "
            "edit the plan or lock without --plan"
        )
        raise ValueError(msg)
    if peers is not None and peers.prepared is not None:
        original = peers.prepared
        prepared = original.with_identity({**original.identity, "plan": plan.name})
    else:
        settings = layered_run_settings(ladder)
        reader = DependencySourceReader(
            path.parent,
            resolve_cache_dir(settings.cache_dir, cache=settings.cache),
            lambda url: _download_input(url, settings.http_backend),
            offline=settings.offline,
        )
        document = read_input_document(path)
        prepared = prepare_lock_input(
            path,
            document,
            plan,
            sources=ladder["input-sources"].value,
            reader=reader,
            workspace_discovery=settings.workspace_discovery,
            project_overrides=project_config_overrides(overrides),
        )
        if peers is not None:
            peers.prepared = prepared

    layer = plan.settings_layer(path)
    effective = {
        **overrides,
        "groups": (),
        "extras": (),
        "all-groups": False,
        "all-extras": False,
        "build-requirements": False,
    }
    ladder = _checked_ladder(
        read_config_ladder(path, effective, project_input=prepared, plan_settings=layer)
    )
    return _LockConfiguration(
        ladder,
        prepared,
        plan,
        output or path.parent / plan.output_name(ladder["format"]),
    )


def _lock_inputs_for_format(
    path: Path, config: NabProjectConfig, format_name: str, input_format: InputFormat
) -> ResolveInputs:
    """Resolve the renderer's package settings from the chosen configuration."""
    inputs = config.resolve_inputs()
    if format_name != "uv":
        return inputs.replace(uv_packages={}) if inputs.uv_packages else inputs
    if not config.import_uv_packages:
        return inputs

    from nab_project.lockfile.native.uv import read_uv_packages  # noqa: PLC0415 - opt-in uv import

    try:
        packages = read_uv_packages(
            path, inputs.local_sources, input_format=input_format
        )
    except (OSError, UnicodeError, tomli.TOMLDecodeError, LockValidationError) as exc:
        printer().error(exc, prefix="cannot import uv packages: ")
        raise SystemExit(1) from None
    return inputs.replace(uv_packages=packages)


def _lock_one(  # noqa: C901, PLR0915 - preserve project lock phase ordering
    path: Path,
    overrides: Mapping[str, object],
    actions: _LockActions,
    *,
    output: Path | None,
    input_format: InputFormat,
    plan: LockPlan | None,
    initial_ladder: dict[str, EffectiveValue],
    batch: LockPlanBatch | None = None,
) -> None:
    """Run one effective project selection using the normal resolver and writer."""
    check_project_overrides_or_exit(project_config_overrides(overrides))

    peers = (
        batch.outputs.pop(plan.name, None)
        if batch is not None and plan is not None
        else None
    )
    try:
        source = _prepare_lock_configuration(
            path,
            overrides,
            output=output,
            plan=plan,
            ladder=initial_ladder,
            peers=peers,
        )
    except (
        OSError,
        ValueError,
        LookupError,
        TypeError,
        SdistHashMismatchError,
        IndexAccessError,
    ) as exc:
        printer().error(exc, prefix="input error: ")
        raise SystemExit(1) from None

    project_overrides = project_config_overrides(overrides)
    ladder = source.ladder
    project_input = source.project_input
    output = source.output
    reject_python_flag_in_universal(ladder, actions.python)
    settings = layered_run_settings_or_exit(ladder)
    if actions.upgrade_packages:
        settings = replace_record(settings, lock_policy=LockPolicy.PREFER_EXISTING)

    output = _lock_output(
        path,
        input_format,
        output=output,
        settings=settings,
        project_overrides=project_overrides,
        locked=actions.locked,
        reproduce=actions.reproduce,
        upgrade=actions.upgrade,
    )
    document_cache = (
        toml_io.ReadCache()
        if settings.lock_policy is LockPolicy.REUSE and not actions.upgrade
        else None
    )
    anchor = _determine_lock_anchor(
        ladder,
        output=output,
        output_format=settings.format,
        build_requirements=settings.build_requirements,
        upgrade=actions.upgrade,
        now=batch.now if batch is not None else None,
        document_cache=document_cache,
    )

    config = load_config_or_exit(
        path,
        discover_workspace=settings.workspace_discovery,
        anchor=anchor,
        cli_overrides=project_overrides,
        input_format=input_format,
        project_input=project_input,
        plan_settings=source.anchored_settings(path, anchor),
    )
    inputs = _lock_inputs_for_format(path, config, settings.format, input_format)
    import_tool_settings = {
        "pdm": config.import_pdm_settings,
        "poetry": config.import_poetry_settings,
    }.get(settings.format, False)
    _warn_legacy_groups(
        path,
        settings.format,
        batch,
        enabled=import_tool_settings and input_format is InputFormat.PROJECT,
    )

    if settings.build_requirements:
        inputs = inputs_for_build_requirements(inputs)

    check_targets_or_exit(config)
    selected_groups = resolve_group_selection(
        path,
        groups=settings.groups,
        all_groups=settings.all_groups,
    )
    selected_extras = resolve_extra_selection(
        path,
        extras=settings.extras,
        all_extras=settings.all_extras,
    )

    workspace_to_drop = (
        config.workspace_member_names if settings.no_emit_workspace else frozenset()
    )

    if config.mode is ResolveMode.UNIVERSAL:
        printer().warning(
            "the multi-target ('universal') lockfile format is"
            " experimental and may change without notice"
        )

    run = _LockRun(
        path=path,
        output=output,
        groups=selected_groups,
        all_groups=settings.all_groups,
        extras=selected_extras,
        all_extras=settings.all_extras,
        offline=settings.offline,
        build_requirements=settings.build_requirements,
        workspace_discovery=settings.workspace_discovery,
        excluded_workspace=workspace_to_drop,
        cli_overrides=overrides,
        upgrade=actions.upgrade,
        input_format=input_format,
        lock_policy=settings.lock_policy,
        project_input=project_input,
        plan_name=plan.name if plan is not None else None,
        upgrade_packages=actions.upgrade_packages,
        native_format=settings.format if settings.format in _NATIVE_FORMATS else None,
        import_tool_settings=import_tool_settings,
    )

    strategy = inputs.resolution if settings.resolution is None else settings.resolution
    _validate_lock_strategy(run, strategy)

    if actions.locked:
        _check_saved(run, config=config, inputs=inputs, exclude=workspace_to_drop)
        return

    if actions.reproduce and run.native_format is None:
        _fast_fail_reproduction(
            run, config=config, inputs=inputs, workspace_to_drop=workspace_to_drop
        )

    validation = (
        _lock_snapshot(run, config, inputs, workspace_to_drop)
        if peers is not None
        or (settings.format in _PROJECT_LOCK_FORMATS and not actions.reproduce)
        else None
    )

    # Try saved reuse before opening any index transport.
    if _reuse_consistent_lock(run, inputs, validation, document_cache):
        return

    provenance = _build_provenance(
        path,
        config=config,
        anchor=anchor,
        command_line=run.refresh_arguments(),
        cli_project_overrides=settings.cli_project_overrides,
    )

    replay = None
    if validation is not None and run.lock_policy is LockPolicy.REUSE:
        replay = _registry_replay(
            run,
            settings,
            actions,
            (
                strategy.value,
                inputs.decision_order.value,
                *(t.label for t in validation[1]),
            ),
        )
    if replay is not None and validation is not None:
        summary = _emit_or_exit(
            partial(replay.replay, inputs, validation[0], provenance)
        )
        if summary is not None:
            printer().done(f"Wrote {replay.target} ({summary})")
            return

    # A stale lock can be large. Drop the parse before starting a fresh resolve.
    del document_cache

    validation_inputs = None if validation is None else validation[0]
    # A live resolve plans its own targets; retain only the input evidence.
    del validation

    previous_lock = _existing_lock_preferences(run)
    capture = replay.capture() if replay is not None else contextlib.nullcontext()
    with capture as evidence:
        lock_input = _resolved_lock_input(
            run,
            config,
            settings,
            inputs,
            previous_lock=previous_lock,
            batch=batch,
            peers=peers,
            validation=validation_inputs,
        )

    # uv follows dependency edges, so its writer needs the omitted members' edges.
    if settings.format != "uv":
        lock_input = drop_workspace_pins(lock_input, workspace_to_drop)
    lock_input = replace_record(lock_input, provenance=provenance)
    _attach_validation_inputs(
        lock_input,
        validation_inputs,
        run=run,
        config=config,
        inputs=inputs,
        exclude=workspace_to_drop,
    )

    emitted = _emit_or_exit(
        lambda: _finish_lock(
            lock_input,
            run,
            output_format=settings.format,
            previous_lock=previous_lock,
            reproduce=actions.reproduce,
        )
    )
    if replay is not None and evidence is not None and emitted is not None:
        replay.store(evidence, *emitted)


def _registry_replay(
    run: _LockRun,
    settings: RunSettings,
    actions: _LockActions,
    selection: tuple[str, ...],
) -> RegistryLockReplay | None:
    """Limit saved-result reuse to ordinary fresh registry project locks."""
    if (
        settings.format != "pylock"
        or settings.http_backend != "httpx2"
        or not settings.cache
        or settings.offline
        or settings.build_requirements
        or actions.upgrade
        or actions.reproduce
        or run.input_format is not InputFormat.PROJECT
        or run.output is not None
        or run.project_input is not None
        or run.groups
        or run.extras
        or printer().verbosity is not Verbosity.NORMAL
    ):
        return None

    target = _check_target_path(run)
    if path_state(target) is not PathState.ABSENT:
        return None

    directory = resolve_cache_dir(settings.cache_dir, cache=settings.cache)
    return (
        None if directory is None else RegistryLockReplay(directory, target, selection)
    )


def _resolved_lock_input(
    run: _LockRun,
    config: NabProjectConfig,
    settings: RunSettings,
    inputs: ResolveInputs,
    *,
    previous_lock: SavedPreferences | None,
    batch: LockPlanBatch | None,
    peers: PlanOutputs | None,
    validation: InputSnapshot | None,
) -> LockInput:
    """Resolve the prepared selection once for all compatible output writers."""
    reconcile = settings.format in _PROJECT_LOCK_FORMATS

    def solve() -> LockInput:
        transport = (
            batch.fetch
            if batch is not None
            else make_resolve_transport(settings.http_backend)
        )
        result = resolve_or_exit(
            run.path,
            config=config,
            cache_dir=resolve_cache_dir(settings.cache_dir, cache=settings.cache),
            offline=settings.offline,
            transport=transport,
            http_backend=settings.http_backend,
            failure_prefix="cannot lock",
            groups=run.groups,
            extras=run.extras,
            build_requirements=settings.build_requirements,
            input_format=run.input_format,
            project_input=run.project_input,
            resolution_strategy=settings.resolution,
            lock_preferences=previous_lock,
            reconcile_build_variants=reconcile,
            include_dependency_requirements=settings.format == "uv"
            or (peers is not None and peers.needs_edges),
            progress=batch.progress
            if batch is not None
            else ProgressReporter(printer()),
            max_concurrency=settings.max_concurrency,
        )

        return build_lock_input(
            result,
            inputs=inputs,
            extras=run.extras,
            dependency_groups=run.groups,
        )

    if peers is not None and validation is not None and previous_lock is None:
        return peers.resolve(inputs, validation, solve, reconcile=reconcile)

    return solve()


def _finish_lock(
    lock_input: LockInput,
    run: _LockRun,
    *,
    output_format: str,
    previous_lock: SavedPreferences | None,
    reproduce: bool,
) -> tuple[str, str] | None:
    """Compare or write the resolved output using this plan's file and declarations."""
    if run.native_format is not None:
        _emit_project_lock(
            lock_input,
            run,
            run.native_format,
            previous_lock=previous_lock,
            reproduce=reproduce,
        )
    elif reproduce:
        _check_reproduction(lock_input, run=run)
    else:
        return _emit(
            lock_input,
            output_format=output_format,
            output=run.output,
            script=run.path if run.input_format is InputFormat.SCRIPT else None,
            build_requirements=run.build_requirements,
            previous_lock=previous_lock,
        )
    return None


async def _fetch_dependency_input(url: str, backend: str) -> bytes:
    from nab_index.simple.client import AsyncSimpleClient  # noqa: PLC0415 - imported sources only

    async with AsyncSimpleClient(make_resolve_transport(backend)) as client:
        return await client.download(url)


def _download_input(url: str, backend: str) -> bytes:
    """Download an input with the same HTTP backend as dependency resolution."""
    from nab_project.download import run_download  # noqa: PLC0415 - imported sources only

    return run_download(partial(_fetch_dependency_input, url, backend))


def _lock_output(
    path: Path,
    input_format: InputFormat,
    *,
    output: Path | None,
    settings: RunSettings,
    project_overrides: Mapping[str, object],
    locked: bool,
    reproduce: bool,
    upgrade: bool,
) -> Path | None:
    """Validate effective lock controls and select the script output filename."""
    check_script_options(
        input_format,
        groups=settings.groups,
        all_groups=settings.all_groups,
        extras=settings.extras,
        all_extras=settings.all_extras,
        build_requirements=settings.build_requirements,
        no_emit_workspace=settings.no_emit_workspace,
    )
    # Saved-lock checks need the script's pylock filename before resolution.
    if (
        input_format is InputFormat.SCRIPT
        and output is None
        and settings.format == "pylock"
    ):
        output = _script_pylock_path(path)

    if output is None and settings.format in _NATIVE_FORMATS:
        if input_format is InputFormat.SCRIPT:
            suffix = ".lock" if settings.format == "uv" else f".{settings.format}.lock"
            output = path.with_name(path.name + suffix)
        else:
            output = _default_output_path(
                settings.format, build_requirements=settings.build_requirements
            )

    _validate_pylock_output_name(output=output, output_format=settings.format)
    _validate_lock_mode(
        output=output,
        output_format=settings.format,
        locked=locked,
        reproduce=reproduce,
        upgrade=upgrade,
        lock_policy=settings.lock_policy,
    )

    if settings.build_requirements:
        _refuse_group_selection_with_build_requirements(settings, project_overrides)

    return output


def _script_pylock_path(path: Path) -> Path:
    """Choose a PEP 751 filename beside the script."""
    stem = path.stem
    if not stem or "." in stem:
        printer().error(
            "this script name needs --output with a valid pylock.<name>.toml filename"
        )
        sys.exit(1)
    return path.with_name(f"pylock.{stem}.toml")


def _emit(
    lock_input: LockInput,
    *,
    output_format: str,
    output: Path | None,
    script: Path | None = None,
    build_requirements: bool = False,
    previous_lock: SavedPreferences | None = None,
) -> tuple[str, str] | None:
    """Write the resolved lock in the requested format."""
    default_output = _default_output_path(
        output_format, build_requirements=build_requirements
    )
    if output_format == "pylock":
        return _emit_pylock(
            lock_input,
            output=output,
            default_output=default_output,
            previous_lock=previous_lock,
        )
    if script is not None:
        default_output = script.with_name(script.name + ".requirements.txt")
    _emit_requirements(
        lock_input,
        output_format=output_format,
        output=output,
        default_output=default_output,
    )
    return None


def _packages_only(text: str) -> dict[str, object]:
    """Parse lock TOML without the volatile ``[tool.nab]`` block.

    Drops the provenance block (its command line and timestamp change every
    run) so two locks compare equal whenever their packages, environments,
    and metadata match. Comparing parsed values also ignores differences in
    TOML layout and accepts tables that cannot be rendered recursively.
    """
    data = toml_io.loads(text)
    data.pop("tool", None)
    return data


_DEFAULT_OUTPUT: dict[str, str] = {
    "pylock": "pylock.toml",
    "pdm": "pdm.lock",
    "poetry": "poetry.lock",
    "uv": "uv.lock",
    "requirements": "requirements.txt",
    "requirements-without-hashes": "requirements.txt",
}

_BUILD_DEFAULT_OUTPUT: dict[str, str] = {
    "pylock": "pylock.build.toml",
    "pdm": "build.pdm.lock",
    "poetry": "build.poetry.lock",
    "uv": "build.uv.lock",
    "requirements": "build-requirements.txt",
    "requirements-without-hashes": "build-requirements.txt",
}


def _default_output_path(
    output_format: str,
    *,
    build_requirements: bool = False,
) -> Path:
    """Return the file this run writes when ``--output`` is not given.

    A build-requirements lock gets a name of its own so it cannot
    overwrite the project's runtime lock.  ``pylock.build.toml`` follows
    the PEP 751 ``pylock.<name>.toml`` filename form.
    """
    names = _BUILD_DEFAULT_OUTPUT if build_requirements else _DEFAULT_OUTPUT
    return Path(names[output_format])


def _refuse_group_selection_with_build_requirements(
    settings: RunSettings, project_overrides: Mapping[str, object]
) -> None:
    """Refuse selections that a build-requirements lock would ignore."""
    selected = (
        settings.groups or settings.extras or settings.all_groups or settings.all_extras
    )
    overridden = any(
        key in project_overrides
        for key in ("default-groups", "base-group", "build-group")
    )
    if not selected and not overridden:
        return
    printer().error(
        "--build-requirements locks [build-system].requires, which has no"
        " groups or extras to select."
    )
    sys.exit(1)


_CMD_SYNTAX = frozenset(' \t\n"&()<>^|')


def _quote_for_cmd(argument: str) -> str:
    """Quote one argument the way a Windows shell reads it back as one token.

    cmd.exe has no single quote, and treats ``&``, ``|``, ``<``, ``>``, ``(``,
    ``)`` and ``^`` as syntax unless they sit inside a double quote.
    ``subprocess.list2cmdline`` is not enough: it quotes for the C runtime's
    argv split, which leaves those characters live.
    """
    if argument and _CMD_SYNTAX.isdisjoint(argument):
        return argument
    return '"' + argument.replace('"', '""') + '"'


def _join_for_cmd(arguments: Iterable[str]) -> str:
    """Join ``arguments`` into one line a Windows shell splits back into them."""
    return " ".join(_quote_for_cmd(argument) for argument in arguments)


_join_command: Callable[[Iterable[str]], str] = (
    _join_for_cmd if sys.platform == "win32" else shlex.join
)


class _LockRun(Record):
    """The flags that decide which file ``nab lock`` writes and what goes in it.

    ``--locked`` writes nothing, so its failure has to name the run that would
    rewrite the file it just read.
    """

    __slots__ = __match_args__ = (
        "path",
        "output",
        "groups",
        "all_groups",
        "extras",
        "all_extras",
        "offline",
        "build_requirements",
        "workspace_discovery",
        "excluded_workspace",
        "cli_overrides",
        "upgrade",
        "input_format",
        "lock_policy",
        "project_input",
        "plan_name",
        "upgrade_packages",
        "native_format",
        "import_tool_settings",
    )

    path: Path
    output: Path | None
    groups: tuple[str, ...]
    all_groups: bool
    extras: tuple[str, ...]
    all_extras: bool
    offline: bool | None
    build_requirements: bool
    workspace_discovery: bool
    excluded_workspace: frozenset[str]
    cli_overrides: Mapping[str, object]
    upgrade: bool
    input_format: InputFormat
    lock_policy: LockPolicy
    project_input: PreparedProjectInput | None
    plan_name: str | None
    upgrade_packages: tuple[str, ...]
    native_format: str | None
    import_tool_settings: bool

    def __init__(  # noqa: PLR0913 - One argument per record field.
        self,
        *,
        path: Path,
        output: Path | None,
        groups: tuple[str, ...],
        all_groups: bool,
        extras: tuple[str, ...],
        all_extras: bool,
        offline: bool | None,
        build_requirements: bool,
        workspace_discovery: bool,
        excluded_workspace: frozenset[str],
        cli_overrides: Mapping[str, object],
        upgrade: bool,
        lock_policy: LockPolicy,
        input_format: InputFormat = InputFormat.PROJECT,
        project_input: PreparedProjectInput | None = None,
        plan_name: str | None = None,
        upgrade_packages: tuple[str, ...] = (),
        native_format: str | None = None,
        import_tool_settings: bool = False,
    ) -> None:
        self.path = path
        self.output = output
        self.groups = groups
        self.all_groups = all_groups
        self.extras = extras
        self.all_extras = all_extras
        self.offline = offline
        self.build_requirements = build_requirements
        self.workspace_discovery = workspace_discovery
        self.excluded_workspace = excluded_workspace
        self.cli_overrides = cli_overrides
        self.upgrade = upgrade
        self.input_format = input_format
        self.lock_policy = lock_policy
        self.project_input = project_input
        self.plan_name = plan_name
        self.upgrade_packages = upgrade_packages
        self.native_format = native_format
        self.import_tool_settings = import_tool_settings

    def refresh_command(self) -> str:
        """Render this run without ``--locked``, ready to paste into a shell."""
        return _join_command(self.refresh_arguments())

    def refresh_arguments(self) -> tuple[str, ...]:
        """Return a replayable invocation for this individual lock."""
        options = [*self._output_arguments(), *self._content_arguments()]
        return ("nab", "lock", *self._with_project_path(options))

    def _with_project_path(self, options: list[str]) -> list[str]:
        """Return ``options`` with the project path placed where nab reads it.

        A path the parser would read as an option is only a path after
        ``--``, which ends the options, so it goes last.
        """
        if self.input_format is InputFormat.SCRIPT:
            return [*option_tokens("--script", (str(self.path),)), *options]
        if self.path == _DEFAULT_PROJECT_PATH:
            return options

        path = str(self.path)
        if is_option(path):
            return [*options, "--", path]
        return [path, *options]

    def _output_arguments(self) -> list[str]:
        """Return the argument naming the file written, when the run names one."""
        if self.output is None:
            return []
        return option_tokens("--output", (str(self.output),))

    def _content_arguments(self) -> list[str]:
        """Replay explicit settings while retaining the one-run upgrade action."""
        overrides = self.cli_overrides
        if self.plan_name is not None:
            overrides = {**overrides, "plan": self.plan_name}
        arguments = config_override_arguments(overrides)
        if self.upgrade:
            arguments.append("--upgrade")
        for name in self.upgrade_packages:
            arguments.extend(("--upgrade-package", name))
        return arguments


def _validate_lock_mode(
    *,
    output: Path | None,
    output_format: str,
    locked: bool,
    reproduce: bool,
    upgrade: bool,
    lock_policy: LockPolicy,
) -> None:
    """Refuse mode combinations that cannot read or write the required lock."""
    if locked and (upgrade or reproduce):
        printer().error("--locked cannot be combined with --upgrade or --reproduce.")
        sys.exit(1)

    if lock_policy is not LockPolicy.RESOLVE and locked:
        printer().error("nondefault --lock-policy cannot be combined with --locked.")
        sys.exit(1)

    if lock_policy is not LockPolicy.RESOLVE and (
        output_format not in _PROJECT_LOCK_FORMATS or _is_stdout(output)
    ):
        printer().error("nondefault --lock-policy requires a project lockfile on disk.")
        sys.exit(1)

    if lock_policy is LockPolicy.REUSE and reproduce:
        printer().error("--lock-policy reuse cannot be combined with --reproduce.")
        sys.exit(1)

    if (locked or reproduce) and (
        output_format not in _PROJECT_LOCK_FORMATS or _is_stdout(output)
    ):
        printer().error(
            "lock checks are only supported for pylock, uv, Poetry or PDM "
            "output to a file."
        )
        sys.exit(1)


def _validate_lock_strategy(run: _LockRun, strategy: ResolutionStrategy) -> None:
    """Enforce the policy restriction before checking a saved solution."""
    if (
        run.lock_policy is not LockPolicy.RESOLVE
        and strategy is not ResolutionStrategy.HIGHEST
    ):
        printer().error("nondefault --lock-policy requires highest resolution.")
        sys.exit(1)


def _reuse_consistent_lock(
    run: _LockRun,
    inputs: ResolveInputs,
    snapshot: tuple[InputSnapshot, tuple[ResolveTarget, ...]] | None,
    document_cache: toml_io.ReadCache | None = None,
) -> bool:
    """Report a supported saved hit before constructing a resolver transport."""
    # An upgrade must emit its new anchor even when constraints are unchanged.
    if run.lock_policy is not LockPolicy.REUSE or snapshot is None or run.upgrade:
        return False

    current, targets = snapshot
    target = _check_target_path(run)
    if not can_reuse_saved_lock(
        target,
        run.path,
        current,
        inputs,
        targets,
        groups=run.groups,
        extras=run.extras,
        build_requirements=run.build_requirements,
        input_format=run.input_format,
        project_input=run.project_input,
        native_format=run.native_format,
        import_tool_settings=run.import_tool_settings,
        document_cache=document_cache,
    ):
        return False

    printer().done(f"Reused consistent lockfile {target}")
    return True


def _existing_lock_preferences(run: _LockRun) -> SavedPreferences | None:
    """Read an explicitly requested prior model under highest resolution."""
    if run.lock_policy is LockPolicy.RESOLVE:
        return None

    return read_lock_preferences(
        _check_target_path(run),
        exclude=run.upgrade_packages,
        native_format=run.native_format,
    )


def _check_target_path(run: _LockRun) -> Path:
    """Return the file this lock check reads."""
    if run.output is not None:
        return run.output
    return _default_output_path("pylock", build_requirements=run.build_requirements)


def _check_saved(
    run: _LockRun,
    *,
    config: NabProjectConfig,
    inputs: ResolveInputs,
    exclude: frozenset[str],
) -> None:
    """Check the saved solution before creating any resolver transport."""
    target = _check_target_path(run)
    try:
        targets = plan_targets(config)
        current = snapshot_inputs(
            run.path,
            inputs,
            targets,
            groups=run.groups,
            extras=run.extras,
            build_requirements=run.build_requirements,
            exclude=exclude,
            input_format=run.input_format,
            project_input=run.project_input,
        )
        check_saved_lock(
            target,
            run.path,
            current,
            inputs,
            targets,
            groups=run.groups,
            extras=run.extras,
            build_requirements=run.build_requirements,
            input_format=run.input_format,
            project_input=run.project_input,
            native_format=run.native_format,
            import_tool_settings=run.import_tool_settings,
        )
    except (
        OSError,
        ValueError,
        LookupError,
        RecursionError,
        InvalidProjectTableError,
    ) as exc:
        printer().error(
            DiagnosticMessage(
                f"--locked: cannot verify {target}: {exc}",
                suggestions=(
                    Suggestion(f"run `{run.refresh_command()}` to update it."),
                ),
            )
        )
        sys.exit(1)
    kind = "script" if run.input_format is InputFormat.SCRIPT else "project"
    printer().done(f"{target} is consistent with the {kind}")


def _fast_fail_reproduction(
    run: _LockRun,
    *,
    config: NabProjectConfig,
    inputs: ResolveInputs,
    workspace_to_drop: frozenset[str],
) -> None:
    """Fast-fail ``nab lock --reproduce`` before any resolve when a mismatch is proven.

    Reads and parses the committed lock, then runs the envelope and validity
    checks.  On the first disqualification it prints the reason and exits
    non-zero; otherwise it returns and the full resolve runs.

    Specific locks also check direct requirements and constraints against their
    target. Universal locks leave per-environment validity to the full resolve.
    """
    target = _check_target_path(run)
    refresh = run.refresh_command()

    # A run whose own requirements cannot be read or evaluated is not the
    # lock's fault, so leave the error to the resolve rather than reporting a
    # stale lock.
    try:
        roots = _active_root_requirements(
            run.path,
            extras=run.extras,
            groups=run.groups,
            default_groups=inputs.default_groups,
            base_group=inputs.base_group,
            build_requirements=run.build_requirements,
            input_format=run.input_format,
            project_input=run.project_input,
            build_group=inputs.build_group,
        )
    except (
        ScriptMetadataError,
        InputChangedError,
        InvalidProjectTableError,
        InvalidProjectRequirementError,
        LookupError,
        UnevaluableMarkerError,
        IntractableMarkerError,
    ):
        return

    # A stat that failed is not an absent lock.
    if path_state(target) is PathState.ABSENT:
        printer().error(
            DiagnosticMessage(
                f"--reproduce: no lockfile at {target} to check",
                suggestions=(Suggestion(f"run `{refresh}` first."),),
            )
        )
        sys.exit(1)

    # The validity shortcut does not select pins by environment marker.
    resolve_target = (
        plan_targets(config)[0] if config.mode is ResolveMode.SPECIFIC else None
    )

    try:
        disqualification = check_locked(
            target,
            requires_python=inputs.requires_python,
            extras=run.extras,
            dependency_groups=run.groups,
            default_groups=inputs.default_groups,
            base_group=inputs.base_group,
            build_group=inputs.build_group,
            roots=roots,
            constraints=inputs.constraints,
            resolve_target=resolve_target,
            exclude=workspace_to_drop,
        )
    except OSError as e:
        printer().error(f"--reproduce: cannot read lockfile {target}: {e}.")
        sys.exit(1)
    except LockfileSyntaxError as e:
        printer().error(
            DiagnosticMessage(
                (f"--reproduce: lockfile {target} is not valid TOML: {e}"),
                suggestions=(Suggestion(f"re-run `{refresh}` to regenerate it."),),
            )
        )
        sys.exit(1)
    except InvalidLockfileError as e:
        printer().error(
            DiagnosticMessage(
                (
                    f"--reproduce: lockfile {target} "
                    f"is not a valid PEP 751 lockfile: {e}"
                ),
                suggestions=(Suggestion(f"re-run `{refresh}` to regenerate it."),),
            )
        )
        sys.exit(1)

    if disqualification is None:
        return

    printer().error(
        DiagnosticMessage(
            (
                f"--reproduce: lockfile {target} "
                f"is out of date: {disqualification.reason}"
            ),
            suggestions=(Suggestion(f"re-run `{refresh}` to update it."),),
        )
    )
    sys.exit(1)


def _lock_snapshot(
    run: _LockRun,
    config: NabProjectConfig,
    inputs: ResolveInputs,
    exclude: frozenset[str],
) -> tuple[InputSnapshot, tuple[ResolveTarget, ...]] | None:
    """Read inputs and targets, leaving invalid declarations to resolution."""
    try:
        targets = plan_targets(config)
        current = snapshot_inputs(
            run.path,
            inputs,
            targets,
            groups=run.groups,
            extras=run.extras,
            build_requirements=run.build_requirements,
            exclude=exclude,
            input_format=run.input_format,
            project_input=run.project_input,
        )
    except (
        ScriptMetadataError,
        InputChangedError,
        InvalidProjectTableError,
        InvalidProjectRequirementError,
        LookupError,
        UnevaluableMarkerError,
        IntractableMarkerError,
        OSError,
        UnicodeError,
        tomli.TOMLDecodeError,
        TypeError,
    ):
        return None
    return current, targets


def _attach_validation_inputs(
    lock_input: LockInput,
    snapshot: InputSnapshot | None,
    *,
    run: _LockRun,
    config: NabProjectConfig,
    inputs: ResolveInputs,
    exclude: frozenset[str],
) -> None:
    """Refuse evidence from a resolve whose project inputs changed."""
    if snapshot is None:
        if run.project_input is not None:
            try:
                run.project_input.read(run.path)
            except (OSError, ValueError) as exc:
                printer().error(exc)
                raise SystemExit(1) from None
        return
    current, _ = _lock_snapshot(run, config, inputs, exclude) or (None, ())
    if current != snapshot:
        kind = "script" if run.input_format is InputFormat.SCRIPT else "project"
        printer().error(f"{kind} inputs changed while locking; re-run nab lock")
        sys.exit(1)
    lock_input.validation_inputs = snapshot


def _active_root_requirements(  # noqa: PLR0913 - independent root sources and selection controls
    path: Path,
    *,
    extras: tuple[str, ...],
    groups: tuple[str, ...],
    default_groups: tuple[str, ...],
    base_group: str | None = None,
    build_requirements: bool = False,
    build_group: str | None = None,
    input_format: InputFormat = InputFormat.PROJECT,
    project_input: PreparedProjectInput | None = None,
) -> list[RootRequirement]:
    """Collect this run's active direct requirements with their source clause.

    Covers ``[project].dependencies`` plus the requirements each selected extra
    and group contributes, each carrying the clause it came from so a
    disqualification can name it.  A default group is expanded only so an
    undeclared name raises here too; its requirements are left to the resolve.

    A build-requirements run has one source and no selection, so
    ``[build-system].requires`` stands alone.  ``build_group`` names them
    on a run that carries them alongside the project's own, and they are
    appended as their own source rather than routed through the group
    table, which does not hold the configured name.
    """
    document = read_input_document(
        path, input_format=input_format, project_input=project_input
    )
    if build_requirements:
        return [
            RootRequirement(requirement=req, source="[build-system].requires")
            for req in build_system_requires(document, path)
        ]

    dependency_source = (
        "PEP 723 dependencies"
        if input_format is InputFormat.SCRIPT
        else "[project].dependencies"
    )
    roots = [
        RootRequirement(requirement=req, source=dependency_source)
        for req in project_dependencies(document)
    ]

    if extras:
        optional = project_optional_dependencies(document)
        project_name = input_project_name(document)
        for extra in extras:
            roots.extend(
                RootRequirement(requirement=req, source=f"the {extra!r} extra")
                for req in expand_extra_requirements(
                    optional, project_name, [extra], bind_extra_markers=True
                )
            )

    effective_groups = active_group_names(
        groups, default_groups, base_group, build_group
    )
    if effective_groups:
        table = input_dependency_groups(document)
        requested_groups = set(groups)
        for group, requirements in iter_group_requirements(table, effective_groups):
            if group not in requested_groups:
                continue
            roots.extend(
                RootRequirement(
                    requirement=req, source=f"the {group!r} dependency group"
                )
                for req in requirements
            )

    if build_group is not None:
        roots.extend(
            RootRequirement(requirement=req, source="[build-system].requires")
            for req in build_system_requires(document, path)
        )

    return roots


def _check_reproduction(lock_input: LockInput, *, run: _LockRun) -> None:
    """Compare a fresh resolve with the committed lock, ignoring provenance."""
    target = _check_target_path(run)
    new_text = _render_or_exit(lambda: render_lock(lock_input, lock_dir=target.parent))
    try:
        committed = _packages_only(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomli.TOMLDecodeError) as exc:
        printer().error(f"--reproduce: cannot read lockfile {target}: {exc}")
        raise SystemExit(1) from None

    if _packages_only(new_text) == committed:
        printer().done(f"Lockfile {target} is up to date.")
        return
    printer().error(
        DiagnosticMessage(
            (f"--reproduce: lockfile {target} is out of date"),
            suggestions=(
                Suggestion(f"re-run `{run.refresh_command()}` to update it."),
            ),
        )
    )
    sys.exit(1)


def _emit_project_lock(
    lock_input: LockInput,
    run: _LockRun,
    output_format: str,
    *,
    previous_lock: SavedPreferences | None,
    reproduce: bool,
) -> None:
    """Write the native file against the consuming project declarations."""
    from nab_project.lockfile.native.pdm import write_pdm_lock  # noqa: PLC0415 - native output only
    from nab_project.lockfile.native.poetry import write_poetry_lock  # noqa: PLC0415 - native output only
    from nab_project.lockfile.native.uv import write_uv_lock  # noqa: PLC0415 - native output only

    path = run.path
    target = _check_target_path(run)
    destination = None if _is_stdout(target) else target
    if destination is not None and previous_lock is None and not reproduce:
        previous_lock = read_lock_preferences(destination, native_format=output_format)
    if output_format == "uv":
        document = read_input_document(
            path, input_format=run.input_format, project_input=run.project_input
        )
        text = _render_or_exit(
            lambda: write_uv_lock(
                lock_input,
                document,
                project_dir=path.parent,
                output_path=destination,
                reproduce=reproduce,
                script=run.input_format is InputFormat.SCRIPT,
                excluded_workspace=run.excluded_workspace,
                build_requirements=run.build_requirements,
            )
        )
    else:
        # Poetry and PDM check their content hash against the on-disk project.
        document = read_input_document(path, input_format=run.input_format)
        write = write_pdm_lock if output_format == "pdm" else write_poetry_lock
        text = _render_or_exit(
            lambda: write(
                lock_input,
                document,
                project_dir=path.parent,
                output_path=destination,
                reproduce=reproduce,
                import_tool_settings=run.import_tool_settings,
            )
        )
    if reproduce:
        printer().done(f"Lockfile {destination} is up to date.")
    elif destination is None:
        _print_lock(text)
    else:
        prior = previous_lock.summary_versions() if previous_lock is not None else None
        summary = summarize_lock(lock_input, prior, exclude=run.excluded_workspace)
        printer().done(f"Wrote {destination} ({summary})")


def _emit_pylock(
    lock_input: LockInput,
    *,
    output: Path | None,
    default_output: Path,
    previous_lock: SavedPreferences | None = None,
) -> tuple[str, str] | None:
    """Write the PEP 751 lock to a file, or print it."""
    if _is_stdout(output):
        _print_lock(_write_lock_or_exit(lock_input, target=None))
        return None

    target = output if output is not None else default_output

    # Read the prior pins before the write overwrites the file.
    prior = (
        read_lockfile_packages(target)
        if previous_lock is None
        else previous_lock.summary_versions()
    )

    # The emitter uses the target directory to write relative artifact paths.
    text = _write_lock_or_exit(lock_input, target=target)
    summary = summarize_lock(lock_input, prior)
    printer().done(f"Wrote {target} ({summary})")
    return text, summary


def _write_lock_or_exit(lock_input: LockInput, *, target: Path | None) -> str:
    """Write the lock, printing a render refusal as one error line and exiting 1."""
    return _render_or_exit(lambda: write_lock(lock_input, output_path=target))


def _render_or_exit(render: Callable[[], str]) -> str:
    """Run a lock render, printing a refusal as one error line and exiting 1."""
    try:
        return render()
    except (MissingHashError, LockValidationError, IntractableMarkerError) as e:
        printer().error(e, prefix="cannot lock: ")
        raise SystemExit(1) from None
    except (DisjointnessError, DivergentBaseDependencyError) as e:
        printer().error(e)
        raise SystemExit(1) from None


def _template_values(target: ResolveTarget) -> dict[str, str]:
    """Return the value each ``--output`` template variable takes on ``target``.

    ``selection`` is empty on an unforked target, so a template naming it
    on a resolve with no conflict fork renders the empty string.
    """
    return {
        "python_version": target.python_version,
        "platform_id": target.platform_id,
        "selection": target.selection_slug,
    }


def _separating_vars(targets: Sequence[ResolveTarget]) -> list[str]:
    """Return the template variables that give each tuple its own file.

    These are the variables whose value differs across ``targets``, but
    only when naming all of them lands every tuple on its own path.  The
    list is empty otherwise: tuples can differ in an axis no variable
    names, so a musl and a glibc target share one ``platform_id``, and a
    CPython and a PyPy target share all three.
    """
    values = [_template_values(target) for target in targets]
    first = values[0]
    varying = [
        name for name in first if any(other[name] != first[name] for other in values)
    ]

    rendered = {tuple(value[name] for name in varying) for value in values}
    return varying if len(rendered) == len(values) else []


def _and_list(names: Sequence[str]) -> str:
    """Render ``names`` as ``a``, ``a and b``, or ``a, b and c``."""
    *rest, last = names
    return f"{', '.join(rest)} and {last}" if rest else last


def _check_output_template(output: Path, template: str) -> None:
    """Reject an --output template that ``str.format`` cannot render.

    Only the bare :data:`TUPLE_TEMPLATE_VARS` fields are
    accepted. An unbalanced brace, an unknown field name, or a field
    carrying a format spec (``{platform_id:d}``) or conversion
    (``{python_version!r}``) is rejected here.
    """
    allowed_vars = TUPLE_TEMPLATE_VARS
    allowed = {
        name
        for v in allowed_vars
        for _, name, _, _ in Formatter().parse(v)
        if name is not None
    }
    try:
        fields = [
            (name, spec, conversion)
            for _, name, spec, conversion in Formatter().parse(template)
            if name is not None
        ]
    except ValueError as e:
        printer().error(f"--output {output} is not a valid template: {e}")
        sys.exit(1)
    supported = _and_list(allowed_vars)
    unknown = sorted(f"{{{name}}}" for name, _, _ in fields if name not in allowed)
    if unknown:
        printer().error(
            f"--output {output} has unknown template placeholder(s)"
            f" {', '.join(unknown)}; only {supported} are supported."
        )
        sys.exit(1)
    decorated = sorted(
        {f"{{{name}}}" for name, spec, conversion in fields if spec or conversion}
    )
    if decorated:
        printer().error(
            f"--output {output} is not a valid template:"
            f" {', '.join(decorated)} may not carry a format spec or conversion;"
            f" only bare {supported} are supported."
        )
        sys.exit(1)


def _emit_requirements(
    lock_input: LockInput,
    *,
    output_format: str,
    output: Path | None,
    default_output: Path,
) -> None:
    """Emit the pins as requirements, one file per target where needed.

    Four output shapes:

    * ``output`` is ``-``, or is unset for a lock covering more than one
      target: write one stdout dump, the targets separated by ``# label``
      blocks.  That is an inspection / piping shape (pip cannot install a
      multi-block file), and it is why a multi-target lock has no default
      file to fall back to: there is no one file to write.
    * ``output`` is unset and the lock covers one target: write
      ``default_output``.
    * ``output`` names a :data:`TUPLE_TEMPLATE_VARS` variable:
      write one file per target, substituting the target's values into
      the template.  This is the constraints-per-Python-version shape
      (e.g. ``constraints-{python_version}.txt``), and
      ``{selection}`` names the conflict fork a target belongs to
      (``req-{selection}.txt`` -> ``req-extra-cpu.txt``).
    * ``output`` is a plain path: write the lock's one target there.

    A plain path with several targets errors clearly: there is no
    one-file shape that pip can install from across all of them.

    Check template collisions and stage every rendered file before replacing
    the first destination.
    """
    with_hashes = output_format == "requirements"
    multi_target = len(lock_input.targets) > 1
    if _is_stdout(output) or (output is None and multi_target):
        text, _ = _render_requirements_or_exit(lock_input, with_hashes)
        _print_lock(text)
        return

    target = output if output is not None else default_output
    # Braces in a script filename are literal unless the user supplies a template.
    template = str(output) if output is not None else ""
    if not any(var in template for var in TUPLE_TEMPLATE_VARS):
        if multi_target:
            _refuse_untemplated(lock_input, target)
        _, count = _render_requirements_or_exit(
            lock_input, with_hashes, output_path=target
        )
        printer().done(f"Wrote {target} ({format_package_count(count)})")
        return

    _check_output_template(target, template)

    _write_requirements_files(
        _render_template_files(lock_input, target, template, with_hashes=with_hashes)
    )


def _refuse_untemplated(lock_input: LockInput, output: Path) -> NoReturn:
    """Exit 1: several tuples, and one plain ``--output`` path for them all.

    Names the variables that separate the tuples, which for a resolve
    forked by ``[tool.nab].conflicts`` is ``{selection}`` alone: the fork
    is a dimension of its own, and the tuples it produces can share every
    other axis.
    """
    targets = [lock.target for lock in lock_input.targets.values()]
    count = len(targets)
    separating = _separating_vars(targets)
    if not separating:
        printer().error(
            DiagnosticMessage(
                (
                    f"the resolve produced {count} tuples and no --output template "
                    f"variable tells them apart, so {output} cannot hold them"
                ),
                suggestions=(Suggestion("emit pylock output instead"),),
            )
        )
        raise SystemExit(1)

    placeholders = _and_list([f"{{{name}}}" for name in separating])
    example = "constraints" + "".join(f"-{{{name}}}" for name in separating) + ".txt"
    printer().error(
        DiagnosticMessage(
            (
                f"the resolve produced {count} tuples but --output {output} has no "
                "template variable to disambiguate"
            ),
            suggestions=(
                Suggestion(
                    f"use {placeholders} in the path, e.g.:\n  --output '{example}'"
                ),
            ),
        )
    )
    raise SystemExit(1)


def _refuse_collision(
    lock_input: LockInput,
    first: TargetLock,
    second: TargetLock,
    *,
    output: Path,
    template: str,
    path: str,
) -> NoReturn:
    """Exit 1: two tuples render one path under this template.

    The separating set covers every tuple in the lock, not just the
    colliding pair: a variable that tells those two apart can still leave
    another pair sharing a path, so offering it would only move the error.
    """
    targets = [lock.target for lock in lock_input.targets.values()]
    separating = _separating_vars(targets)
    missing = [name for name in separating if f"{{{name}}}" not in template]

    head = (
        f"tuples {first.target.label!r} and {second.target.label!r}"
        f" both map to {path!r}"
    )
    if not separating:
        message = f"{head}; no --output template variable tells them apart"
        advice = "emit pylock output instead"
    elif missing:
        placeholders = _and_list([f"{{{name}}}" for name in missing])
        message = (
            f"{head}; --output {output} is missing a template variable to disambiguate"
        )
        advice = f"add {placeholders} to the path."
    else:
        placeholders = _and_list([f"{{{name}}}" for name in separating])
        message = head
        advice = f"put {placeholders} in the filename."

    printer().error(DiagnosticMessage(message, suggestions=(Suggestion(advice),)))
    raise SystemExit(1)


def _render_template_files(
    lock_input: LockInput, output: Path, template: str, *, with_hashes: bool
) -> list[_RenderedFile]:
    """Render each destination once, including equivalent slices of a Python minor."""
    files: dict[Path, _RenderedFile] = {}
    for label, lock in lock_input.targets.items():
        target = lock.target
        path = Path(template.format(**_template_values(target)))
        # The writer replaces a directory entry, so resolve only its parent.
        destination = realpath(path.parent) / path.name
        text, count = _render_requirements_or_exit(
            _for_target(lock_input, label), with_hashes
        )

        if previous := files.get(destination):
            first = lock_input.targets[previous.label]
            # A metadata marker can split a Python minor even when both slices
            # select exactly the same requirements, including their hashes.
            if (
                target.micro_clauses
                and first.target.micro_clauses
                and target.python_version == first.target.python_version
                and target.implementation == first.target.implementation
                and target.platform_spec == first.target.platform_spec
                and target.selection == first.target.selection
                and previous.text == text
            ):
                continue

            _refuse_collision(
                lock_input,
                first,
                lock,
                output=output,
                template=template,
                path=str(destination),
            )

        files[destination] = _RenderedFile(
            path=path, label=label, text=text, pin_count=count
        )
    return list(files.values())


def _for_target(lock_input: LockInput, label: str) -> LockInput:
    """Narrow ``lock_input`` to the one target ``label`` names."""
    return replace_record(lock_input, targets={label: lock_input.targets[label]})


class _RenderedFile(NamedTuple):
    """One tuple's requirements text and the file it belongs in."""

    path: Path
    label: str
    text: str
    pin_count: int


def _write_requirements_files(rendered: list[_RenderedFile]) -> None:
    """Stage every rendered file before replacing any destination."""
    staged: deque[tuple[Path, _RenderedFile]] = deque()
    try:
        for item in rendered:
            with _stage_path(item.path) as tmp:
                staged.append((tmp, item))
            tmp.write_text(item.text, encoding="utf-8")
            tmp.chmod(_destination_mode(item.path))

        while staged:
            tmp, item = staged[0]
            tmp.replace(item.path)
            staged.popleft()
            packages = format_package_count(item.pin_count)
            printer().done(f"Wrote {item.path} ({packages}, tuple {item.label})")
    except BaseException:
        for tmp, _ in staged:
            _discard(tmp)
        raise


@contextlib.contextmanager
def _stage_path(output: Path) -> Generator[Path, None, None]:
    """Create a stage and discard it if closing or registering it fails.

    Stage beside the destination for atomic renames; refuse directory destinations.
    """
    if output.is_dir():
        raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), str(output))
    fd, staged = create_staging_file(output)
    try:
        os.close(fd)
        yield staged
    except BaseException:
        _discard(staged)
        raise


def _destination_mode(output: Path) -> int:
    """Permissions to give a staged file before it replaces ``output``.

    The staging file starts at 0600, so a staged file needs the mode the
    destination already has, or the one a fresh write would have given it.
    """
    try:
        return stat.S_IMODE(output.stat().st_mode)
    except FileNotFoundError:
        return default_file_mode()


def _discard(staged: Path) -> None:
    """Remove a staged file, ignoring a failure to remove it."""
    with contextlib.suppress(OSError):
        staged.unlink()


def _render_requirements_or_exit(
    lock_input: LockInput,
    with_hashes: bool,  # noqa: FBT001 - internal, one call shape
    *,
    output_path: Path | None = None,
) -> tuple[str, int]:
    """Render the requirements text and pin count, exiting on a missing hash.

    The emitter does the writing when ``output_path`` is given, so the
    text lands through a temp file and a rename rather than truncating
    the destination first.
    """
    try:
        if with_hashes:
            text = write_requirements_with_hashes(lock_input, output_path=output_path)
        else:
            text = write_requirements_without_hashes(
                lock_input, output_path=output_path
            )
    except MissingHashError as e:
        printer().error(e, prefix="cannot lock: ")
        sys.exit(1)
    return text, sum(len(lock.pins) for lock in lock_input.targets.values())


def _build_provenance(
    path: Path,
    *,
    config: NabProjectConfig,
    anchor: datetime,
    command_line: tuple[str, ...],
    cli_project_overrides: tuple[tuple[str, str], ...] = (),
) -> Provenance:
    """Capture the inputs that produced this run for the lockfile.

    The block lands under ``[tool.nab]`` and is informational only.

    ``anchor`` is the timestamp used as ``now`` when resolving relative
    ``P<n>D`` durations on this run.  Recording it as ``created-at``
    lets the next ``nab lock`` reuse the same anchor and reproduce the
    same cutoff.  ``cli_project_overrides`` records the ``--project-*``
    overrides passed on this run so the lock is auditable.
    """
    python_specifier: str | None
    platforms: tuple[str, ...]
    if config.matrix is not None:
        python_specifier = config.matrix.python
        platforms = tuple(p.label for p in config.matrix.platforms)
    else:
        python_specifier = config.requires_python
        platforms = ()

    return Provenance(
        nab_version=__version__,
        created_at=anchor,
        command_line=command_line,
        input_path=str(path),
        mode=config.mode.value,
        python_specifier=python_specifier,
        platforms=platforms,
        cli_project_overrides=cli_project_overrides,
        package_metadata_overrides=package_metadata_override_records(
            config.package_overrides
        ),
    )


def _reused_lock_anchor(
    ladder: ConfigLadder,
    *,
    output: Path | None,
    output_format: str,
    build_requirements: bool = False,
    document_cache: toml_io.ReadCache | None = None,
) -> tuple[datetime | None, datetime | None]:
    """Return ``(absolute_cutoff, prior_lock_anchor)`` for the re-lock anchor.

    An absolute ``uploaded-prior-to`` fixes the resolve window, so it is the
    anchor regardless of ``--upgrade``, and two locks from identical inputs
    produce identical bytes.  When there is no absolute cutoff, a ``pylock``
    written to a file reuses the ``created-at`` from the existing lock so
    re-locks reproduce the same cutoff; that recorded timestamp is the only
    anchor ``--upgrade`` actually drops.  Stdout, the requirements formats,
    and a first lock have nothing to reuse.
    """
    absolute = lock_anchor(ladder)
    if absolute is not None:
        return absolute, None
    if _is_stdout(output) or output_format not in _PROJECT_LOCK_FORMATS:
        return None, None
    target = _default_output_path(output_format, build_requirements=build_requirements)
    return None, read_lockfile_anchor(
        output if output is not None else target, cache=document_cache
    )


def _determine_lock_anchor(
    ladder: ConfigLadder,
    *,
    output: Path | None,
    output_format: str,
    build_requirements: bool = False,
    upgrade: bool,
    now: datetime | None = None,
    document_cache: toml_io.ReadCache | None = None,
) -> datetime:
    """Pick the ``P<n>D`` anchor for ``nab lock``.

    Without ``--upgrade`` the anchor is the cutoff a re-lock reuses: an
    absolute ``uploaded-prior-to`` cutoff, or the ``created-at`` from an
    existing pylock, falling back to ``datetime.now(UTC)``.  ``--upgrade``
    re-anchors to now.  It changes the resolve only when it drops a reused
    lockfile ``created-at`` (an absolute cutoff still governs the resolve
    either way), so the notice fires only in that case.
    """
    absolute, prior = _reused_lock_anchor(
        ladder,
        output=output,
        output_format=output_format,
        build_requirements=build_requirements,
        document_cache=document_cache,
    )
    if upgrade:
        fresh = now if now is not None else datetime.now(timezone.utc)
        if prior is not None:
            printer().note(
                "--upgrade re-anchored the resolve window to"
                f" {fresh.isoformat()}, dropping the cutoff {prior.isoformat()}"
                " recorded in the existing lockfile."
            )
        return fresh
    reused = absolute if absolute is not None else prior
    if reused is not None:
        return reused

    return now if now is not None else datetime.now(timezone.utc)


def _validate_pylock_output_name(
    *,
    output: Path | None,
    output_format: str,
) -> None:
    """Reject a ``--output`` name that PEP 751 would not recognise.

    A pylock-format lockfile must be ``pylock.toml`` or match
    ``pylock.<name>.toml`` (dot separators).  stdout (``-``) and the
    requirements formats are exempt; a directory-like output (no file
    name) and a bad name both exit 1, the latter with a suggested
    correction.
    """
    if output_format != "pylock" or output is None or _is_stdout(output):
        return

    if is_valid_pylock_path(output):
        return

    if not output.name:
        printer().error(
            f"--output {str(output)!r} names a directory, not a file; the"
            " pylock output must be a file named 'pylock.toml' or"
            " 'pylock.<name>.toml'."
        )
        sys.exit(1)
    # Path(name), not output.with_name(name): with_name raises on names its
    # dotted form can produce, such as '.' from a bare '-'.
    dotted = output.name.replace("-", ".")
    suggestion = dotted if is_valid_pylock_path(Path(dotted)) else "pylock.toml"
    printer().error(
        DiagnosticMessage(
            (
                f"output file name {output.name!r} must match 'pylock.toml' or "
                "'pylock.<name>.toml' per PEP 751 (note the dot separator, not a "
                "hyphen)"
            ),
            suggestions=(Suggestion(f"use {suggestion!r}."),),
        )
    )
    sys.exit(1)
