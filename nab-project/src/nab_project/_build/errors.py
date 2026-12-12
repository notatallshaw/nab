"""Errors shared by the static metadata reader and the build runner."""

from __future__ import annotations

__all__ = [
    "BuildBackendError",
    "BuildEnvError",
]


class BuildBackendError(Exception):
    """A build-backend operation failed or returned unparseable metadata."""


class BuildEnvError(Exception):
    """The build env could not be set up.

    Covers the temp tree the env lives in, venv creation, the
    interpreter scheme probe, and the inner resolve, download, and
    install of ``[build-system].requires``.
    """
