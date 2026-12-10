"""Project lockfile writers for native package managers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .pdm import pdm_content_hash
from .poetry import poetry_content_hash
from .saved import uv_project_identity

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "native_project_identity",
]


def native_project_identity(format_name: str, document: Mapping[str, Any]) -> str:
    """Return the fingerprint the native writer records for its project."""
    identity = {
        "pdm": pdm_content_hash,
        "poetry": poetry_content_hash,
        "uv": uv_project_identity,
    }
    return identity[format_name](document)
