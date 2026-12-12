"""Backoff, Retry-After and certificate checks shared by index GETs."""

from __future__ import annotations

__lazy_modules__ = ("email.utils", "random", "ssl", "time")

import random
import ssl
import time
from email.utils import mktime_tz, parsedate_tz

__all__ = [
    "BACKOFF_FACTOR",
    "BACKOFF_JITTER",
    "is_certificate_error",
    "next_delay",
    "retry_after_seconds",
]

BACKOFF_FACTOR = 0.25

# Without a random spread, requests throttled together retry in lockstep and
# re-trigger the throttle.
BACKOFF_JITTER = 0.25

# Unbounded, a "Retry-After: 3600" would park the resolve for an hour.
_RETRY_AFTER_MAX_SECONDS = 10.0


def retry_after_seconds(value: str) -> float | None:
    """Bound a delay in seconds or an HTTP date, ignoring malformed headers."""
    seconds: float
    value = value.strip()

    try:
        if value.isascii() and value.isdigit():
            seconds = int(value)
        else:
            date = parsedate_tz(value)
            if date is None:
                return None

            seconds = max(0.0, mktime_tz(date) - time.time())
    except (ValueError, OverflowError):
        # Oversized integers and dates outside the calendar can fail conversion.
        return None

    return min(seconds, _RETRY_AFTER_MAX_SECONDS)


def is_certificate_error(error: BaseException | None) -> bool:
    """Recognize certificate verification failures through transport wrappers."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        if isinstance(error, ssl.SSLCertVerificationError):
            return True
        seen.add(id(error))
        error = error.__cause__ or error.__context__
    return False


def next_delay(failures: int, retry_after: str | None = None) -> float:
    """Seconds to wait after ``failures`` attempts, on urllib3's schedule."""
    if retry_after is not None:
        seconds = retry_after_seconds(retry_after)
        if seconds is not None:
            return seconds

    if failures <= 1:
        return 0.0

    # Annotated because typeshed types int ** int as Any: a negative exponent
    # yields a float.
    backoff: float = BACKOFF_FACTOR * 2 ** (failures - 1)
    return backoff + random.random() * BACKOFF_JITTER  # noqa: S311
