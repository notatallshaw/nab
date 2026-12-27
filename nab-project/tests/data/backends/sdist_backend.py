"""PEP 517 backend copied into buildable source distribution fixtures."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import NamedTuple

from .wheels import make_installable_wheel


class SdistBackendSettings(NamedTuple):
    name: str
    version: str
    requires_python: str | None
    wheel_tag: str
    trace_build: bool


def build_wheel(
    wheel_directory: str,
    _config_settings: object = None,
    _metadata_directory: str | None = None,
) -> str:
    """Build a wheel with the fixture's tag and Python requirement."""
    settings_path = Path(__file__).with_name("backend-settings.json")
    settings = SdistBackendSettings(**json.loads(settings_path.read_bytes()))

    name = settings.name
    version = settings.version
    requires_python = settings.requires_python
    if settings.trace_build:
        with Path(os.environ["NAB_TEST_BUILD_TRACE"]).open(
            "a", encoding="utf-8"
        ) as trace:
            trace.write(f"{version}\n")
        requires_python = os.environ[f"NAB_TEST_PYTHON_{version}"]

    tag = settings.wheel_tag
    filename = f"{name.replace('-', '_')}-{version}-{tag}.whl"
    make_installable_wheel(
        Path(wheel_directory) / filename,
        name,
        version,
        requires_python=requires_python,
        tags=(tag,),
    )
    return filename
