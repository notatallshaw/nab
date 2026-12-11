"""Deprecated import for IndexConfig."""

from __future__ import annotations

import warnings

from nab_provider.index.config import IndexConfig

__all__ = ["IndexConfig"]

warnings.warn(
    "nab_index.multi_index is deprecated. "
    "Import IndexConfig from nab_provider.index.config instead.",
    DeprecationWarning,
    stacklevel=2,
)
