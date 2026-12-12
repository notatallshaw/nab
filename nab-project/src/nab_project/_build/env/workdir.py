"""Scratch directories for isolated builds."""

from __future__ import annotations

__lazy_modules__ = ("nab_project._build.errors", "tempfile")

import tempfile

from ..errors import BuildEnvError


def build_tempdir(prefix: str) -> tempfile.TemporaryDirectory[str]:
    """Return a temp directory for the build, or raise :class:`BuildEnvError`."""
    try:
        return tempfile.TemporaryDirectory(prefix=prefix, ignore_cleanup_errors=True)
    except OSError as exc:
        msg = f"could not create a temporary build directory: {exc}"
        raise BuildEnvError(msg) from exc
