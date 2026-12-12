"""Deprecated import for AsyncHttpTransport."""

from __future__ import annotations

import warnings

from .http.transport import AsyncHttpTransport

__all__ = ["AsyncHttpTransport"]

warnings.warn(
    "nab_index.transport is deprecated. "
    "Import AsyncHttpTransport from nab_index.http.transport instead.",
    DeprecationWarning,
    stacklevel=2,
)
