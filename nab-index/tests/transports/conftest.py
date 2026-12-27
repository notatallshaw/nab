"""Shared fixtures for the HTTP transports."""

import time
from types import SimpleNamespace

import pytest
from urllib3.util import retry

from nab_index.http import _httpx, urllib3


@pytest.fixture
def httpx_delays(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record both HTTPX adapters' backoff without delaying the event loop."""
    delays: list[float] = []

    async def sleep(delay: float) -> None:
        delays.append(delay)

    # Keep the real asyncio.sleep available to the test runner.
    monkeypatch.setattr(_httpx, "asyncio", SimpleNamespace(sleep=sleep))
    return delays


@pytest.fixture
def urllib3_delays(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record retries for connection failures and truncated response bodies."""
    delays: list[float] = []
    # Patch only the retry code. The loopback server and runner need real sleeps.
    clock = SimpleNamespace(time=time.time, sleep=delays.append)
    monkeypatch.setattr(retry, "time", clock)
    monkeypatch.setattr(urllib3, "time", clock)
    return delays
