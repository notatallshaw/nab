"""Run asynchronous index tests on the transport backend used in production."""

import pytest


@pytest.fixture
def anyio_backend() -> str:
    """The index clients use asyncio tasks, locks and cancellation directly."""
    return "asyncio"
