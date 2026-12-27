"""Select effective configuration values and retain their sources.

:data:`nab.config.registry.OPTIONS` lists the options in display order.
Sources bind whole values by rank. The two project files share a rank.
CLI table-key flags replace only the keys they name.

"""

from __future__ import annotations

__lazy_modules__ = (
    "collections.abc",
    "nab.config.assignments",
    "nab.config.errors",
    "nab.config.hooks",
    "nab.config.subflags",
    "nab_project",
    "nab_provider.policy",
    "nab_resolver.diagnostics",
    "pathlib",
)

import enum
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Generic, NoReturn, TypeVar

from nab_candidates.records import HashableRecord
from nab_project import toml_io
from nab_provider.policy import ResolveMode
from nab_resolver.diagnostics import DiagnosticMessage, Suggestion

from . import registry
from .assignments import CliSetting, parse_settings
from .errors import CliTableError, SourceConfigError
from .hooks import declaring_dir, key_prefix
from .subflags import (
    BY_PARENT,
    CliTable,
    build_cli_tables,
    cli_argument_tokens,
    cli_table_label,
    fold_cli_table,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import TypeGuard

    from typing_extensions import TypeVar as TypeVarWithDefault

    from .._cli.definition.model import Opt

    _RawBinding = Mapping[str, object] | CliTable | CliSetting
    _SettingValue_co = TypeVarWithDefault(
        "_SettingValue_co", covariant=True, default=object
    )
else:
    _SettingValue_co = TypeVar("_SettingValue_co", covariant=True)

_ParsedSetting = TypeVar("_ParsedSetting")
_BuiltinDefault = TypeVar("_BuiltinDefault")

__all__ = [
    "BY_KEY",
    "EffectiveValue",
    "Layer",
    "Origin",
    "RejectedLayer",
    "Settings",
    "SourceKind",
    "build_cli_layer",
    "build_cli_overrides",
    "project_key_path",
    "pyproject_registry_keys",
    "resolve_config",
    "scope_label",
]


class SourceKind(enum.Enum):
    """One discoverable configuration source, low precedence to high.

    The two project-level TOML sources (``PYPROJECT`` and
    ``PROJECT_TOML``) share a precedence rank; the rest are totally
    sorted by configuration precedence.
    """

    DEFAULT = "default"
    SYSTEM_TOML = "system"
    USER_TOML = "user"
    PYPROJECT = "pyproject"
    SCRIPT = "script"
    PROJECT_TOML = "project"
    LOCK_PLAN = "plan"
    ENV = "env"
    CLI = "cli"


# Precedence rank, low -> high.  PYPROJECT and PROJECT_TOML share rank 3:
# they are the same (project) precedence level, and on a tie PROJECT_TOML
# (the project-dir nab.toml) sorts last (wins).
_PRECEDENCE: dict[SourceKind, int] = {
    SourceKind.DEFAULT: 0,
    SourceKind.SYSTEM_TOML: 1,
    SourceKind.USER_TOML: 2,
    SourceKind.PYPROJECT: 3,
    SourceKind.SCRIPT: 3,
    SourceKind.PROJECT_TOML: 3,
    SourceKind.ENV: 4,
    SourceKind.LOCK_PLAN: 4,
    SourceKind.CLI: 5,
}

BY_KEY: dict[str, Opt] = {row.name: row for row in registry.OPTIONS}


def project_key_path(key: str, kind: SourceKind) -> str:
    """Return a project's TOML path for ``key``."""
    return key if kind is SourceKind.PROJECT_TOML else f"tool.nab.{key}"


def plan_settings_layer(
    name: str, settings: Mapping[str, object], directory: Path
) -> Layer:
    """Parse a lock plan's project settings above files and below CLI overrides."""
    values = {}
    label = f"plan {name!r}"
    with declaring_dir(directory), key_prefix(None):
        for key, value in settings.items():
            spec = BY_KEY.get(key)
            if (
                spec is None
                or not spec.allowed_in_toml(SourceKind.PYPROJECT)
                or key
                in {
                    "plans",
                    "input-sources",
                    "default-groups",
                    "base-group",
                    "build-group",
                }
            ):
                msg = f"{label}: {key!r} cannot be set in plan settings"
                raise SourceConfigError(msg)
            values[key] = spec.parse(value, f"{label}: {key}")
    return Layer(
        Origin(SourceKind.LOCK_PLAN, label),
        values,
        {
            key: value
            for key, value in settings.items()
            if key in BY_PARENT and isinstance(value, Mapping)
        },
    )


def pyproject_registry_keys() -> frozenset[str]:
    """Return registry keys allowed in pyproject ``[tool.nab]``."""
    return frozenset(
        spec.name
        for spec in registry.OPTIONS
        if spec.allowed_in_toml(SourceKind.PYPROJECT)
    )


class Origin(HashableRecord):
    """Where a value came from: a source kind plus a display label."""

    __slots__ = __match_args__ = ("kind", "label")

    kind: SourceKind
    label: str

    def __init__(self, kind: SourceKind, label: str) -> None:
        """Record the source a value came from."""
        self.kind = kind
        self.label = label

    @property
    def scope(self) -> str:
        """Return the provenance scope shown by ``nab config``."""
        return scope_label(self.kind)

    def outranks(self, other: Origin) -> bool:
        """Return whether this origin has strictly higher precedence."""
        return _PRECEDENCE[self.kind] > _PRECEDENCE[other.kind]


def scope_label(kind: SourceKind) -> str:
    """Return the source scope reported by ``nab config``."""
    return (
        "project" if kind in (SourceKind.PYPROJECT, SourceKind.SCRIPT) else kind.value
    )


# A source that declared no table a sub-flag spells.
_NO_RAW = MappingProxyType[str, NoReturn]({})


class Layer(HashableRecord):
    """Bindings discovered from one configuration source.

    ``raw`` retains file tables and CLI overrides for merging before parsing.
    """

    __slots__ = __match_args__ = ("origin", "values", "raw")

    origin: Origin
    values: Mapping[str, object]
    raw: Mapping[str, _RawBinding]

    def __init__(
        self,
        origin: Origin,
        values: Mapping[str, object],
        raw: Mapping[str, _RawBinding] = _NO_RAW,
    ) -> None:
        """Record the bindings ``origin`` supplied."""
        self.origin = origin
        self.values = values
        self.raw = raw


class RejectedLayer(HashableRecord):
    """A source binding rejected for its key or scope."""

    __slots__ = __match_args__ = ("origin", "key", "reason")

    origin: Origin
    key: str
    reason: str

    def __init__(self, origin: Origin, key: str, reason: str) -> None:
        """Record why ``origin``'s ``key`` was refused."""
        self.origin = origin
        self.key = key
        self.reason = reason


class EffectiveValue(HashableRecord, Generic[_SettingValue_co]):
    """One option's winning value plus its full shadowed stack."""

    __slots__ = __match_args__ = (
        "spec",
        "value",
        "origin",
        "stack",
        "rejected",
        "cli_table",
    )

    origin: Origin
    rejected: tuple[RejectedLayer, ...]
    # An explicit whole-value assignment or named table sub-flags.
    cli_table: CliTable | CliSetting | None

    def __init__(
        self,
        spec: Opt[_SettingValue_co, _SettingValue_co],
        value: _SettingValue_co,
        origin: Origin,
        stack: tuple[tuple[Origin, _SettingValue_co], ...],
        rejected: tuple[RejectedLayer, ...] = (),
        cli_table: CliTable | CliSetting | None = None,
    ) -> None:
        """Record the value ``origin`` bound for ``spec``."""
        self.spec: Final = spec
        self.value: Final = value
        self.origin = origin
        # Bindings in ascending precedence, with the winning value last.
        self.stack: Final = stack
        self.rejected = rejected
        self.cli_table = cli_table


def _resolved_with(
    entry: EffectiveValue, option: Opt[_ParsedSetting, _BuiltinDefault]
) -> TypeGuard[EffectiveValue[_ParsedSetting | _BuiltinDefault]]:
    """Check which option supplied the parser and default for this setting."""
    return entry.spec is option


class Settings:
    """Read a heterogeneous configuration by its declared options."""

    __slots__ = ("_entries",)

    def __init__(self, entries: Mapping[str, EffectiveValue]) -> None:
        """Keep the selected entries and their original provenance."""
        self._entries = entries

    def __getitem__(
        self, option: Opt[_ParsedSetting, _BuiltinDefault]
    ) -> EffectiveValue[_ParsedSetting | _BuiltinDefault]:
        """Look up a value using the parser and default that produced it."""
        entry = self._entries[option.name]
        if not _resolved_with(entry, option):
            msg = f"{option.name!r} was resolved with a different option"
            raise ValueError(msg)

        return entry


def build_cli_overrides(
    parameters: Mapping[str, object], flags: Mapping[str, str]
) -> dict[str, object]:
    """Return registry-keyed overrides for CLI parameters the user set.

    Commands can supply just the parameters they support. Table sub-flags
    are collected by :func:`build_cli_tables`.
    """
    out: dict[str, object] = {}
    for spec in registry.OPTIONS:
        if spec.cli_param is None:
            continue
        value = parameters.get(spec.cli_param)
        if value is None or (isinstance(value, tuple) and not value):
            continue
        out[spec.name] = value

    # Include named sub-flags before checking whole-value assignments for conflicts.
    out.update(build_cli_tables(parameters, flags))
    settings = cli_argument_tokens(parameters.get("setting"), "--setting")
    out.update(parse_settings(settings, BY_KEY, out))

    return out


def resolve_config(
    layers: Sequence[Layer],
    env_layer: Layer,
    cli_layer: Layer,
    *,
    rejected: Sequence[RejectedLayer] = (),
) -> dict[str, EffectiveValue]:
    """Merge all layers into one effective value per registry option.

    ``layers`` are the discovered TOML layers in any order.
    ``env_layer`` and ``cli_layer`` are the env
    and CLI bindings.  Returns a ``key -> EffectiveValue`` map covering
    every registry row, each carrying its winner ``(scope, origin)`` and
    the full shadowed stack.  ``rejected`` (source-scope rejections) is
    attached per key for ``explain --include-rejected``.

    Whatever the row's type, the highest source that binds the key
    supplies the whole value: a list or table from a higher source
    replaces the one below rather than adding to it.  The command line is
    the one exception, and only on a key its sub-flags spell: those keys
    are laid over the table the files declare and the merged table goes
    to the key's parse hook.
    """
    all_layers = sorted([*layers, env_layer, cli_layer], key=_layer_rank)
    bindings: dict[str, list[tuple[Origin, object]]] = {}
    for layer in all_layers:
        for key, value in layer.values.items():
            bindings.setdefault(key, []).append((layer.origin, value))

    rejected_by_key: dict[str, list[RejectedLayer]] = {}
    for refusal in rejected:
        rejected_by_key.setdefault(refusal.key, []).append(refusal)

    out: dict[str, EffectiveValue] = {}
    for spec in registry.OPTIONS:
        stack = bindings.get(spec.name, [])
        _check_project_file_conflict(spec, stack)
        cli_table: CliTable | CliSetting | None = None
        raw = cli_layer.raw.get(spec.name)
        if isinstance(raw, (CliTable, CliSetting)):
            cli_table = raw
            stack.append(_folded(spec, cli_table, all_layers))

        if stack:
            origin, value = stack[-1]
        else:
            origin, value = Origin(SourceKind.DEFAULT, "builtin-default"), spec.rdefault
        out[spec.name] = EffectiveValue(
            spec=spec,
            value=value,
            origin=origin,
            stack=tuple(stack) if stack else ((origin, value),),
            rejected=tuple(rejected_by_key.get(spec.name, ())),
            cli_table=cli_table,
        )

    # Infer mode only after configuration precedence has selected the matrix.
    _apply_mode_default(out)
    return out


def _apply_mode_default(effective: dict[str, EffectiveValue]) -> None:
    """Derive an unset mode from the matrix selected by configuration precedence."""
    settings = Settings(effective)
    mode = settings[registry.MODE]
    matrix = settings[registry.MATRIX].value
    if mode.origin.kind is not SourceKind.DEFAULT or matrix is None:
        return

    value = ResolveMode.UNIVERSAL if matrix.target_count() > 1 else ResolveMode.SPECIFIC
    origin = Origin(SourceKind.DEFAULT, "inferred from matrix")
    effective[registry.MODE.name] = EffectiveValue(
        spec=mode.spec,
        value=value,
        origin=origin,
        stack=((origin, value),),
        rejected=mode.rejected,
    )


def _folded(
    spec: Opt, table: CliTable | CliSetting, all_layers: Sequence[Layer]
) -> tuple[Origin, object]:
    """Parse a whole assignment or apply named flags over a file table."""
    if isinstance(table, CliSetting):
        # CLI paths are relative to the working directory, not a config file.
        with declaring_dir(Path.cwd()):
            value = spec.parse(
                table.value, f"--setting {table.written.partition('=')[0]}"
            )
        # Replay formatting is part of accepting the CLI value.
        _ = table.display
        return Origin(SourceKind.CLI, "cli"), value

    merged = fold_cli_table(spec, table, _file_raw(spec, all_layers))
    try:
        value = spec.parse(merged, cli_table_label(spec))
    except SourceConfigError as exc:
        raise CliTableError(*exc.args) from exc

    return Origin(SourceKind.CLI, "cli"), value


def _file_raw(spec: Opt, all_layers: Sequence[Layer]) -> Mapping[str, object] | None:
    """Return the last unparsed file table from the precedence-sorted layers."""
    for layer in reversed(all_layers):
        if layer.origin.kind is SourceKind.CLI:
            continue

        raw = layer.raw.get(spec.name)
        if raw is not None and not isinstance(raw, (CliSetting, CliTable)):
            return raw
    return None


def _layer_rank(layer: Layer) -> tuple[int, bool]:
    """Sort by precedence, with project nab.toml winning its tie."""
    kind = layer.origin.kind
    return (_PRECEDENCE[kind], kind is SourceKind.PROJECT_TOML)


def _check_project_file_conflict(
    spec: Opt, found: Sequence[tuple[Origin, object]]
) -> None:
    """Reject a key set differently in both project files."""
    if len(found) <= 1:
        return

    by_kind = {origin.kind: value for origin, value in found}
    input_kind = (
        SourceKind.SCRIPT if SourceKind.SCRIPT in by_kind else SourceKind.PYPROJECT
    )
    if input_kind not in by_kind or SourceKind.PROJECT_TOML not in by_kind:
        return
    pyproject_value = by_kind[input_kind]
    project_value = by_kind[SourceKind.PROJECT_TOML]
    if spec.name in {"plans", "input-sources"}:
        # These tables keep their TOML fields until a plan selects them.
        same = toml_io.values_match(pyproject_value, project_value)
    else:
        same = pyproject_value == project_value
    if same:
        return
    report = DiagnosticMessage(
        (
            f"config {spec.name!r} is set to conflicting values in {input_kind.value} "
            f"[tool.nab] ({spec.render(pyproject_value)!r}) and project-dir nab.toml ("
            f"{spec.render(project_value)!r}).  Both files sit at the same precedence "
            "level"
        ),
        suggestions=(
            Suggestion("set the key in only one, or set them to the same value."),
        ),
    )
    raise SourceConfigError(report)


def build_cli_layer(values: Mapping[str, object]) -> Layer:
    """Build a CLI layer from registry-keyed overrides.

    Table keys remain unparsed until :func:`resolve_config` folds them.
    """
    parsed: dict[str, object] = {}
    raw_tables: dict[str, CliTable | CliSetting] = {}
    for key, value in values.items():
        spec = BY_KEY[key]
        if isinstance(value, (CliTable, CliSetting)):
            raw_tables[key] = value
            continue

        if not spec.commands:
            msg = f"{key} takes no command line, so no CLI layer can set it"
            raise ValueError(msg)

        # Parse hooks expect repeatable flags in their TOML list form.
        raw_value = list(value) if isinstance(value, tuple) else value
        parsed[key] = spec.parse(raw_value, str(spec.cli_flag))

    return Layer(Origin(SourceKind.CLI, "cli"), parsed, raw_tables)
