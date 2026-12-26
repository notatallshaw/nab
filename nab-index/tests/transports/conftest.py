"""Shared fixtures for the HTTP transports."""

from types import SimpleNamespace

import pytest

from nab_index.http import _httpx


@pytest.fixture
def httpx_delays(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record both HTTPX adapters' backoff without delaying the event loop."""
    delays: list[float] = []

    async def sleep(delay: float) -> None:
        delays.append(delay)

    # Keep the real asyncio.sleep available to the test runner.
    monkeypatch.setattr(_httpx, "asyncio", SimpleNamespace(sleep=sleep))
    return delays
