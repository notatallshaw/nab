"""Shared fixtures for the Nab test suites."""

from __future__ import annotations

import sys


def get_int_max_str_digits() -> int:
    """Read the integer conversion limit, with zero on older Python builds."""
    get_limit = getattr(sys, "get_int_max_str_digits", None)
    return 0 if get_limit is None else get_limit()
