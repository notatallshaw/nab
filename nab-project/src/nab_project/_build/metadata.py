"""Interpret the metadata produced by a PEP 517 backend."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_project._build.errors",
    "nab_provider.metadata",
    "packaging.utils",
)

from typing import TYPE_CHECKING

from packaging.utils import canonicalize_name

from nab_provider.metadata import parse_metadata

from .errors import BuildBackendError

if TYPE_CHECKING:
    from pathlib import Path

    from nab_provider.metadata import WheelMetadata


def parse_backend_metadata(text: str, path: Path) -> WheelMetadata:
    """Read backend metadata and normalize its project and extra names."""
    try:
        metadata = parse_metadata(text)
    except ValueError as exc:
        msg = f"backend METADATA at {path}: {exc}"
        raise BuildBackendError(msg) from exc

    metadata.name = canonicalize_name(metadata.name)
    extras: set[str] = {
        canonicalize_name(extra) for extra in metadata.provides_extra if extra
    }
    metadata.provides_extra = sorted(extras)
    return metadata
