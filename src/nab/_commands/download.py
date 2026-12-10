"""``nab download`` subcommand.

Resolves a project and fetches every wheel, sdist, and direct-URL
archive into a local directory: the union of every target's
artefacts, deduplicated by URL, which for a declared matrix
pre-populates a directory for offline deployment across platforms.

The helpers this shares with :mod:`nab._commands.lock` live in :mod:`nab._run`
and :mod:`nab._resolve`, and the run's printer in :mod:`nab.output`;
everything else is imported from the module that defines it.
"""

from __future__ import annotations

__lazy_modules__ = (
    "nab._resolve",
    "nab._run",
    "nab.flagtypes",
    "nab.output",
    "nab_project.download",
    "nab_project.resolve",
    "sys",
)

import sys
from pathlib import Path

from nab_project.download import DownloadError, download_lock
from nab_project.resolve import build_lock_input

from .._resolve import (
    load_config_or_exit,
    make_transport,
    plan_targets_or_exit,
    resolve_or_exit,
    resolve_project_selection,
)
from .._run import (
    check_project_overrides_or_exit,
    check_script_options,
    collect_cli_overrides,
    project_config_overrides,
    read_config_ladder_or_exit,
    reject_python_flag_in_universal,
    require_pyproject_file,
    resolve_cache_dir,
    run_settings_with_notice,
    select_input,
)
from ..flagtypes import (  # noqa: TC001 - get_type_hints resolves these at runtime
    BuildPolicyFlag,
    DecisionOrderFlag,
    DistPolicyFlag,
    HttpBackend,
    ImplementationFlag,
    MatrixOrderFlag,
    MetadataPolicyFlag,
    ModeFlag,
    ResolutionFlag,
)
from ..output import ProgressReporter, printer


def download(  # noqa: PLR0913 - one keyword per flag is the public surface
    path: Path = Path("pyproject.toml"),
    *,
    script: Path | None = None,
    output: Path = Path("wheels"),
    http_backend: HttpBackend | None = None,
    setting: tuple[str, ...] = (),
    cache_dir: Path | None = None,
    cache: bool | None = None,
    offline: bool | None = None,
    python: str | None = None,
    max_concurrency: int | None = None,
    workspace_discovery: bool | None = None,
    groups: tuple[str, ...] = (),
    all_groups: bool | None = None,
    extras: tuple[str, ...] = (),
    all_extras: bool | None = None,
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
) -> None:
    """Resolve and download every wheel, sdist, and direct-URL archive.

    Output files are named after the recorded artefact filename.  The
    download is idempotent: files whose sha256 already matches are
    left alone.  Local and VCS pins are skipped.

    ``--groups`` / ``--all-groups`` and ``--extras`` / ``--all-extras``
    mirror ``nab lock``: a project declaring an ``exactly-one`` or
    ``at-least-one`` conflict needs at least one member selected for
    the resolve to start, so these flags also determine what is
    downloaded.

    ``--python X.Y`` resolves for that Python on this machine instead of
    the running interpreter, as on ``nab lock``.  It is the short form of
    ``--project-environment-python`` and writing both is refused.

    ``--offline``, ``--cache-dir``, ``--http-backend``,
    ``--max-concurrency`` and ``--project-resolution`` flow through the
    same config sources ``nab lock`` uses, so a ``NAB_*`` env var or a
    system/user/project ``nab.toml`` is read for ``nab download`` as for
    ``nab lock``.
    """
    path, input_format = select_input(path, script)
    project_document = require_pyproject_file(path, input_format=input_format)
    overrides = collect_cli_overrides(
        cli_resolution=project_resolution,
        cli_offline=offline,
        cli_cache_dir=cache_dir,
        cli_http_backend=http_backend,
        cli_settings=setting,
        cli_cache=cache,
        cli_groups=groups,
        cli_all_groups=all_groups,
        cli_extras=extras,
        cli_all_extras=all_extras,
        cli_workspace_discovery=workspace_discovery,
        cli_max_concurrency=max_concurrency,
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
    project_overrides = project_config_overrides(overrides)
    check_project_overrides_or_exit(project_overrides)

    ladder = read_config_ladder_or_exit(
        path, overrides, input_format=input_format, project_document=project_document
    )
    reject_python_flag_in_universal(ladder, python)
    settings = run_settings_with_notice(ladder, produces_lock=False)
    check_script_options(
        input_format,
        groups=settings.groups,
        all_groups=settings.all_groups,
        extras=settings.extras,
        all_extras=settings.all_extras,
    )
    selected_groups, selected_extras = resolve_project_selection(
        path,
        groups=settings.groups,
        all_groups=settings.all_groups,
        extras=settings.extras,
        all_extras=settings.all_extras,
    )

    config = load_config_or_exit(
        path,
        discover_workspace=settings.workspace_discovery,
        cli_overrides=project_overrides,
        input_format=input_format,
    )

    effective_cache_dir = resolve_cache_dir(settings.cache_dir, cache=settings.cache)
    targets = plan_targets_or_exit(config)
    inputs = config.resolve_inputs()

    transport = make_transport(settings.http_backend)
    result = resolve_or_exit(
        path,
        inputs=inputs,
        targets=targets,
        cache_dir=effective_cache_dir,
        offline=settings.offline,
        transport=transport,
        http_backend=settings.http_backend,
        failure_prefix="cannot download",
        groups=selected_groups,
        extras=selected_extras,
        input_format=input_format,
        progress=ProgressReporter(printer()),
        max_concurrency=settings.max_concurrency,
    )

    lock_input = build_lock_input(
        result,
        inputs=inputs,
        extras=selected_extras,
        dependency_groups=selected_groups,
    )

    download_transport = make_transport(settings.http_backend)
    try:
        outcome = download_lock(
            lock_input,
            download_transport,
            output,
            max_concurrency=settings.max_concurrency,
            offline=settings.offline,
        )
    except DownloadError as e:
        printer().error(e, prefix="download failed: ")
        sys.exit(1)
    except OSError as e:
        printer().error(f"cannot write to output directory {output}: {e}")
        sys.exit(1)

    printer().done(
        f"Downloaded {len(outcome.written)} files,"
        f" {len(outcome.skipped)} already present, into {output}"
    )
