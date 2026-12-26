"""PEP 517 fixture that records which source inputs were used for each build."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import NamedTuple


class CacheBackendSettings(NamedTuple):
    """Inputs written beside the backend in a temporary source tree."""

    build_log: str = "builds"
    version_file: str | None = None
    next_version: str | None = None
    include_environment_version: bool = True


def prepare_metadata_for_build_wheel(
    metadata_directory: str, _config_settings: object = None
) -> str:
    """Write the selected version to metadata and append it to the build log."""
    settings_file = Path("cache-backend.json")
    settings = (
        CacheBackendSettings(**json.loads(settings_file.read_bytes()))
        if settings_file.is_file()
        else CacheBackendSettings()
    )

    parts: list[str] = []
    if filename := settings.version_file:
        source = Path(filename)
        parts.append(source.read_text(encoding="utf-8"))
        if next_version := settings.next_version:
            source.write_text(next_version, encoding="utf-8")
    if settings.include_environment_version:
        parts.append(os.environ["SOURCE_TEST_VERSION"])

    version = ".".join(parts)
    with Path(settings.build_log).open("a", encoding="utf-8") as log:
        print(version, file=log)

    target = Path(metadata_directory) / f"pkg-{version}.dist-info"
    target.mkdir()
    (target / "METADATA").write_text(
        f"Metadata-Version: 2.4\nName: pkg\nVersion: {version}\n", encoding="utf-8"
    )
    return target.name
