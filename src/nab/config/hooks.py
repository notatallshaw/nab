"""Parse and render configuration values that need ladder-owned state.

Context variables supply time, path, and table-name state to fixed-arity
parser hooks.
"""

from __future__ import annotations

__lazy_modules__ = (
    "datetime",
    "nab.config.errors",
    "nab.config.values",
    "nab_provider.index.config",
)

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from nab_index.file_urls import parse_file_url
from nab_project.toml_writer import dumps_value
from nab_provider.index.config import IndexConfig, SimpleSerialization

from .errors import SourceConfigError
from .values import overrides, scalars, sources, targets

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable, Mapping, Sequence
    from pathlib import Path

    from nab_project.conflicts import ConflictSet
    from nab_project.project_input.workspace import WorkspaceConfig
    from nab_provider.overrides import IndexOverride, PackageOverride
    from nab_provider.policy import DistPolicy
    from nab_provider.sources.model import ArchiveSource, LocalSource, VcsSource
    from nab_provider.sources.vcs_admission import VcsConfig
    from nab_provider.targets.matrix import (
        ImplementationOverride,
        Matrix,
        MatrixInclude,
    )

    from ..flagtypes import EnumValue

__all__ = [
    "declaring_dir",
    "inspector_anchor",
    "key_prefix",
    "parse_index_overrides",
    "parse_indexes",
    "parse_local_sources",
    "parse_matrix",
    "parse_package_rules",
    "parse_packages",
    "parse_uploaded_prior_to",
    "render_archive_sources",
    "render_bool",
    "render_cache_dir",
    "render_conflicts",
    "render_dist_policy",
    "render_enum_value",
    "render_environment",
    "render_index_list",
    "render_index_overrides",
    "render_local_sources",
    "render_marker_environment",
    "render_matrix",
    "render_optional_text",
    "render_package_overrides",
    "render_string_tuple",
    "render_text",
    "render_uploaded_prior_to",
    "render_vcs",
    "render_vcs_sources",
    "render_workspace",
    "resolve_anchor",
]

# The resolve anchor for ``P<n>D`` values, kept out of fixed-arity parsers.
_RESOLVE_ANCHOR: ContextVar[datetime | None] = ContextVar(
    "_RESOLVE_ANCHOR", default=None
)

# The directory of the TOML file currently being parsed.  Relative
# ``local-sources`` paths resolve against the declaring file's directory;
# carried structurally on a ContextVar (bound by :func:`declaring_dir`)
# rather than re-derived by splitting a human-facing ``where`` label.
_DECLARING_DIR: ContextVar[Path | None] = ContextVar("_DECLARING_DIR", default=None)

# A standalone file uses an empty prefix. Plan hints address their settings locally.
_KEY_PREFIX: ContextVar[str | None] = ContextVar("_KEY_PREFIX", default="tool.nab.")

# One timestamp per inspector pass keeps equal relative values equal across files.
_INSPECTOR_ANCHOR: ContextVar[datetime | None] = ContextVar(
    "_INSPECTOR_ANCHOR", default=None
)


def _current_anchor() -> datetime:
    """Return the anchor bound for this merge, or use the current time."""
    anchor = _RESOLVE_ANCHOR.get()
    if anchor is None:
        anchor = _INSPECTOR_ANCHOR.get()
    return anchor if anchor is not None else datetime.now(timezone.utc)


@contextmanager
def resolve_anchor(anchor: datetime | None) -> Generator[None, None, None]:
    """Bind the ``P<n>D`` resolve anchor for one config merge."""
    token = _RESOLVE_ANCHOR.set(anchor)
    try:
        yield
    finally:
        _RESOLVE_ANCHOR.reset(token)


@contextmanager
def inspector_anchor() -> Generator[None, None, None]:
    """Pin one current-time anchor for an inspector merge.

    Override bodies resolve relative durations eagerly. Sharing one instant
    keeps equal values in both project files from becoming a false conflict.
    """
    token = _INSPECTOR_ANCHOR.set(datetime.now(timezone.utc))
    try:
        yield
    finally:
        _INSPECTOR_ANCHOR.reset(token)


@contextmanager
def declaring_dir(directory: Path) -> Generator[None, None, None]:
    """Bind the declaring file's directory for resolving relative paths."""
    token = _DECLARING_DIR.set(directory)
    try:
        yield
    finally:
        _DECLARING_DIR.reset(token)


@contextmanager
def key_prefix(prefix: str | None) -> Generator[None, None, None]:
    """Bind the declaring file's TOML key prefix for parser hints."""
    token = _KEY_PREFIX.set(prefix)
    try:
        yield
    finally:
        _KEY_PREFIX.reset(token)


def parse_uploaded_prior_to(value: object, where: str) -> datetime | str:
    """Parse ``uploaded-prior-to`` without re-anchoring relative durations.

    A ``P<n>D`` duration anchors to the lockfile at resolve time, and the
    registry only validates and displays the key. It must not silently
    re-anchor one to ``now``. A relative duration is carried as its raw
    string (the cross-file conflict check compares raw strings, so identical
    durations match and different ones conflict), and only an absolute
    datetime is normalised through the shared parser.
    """
    if (
        isinstance(value, str)
        and scalars.DURATION_PATTERN.match(value)
        and _RESOLVE_ANCHOR.get() is None
    ):
        # The inspector leaves the anchor unset, so a relative duration is
        # carried as its raw string; a now-anchor would be misleading in a
        # stored value.  The resolve path sets it and falls through, so the
        # duration resolves to the lockfile's cutoff.
        return value

    # An absolute datetime ignores the anchor, but the parser requires one.
    return scalars.parse_uploaded_prior_to(value, where, anchor=_current_anchor())


def parse_local_sources(value: object, where: str) -> tuple[LocalSource, ...]:
    """Return the ``local-sources`` row's sources."""
    # One file's array-of-tables (name, path, editable, subdirectory).  Paths
    # resolve relative to the declaring file's directory (both legal sources
    # share the project dir).  The cross-source local/vcs/archive name check
    # is a whole-config pass on the resolve path.
    return sources.parse_local_sources(
        value, where, pyproject_dir=_current_declaring_dir()
    )


def parse_indexes(value: object, where: str) -> tuple[IndexConfig, ...]:
    """Validate file-index URLs and anchor relative paths at their declaring file."""
    indexes = sources.parse_indexes(value, where)
    result = []
    for index in indexes:
        try:
            parsed = urlsplit(index.url)
        except ValueError:
            result.append(index)
            continue
        configured = index
        if parsed.scheme == "file":
            try:
                path = parse_file_url(index.url)
            except ValueError as exc:
                message = f"{where}: invalid file-index URL: {exc}"
                raise SourceConfigError(message) from exc
            if not parsed.netloc and not path.is_absolute():
                url = (_current_declaring_dir() / path).absolute().as_uri()
                configured = IndexConfig(index.name, url, index.serialization)
        result.append(configured)
    return tuple(result)


def _current_declaring_dir() -> Path:
    """Return the directory set while parsing a file's relative locations."""
    base = _DECLARING_DIR.get()
    if base is None:  # pragma: no cover - per-layer parse always sets it
        msg = "relative location parsed without a declaring directory"
        raise SourceConfigError(msg)
    return base


def parse_matrix(value: object, where: str) -> Matrix:
    """Return the ``matrix`` row's config, its table named for the declaring file."""
    prefix = _KEY_PREFIX.get()
    table = None if prefix is None else f"{prefix}matrix"
    return targets.parse_matrix(value, where, table=table)


def parse_packages(value: object, where: str) -> tuple[PackageOverride, ...]:
    """Return the ``packages`` row's overrides, desugared."""
    return _checked_overrides(
        overrides.parse_packages_sugar(
            value, where, anchor=_current_anchor(), key_prefix=_KEY_PREFIX.get()
        )
    )


def parse_package_rules(value: object, where: str) -> tuple[PackageOverride, ...]:
    """Return the ``package-rules`` row's overrides."""
    return _checked_overrides(
        overrides.parse_package_rules(
            value, where, anchor=_current_anchor(), key_prefix=_KEY_PREFIX.get()
        )
    )


def _checked_overrides(
    entries: Iterable[PackageOverride],
) -> tuple[PackageOverride, ...]:
    """Return one table's overrides after rejecting same-field overlaps."""
    built = tuple(entries)
    overrides.check_package_override_overlap(built)
    return built


def parse_index_overrides(value: object, where: str) -> Mapping[str, IndexOverride]:
    """Return the ``index`` row's per-index overrides."""
    # Name-keyed table (``[tool.nab.index.<name>]``).  The body (policy
    # fields) is validated as on the pyproject path; the
    # key-names-a-declared-index check needs the merged indexes and so runs on
    # the resolve path.
    return overrides.parse_index_overrides(value, where, anchor=_current_anchor())


def render_conflicts(value: Sequence[ConflictSet]) -> str:
    """Render every conflict set, or ``<none>``."""
    if not value:
        return "<none>"
    return "; ".join(str(cs) for cs in value)


def render_matrix(value: Matrix | None) -> str:
    """Render shared matrix axes and the values explicitly supplied by each entry."""
    if value is None:
        return "<none>"

    platforms = [platform.label for platform in value.platforms]
    rendered = f"python={value.python}, platforms={platforms}"
    if value.free_threaded is not None:
        rendered += f", free-threaded={_feature_value(value=value.free_threaded)}"
    if bool(value.implementation_overrides) or value.include:
        rendered += f", implementations={list(value.implementations)}"

    if value.implementation_overrides is not None and bool(
        value.implementation_overrides
    ):
        overrides = _implementation_values(value.implementation_overrides)
        rendered += f", overrides={{'implementations': {overrides}}}"
    if value.include:
        rendered += f", include={_matrix_include_values(value.include)}"

    return rendered


def _feature_value(*, value: bool | tuple[bool, ...]) -> bool | list[bool]:
    """Render multiple feature selections as a list."""
    return list(value) if isinstance(value, tuple) else value


def _implementation_values(
    overrides: Mapping[str, ImplementationOverride],
) -> dict[str, dict[str, str | bool | list[str] | list[bool]]]:
    """Render only the axes each implementation explicitly overrides."""
    bodies: dict[str, dict[str, str | bool | list[str] | list[bool]]] = {}
    for implementation, override in overrides.items():
        body: dict[str, str | bool | list[str] | list[bool]] = {}
        if override.python is not None:
            body["python"] = override.python
        if override.platforms is not None:
            body["platforms"] = [platform.label for platform in override.platforms]
        if override.free_threaded is not None:
            body["free-threaded"] = _feature_value(value=override.free_threaded)
        bodies[implementation] = body
    return bodies


def _matrix_include_values(
    entries: Sequence[MatrixInclude],
) -> list[dict[str, str | bool | list[str] | list[bool]]]:
    """Keep omitted axes distinct from explicit values in configuration output."""
    bodies: list[dict[str, str | bool | list[str] | list[bool]]] = []
    for entry in entries:
        body: dict[str, str | bool | list[str] | list[bool]] = {}
        if entry.python is not None:
            body["python"] = entry.python
        if entry.platforms is not None:
            body["platforms"] = [platform.label for platform in entry.platforms]
        if entry.implementations is not None:
            body["implementations"] = list(entry.implementations)
        if entry.free_threaded is not None:
            body["free-threaded"] = _feature_value(value=entry.free_threaded)
        bodies.append(body)
    return bodies


def render_package_overrides(value: Sequence[PackageOverride]) -> str:
    """Render each override's requirement, or ``<none>``."""
    if not value:
        return "<none>"
    return ", ".join(str(o.requirement) for o in value)


def render_index_overrides(value: Mapping[str, IndexOverride]) -> str:
    """Render the overridden index names, or ``<none>``."""
    if not value:
        return "<none>"
    return ", ".join(sorted(value))


def render_index_list(value: Sequence[IndexConfig]) -> str:
    """Render each index as ``name=url``, or ``<none>``."""
    if not value:
        return "<none>"
    return ", ".join(f"{i.name}={i.url}{_render_index_pin(i)}" for i in value)


def _render_index_pin(index: IndexConfig) -> str:
    if index.serialization is SimpleSerialization.NEGOTIATE:
        return ""
    return f" serialization={index.serialization.value}"


def render_local_sources(value: Sequence[LocalSource]) -> str:
    """Render each source as ``name@path``, or ``<none>``."""
    if not value:
        return "<none>"

    return ", ".join(
        f"{source.name}@{source.path}"
        + (" cache-built-metadata=true" if source.cache_built_metadata else "")
        for source in value
    )


def _render_url_source(source: VcsSource | ArchiveSource) -> str:
    description = f"{source.name}@{source.url}"
    if source.cache_built_metadata:
        return f"{description} cache-built-metadata=true"
    return description


def render_vcs_sources(value: Sequence[VcsSource]) -> str:
    """Render each source as ``name@url``, or ``<none>``."""
    if not value:
        return "<none>"
    return ", ".join(_render_url_source(s) for s in value)


def render_archive_sources(value: Sequence[ArchiveSource]) -> str:
    """Render each source as ``name@url``, or ``<none>``."""
    if not value:
        return "<none>"
    return ", ".join(_render_url_source(s) for s in value)


def render_string_tuple(value: Sequence[str]) -> str:
    """Render a list row as a comma-separated line, or ``<none>``."""
    return "<none>" if not value else ", ".join(value)


def render_marker_environment(value: Mapping[str, str]) -> str:
    """Render each marker as ``name=value``, or ``<none>``."""
    if not value:
        return "<none>"
    return ", ".join(f"{k}={v}" for k, v in sorted(value.items()))


def render_environment(value: Mapping[str, object]) -> str:
    """Render each axis as ``name=value``, or ``<host>`` when unset."""
    if not value:
        return "<host>"
    return ", ".join(
        f"{k}={_render_environment_axis(v)}" for k, v in sorted(value.items())
    )


def _render_environment_axis(value: object) -> str:
    """Render one axis, the platform table as ``id[knob=value, ...]``."""
    if not isinstance(value, dict):
        return str(value)
    knobs = ", ".join(f"{k}={v}" for k, v in sorted(value.items()) if k != "id")
    platform_id = value["id"]
    return f"{platform_id}[{knobs}]" if knobs else str(platform_id)


def render_vcs(value: VcsConfig) -> str:
    """Render the policy and any allow-list or pin rule it carries."""
    parts = [f"policy={value.policy.value}"]
    if value.allowed_schemes:
        parts.append(f"allowed-schemes={sorted(value.allowed_schemes)}")
    if value.allowed_repos:
        parts.append(f"allowed-repos={list(value.allowed_repos)}")
    if not value.require_pin:
        parts.append("require-pin=false")
    return ", ".join(parts)


def render_workspace(value: WorkspaceConfig | None) -> str:
    """Render the declared members, or ``<none>``."""
    if value is None:
        return "<none>"

    members = [
        repr(member)
        if isinstance(member, str)
        else dumps_value(
            {"path": member.path, "ignore-version-bounds": member.ignore_version_bounds}
        )
        for member in value.members
    ]
    return f"members=[{', '.join(members)}]"


def render_input_tables(value: Mapping[str, Mapping[str, object]]) -> str:
    """Render lock plan or dependency-input declarations as TOML."""
    return dumps_value(value)


def render_uv_packages(value: Mapping[str, bool]) -> str:
    """Render the package choices as a TOML table."""
    return dumps_value(value)


def render_uploaded_prior_to(value: datetime | str | None) -> str:
    """Render the cutoff, or ``<none>``."""
    return "<none>" if value is None else str(value)


def render_dist_policy(value: tuple[DistPolicy, bool]) -> str:
    """Render the policy, naming the sdist-trust flag when it is set."""
    # value is the (policy, trust_unverified_deps) pair the global parser
    # returns; show the trust flag only when it diverges from the default.
    policy, trust = value
    return f"{policy.value} (trust-unverified-deps)" if trust else policy.value


def render_enum_value(value: EnumValue) -> str:
    """Render an enum-valued row as its member value."""
    return value.value


def render_text(value: str | int) -> str:
    """Render a scalar row's value as plain text."""
    return str(value)


def render_optional_text(value: str | None) -> str:
    """Render a scalar row's value, or ``<none>`` where it is unset."""
    return "<none>" if value is None else value


def render_bool(value: bool) -> str:  # noqa: FBT001 - the render hook takes its value positionally
    """Render a boolean row the way TOML spells one."""
    return "true" if value else "false"


def render_cache_dir(value: Path | None) -> str:
    """Render the cache root, or ``<computed>`` where nab derives it."""
    return "<computed>" if value is None else str(value)
