"""HTTP response fixtures for tests that provide their own network transport."""

from __future__ import annotations

import json
from http import HTTPStatus
from typing import TYPE_CHECKING

from nab_provider.errors import HttpError

if TYPE_CHECKING:
    from nab_index.http.transport import JsonValue


class FixtureResponse:
    """A response with the status, headers and buffered body supplied by a test."""

    def __init__(
        self, status: int, headers: dict[str, str], content: bytes, url: str
    ) -> None:
        """Use the final response URL supplied by the transport fixture."""
        self.status_code = status
        self.headers = headers
        self.content = content
        self.url = url

    @property
    def text(self) -> str:
        """Decode the buffered body as UTF-8."""
        return self.content.decode("utf-8")

    def json(self) -> JsonValue:
        """Decode the buffered body as JSON."""
        value: JsonValue = json.loads(self.content)
        return value

    def raise_for_status(self) -> None:
        """Surface an error status through the fetch port's exception type."""
        if self.status_code >= HTTPStatus.BAD_REQUEST:
            msg = f"HTTP {self.status_code}"
            raise HttpError(msg)
