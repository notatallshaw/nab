"""Compatibility import for the urllib3 transport."""

from .http.urllib3 import Urllib3AsyncTransport

__all__ = ["Urllib3AsyncTransport"]
