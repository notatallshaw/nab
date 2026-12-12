"""Deprecated import for IndexConfig."""

from __future__ import annotations

import warnings

from .simple.config import IndexConfig

__all__ = ["IndexConfig"]

warnings.warn(
    "nab_index.multi_index is deprecated. "
    "Import IndexConfig from nab_index.simple.config instead.",
    DeprecationWarning,
    stacklevel=2,
)
