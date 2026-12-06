"""Simple API formats that an index configuration can request."""

from __future__ import annotations

__lazy_modules__ = ("nab_provider.errors", "nab_resolver.diagnostics")

import enum

from nab_resolver.diagnostics import DiagnosticMessage, Suggestion

from .errors import MalformedSimpleResponseError

__all__ = ["SimpleSerialization"]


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
