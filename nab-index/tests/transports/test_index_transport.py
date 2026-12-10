"""Tests for the index transport's default request headers."""

from __future__ import annotations

from importlib.metadata import version

from nab_index.http._wire import DEFAULT_HEADERS, USER_AGENT


def test_user_agent_names_nab_index_and_its_version() -> None:
    assert f"nab-index/{version('nab-index')}" == USER_AGENT


def test_default_headers_ask_for_gzip_and_name_nab_index() -> None:
    assert DEFAULT_HEADERS == {"Accept-Encoding": "gzip", "User-Agent": USER_AGENT}
