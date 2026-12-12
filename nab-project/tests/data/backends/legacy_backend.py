"""Expose the checked hooks through the legacy setuptools entry point."""

from . import project_backend

__legacy__ = project_backend
