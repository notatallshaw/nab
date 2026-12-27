"""Script HTTP responses for index and cache tests."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace

from nab_index.errors import HttpError


@dataclass(frozen=True)
class Response:
    """Serve bytes with a status, headers and an optional redirect URL."""

    content: bytes
    status_code: int = 200
    headers: Mapping[str, str] = field(default_factory=dict)
    url: str = ""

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
        # Keep redirects, but bind a reusable response to each new request.
        return response if response.url else replace(response, url=url)

    async def aclose(self) -> None:
        self.closes += 1
