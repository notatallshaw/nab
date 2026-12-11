"""Deprecated import for ResolveTarget."""

from __future__ import annotations

import warnings

from .targets.model import ResolveTarget

__all__ = ["ResolveTarget"]

warnings.warn(
    "nab_provider.target is deprecated. "
    "Import ResolveTarget from nab_provider.targets.model instead.",
    DeprecationWarning,
    stacklevel=2,
)
