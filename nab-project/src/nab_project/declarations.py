"""Deprecated import for DependencyDeclaration."""

from __future__ import annotations

import warnings

from nab_provider.requirements.declarations import DependencyDeclaration

__all__ = ["DependencyDeclaration"]

warnings.warn(
    "nab_project.declarations is deprecated. "
    "Import DependencyDeclaration from nab_provider.requirements.declarations instead.",
    DeprecationWarning,
    stacklevel=2,
)
