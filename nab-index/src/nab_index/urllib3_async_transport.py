"""Deprecated import for Urllib3AsyncTransport."""

from __future__ import annotations

import warnings

from .http.urllib3 import Urllib3AsyncTransport

__all__ = ["Urllib3AsyncTransport"]

warnings.warn(
    "nab_index.urllib3_async_transport is deprecated. "
    "Import Urllib3AsyncTransport from nab_index.http.urllib3 instead.",
    DeprecationWarning,
    stacklevel=2,
)
