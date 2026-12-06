"""Tests for urllib3 transport pooling and the default request headers."""

from __future__ import annotations

from importlib.metadata import version

from nab_index.http._wire import DEFAULT_HEADERS, USER_AGENT
from nab_index.http.urllib3 import Urllib3AsyncTransport
from nab_index.urllib3_async_transport import (
    Urllib3AsyncTransport as LegacyUrllib3AsyncTransport,
)


def test_pool_reused_within_thread() -> None:
    # The pool is created lazily on first use and cached per worker thread,
    # so a second call on the same thread returns the same PoolManager.
    transport = Urllib3AsyncTransport()
    first = transport._pool()
    second = transport._pool()
    assert first is second


def test_legacy_urllib3_import_resolves_to_the_same_adapter() -> None:
    assert LegacyUrllib3AsyncTransport is Urllib3AsyncTransport


def test_user_agent_names_nab_index_and_its_version() -> None:
    assert f"nab-index/{version('nab-index')}" == USER_AGENT


def test_default_headers_ask_for_gzip_and_name_nab_index() -> None:
    assert DEFAULT_HEADERS == {"Accept-Encoding": "gzip", "User-Agent": USER_AGENT}
