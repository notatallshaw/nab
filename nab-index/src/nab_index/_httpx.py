"""Buffered requests and retries shared by the two HTTPX adapters."""

from __future__ import annotations

__lazy_modules__ = (
    "asyncio",
    "nab_index.retry",
    "nab_index.retry_limits",
    "nab_index.transport",
)

import asyncio
from typing import TYPE_CHECKING

from .retry import is_certificate_error, next_delay
from .retry_limits import MAX_RETRIES, RETRY_STATUSES
from .transport import (
    ContentDecodingError,
    HttpError,
    accepts_gzip,
    decode_body,
    merge_request_headers,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    import httpx
    import httpx2


async def get_with_retries(
    request_client: Callable[[], httpx.AsyncClient | httpx2.AsyncClient],
    url: str,
    *,
    headers: dict[str, str] | None,
    request_error: type[Exception],
    terminal_errors: tuple[type[Exception], ...],
) -> tuple[httpx.Response | httpx2.Response, bytes]:
    """Buffer a GET and retry transient failures within a shared budget."""
    request_headers = merge_request_headers(headers)
    decode = accepts_gzip(request_headers)
    failures = 0

    while True:
        try:
            client = request_client()
            async with client.stream("GET", url, headers=request_headers) as response:
                raw = b"".join([part async for part in response.aiter_raw()])
                content = (
                    decode_body(raw, response.headers.get("Content-Encoding"))
                    if decode
                    else raw
                )
        except terminal_errors as exc:
            msg = f"GET {url} failed: {exc}"
            raise HttpError(msg) from exc
        except (request_error, ContentDecodingError) as exc:
            failures += 1
            if is_certificate_error(exc) or failures > MAX_RETRIES:
                msg = f"GET {url} failed: {exc}"
                raise HttpError(msg) from exc

            delay = next_delay(failures)
        except Exception as exc:
            # Invalid URLs and IDNA errors can escape the HTTP error hierarchy.
            msg = f"GET {url} failed: {exc}"
            raise HttpError(msg) from exc
        else:
            # An exhausted status retry returns the response the index served.
            if response.status_code not in RETRY_STATUSES or failures >= MAX_RETRIES:
                return response, content

            failures += 1
            delay = next_delay(failures, response.headers.get("Retry-After"))

        await asyncio.sleep(delay)
