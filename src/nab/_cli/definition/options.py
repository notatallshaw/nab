"""Declare the rows that drive CLI parsing, configuration, and option docs.

A table binds each name once, and body order sets help order. Shared rows
therefore sit in narrow tables whose command sets may differ from nearby rows.
"""

from __future__ import annotations

import types
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, NewType

from nab_project.conflicts import ConflictSet
from nab_project.lockfile.policy import LockPolicy
from nab_project.project_input.workspace import WorkspaceConfig
from nab_provider.index.config import DEFAULT_INDEX_NAME, DEFAULT_INDEX_URL, IndexConfig
from nab_provider.policy import (
    BuildPolicy,
    DecisionOrder,
    DistPolicy,
    MetadataPolicy,
    ResolutionStrategy,
    ResolveMode,
)
from nab_provider.sources.model import ArchiveSource, LocalSource, VcsSource
from nab_provider.sources.vcs_admission import VcsConfig
from nab_provider.targets.matrix import Matrix

from ... import env
from ...config import hooks
from ...config.values import overrides, project, scalars, sources, targets
from ...flagtypes import (
    BuildPolicyFlag,
    CacheAction,
    CacheKind,
    ConfigAction,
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
from ...output import ColorChoice
from .build import build_options
from .model import GLOBAL, Opt, Scope
from .rows import (
    Count,
    Eager,
    Item,
    Items,
    Key,
    Layer,
    Many,
    Operand,
    Pairs,
    Star,
    Switch,
    Toggle,
    Tri,
    Value,
    Verb,
)
from .tables import Table

Group = NewType("Group", str)
Requirement = NewType("Requirement", str)
Specifier = NewType("Specifier", str)

_EMPTY_MAPPING: types.MappingProxyType[str, Any] = types.MappingProxyType({})

_LAYERED = ("lock", "download", "config")
_EVERY = ("lock", "download", "config", "cache")
_RUN = ("lock", "download")


class Root(Table, on=GLOBAL, docs="reference/cli.md"):
    """The rows read on either side of the command name."""

    verbose = Count(
        short="v",
        help="raise verbosity; -v adds INFO records, -vv adds DEBUG",
        environ=("NAB_VERBOSITY",),
    )

    quiet = Count(
        short="q",
        help="lower verbosity; -q drops the summary and notes, -qq keeps errors alone",
        environ=("NAB_VERBOSITY",),
    )

    color = Value[ColorChoice](
        help="when to colour nab's output",
        environ=("NO_COLOR", "FORCE_COLOR"),
    )

    no_color = Switch(
        default=False,
        help="shorthand for --color never",
        environ=("NO_COLOR",),
    )

    no_progress = Switch(
        default=False,
        help="suppress the live progress line",
        environ=("NAB_NO_PROGRESS",),
    )

    version = Eager(
        short="V",
        help="print the version and exit",
    )

    help = Eager(
        short="h",
        help="print this help and exit",
    )


class ProjectKeys(
    Table, on=_LAYERED, scope=Scope.PROJECT, docs="reference/resolution-settings.md"
):
    """The project's settings and their command-line overrides."""

    resolution = Value[ResolutionFlag | None](
        mirrors=ResolutionStrategy,
        key=Layer[ResolutionStrategy](
            rdefault=ResolutionStrategy.HIGHEST,
            parse=scalars.parse_resolution,
            render=hooks.render_enum_value,
        ),
        help="which version of each package to prefer",
    )

    decision_order = Value[DecisionOrderFlag | None](
        mirrors=DecisionOrder,
        key=Layer[DecisionOrder](
            rdefault=DecisionOrder.STABLE,
            parse=scalars.parse_decision_order,
            render=hooks.render_enum_value,
        ),
        help="whether an arrived listing may steer the decision order",
    )

    mode = Value[ModeFlag | None](
        mirrors=ResolveMode,
        key=Layer[ResolveMode](
            rdefault=ResolveMode.SPECIFIC,
            parse=scalars.parse_mode,
            render=hooks.render_enum_value,
        ),
        help="resolve for this environment or across a matrix",
        docs="reference/target-matrix.md",
    )

    constraints = Many[Requirement](
        key=Layer[tuple[str, ...]](
            rdefault=(),
            parse=project.parse_constraints,
            render=hooks.render_string_tuple,
            sample="attrs<24",
        ),
        help="bound a package's versions without pulling it into the resolve",
    )

    default_groups = Many[Group](
        key=Layer[tuple[str, ...]](
            rdefault=(),
            parse=project.parse_default_groups,
            render=hooks.render_string_tuple,
            sample="dev",
        ),
        help="a dependency group every resolve selects",
        docs="reference/selection.md",
    )

    base_group = Value[Group | None](
        key=Layer[str | None](
            rdefault=None,
            parse=project.parse_base_group,
            render=hooks.render_optional_text,
            sample="runtime",
        ),
        help="the group name the project's own dependencies lock under",
        docs="reference/selection.md",
    )

    build_group = Value[Group | None](
        key=Layer[str | None](
            rdefault=None,
            parse=project.parse_build_group,
            render=hooks.render_optional_text,
            sample="build",
        ),
        help="the group name [build-system].requires locks under",
        docs="reference/selection.md",
    )

    requires_python = Value[Specifier | None](
        key=Layer[str | None](
            rdefault=None,
            parse=scalars.parse_requires_python,
            render=hooks.render_optional_text,
            sample=">=3.11",
        ),
        help="the Python range the project supports, as a specifier",
    )

    uploaded_prior_to = Value[str | None](
        key=Layer[datetime | str | None](
            rdefault=None,
            parse=hooks.parse_uploaded_prior_to,
            render=hooks.render_uploaded_prior_to,
            sample="P7D",
            label="datetime|PnD",
        ),
        help="exclude distributions uploaded at or after the cutoff",
    )

    dist_policy = Value[DistPolicyFlag | None](
        mirrors=DistPolicy,
        key=Layer[tuple[DistPolicy, bool]](
            rdefault=(DistPolicy.WHEEL_OR_SDIST, False),
            parse=overrides.parse_dist_policy,
            render=hooks.render_dist_policy,
        ),
        help="which distribution kinds the resolve may pin",
        docs="reference/distribution-policy.md",
    )

    metadata_policy = Value[MetadataPolicyFlag | None](
        mirrors=MetadataPolicy,
        key=Layer[MetadataPolicy](
            rdefault=MetadataPolicy.MATCH_ARTIFACT,
            parse=overrides.parse_metadata_policy,
            render=hooks.render_enum_value,
        ),
        help="which artifact supplies dependency metadata",
        docs="reference/distribution-policy.md",
    )

    assume_universal_deps = Tri(
        key=Layer[bool](
            rdefault=False, parse=scalars.parse_bool, render=hooks.render_bool
        ),
        help="assume dependency metadata applies across targets",
        docs="reference/build-policy.md",
    )

    assume_consistent_metadata = Tri(
        key=Layer[bool](
            rdefault=False, parse=scalars.parse_bool, render=hooks.render_bool
        ),
        help="assume all wheels of a release have identical metadata",
        docs="reference/distribution-policy.md",
    )

    cache_built_metadata = Tri(
        key=Layer[bool](
            rdefault=False, parse=scalars.parse_bool, render=hooks.render_bool
        ),
        help="reuse cached metadata from permitted index source builds",
        docs="reference/package-policy.md",
    )

    allow_zip_sdists = Tri(
        key=Layer[bool](
            rdefault=False, parse=scalars.parse_bool, render=hooks.render_bool
        ),
        help="allow legacy .zip source distributions",
        docs="reference/distribution-policy.md",
    )

    build_policy = Value[BuildPolicyFlag | None](
        mirrors=BuildPolicy,
        key=Layer[BuildPolicy](
            rdefault=BuildPolicy.BUILD_LOCAL,
            parse=scalars.parse_build_policy,
            render=hooks.render_enum_value,
        ),
        help="whether nab may build an sdist, and which ones",
        docs="reference/build-policy.md",
    )

    build_requires_depth = Value[int | None](
        key=Layer[int](
            rdefault=0,
            parse=scalars.parse_build_requires_depth,
            render=hooks.render_text,
            sample="1",
        ),
        help="how many build environments nab may open beneath the first",
        docs="reference/build-policy.md",
    )

    environment = Key(
        Layer[Mapping[str, Any]](
            rdefault=_EMPTY_MAPPING,
            parse=targets.parse_environment,
            render=hooks.render_environment,
            label="table(python,platform[,knobs],implementation)",
        ),
        help="the target whose markers and wheel tags the resolve uses",
        docs="reference/target-environment.md",
    )

    marker_environment = Key(
        Layer[Mapping[str, str]](
            rdefault=_EMPTY_MAPPING,
            parse=targets.parse_marker_environment,
            render=hooks.render_marker_environment,
            label="table(marker-var=str)",
        ),
        deprecated=True,
        help="PEP 508 marker variables, set one at a time",
        docs="reference/target-environment.md",
    )

    vcs = Key(
        Layer[VcsConfig](
            rdefault=VcsConfig(),
            parse=sources.parse_vcs,
            render=hooks.render_vcs,
            label="table(vcs-policy)",
        ),
        help="whether a requirement may name a VCS URL, and which ones",
        docs="how-to/vcs.md",
    )

    workspace = Key(
        Layer[WorkspaceConfig | None](
            rdefault=None,
            parse=project.parse_workspace,
            render=hooks.render_workspace,
            label="table(members)",
        ),
        help="the member paths a workspace root declares",
        docs="how-to/workspaces.md",
    )

    uv_packages = Key(
        Layer[Mapping[str, bool]](
            rdefault=_EMPTY_MAPPING,
            parse=project.parse_uv_packages,
            render=hooks.render_uv_packages,
            label="table(package=bool)",
        ),
        help="which project or workspace packages uv locks install",
        docs="reference/formats.md",
    )

    import_uv_packages = Key(
        Layer[bool](rdefault=False, parse=scalars.parse_bool, render=hooks.render_bool),
        help="read uv's package choices when writing a uv lock",
        docs="reference/formats.md",
    )

    import_pdm_settings = Key(
        Layer[bool](rdefault=False, parse=scalars.parse_bool, render=hooks.render_bool),
        help="read PDM settings when writing and checking a PDM lock",
        docs="reference/formats.md",
    )

    import_poetry_settings = Key(
        Layer[bool](rdefault=False, parse=scalars.parse_bool, render=hooks.render_bool),
        help="read Poetry settings when writing and checking a Poetry lock",
        docs="reference/formats.md",
    )

    plans = Key(
        Layer[Mapping[str, Mapping[str, object]]](
            rdefault=_EMPTY_MAPPING,
            parse=project.parse_input_tables,
            render=hooks.render_input_tables,
            label="table(lock-plan)",
        ),
        help="named lock plans with selections and project settings",
        docs="reference/lock-plans.md",
    )

    input_sources = Key(
        Layer[Mapping[str, Mapping[str, object]]](
            rdefault=_EMPTY_MAPPING,
            parse=project.parse_input_tables,
            render=hooks.render_input_tables,
            label="table(input-source)",
        ),
        help="named sources of dependency declarations",
        docs="reference/lock-plans.md",
    )

    indexes = Key(
        Layer[tuple[IndexConfig, ...]](
            rdefault=(IndexConfig(DEFAULT_INDEX_NAME, DEFAULT_INDEX_URL),),
            parse=hooks.parse_indexes,
            render=hooks.render_index_list,
            label="array-of-tables(name,url,serialization)",
        ),
        help="the package indexes, consulted in the order declared",
        docs="how-to/multi-index.md",
    )

    local_sources = Key(
        Layer[tuple[LocalSource, ...]](
            rdefault=(),
            parse=hooks.parse_local_sources,
            render=hooks.render_local_sources,
            label="array-of-tables(name,path)",
        ),
        help="a directory that becomes the only candidate for a named package",
        docs="how-to/local-sources.md",
    )

    vcs_sources = Key(
        Layer[tuple[VcsSource, ...]](
            rdefault=(),
            parse=sources.parse_vcs_sources,
            render=hooks.render_vcs_sources,
            label="array-of-tables(name,url)",
        ),
        help="a repository that becomes the only candidate for a named package",
        docs="how-to/vcs.md",
    )

    archive_sources = Key(
        Layer[tuple[ArchiveSource, ...]](
            rdefault=(),
            parse=sources.parse_archive_sources,
            render=hooks.render_archive_sources,
            label="array-of-tables(name,url)",
        ),
        help="a hashed .tar.gz URL a named package is pinned to",
        docs="reference/dependency-sources.md",
    )

    packages = Key(
        Layer[tuple[Any, ...]](
            rdefault=(),
            parse=hooks.parse_packages,
            render=hooks.render_package_overrides,
            label="table(package-override)",
        ),
        help="policy and metadata overrides keyed by package name",
        docs="reference/package-policy.md",
    )

    package_rules = Key(
        Layer[tuple[Any, ...]](
            rdefault=(),
            parse=hooks.parse_package_rules,
            render=hooks.render_package_overrides,
            label="array-of-tables(match,policy)",
        ),
        help="policy and metadata overrides selected by a list of requirements",
        docs="reference/package-policy.md",
    )

    index = Key(
        Layer[Mapping[str, Any]](
            rdefault=_EMPTY_MAPPING,
            parse=hooks.parse_index_overrides,
            render=hooks.render_index_overrides,
            label="table(index-override)",
        ),
        help="policy overrides keyed by index name",
        docs="how-to/multi-index.md",
    )

    conflicts = Key(
        Layer[tuple[ConflictSet, ...]](
            rdefault=(),
            parse=project.parse_conflicts,
            render=hooks.render_conflicts,
            label="array-of-tables(members,policy)",
        ),
        help="sets of groups and extras that cannot be selected together",
        docs="explanation/conflicts.md",
    )

    matrix = Key(
        Layer[Matrix | None](
            rdefault=None,
            parse=hooks.parse_matrix,
            render=hooks.render_matrix,
            label="table(python,platforms)",
        ),
        help="the Python and platform axes a universal resolve covers",
        docs="reference/target-matrix.md",
    )


class MatrixKeys(
    Table,
    on=_LAYERED,
    scope=Scope.PROJECT,
    under="matrix",
    needs=("python", "platforms"),
    docs="reference/target-matrix.md",
):
    """Shared matrix axes, as the flags that set them.

    These rows carry no configuration key of their own: ``under`` names the
    one they spell, and :mod:`nab.config.subflags` assembles what they read
    into the value ``matrix`` takes.  A key the command line leaves out keeps
    the file's; ``needs`` is the pair a command line has to give when no file
    declares the table.
    """

    python = Value[Specifier | None](
        help="the Python range a universal resolve covers, as a specifier",
    )

    platforms = Items[str](
        opened_by="id",
        help="the platforms to model: an id, then any KEY=VALUE tag knobs",
    )

    implementations = Star[str](
        help="the interpreter implementations to model",
    )

    free_threaded = Star[str](
        help="the free-threaded ABI values to include: false, true",
    )

    python_order = Value[MatrixOrderFlag | None](
        help="the direction the python axis aligns across targets",
    )

    python_patches = Pairs[str](
        help="pin a Python minor to one patch release, as MINOR=FULL",
    )


class EnvironmentKeys(
    Table,
    on=_LAYERED,
    scope=Scope.PROJECT,
    under="environment",
    docs="reference/target-environment.md",
):
    """``[tool.nab.environment]``'s three axes, as the flags that set them.

    No ``needs``: an axis the command line leaves out keeps the file's, and
    an axis no source sets is the host's.
    """

    python = Value[str | None](
        help="the Python version the resolve targets, as a version not a specifier",
    )

    platform = Item[str](
        opened_by="id",
        help="the machine to model: an id, then any KEY=VALUE tag knobs",
    )

    implementation = Value[ImplementationFlag | None](
        help="the interpreter implementation the resolve targets",
    )


class UserKeys(Table, on=_LAYERED, scope=Scope.USER, docs="reference/cli.md"):
    """Settings a user can supply through files, environment and CLI."""

    offline = Tri(
        key=Layer[bool](
            rdefault=False, parse=scalars.parse_bool, render=hooks.render_bool
        ),
        env=True,
        help="never hit the network; resolve from the cache alone",
    )

    cache_dir = Value[Path | None](
        key=Layer[Path | None](
            rdefault=None,
            parse=scalars.parse_path,
            render=hooks.render_cache_dir,
            sample="nab-cache",
        ),
        env=True,
        help="the on-disk cache root",
        docs="reference/cache.md",
        on=_EVERY,
    )

    http_backend = Value[HttpBackend | None](
        key=Layer[str](
            rdefault="urllib3",
            parse=scalars.parse_http_backend,
            render=hooks.render_text,
            # The one written label: the flag offers the alias's order and
            # ``nab config explain`` prints them alphabetically.
            label="enum(httpx|httpx2|urllib3)",
        ),
        env=True,
        help="the transport index and artefact fetches go through",
    )

    max_concurrency = Value[int | None](
        key=Layer[int](
            rdefault=8,
            parse=scalars.parse_max_concurrency,
            render=hooks.render_text,
            sample="4",
        ),
        env=True,
        help="how many fetches may be in flight at once",
        on=("download", "config"),
    )

    lock_policy = Value[LockPolicyFlag | None](
        mirrors=LockPolicy,
        key=Layer[LockPolicy](
            rdefault=LockPolicy.RESOLVE,
            parse=scalars.parse_lock_policy,
            render=hooks.render_enum_value,
        ),
        env=True,
        help="resolve, check existing choices, or reuse a consistent saved lock",
        on=("lock", "config"),
    )

    format = Value[LockFormat | None](
        key=Layer[str](
            rdefault="pylock", parse=scalars.parse_lock_format, render=hooks.render_text
        ),
        env=True,
        help=(
            "emit pylock, uv.lock, poetry.lock, pdm.lock, requirements with index-pin "
            "hash lines, or requirements without them"
        ),
        docs="reference/formats.md",
        on=("lock", "config"),
    )

    cache = Toggle(
        key=Layer[bool](
            rdefault=True, parse=scalars.parse_bool, render=hooks.render_bool
        ),
        env=True,
        help="read and write the on-disk cache",
        docs="reference/cache.md",
    )

    plan = Value[str | None](
        key=Layer[str | None](
            rdefault=None,
            parse=project.parse_plan_name,
            render=hooks.render_optional_text,
            sample="dev",
        ),
        env=True,
        help="use a named lock plan (saved selections and settings)",
        on=("lock",),
        docs="reference/lock-plans.md",
    )

    groups = Star[str](
        key=Layer[tuple[str, ...]](
            rdefault=(),
            parse=scalars.parse_run_selection,
            render=hooks.render_string_tuple,
            sample="dev",
        ),
        env=True,
        help="the dependency groups to select",
        docs="reference/selection.md",
    )

    all_groups = Toggle(
        key=Layer[bool](
            rdefault=False, parse=scalars.parse_bool, render=hooks.render_bool
        ),
        env=True,
        help="select every dependency group",
        docs="reference/selection.md",
    )

    extras = Star[str](
        key=Layer[tuple[str, ...]](
            rdefault=(),
            parse=scalars.parse_run_selection,
            render=hooks.render_string_tuple,
            sample="dev",
        ),
        env=True,
        help="the extras to select",
        docs="reference/selection.md",
    )

    all_extras = Toggle(
        key=Layer[bool](
            rdefault=False, parse=scalars.parse_bool, render=hooks.render_bool
        ),
        env=True,
        help="select every extra",
        docs="reference/selection.md",
    )

    workspace_discovery = Toggle(
        key=Layer[bool](
            rdefault=True, parse=scalars.parse_bool, render=hooks.render_bool
        ),
        env=True,
        help="resolve against the workspace members found in the tree",
        docs="how-to/workspaces.md",
    )

    build_requirements = Toggle(
        key=Layer[bool](
            rdefault=False, parse=scalars.parse_bool, render=hooks.render_bool
        ),
        env=True,
        help=(
            "lock [build-system].requires; defaults to pylock.build.toml or "
            "build-requirements.txt"
        ),
        docs="reference/selection.md",
        on=("lock", "config"),
    )

    no_emit_workspace = Toggle(
        key=Layer[bool](
            rdefault=False, parse=scalars.parse_bool, render=hooks.render_bool
        ),
        negatable=False,
        env=True,
        help=(
            "omit workspace pins but keep members in resolution; install them "
            "outside a hashed-requirements run"
        ),
        docs="how-to/workspaces.md",
        on=("lock", "config"),
    )


class ConfigWords(Table, on=("config",), docs="reference/cli.md"):
    """``nab config``'s two words, and the project path lock and download read."""

    path = Operand[Path](
        default=Path("pyproject.toml"),
        help="the project file to resolve",
        on=_RUN,
    )

    action = Verb[ConfigAction](
        help="which configuration report to print",
    )

    key = Operand[str](
        default="",
        help="the option get and explain report on",
    )


class CacheWords(Table, on=("cache",), docs="reference/cache.md"):
    """``nab cache``'s operands, plus ``nab config``'s path and ``nab lock``'s output.

    Those two are second declarations of names ``ConfigWords`` and
    ``RunFlags`` have already bound, and a table binds each name once.
    """

    action = Verb[CacheAction](
        help="what to do with the cache",
    )

    kind = Operand[CacheKind](
        default="all",
        help="which cache to clear (default: all)",
    )

    path = Value[Path](
        default=Path("pyproject.toml"),
        help="the project file the configuration is read for",
        docs="reference/cli.md",
        on=("config",),
        action=True,
    )

    output = Value[Path | None](
        help=(
            "output path or -; project defaults to pylock.toml or requirements.txt; "
            "script defaults to pylock.<stem>.toml or "
            "<script>.requirements.txt beside the input; "
            "universal requirements paths may use {python_version}, "
            "{platform_id}, and {selection}, but must render uniquely for every "
            "target; otherwise use pylock"
        ),
        docs="reference/formats.md",
        on=("lock",),
        action=True,
    )


class RunFlags(Table, on=_RUN, docs="reference/cli.md"):
    """The flags a resolve takes, where its result is written, and one more.

    ``include-rejected`` belongs to ``nab config`` and sits here because
    body order is help order and it prints after everything above it.
    """

    script = Value[Path | None](
        help="read dependencies and configuration from a PEP 723 Python script",
        docs="how-to/scripts.md",
        on=_LAYERED,
        action=True,
    )

    all_plans = Switch(
        default=False,
        negatable=True,
        help="run every declared lock plan",
        on=("lock",),
        action=True,
        docs="reference/lock-plans.md",
    )

    output = Value[Path](
        default=Path("wheels"),
        help="the directory the artefacts are written to",
        on=("download",),
        action=True,
    )

    python = Value[str | None](
        help="resolve for this Python version instead of the running one",
        alias="environment.python",
    )

    upgrade = Switch(
        default=False,
        negatable=True,
        help="re-anchor a relative upload window to now",
        on=("lock",),
        action=True,
    )

    upgrade_packages = Many[str](
        help="resolve a package afresh while preferring other saved versions",
        on=("lock",),
        action=True,
    )

    locked = Switch(
        default=False,
        negatable=True,
        help="check the saved solution without resolving or writing",
        on=("lock",),
        action=True,
    )

    reproduce = Switch(
        default=False,
        negatable=True,
        help="resolve afresh and check the saved lock without writing",
        on=("lock",),
        action=True,
    )

    settings = Many[str](
        help="override configuration with project.KEY=TOML or user.KEY=TOML",
        docs="reference/configuration-sources.md",
        on=_LAYERED,
        alias="*",
    )

    include_rejected = Switch(
        default=False,
        negatable=True,
        help="report the sources a config error would have refused",
        on=("config",),
        action=True,
    )


TABLES = (
    Root,
    ProjectKeys,
    MatrixKeys,
    EnvironmentKeys,
    UserKeys,
    ConfigWords,
    CacheWords,
    RunFlags,
)

ALL: tuple[Opt, ...] = build_options(
    *TABLES, environment_names=env.OUTPUT_OWNED | {env.NO_COLOR, env.FORCE_COLOR}
)
