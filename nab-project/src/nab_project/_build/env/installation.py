"""Install and replace build wheels inside a virtual environment."""

from __future__ import annotations

__lazy_modules__ = (
    "glob",
    "installer",
    "installer.sources",
    "installer.utils",
    "json",
    "nab_project._build.env.wheel_image",
    "nab_project._build.errors",
    "pathlib",
    "subprocess",
    "sys",
    "zipfile",
)

import glob
import json
import logging
import subprocess
import sys
import zipfile
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

from installer import install as installer_install
from installer.destinations import SchemeDictionaryDestination
from installer.sources import WheelFile
from installer.utils import get_launcher_kind

from ..._compat import override
from ..errors import BuildEnvError
from .wheel_image import install_library_wheel

if TYPE_CHECKING:
    from collections.abc import Iterable

    from installer.records import RecordEntry
    from installer.scripts import LauncherKind
    from installer.utils import Scheme


class _RecordingDestination(SchemeDictionaryDestination):
    """Track each installed file so a later build can remove it."""

    written: list[tuple[Path, Path]]

    def __init__(
        self,
        scheme_dict: dict[str, str],
        interpreter: str,
        script_kind: LauncherKind,
    ) -> None:
        super().__init__(
            scheme_dict,
            interpreter,
            script_kind,
            overwrite_existing=True,
        )
        self.written: list[tuple[Path, Path]] = []

    @override
    def finalize_installation(
        self,
        scheme: Scheme,
        record_file_path: str,
        records: Iterable[tuple[Scheme, RecordEntry]],
    ) -> None:
        # ``records`` is consumed once, so materialize it before passing it on.
        entries = list(records)
        self.written = [
            (Path(self.scheme_dict[entry_scheme]), Path(entry.path))
            for entry_scheme, entry in entries
        ]

        super().finalize_installation(scheme, record_file_path, entries)


logger = logging.getLogger(__name__)


def select_launcher_kind(kind: LauncherKind, maxsize: int) -> LauncherKind:
    """Choose a script launcher from the installer's result and ``sys.maxsize``.

    ``get_launcher_kind`` reads the architecture out of ``sys.version``, which
    can omit the architecture. It returns ``win-ia32`` in that case on Windows,
    so use an AMD64 launcher when that fallback came from a 64-bit interpreter.
    """
    if kind == "win-ia32" and maxsize > 2**32:
        return "win-amd64"
    return kind


class WheelInstaller:
    """Track the files written into one build interpreter's environment."""

    def __init__(self, python_executable: Path, cache_dir: Path | None) -> None:
        self.python_executable = python_executable
        self._cache_dir = cache_dir
        self._installed_files: list[tuple[Path, Path]] = []

    def replace(self, wheel_paths: list[Path], scheme_paths: dict[str, str]) -> None:
        """Remove the previous wheel set and install its replacement.

        Finish all removals before the first write because wheels can
        share paths. The interpreter sees only one metadata directory
        for each installed distribution.

        Report failures to open or install a wheel as :class:`BuildEnvError`.
        """
        _remove_files(self._installed_files)
        self._installed_files.clear()

        launcher_kind = select_launcher_kind(get_launcher_kind(), sys.maxsize)
        for wheel_path in wheel_paths:
            logger.debug("installing %s", wheel_path.name)
            try:
                with zipfile.ZipFile(wheel_path) as archive:
                    source = WheelFile(archive)
                    destination = _RecordingDestination(
                        scheme_dict=_dist_scheme_paths(
                            scheme_paths, source.distribution
                        ),
                        interpreter=str(self.python_executable),
                        script_kind=launcher_kind,
                    )
                    if not install_library_wheel(
                        wheel_path, archive, source, destination, self._cache_dir
                    ):
                        installer_install(
                            source=source,
                            destination=destination,
                            additional_metadata={"INSTALLER": b"nab\n"},
                        )
                    self._installed_files.extend(destination.written)
            except Exception as exc:
                msg = f"could not install build dependency {wheel_path.name}: {exc}"
                raise BuildEnvError(msg) from exc


def _remove_files(entries: list[tuple[Path, Path]]) -> None:
    """Delete installed files and their bytecode, and directories left empty.

    ``entries`` are ``(scheme root, path within it)`` pairs.  The
    scheme roots stay, as does any directory still holding something
    the install did not write.

    Cached bytecode goes with its source file: the backend has already
    run in this venv, so a removed package has usually been imported,
    and the ``__pycache__`` that import wrote would keep its directory
    importable as a namespace package.

    A wheel member's name can hold glob syntax, so the stem is escaped
    before the cache is searched for it.
    """
    directories: set[Path] = set()
    roots: set[Path] = set()

    for root, relative in entries:
        target = root / relative
        target.unlink(missing_ok=True)

        if target.suffix == ".py":
            cache = target.parent / "__pycache__"
            for compiled in cache.glob(f"{glob.escape(target.stem)}.*.pyc"):
                compiled.unlink()
            directories.add(cache)

        roots.add(root)
        directories.update(root / parent for parent in relative.parents)

    # Deepest first, so a parent is tried after the children that emptied it.
    for directory in sorted(
        directories - roots, key=lambda path: len(path.parts), reverse=True
    ):
        with suppress(OSError):
            directory.rmdir()


def venv_scheme_paths(python_executable: Path) -> dict[str, str]:
    """Ask the build interpreter where to install wheels.

    The helper uses the standard library in isolated mode. Use the venv
    prefix for wheel headers because its ``sysconfig`` include path points
    at the base interpreter.
    """
    scheme_script = Path(__file__).with_name("_scheme.py")
    try:
        result = subprocess.run(  # noqa: S603 - controlled command, no shell
            [str(python_executable), "-I", str(scheme_script)],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        msg = f"build venv interpreter probe failed: {exc}"
        raise BuildEnvError(msg) from exc

    try:
        probe = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        msg = f"build venv interpreter probe returned non-JSON output: {exc}"
        raise BuildEnvError(msg) from exc

    paths: dict[str, str] = dict(probe["paths"])
    paths["headers"] = str(
        Path(probe["prefix"], "include", "site", f"python{probe['py_version']}")
    )
    return paths


def _dist_scheme_paths(
    scheme_paths: dict[str, str], distribution: str
) -> dict[str, str]:
    """Scheme paths for one wheel; its headers go in a directory of its own."""
    paths = dict(scheme_paths)
    paths["headers"] = str(Path(paths["headers"], distribution))
    return paths
