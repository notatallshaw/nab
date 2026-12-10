"""Index declarations and Simple API format selection."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_provider.errors",
    "nab_resolver.diagnostics",
)

import enum
from typing import Final

from nab_candidates.records import HashableRecord
from nab_resolver.diagnostics import DiagnosticMessage, Suggestion

from ..errors import MalformedSimpleResponseError

__all__ = [
    "DEFAULT_INDEX_NAME",
    "DEFAULT_INDEX_URL",
    "IndexConfig",
    "SimpleSerialization",
]


class SimpleSerialization(enum.Enum):
    """Which Simple-API serialization nab asks an index for."""

    NEGOTIATE = "negotiate"
    JSON = "json"
    HTML = "html"

    def mismatch_error(
        self,
        index_url: str,
        package: str,
        content_type: str | None,
        *,
        served_html: bool,
    ) -> MalformedSimpleResponseError:
        """Explain how to fix an index pin that disagrees with its response."""
        served = (
            f"Content-Type {content_type!r}"
            if content_type is not None
            else "no Content-Type"
        )
        instead = (
            f" set serialization = {SimpleSerialization.HTML.value!r},"
            if served_html
            else ""
        )
        report = DiagnosticMessage(
            f"{index_url} served {package!r} with {served}, but this index is "
            f"pinned to serialization = {self.value!r}.",
            suggestions=(
                Suggestion(
                    f"drop the pin,{instead} or set url to an endpoint that serves "
                    f"{self.value}."
                ),
            ),
        )
        return MalformedSimpleResponseError(report)


class IndexConfig(HashableRecord):
    """Declares one index in the ordered list of indexes.

    ``name`` is the index identifier used by overrides and lockfile
    output.  ``url`` is the Simple API root (HTTPS or ``file://``).
    Order is significant: callers walk the list left-to-right and
    presence-based first-index applies.  ``serialization`` pins which
    Simple-API serialization this index is asked for and read as.
    """

    __slots__ = __match_args__ = ("name", "url", "serialization")

    name: Final[str]
    url: Final[str]
    serialization: Final[SimpleSerialization]

    def __init__(
        self,
        name: str,
        url: str,
        serialization: SimpleSerialization = SimpleSerialization.NEGOTIATE,
    ) -> None:
        """Name an index and select its Simple API representation."""
        self.name = name
        self.url = url
        self.serialization = serialization


# The index a run uses when nothing declares one.
DEFAULT_INDEX_NAME = "pypi"
DEFAULT_INDEX_URL = "https://pypi.org/simple/"
