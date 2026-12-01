"""Errors shared by the static metadata reader and the build runner."""

from __future__ import annotations

__all__ = [
    "BuildBackendError",
]


class BuildBackendError(Exception):
    """A build-backend operation failed or returned unparseable metadata."""
