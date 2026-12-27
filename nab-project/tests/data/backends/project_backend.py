"""PEP 517 hooks for temporary test projects."""

from __future__ import annotations

import json
import zipfile
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Sequence


_WHEEL_NAME = "fake_dyn-9.9.9-py3-none-any.whl"


class ProjectBackendSettings(NamedTuple):
    """Inputs supplied by the test that creates a project."""

    name: str = "fake-pkg"
    hook_requirements: Sequence[str | None] | str | None = None
    import_on_load: str | None = None
    import_in_requirement_hook: str | None = None
    import_in_metadata_hook: str | None = None
    wheel_result: int | str = _WHEEL_NAME
    error: str | None = None


_settings_file = Path(__file__).with_name("backend-settings.json")
_settings = (
    ProjectBackendSettings(**json.loads(_settings_file.read_bytes()))
    if _settings_file.is_file()
    else ProjectBackendSettings()
)

if _settings.error:
    raise RuntimeError(_settings.error)
if _settings.import_on_load:
    import_module(_settings.import_on_load)


def get_requires_for_build_wheel(
    _config_settings: object = None,
) -> Sequence[str | None] | str:
    """Return the configured hook result, which can be invalid for a test."""
    if _settings.import_in_requirement_hook:
        import_module(_settings.import_in_requirement_hook)

    if _settings.hook_requirements is None:
        return list[str]()

    return _settings.hook_requirements


def prepare_metadata_for_build_wheel(
    metadata_directory: str, _config_settings: object = None
) -> str:
    """Write metadata that selects a dependency and a conditional extra."""
    if _settings.import_in_metadata_hook:
        import_module(_settings.import_in_metadata_hook)

    name = _settings.name
    target = Path(metadata_directory) / f"{name.replace('-', '_')}-1.2.3.dist-info"
    target.mkdir()
    (target / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.2.3\nRequires-Python: >=3.10\n"
        'Requires-Dist: click>=8\nRequires-Dist: rich>=13; extra == "cli"\n'
        "Provides-Extra: cli\n",
        encoding="utf-8",
    )
    return target.name


def build_wheel(
    wheel_directory: str,
    _config_settings: object = None,
    _metadata_directory: str | None = None,
) -> str | int:
    """Return a wheel for the fallback that reads metadata from a built file."""
    distinfo = "fake_dyn-9.9.9.dist-info"
    with zipfile.ZipFile(Path(wheel_directory) / _WHEEL_NAME, "w") as archive:
        archive.writestr(
            f"{distinfo}/METADATA",
            "Metadata-Version: 2.1\nName: fake-dyn\nVersion: 9.9.9\n"
            "Requires-Python: >=3.10\nRequires-Dist: click>=8\n",
        )
        archive.writestr(
            f"{distinfo}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: nab-test\n"
            "Root-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr(f"{distinfo}/RECORD", "")
    return _settings.wheel_result
