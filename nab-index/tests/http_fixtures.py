"""Script HTTP responses for index and cache tests."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping

from nab_index.errors import HttpError


class Response:
    """Serve bytes with a status, headers and an optional redirect URL."""

    def __init__(
        self,
        body: bytes,
        status: int = 200,
        headers: Mapping[str, str] | None = None,
        url: str = "",
    ) -> None:
        self.content = body
        self.status_code = status
        self.headers = headers or {}
        self.url = url

    @property
    def text(self) -> str:
        return self.content.decode()

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            msg = f"status {self.status_code}"
            raise HttpError(msg)


class QueueTransport:
    """Record requests and supply one response per request, in order."""

    def __init__(self, responses: Iterable[Response] = ()) -> None:
        self._responses = deque(responses)
        self.closes = 0
        self.calls: list[tuple[str, dict[str, str] | None]] = []

    async def get(self, url: str, *, headers: dict[str, str] | None = None) -> Response:
        self.calls.append((url, headers))
        if not self._responses:
            msg = f"unexpected request to {url}"
            raise AssertionError(msg)

        response = self._responses.popleft()
        # An explicit URL represents a redirect and determines the base for links.
        if not response.url:
            response.url = url
        return response

    async def aclose(self) -> None:
        self.closes += 1
