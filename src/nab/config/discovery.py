"""Find TOML sources and read configuration from files and the environment."""

from __future__ import annotations

__lazy_modules__ = (
    "collections.abc",
    "nab",
    "nab.config.errors",
    "nab.config.hooks",
    "nab_project",
    "nab_project.paths",
    "nab_resolver.diagnostics",
    "pathlib",
    "tomli",
)

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

import tomli

from nab_candidates.records import HashableRecord
from nab_project import toml_io
from nab_project.paths import PathState, path_state, realpath
from nab_project.project_input.document import InputFormat, read_input_document
from nab_project.project_input.errors import ScriptMetadataError
from nab_resolver.diagnostics import DiagnosticMessage, Suggestion

from .. import env
from .._cli.definition.model import Scope
from .errors import SourceConfigError
from .hooks import declaring_dir, key_prefix
from .ladder import (
    BY_KEY,
    Layer,
    Origin,
    RejectedLayer,
    SourceKind,
    project_key_path,
    scope_label,
)
from .registry import OPTIONS
from .subflags import BY_PARENT

if TYPE_CHECKING:
    from nab_project.project_input.prepared import PreparedProjectInput

    from .._cli.definition.model import Opt


class SourceRoots(HashableRecord):
    """Injectable roots for configuration discovery.

    A ``None`` field skips that source. Project discovery does not walk upward.
    """

    __slots__ = __match_args__ = (
        "system_toml",
        "user_toml",
        "project_dir",
        "pyproject",
        "input_format",
    )

    system_toml: Path | None
    user_toml: Path | None
    project_dir: Path | None
    pyproject: Path | None
    input_format: InputFormat

    def __init__(
        self,
        system_toml: Path | None = None,
        user_toml: Path | None = None,
        project_dir: Path | None = None,
        pyproject: Path | None = None,
        input_format: InputFormat = InputFormat.PROJECT,
    ) -> None:
        """Record the roots config discovery may read."""
        self.system_toml = system_toml
        self.user_toml = user_toml
        self.project_dir = project_dir
        self.pyproject = pyproject
        self.input_format = input_format


_logger = logging.getLogger(__name__)


def reject_user_keys_in_pyproject(
    raw: Mapping[str, object], *, kind: SourceKind = SourceKind.PYPROJECT
) -> None:
    """Reject user-scope registry keys in pyproject ``[tool.nab]``."""
    for key in raw:
        spec = BY_KEY.get(key)
        if spec is None:
            continue
        if not spec.allowed_in_toml(kind):
            raise SourceConfigError(_gate_reason(spec, kind))


def _parse_toml_layer(
    path: Path,
    kind: SourceKind,
    raw: Mapping[str, object],
    *,
    rejections: list[RejectedLayer] | None = None,
) -> Layer:
    """Parse a source's settings, collecting or raising scope errors."""
    origin = Origin(kind, str(path))
    values: dict[str, object] = {}
    raw_tables: dict[str, Mapping[str, object]] = {}

    with declaring_dir(path.parent), key_prefix(project_key_path("", kind)):
        for key, value in raw.items():
            spec = BY_KEY.get(key)
            if spec is None:
                # The resolve path rejects an unknown pyproject key
                # before this loader runs. The inspector reaches here
                # and reports the typo instead of silently ignoring it.
                valid = sorted(BY_KEY)
                msg = (
                    f"{path}: {key!r} is not a valid nab setting; the known"
                    f" keys are {valid!r}."
                )
                if rejections is not None:
                    rejections.append(RejectedLayer(origin, key, msg))
                    continue
                raise SourceConfigError(msg)

            where = f"{path}: {key}"
            if not spec.allowed_in_toml(kind):
                reason = _gate_reason(spec, kind)
                if rejections is not None:
                    rejections.append(RejectedLayer(origin, key, reason))
                    continue
                msg = f"{path}: {reason}"
                raise SourceConfigError(msg)

            values[key] = spec.parse(value, where)
            if key in BY_PARENT and isinstance(value, Mapping):
                raw_tables[key] = value

    return Layer(origin, values, raw_tables)


def _gate_reason(spec: Opt, kind: SourceKind) -> str:
    if kind is SourceKind.PYPROJECT:
        where = "pyproject [tool.nab] (project-scope only)"
    elif kind is SourceKind.SCRIPT:
        where = "script [tool.nab] (project-scope only)"
    else:
        where = f"a {scope_label(kind)} nab.toml"
    return (
        f"{spec.name!r} is a {spec.scope_name}-scope option and cannot be set"
        f" in {where}"
    )


def _read_raw_table(
    path: Path, kind: SourceKind, *, project_input: PreparedProjectInput | None = None
) -> Mapping[str, object]:
    # TOML is UTF-8, so a file that will not decode is invalid TOML.
    try:
        if kind is SourceKind.PYPROJECT and project_input is not None:
            data = read_input_document(path, project_input=project_input)
        elif kind is SourceKind.SCRIPT:
            data = read_input_document(
                path, input_format=InputFormat.SCRIPT, project_input=project_input
            )
        else:
            with path.open("rb") as f:
                data = toml_io.load(f)
    except ScriptMetadataError as exc:
        raise SourceConfigError(str(exc)) from exc
    except (UnicodeDecodeError, tomli.TOMLDecodeError) as exc:
        msg = f"{path} is not valid TOML: {exc}"
        raise SourceConfigError(msg) from exc
    except OSError as exc:
        msg = f"cannot read {path}: {exc}"
        raise SourceConfigError(msg) from exc
    if kind in (SourceKind.PYPROJECT, SourceKind.SCRIPT):
        section = toml_io.tool_nab_section(data)
        # A non-table [tool.nab] is malformed, not an empty config.
        if not isinstance(section, dict):
            msg = f"{path}: [tool.nab] must be a table, got {type(section).__name__}"
            raise SourceConfigError(msg)
        return section
    return data


def read_env_layer(
    environ: Mapping[str, str] | None = None,
    *,
    rejections: list[RejectedLayer] | None = None,
) -> Layer:
    """Read user settings from the supplied or process environment.

    Warn about project settings and unknown names under ``NAB_*``.
    The inspector can collect those refusals in ``rejections``. Output
    settings are handled separately by the printer.
    """
    environ = env.current(environ)
    _warn_renamed_env(environ, rejections=rejections)
    _warn_unknown_env(environ, rejections=rejections)
    values: dict[str, object] = {}
    for spec in OPTIONS:
        if spec.env_var is None:
            continue
        if spec.env_var not in environ:
            continue
        values[spec.name] = spec.parse(environ[spec.env_var], spec.env_var)
    return Layer(Origin(SourceKind.ENV, "env"), values)


def _warn_unknown_env(
    environ: Mapping[str, str],
    *,
    rejections: list[RejectedLayer] | None = None,
) -> None:
    """Warn about any ``NAB_*`` var that is neither a known nor renamed name.

    For environment sources, a typo'd or made-up ``NAB_<KEY>``
    (e.g. ``NAB_OFLINE``) is ignored with a warning naming the variable,
    never applied and never fatal.  Renamed PROJECT names are left for
    :func:`_warn_renamed_env`, which gives the more specific
    not-env-settable message.  The names the output layer owns
    (:data:`nab.env.OUTPUT_OWNED`) set no registry row, so they are skipped
    here, but the message still offers them: a user who mistyped
    ``NAB_VERBOSITY`` is reaching for a variable nab honours.  When
    ``rejections`` is supplied the var is recorded there instead of warned.
    """
    known = {spec.env_var for spec in OPTIONS if spec.env_var is not None}
    renamed = set(_renamed_env_names())
    honoured = ", ".join(sorted(known | env.OUTPUT_OWNED))

    for name in environ:
        if (
            not name.startswith("NAB_")
            or name in known
            or name in renamed
            or name in env.OUTPUT_OWNED
        ):
            continue

        report = DiagnosticMessage(
            f"{name} is not a recognized nab setting and was ignored",
            suggestions=(
                Suggestion(f"use one of the known NAB_* variables: {honoured}"),
            ),
        )

        if rejections is not None:
            rejections.append(
                RejectedLayer(Origin(SourceKind.ENV, name), name, str(report))
            )
            continue

        _logger.warning("%s", report)


def _renamed_env_names() -> dict[str, Opt]:
    """Map every PROJECT row's would-be ``NAB_<KEY>`` name to its row."""
    names: dict[str, Opt] = {}
    for spec in OPTIONS:
        if spec.scope is Scope.PROJECT:
            env_name = "NAB_" + spec.name.upper().replace("-", "_")
            names[env_name] = spec
    return names


def _warn_renamed_env(
    environ: Mapping[str, str],
    *,
    rejections: list[RejectedLayer] | None = None,
) -> None:
    """Warn about a ``NAB_<KEY>`` naming a PROJECT (non-env-settable) option.

    The variable is ignored, never applied and never fatal.  When
    ``rejections`` is supplied the var is recorded there under the spec's
    key (so ``explain <key> --include-rejected`` lists it) instead of
    warned.
    """
    for env_name, spec in _renamed_env_names().items():
        if env_name in environ:
            # A file-only row (cli_flag is None) carries no per-run flag,
            # so the message names only the two project files for it.
            override = (
                ""
                if spec.cli_flag is None
                else f", or override per-run with {spec.cli_flag}"
            )
            report = DiagnosticMessage(
                (
                    f"{env_name} was ignored: {spec.name!r} is a {spec.scope_name}"
                    "-scope option and is not env-settable"
                ),
                suggestions=(
                    Suggestion(
                        f"set it in pyproject [tool.nab].{spec.name} or a "
                        f"project-dir nab.toml{override}."
                    ),
                ),
            )

            if rejections is not None:
                rejections.append(
                    RejectedLayer(
                        Origin(SourceKind.ENV, env_name), spec.name, str(report)
                    )
                )
                continue

            _logger.warning("%s", report)


def config_search_roots(pyproject: Path) -> SourceRoots:
    """Locate the system/user/project config roots for ``pyproject``.

    Read the selected project file and any ``nab.toml`` beside it. When the
    project file is a symlink, the link's directory supplies that config
    and the base for relative source paths.
    """
    base = env.config_root()
    user_dir = Path(base) if base else Path.home() / ".config"
    project_dir = realpath(pyproject.parent)
    return SourceRoots(
        system_toml=Path("/etc/nab/nab.toml"),
        user_toml=user_dir / "nab" / "nab.toml",
        project_dir=project_dir,
        pyproject=project_dir / pyproject.name,
    )


def discover_layers(
    roots: SourceRoots,
    *,
    rejections: list[RejectedLayer] | None = None,
    read_pyproject: bool = True,
    project_input: PreparedProjectInput | None = None,
    project_table: Mapping[str, object] | None = None,
) -> list[Layer]:
    """Read every present TOML source into ordered layers (low -> high).

    Read system, user, and project files in precedence order. Skip roots
    that are ``None`` or whose file is absent. Project discovery stays in
    the supplied directory.

    ``read_pyproject=False`` drops the pyproject layer while keeping the
    project-dir ``nab.toml``, for a caller reading a USER-scope option
    that pyproject cannot set.

    A caller that already read the project or script can supply its Nab
    settings as ``project_table``.
    """
    if roots.project_dir is None or not read_pyproject:
        pyproject_path = None
    elif roots.pyproject is not None:
        pyproject_path = roots.pyproject
    else:
        pyproject_path = roots.project_dir / "pyproject.toml"
    layers: list[Layer] = []
    plan: list[tuple[Path | None, SourceKind]] = [
        (roots.system_toml, SourceKind.SYSTEM_TOML),
        (roots.user_toml, SourceKind.USER_TOML),
        (
            pyproject_path,
            SourceKind.SCRIPT
            if roots.input_format is InputFormat.SCRIPT
            else SourceKind.PYPROJECT,
        ),
        (
            None if roots.project_dir is None else roots.project_dir / "nab.toml",
            SourceKind.PROJECT_TOML,
        ),
    ]
    for path, kind in plan:
        if path is None:
            continue

        if project_table is not None and kind in (
            SourceKind.PYPROJECT,
            SourceKind.SCRIPT,
        ):
            raw = project_table
        else:
            state = path_state(path)
            if state is PathState.ABSENT:
                continue
            if not state.should_read:
                # Report invalid file types here. Send failed stat calls through
                # the read so the error names the filesystem problem.
                msg = f"{path} exists but is not a regular file"
                raise SourceConfigError(msg)

            raw = _read_raw_table(path, kind, project_input=project_input)

        layers.append(_parse_toml_layer(path, kind, raw, rejections=rejections))
    return layers
