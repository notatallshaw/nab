"""Provision an isolated build interpreter and install its resolved wheels."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_index.cache",
    "nab_project._build.env.installation",
    "nab_project._build.env.requirements",
    "nab_project._build.env.workdir",
    "nab_project._build.errors",
    "os",
    "pathlib",
    "sys",
    "tempfile",
    "venv",
)

import logging
import os
import sys
import tempfile
import venv
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from nab_index.cache import invalidate_cache_reads

from ..errors import BuildEnvError
from .installation import WheelInstaller, venv_scheme_paths
from .requirements import BuildRequirements
from .workdir import build_tempdir

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    from typing_extensions import Self

    from nab_index.http.transport import AsyncHttpTransport

    from ...inputs import ResolveInputs
    from .requirements import BuildChain

logger = logging.getLogger(__name__)


@contextmanager
def _as_build_env_error(action: str) -> Generator[None, None, None]:
    """Report filesystem errors with the build operation that failed."""
    try:
        yield
    except OSError as exc:
        msg = f"{action}: {exc}"
        raise BuildEnvError(msg) from exc


def _venv_python(venv_path: Path) -> Path:
    """Return the interpreter in the platform's scripts directory."""
    if sys.platform == "win32":
        return venv_path / "Scripts" / "python.exe"  # pragma: no cover
    return venv_path / "bin" / "python"  # pragma: no cover


class NabBuildEnv:
    """Own the temporary interpreter for a PEP 517 build.

    Entering provisions a venv for the host Python and installs the declared
    build requirements. The backend may ask for more requirements after entry,
    in which case a new resolve replaces the installed wheels.
    """

    def __init__(
        self,
        requires: list[str],
        *,
        config: ResolveInputs,
        offline: bool = False,
        source_dir: Path | None = None,
        transport_factory: Callable[[], AsyncHttpTransport] | None = None,
        chain: BuildChain = (),
    ) -> None:
        self._resolver = BuildRequirements(
            requires,
            config=config,
            offline=offline,
            source_dir=source_dir,
            transport_factory=transport_factory,
            chain=chain,
        )
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self._installer: WheelInstaller | None = None
        self._scheme: dict[str, str] | None = None

    def __enter__(self) -> Self:
        if self._tmpdir is not None:
            msg = "NabBuildEnv is already active"
            raise BuildEnvError(msg)

        invalidate_cache_reads()
        self._tmpdir = build_tempdir("nab-build-env-")
        try:
            with _as_build_env_error("could not populate the build env"):
                self._provision(Path(self._tmpdir.name))
        except BaseException:
            self._cleanup()
            raise
        return self

    def _provision(self, root: Path) -> None:
        """Create the venv and install bootstrap requirements."""
        venv_path = root / "venv"
        wheel_dir = root / "wheels"
        logger.debug("creating build venv at %s", venv_path)
        builder = venv.EnvBuilder(
            with_pip=False, symlinks=sys.platform != "win32", clear=False
        )
        # venv can reject a path that contains the platform's PATH separator.
        try:
            wheel_dir.mkdir()
            builder.create(venv_path)
        except (OSError, ValueError) as exc:
            msg = f"could not create build venv at {venv_path}: {exc}"
            raise BuildEnvError(msg) from exc

        installer = WheelInstaller(_venv_python(venv_path), self._resolver.cache_dir)
        self._installer = installer
        if self._resolver.needs_install:
            scheme = self._install_scheme(installer)
            wheels = self._resolver.resolve_and_download(wheel_dir)
            installer.replace(wheels, scheme)

    def _install_scheme(self, installer: WheelInstaller) -> dict[str, str]:
        """Probe this interpreter once, even if the backend requests more wheels."""
        if self._scheme is None:
            self._scheme = venv_scheme_paths(installer.python_executable)
        return self._scheme

    def __exit__(self, *args: object) -> None:
        self._cleanup()

    def _cleanup(self) -> None:
        """Retire the installer and remove the temporary tree."""
        self._installer = None
        self._scheme = None
        if self._tmpdir is not None:
            self._tmpdir.cleanup()
            self._tmpdir = None

    @property
    def python_executable(self) -> str:
        """Path to the interpreter that runs backend hooks."""
        if self._installer is None:
            msg = "NabBuildEnv used outside its context-manager scope"
            raise BuildEnvError(msg)

        return str(self._installer.python_executable)

    def make_extra_environ(self) -> Mapping[str, str]:
        """Expose build entry points and isolate backend imports."""
        scripts_dir = Path(self.python_executable).parent
        host_path = os.environ.get("PATH")
        new_path = (
            f"{scripts_dir}{os.pathsep}{host_path}" if host_path else str(scripts_dir)
        )

        # Keep dependency bytecode beside sources for replacement cleanup.
        return {"PATH": new_path, "PYTHONPATH": "", "PYTHONPYCACHEPREFIX": ""}

    def install(self, requirements: list[str]) -> None:
        """Replace the install with the combined bootstrap and hook requirements."""
        installer = self._installer
        if self._tmpdir is None or installer is None:
            msg = "NabBuildEnv used outside its context-manager scope"
            raise BuildEnvError(msg)
        if not requirements:
            return

        with _as_build_env_error("could not install extra build requirements"):
            wheel_dir = Path(self._tmpdir.name) / "wheels"
            # Keep follow-up artifacts separate from the bootstrap set.
            sub = Path(tempfile.mkdtemp(prefix="_extra_", dir=wheel_dir))
            wheels = self._resolver.resolve_and_download(sub, extra=requirements)
            scheme = self._install_scheme(installer)
            installer.replace(wheels, scheme)
