"""Orchestrate ``[build-system]`` setup and metadata extraction.

The entry point is :func:`run_build_backend`.  Given a source
directory with a ``pyproject.toml`` whose ``project.dynamic``
contains fields nab cannot read statically, run_build_backend:

1. Reads ``[build-system].requires`` and ``[build-system].build-backend``
   (defaulting to ``setuptools.build_meta:__legacy__`` per PEP 517).
2. Opens a :class:`~nab_project._build.env.NabBuildEnv` populated with
   those requirements.
3. Calls the backend's wheel metadata hook with the venv's interpreter.
   When that optional hook is absent, builds a wheel and reads its METADATA.
4. Parses the resulting ``METADATA`` file into
   :class:`~nab_provider.metadata.WheelMetadata`.

The hatchling-with-dynamic-deps quirk uv documents (the prepare
hook can return data that does not match the eventual wheel) is
covered by skipping the prepare step for that combination; see
:func:`_should_skip_prepare`.
"""

from __future__ import annotations

__lazy_modules__ = (
    "email",
    "nab_index.local_index",
    "nab_project",
    "nab_project._build.env",
    "nab_project._build.errors",
    "nab_project.paths",
    "nab_provider.errors",
    "nab_provider.metadata",
    "nab_provider.pep508",
    "nab_provider.requirements_file",
    "nab_resolver.diagnostics",
    "nab_resolver.errors",
    "os",
    "packaging.specifiers",
    "packaging.utils",
    "packaging.version",
    "pathlib",
    "pyproject_hooks",
    "subprocess",
    "tempfile",
    "tomli",
    "zipfile",
)

import logging
import os
import subprocess
import tempfile
import zipfile
from contextlib import contextmanager
from email import message_from_string
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pyproject_hooks
import tomli
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

from nab_index.local_index import wheel_metadata_member
from nab_provider.errors import UnsupportedWheelError
from nab_provider.metadata import (
    WheelMetadata,
    check_metadata_version,
    validate_specifier_versions,
)
from nab_provider.pep508 import parse_requirement
from nab_provider.requirements_file import (
    InvalidProjectRequirementError,
    require_string_list,
)
from nab_resolver.diagnostics import DiagnosticMessage, Suggestion, error_message
from nab_resolver.errors import ResolutionError

from .. import toml_io
from ..paths import PathState, path_state
from .env import BuildChain, BuildEnvError, NabBuildEnv
from .errors import BuildBackendError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping, Sequence

    from packaging.requirements import Requirement

    from nab_index.transport import AsyncHttpTransport

    from ..inputs import ResolveInputs

__all__ = [
    "BuildBackendError",
    "build_wheel_for_install",
    "run_build_backend",
]

logger = logging.getLogger(__name__)


_DEFAULT_BACKEND = "setuptools.build_meta:__legacy__"
_DEFAULT_REQUIRES = ("setuptools >= 40.8.0",)


def run_build_backend(
    source_dir: Path,
    *,
    config: ResolveInputs,
    offline: bool = False,
    chain: BuildChain = (),
    transport_factory: Callable[[], AsyncHttpTransport] | None = None,
    on_metadata: Callable[[WheelMetadata, str], None] | None = None,
) -> WheelMetadata:
    """Extract wheel metadata for ``source_dir`` via the build backend.

    Returns a :class:`~nab_provider.metadata.WheelMetadata` parsed from
    the ``METADATA`` file the backend produces.  Raises
    :class:`BuildBackendError` on any failure: backend import
    error, a rejected ``backend-path``, hook crash, METADATA that
    is unreadable or malformed, an unreadable built wheel, scratch
    space that cannot be created, a build requirement that cannot be
    installed or built, or build requirements ``offline`` bars from
    being fetched.

    The build runs in an isolated venv driven by
    :class:`NabBuildEnv`; nothing in the user's main environment is
    perturbed.  The build env owns its own HTTP transport (see
    :class:`NabBuildEnv` for why). ``transport_factory`` supplies fresh clients
    for build-dependency resolution and downloads.

    ``chain`` names the builds this one is nested inside; see
    :data:`~nab_project._build.env.BuildChain`.
    """
    data = _read_pyproject(source_dir)

    with (
        _prepared_project(
            source_dir,
            data,
            config=config,
            offline=offline,
            chain=chain,
            transport_factory=transport_factory,
        ) as (project, backend),
        _metadata_output_dir(backend) as out_str,
    ):
        metadata_dir = _extract_metadata_dir(
            project,
            Path(out_str),
            backend=backend,
            skip_prepare=_should_skip_prepare(backend, data),
        )
        return _parse_metadata(
            metadata_dir / "METADATA", output_dir=Path(out_str), on_metadata=on_metadata
        )


def build_wheel_for_install(
    source_dir: Path,
    *,
    output_dir: Path,
    config: ResolveInputs,
    offline: bool = False,
    chain: BuildChain = (),
    transport_factory: Callable[[], AsyncHttpTransport] | None = None,
) -> Path:
    """Build ``source_dir`` into a wheel under ``output_dir`` and return its path.

    The metadata path only ever needs a backend's answer, so it can
    stop at ``prepare_metadata_for_build_wheel``.  This one is for a
    build requirement that has to be installed, which takes a real
    wheel and therefore the full ``build_wheel`` hook.

    Raises :class:`BuildBackendError` on any failure, like
    :func:`run_build_backend`.
    """
    data = _read_pyproject(source_dir)

    with _prepared_project(
        source_dir,
        data,
        config=config,
        offline=offline,
        chain=chain,
        transport_factory=transport_factory,
    ) as (project, backend):
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            msg = f"could not create wheel output directory {output_dir}: {exc}"
            raise BuildBackendError(msg) from exc

        return _build_wheel(project, output_dir.absolute(), backend)


def _metadata_output_dir(backend: str) -> tempfile.TemporaryDirectory[str]:
    """Return the temp directory ``backend`` writes its metadata into."""
    try:
        return tempfile.TemporaryDirectory(
            prefix="nab-build-meta-", ignore_cleanup_errors=True
        )
    except OSError as exc:
        msg = (
            "could not create a temporary metadata directory for build"
            f" backend {backend!r}: {exc}"
        )
        raise BuildBackendError(msg) from exc


@contextmanager
def _prepared_project(
    source_dir: Path,
    data: dict[str, Any],
    *,
    config: ResolveInputs,
    offline: bool,
    chain: BuildChain,
    transport_factory: Callable[[], AsyncHttpTransport] | None = None,
) -> Generator[tuple[pyproject_hooks.BuildBackendHookCaller, str], None, None]:
    """Yield an isolated builder for ``source_dir`` and its backend name.

    Wrap build failures from setup or the caller's block as :class:`BuildBackendError`.
    """
    if "build_system" in data and "build-system" not in data:
        logger.warning(
            DiagnosticMessage(
                f"Ignoring [build_system] in {source_dir / 'pyproject.toml'}",
                suggestions=(Suggestion("use [build-system] to select the backend"),),
            )
        )

    backend, requires, backend_path = _read_build_system(data)
    _validate_backend_path(source_dir, backend_path)

    try:
        with NabBuildEnv(
            requires=list(requires),
            config=config,
            offline=offline,
            source_dir=source_dir,
            chain=chain,
            transport_factory=transport_factory,
        ) as env:
            project = pyproject_hooks.BuildBackendHookCaller(
                str(source_dir),
                backend,
                backend_path=backend_path,
                python_executable=env.python_executable,
                runner=partial(_run_hook, env.make_extra_environ()),
            )
            _install_extra_requires(project, env, requires, backend=backend)
            yield project, backend
    except (BuildEnvError, ResolutionError) as exc:
        report = error_message(exc).prefixed(
            f"build env setup for {backend!r} failed: "
        )
        raise BuildBackendError(report) from exc


@contextmanager
def _hook_errors(backend: str, hook: str) -> Generator[None, None, None]:
    """Translate failures to launch a hook or read its response."""
    try:
        yield
    except BuildBackendError:
        raise
    except subprocess.CalledProcessError as exc:
        msg = f"build backend {backend!r}: {hook} exited with status {exc.returncode}"
        raise BuildBackendError(msg) from exc
    except Exception as exc:
        msg = f"build backend {backend!r}: {hook} failed: {exc}"
        raise BuildBackendError(msg) from exc


def _hook_output(directory: Path, basename: object, backend: str) -> Path:
    """PEP 517 hooks return one name relative to their output directory."""
    if not isinstance(basename, str):
        msg = f"build backend {backend!r} returned a non-string path: {basename!r}"
        raise BuildBackendError(msg)
    if basename in {"", ".", ".."} or Path(basename).name != basename:
        msg = f"build backend {backend!r} returned an invalid output name: {basename!r}"
        raise BuildBackendError(msg)

    return directory / basename


def _build_wheel(
    project: pyproject_hooks.BuildBackendHookCaller, directory: Path, backend: str
) -> Path:
    with _hook_errors(backend, "build_wheel"):
        name = project.build_wheel(str(directory))
    return _hook_output(directory, name, backend)


def _run_hook(
    environment: Mapping[str, str],
    cmd: Sequence[str],
    cwd: str | None = None,
    extra_environ: Mapping[str, str] | None = None,
) -> None:
    """Combine the venv and hook environments for one backend subprocess."""
    pyproject_hooks.quiet_subprocess_runner(
        cmd, cwd, {**environment, **(extra_environ or {})}
    )


def read_build_requirements(source_dir: Path) -> tuple[str, ...]:
    """Read the requirements of the declared backend without invoking it."""
    _backend, requires, backend_path = _read_build_system(_read_pyproject(source_dir))
    _validate_backend_path(source_dir, backend_path)
    return requires


def _install_extra_requires(
    project: pyproject_hooks.BuildBackendHookCaller,
    env: NabBuildEnv,
    requires: tuple[str, ...],
    *,
    backend: str,
) -> None:
    """Install hook requirements that were absent from the bootstrap resolve."""
    with _hook_errors(backend, "get_requires_for_build_wheel"):
        requested = project.get_requires_for_build_wheel()

    if not isinstance(requested, list):
        msg = (
            f"build backend {backend!r} must return a list"
            " from get_requires_for_build_wheel"
        )
        raise BuildBackendError(msg)

    _validate_extra_requires(requested, backend=backend)
    extra = sorted(set(requested).difference(requires))
    if not extra:
        return

    logger.debug("build backend asked for extras: %s", extra)
    env.install(extra)


def _validate_extra_requires(extra: list[Any], *, backend: str) -> None:
    """Reject a hook result the build env cannot install.

    PEP 517 requires strings, and the build env writes each one into the
    UTF-8 pyproject its inner resolve reads.
    """
    non_str = [item for item in extra if not isinstance(item, str)]
    if non_str:
        msg = (
            f"build backend {backend!r} returned a non-string build"
            f" requirement from get_requires_for_build_wheel: {non_str!r}"
        )
        raise BuildBackendError(msg)

    for item in extra:
        try:
            item.encode("utf-8")
        except UnicodeEncodeError as exc:
            msg = (
                f"build backend {backend!r} returned a build requirement from"
                f" get_requires_for_build_wheel that cannot be encoded as"
                f" UTF-8: {item!r}"
            )
            raise BuildBackendError(msg) from exc


def _read_pyproject(source_dir: Path) -> dict[str, Any]:
    """Return the parsed ``pyproject.toml``, or ``{}`` for a legacy setup.py tree."""
    pyproject = source_dir / "pyproject.toml"
    state = path_state(pyproject)

    if state.should_read:
        try:
            return toml_io.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomli.TOMLDecodeError) as exc:
            msg = f"could not read pyproject.toml at {source_dir}: {exc}"
            raise BuildBackendError(msg) from exc
    if state is not PathState.ABSENT:
        # The file is there, so the tree is not the legacy setup.py case.
        msg = f"{pyproject} exists but is not a regular file"
        raise BuildBackendError(msg)
    if path_state(source_dir / "setup.py").should_read:
        # PEP 517 fallback for legacy setup.py projects: treat the
        # missing ``[build-system]`` as the documented default
        # (setuptools.build_meta:__legacy__).
        return {}

    msg = f"no pyproject.toml or setup.py at {source_dir}"
    raise BuildBackendError(msg)


def _read_build_system(
    data: dict[str, Any],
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
        if os.path.isabs(entry):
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


def _should_skip_prepare(backend: str, data: dict[str, Any]) -> bool:
    """Skip ``prepare_metadata_for_build_wheel`` when it would lie.

    uv documents one specific quirk: hatchling's prepare-metadata
    hook can return a metadata that does not match the eventual
    ``build_wheel`` output when ``project.dynamic`` includes
    ``dependencies`` (or ``optional-dependencies``).  Mirror that.
    """
    if not backend.startswith("hatchling."):
        return False
    project = data.get("project")
    if not isinstance(project, dict):
        return False
    dynamic = project.get("dynamic")
    if not isinstance(dynamic, list):
        return False
    dyn = {d for d in dynamic if isinstance(d, str)}
    return bool(dyn & {"dependencies", "optional-dependencies"})


def _extract_metadata_dir(
    project: pyproject_hooks.BuildBackendHookCaller,
    output_dir: Path,
    *,
    backend: str,
    skip_prepare: bool,
) -> Path:
    """Use the prepare hook when available, falling back to the wheel's METADATA."""
    if not skip_prepare:
        with _hook_errors(backend, "prepare_metadata_for_build_wheel"):
            try:
                prepared = project.prepare_metadata_for_build_wheel(
                    str(output_dir), _allow_fallback=False
                )
            except pyproject_hooks.HookMissing:
                pass
            else:
                return _hook_output(output_dir, prepared, backend)

    wheel = _build_wheel(project, output_dir, backend)
    try:
        return _extract_wheel_metadata(wheel, output_dir)
    except BuildBackendError:
        raise
    except Exception as exc:
        # zipfile propagates errors from the member's compression library.
        msg = f"build backend {backend!r} produced an unreadable wheel: {exc}"
        raise BuildBackendError(msg) from exc


def _extract_wheel_metadata(wheel_path: Path, output_directory: Path) -> Path:
    """Extract the built wheel's METADATA and return its dist-info directory."""
    expected = parse_wheel_filename(wheel_path.name)[0]

    with zipfile.ZipFile(wheel_path) as zf:
        try:
            member = wheel_metadata_member(zf.namelist(), expected)
        except UnsupportedWheelError as exc:
            msg = f"built wheel {wheel_path.name} is unusable: {exc}"
            raise BuildBackendError(msg) from exc
        if member is None:
            msg = f"built wheel {wheel_path.name} has no .dist-info/METADATA"
            raise BuildBackendError(msg)

        return Path(zf.extract(member, output_directory)).parent


def _metadata_display_path(metadata_path: Path, output_dir: Path | None) -> Path:
    """Return a path relative to the build output, retaining external paths."""
    if output_dir is not None and metadata_path.is_relative_to(output_dir):
        return metadata_path.relative_to(output_dir)
    return metadata_path


def _read_backend_metadata(metadata_path: Path, display_path: Path) -> str:
    """Read the backend's UTF-8 METADATA or report its path in the build error."""
    if not path_state(metadata_path).should_read:
        msg = f"backend produced no METADATA file at {display_path}"
        raise BuildBackendError(msg)

    try:
        return metadata_path.read_text(encoding="utf-8")
    except OSError as exc:
        detail = str(exc).replace(repr(str(metadata_path)), repr(str(display_path)))
        msg = f"backend METADATA at {display_path} could not be read: {detail}"
        raise BuildBackendError(msg) from exc
    except UnicodeDecodeError as exc:
        msg = f"backend METADATA at {display_path} is not valid UTF-8: {exc}"
        raise BuildBackendError(msg) from exc


def _parse_metadata(
    metadata_path: Path,
    *,
    output_dir: Path | None = None,
    on_metadata: Callable[[WheelMetadata, str], None] | None = None,
) -> WheelMetadata:
    """Parse METADATA, displaying paths inside ``output_dir`` relative to it."""
    display_path = _metadata_display_path(metadata_path, output_dir)
    text = _read_backend_metadata(metadata_path, display_path)
    metadata = parse_backend_metadata(text, display_path)
    if on_metadata is not None:
        on_metadata(metadata, text)
    return metadata


def parse_backend_metadata(text: str, display_path: Path) -> WheelMetadata:
    """Read the dependency fields produced by a build backend."""
    msg_obj = message_from_string(text)

    name_raw = msg_obj.get("Name")
    version_raw = msg_obj.get("Version")
    if not name_raw or not version_raw:
        msg = (
            f"backend METADATA at {display_path} is missing Name or Version"
            f" (Name={name_raw!r}, Version={version_raw!r})"
        )
        raise BuildBackendError(msg)

    try:
        check_metadata_version(msg_obj.get("Metadata-Version"), name_raw, version_raw)
    except ValueError as exc:
        raise BuildBackendError(str(exc)) from exc

    try:
        version = Version(version_raw)
    except ValueError as exc:
        # InvalidVersion, or int() refusing a digit run past CPython's limit.
        msg = f"backend METADATA has invalid Version {version_raw!r}: {exc}"
        raise BuildBackendError(msg) from exc

    requires_python_raw = msg_obj.get("Requires-Python")
    requires_python = None
    if requires_python_raw:
        try:
            requires_python = SpecifierSet(requires_python_raw)
            validate_specifier_versions(requires_python)
        except ValueError as exc:
            msg = (
                f"backend METADATA has invalid Requires-Python "
                f"{requires_python_raw!r}: {exc}"
            )
            raise BuildBackendError(msg) from exc

    requires_dist: list[Requirement] = []
    for raw in msg_obj.get_all("Requires-Dist") or ():
        try:
            req = parse_requirement(raw)
            validate_specifier_versions(req.specifier)
        except ValueError as exc:
            msg = f"backend METADATA has an invalid Requires-Dist: {exc}"
            raise BuildBackendError(msg) from exc
        requires_dist.append(req)

    provides_extra: list[str] = sorted(
        {
            canonicalize_name(stripped)
            for extra in msg_obj.get_all("Provides-Extra") or ()
            if (stripped := extra.strip())
        }
    )

    return WheelMetadata(
        name=canonicalize_name(name_raw.strip()),
        version=version,
        requires_python=requires_python,
        requires_dist=requires_dist,
        provides_extra=provides_extra,
    )
