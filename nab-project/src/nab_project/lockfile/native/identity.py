"""Project lockfile writers for native package managers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .pdm import pdm_content_hash
from .poetry import poetry_content_hash
from .saved import uv_project_identity

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "native_project_identity",
]


def native_project_identity(
    format_name: str,
    document: Mapping[str, object],
    *,
    import_tool_settings: bool = False,
) -> str:
    """Return the fingerprint the native writer records for its project."""
    if format_name == "uv":
        return uv_project_identity(document)

    identity = {
        "pdm": pdm_content_hash,
        "poetry": poetry_content_hash,
    }
    return identity[format_name](document, import_tool_settings=import_tool_settings)
