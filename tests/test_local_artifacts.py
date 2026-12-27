"""Test the archive bytes used by lock and cache fixtures."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from nab_test_support.archives import build_tarball, build_zip


@pytest.mark.parametrize("build", [build_tarball, build_zip])
def test_archive_identity_does_not_depend_on_the_clock(
    build: Callable[[list[tuple[str, bytes]]], bytes],
) -> None:
    members = [("demo-1/PKG-INFO", b"Name: demo\nVersion: 1\n")]

    with patch.object(
        time, "time", return_value=datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp()
    ):
        original = build(members)
    with patch.object(
        time, "time", return_value=datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp()
    ):
        later = build(members)
        changed = build([("demo-1/PKG-INFO", b"Name: other\n")])

    assert later == original
    assert changed != later
