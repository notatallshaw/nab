"""Read static metadata and build-system declarations from a source project."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_project",
    "nab_project._build.errors",
    "nab_project.paths",
    "nab_provider.metadata",
    "nab_provider.project_requirements",
    "os",
    "packaging.utils",
    "packaging.version",
    "pathlib",
    "tomli",
)

import os
from pathlib import Path
from typing import TYPE_CHECKING

import tomli
from packaging.utils import canonicalize_name
from packaging.version import Version

from nab_provider.metadata import (
    WheelMetadata,
    static_project_from_table,
)
from nab_provider.project_requirements import (
    InvalidProjectRequirementError,
    normalize_project_extra,
    parse_project_requirement,
    parse_project_requires_python,
    parse_requirements,
    require_string_list,
)

from .. import toml_io
from ..paths import PathState, is_absent_error, path_state
from .errors import BuildBackendError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from packaging.requirements import Requirement


_DEFAULT_BACKEND = "setuptools.build_meta:__legacy__"
_DEFAULT_REQUIRES = ("setuptools >= 40.8.0",)


def extract_static_metadata(source_dir: Path) -> WheelMetadata | None:
    """Return authoritative static metadata from ``pyproject.toml`` when possible.

    Missing or non-static project metadata returns ``None``. An unreadable or
    invalid TOML file raises :class:`BuildBackendError`.

    Invalid static dependency fields, versions, and Python constraints raise
    :class:`InvalidProjectRequirementError`. ``provides_extra`` contains the
    normalized keys declared by ``project.optional-dependencies``.

    Reads the current file on each call; a source directory is mutable.
    """
    return static_metadata_from_document(read_source_pyproject(source_dir) or {})


def read_source_pyproject(source_dir: Path) -> dict[str, object] | None:
    """Read the current source manifest. A legacy source tree has no project table."""
    pyproject = source_dir / "pyproject.toml"
    state = path_state(pyproject)
    if state is PathState.ABSENT:
        return None

    if not state.should_read:
        msg = f"{pyproject} exists but is not a regular file"
        raise BuildBackendError(msg)

    try:
        return toml_io.loads(pyproject.read_text(encoding="utf-8"))
    except OSError as exc:
        if is_absent_error(exc):
            # The presence check is racy: the file may vanish before the read.
            return None

        msg = f"could not read pyproject.toml at {source_dir}: {exc}"
        raise BuildBackendError(msg) from exc
    except (UnicodeDecodeError, tomli.TOMLDecodeError) as exc:
        msg = f"could not read pyproject.toml at {source_dir}: {exc}"
        raise BuildBackendError(msg) from exc


def static_metadata_from_document(data: Mapping[str, object]) -> WheelMetadata | None:
    """Read the resolution fields a source manifest fixes before a build."""
    project = static_project_from_table(data)
    if project is None:
        return None

    return project_metadata(project)


def project_metadata(project: Mapping[str, object]) -> WheelMetadata | None:
    """Convert a static ``[project]`` table to :class:`WheelMetadata`."""
    name = project.get("name")
    version_raw = project.get("version")
    if not isinstance(name, str) or not isinstance(version_raw, str):
        return None

    # A dynamic field is computed by the build backend; a static value
    # alongside it is a stale placeholder, not authoritative.
    dynamic = project.get("dynamic")
    if isinstance(dynamic, list) and (
        "version" in dynamic or "requires-python" in dynamic
    ):
        return None

    # Past the dynamic guard, version is authoritative, so a corrupt value
    # raises instead of returning None.
    try:
        version = Version(version_raw)
    except ValueError as exc:
        # InvalidVersion, or int() refusing a digit run past CPython's limit.
        msg = f"invalid [project].version {version_raw!r}: {exc}"
        raise InvalidProjectRequirementError(msg) from exc

    requires_python = parse_project_requires_python(project.get("requires-python"))
    requires_dist, provides_extra = _project_dependencies(project)

    return WheelMetadata(
        name=canonicalize_name(name),
        version=version,
        requires_python=requires_python,
        requires_dist=requires_dist,
        provides_extra=provides_extra,
    )


def _project_dependencies(
    project: Mapping[str, object],
) -> tuple[list[Requirement], list[str]]:
    """Read the requirements and declared extras from a static project table."""
    source = "[project].dependencies"
    requires_dist = parse_requirements(
        require_string_list(project.get("dependencies", []), source), source
    )
    optional = project.get("optional-dependencies", {})
    if not isinstance(optional, dict):
        msg = "[project].optional-dependencies must be a table"
        raise InvalidProjectRequirementError(msg)

    extras = set()
    for raw_extra, deps in sorted(optional.items()):
        extra = normalize_project_extra(raw_extra)
        extras.add(extra)
        source = f"[project].optional-dependencies extra {raw_extra!r}"
        requires_dist.extend(
            parse_project_requirement(dep, source, extra=extra)
            for dep in require_string_list(deps, source)
        )
    return requires_dist, sorted(extras)


def read_build_pyproject(source_dir: Path) -> dict[str, object]:
    """Use the legacy backend defaults for a tree that only supplies setup.py."""
    data = read_source_pyproject(source_dir)
    if data is not None:
        return data
    if path_state(source_dir / "setup.py").should_read:
        return {}

    msg = f"no pyproject.toml or setup.py at {source_dir}"
    raise BuildBackendError(msg)


def build_system(
    source_dir: Path, data: Mapping[str, object]
) -> tuple[str, tuple[str, ...], tuple[str, ...] | None]:
    """Read the backend and requirements, validating its import paths before setup."""
    backend, requires, backend_path = _read_build_system(data)
    _validate_backend_path(source_dir, backend_path)
    return backend, requires, backend_path


def _read_build_system(
    data: Mapping[str, object],
) -> tuple[str, tuple[str, ...], tuple[str, ...] | None]:
    """Return ``(backend, requires, backend_path)`` per PEP 517 / 518.

    A missing ``[build-system]`` takes the PEP 517 defaults; a
    ``build-system`` that is not a table is malformed, not absent.
    Inside the table a default stands in only for a key the file omits,
    never for one it declares with the wrong shape.
    """
    if "build-system" not in data:
        return _DEFAULT_BACKEND, _DEFAULT_REQUIRES, None

    table = data["build-system"]
    if not isinstance(table, dict):
        msg = (
            "[build-system] in pyproject.toml must be a table,"
            f" not {type(table).__name__}"
        )
        raise BuildBackendError(msg)

    if "requires" not in table:
        msg = (
            "[build-system].requires is required by PEP 518 and"
            " pyproject.toml does not declare it"
        )
        raise BuildBackendError(msg)

    requires = _read_string_array(table["requires"], "requires")

    backend = table.get("build-backend", _DEFAULT_BACKEND)
    if not isinstance(backend, str):
        msg = (
            "[build-system].build-backend in pyproject.toml must be a string,"
            f" not {type(backend).__name__}"
        )
        raise BuildBackendError(msg)

    unknown = table.keys() - {"build-backend", "backend-path", "requires"}
    if unknown:
        msg = (
            f"build backend {backend!r} has unknown build-system keys: "
            f"{sorted(unknown)}"
        )
        raise BuildBackendError(msg)

    backend_path = (
        _read_string_array(table["backend-path"], "backend-path")
        if "backend-path" in table
        else None
    )

    return backend, requires, backend_path


def _read_string_array(value: object, key: str) -> tuple[str, ...]:
    """Return ``[build-system].<key>``, or raise if it is not an array of strings."""
    try:
        return tuple(require_string_list(value, f"[build-system].{key}"))
    except InvalidProjectRequirementError as exc:
        raise BuildBackendError(str(exc)) from exc


def _validate_backend_path(
    source_dir: Path, backend_path: tuple[str, ...] | None
) -> None:
    """Reject absolute ``backend-path`` entries and paths outside the source tree."""
    root = os.path.abspath(source_dir)
    norm_root = os.path.normcase(root)

    for entry in backend_path or ():
        if Path(entry).is_absolute():
            msg = (
                f"backend-path entry {entry!r} in pyproject.toml must be"
                " relative to the project root"
            )
            raise BuildBackendError(msg)

        resolved = os.path.normcase(os.path.normpath(os.path.join(root, entry)))
        if not Path(resolved).is_relative_to(norm_root):
            msg = (
                f"backend-path entry {entry!r} in pyproject.toml is outside"
                " the source tree"
            )
            raise BuildBackendError(msg)
        if not Path(resolved).is_dir():
            msg = f"backend-path entry {entry!r} is not a directory"
            raise BuildBackendError(msg)
