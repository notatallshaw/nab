"""Request headers, response decoding and HTTP failure reporting."""

from __future__ import annotations

__lazy_modules__ = (
    "gzip",
    "nab_index.http._retry_limits",
    "nab_index.urls",
    "nab_provider.errors",
    "zlib",
)

import gzip
import zlib
from typing import TYPE_CHECKING, Final

from nab_provider.errors import HttpError, UnserveableUrlError

from .._version import __version__
from ..urls import url_for_diagnostic
from ._retry_limits import RETRY_STATUSES

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "DEFAULT_HEADERS",
    "USER_AGENT",
    "ContentDecodingError",
    "accepts_gzip",
    "decode_body",
    "merge_request_headers",
    "raise_for_error_status",
    "request_failure",
]


# The name PyPI's API guidelines ask a client to send.
USER_AGENT: Final[str] = f"nab-index/{__version__}"

# Sent on every request unless the caller overrides an entry.
DEFAULT_HEADERS: Final[dict[str, str]] = {
    "Accept-Encoding": "gzip",
    "User-Agent": USER_AGENT,
}

_HTTP_BAD_REQUEST: Final = 400
_HTTP_SERVER_ERROR: Final = 500

# RFC 9110 8.4.1.3: "x-gzip" is the same coding as "gzip".
_GZIP_CODINGS: Final[frozenset[str]] = frozenset({"gzip", "x-gzip"})


class ContentDecodingError(Exception):
    """A response body did not decode as its Content-Encoding promised."""


def merge_request_headers(overrides: Mapping[str, str] | None) -> dict[str, str]:
    """Merge HTTP fields case-insensitively, keeping each caller-supplied name."""
    if not overrides:
        return dict(DEFAULT_HEADERS)

    fields = {name.lower(): (name, value) for name, value in DEFAULT_HEADERS.items()}
    for name, value in overrides.items():
        fields[name.lower()] = (name, value)
    return dict(fields.values())


def _quality(params: str) -> float:
    """Return an Accept-Encoding entry's ``q`` value, 1.0 when it carries none.

    A ``q`` that does not parse reads as a refusal.
    """
    for param in params.split(";"):
        key, _, value = param.partition("=")
        if key.strip().lower() == "q":
            try:
                return float(value)
            except ValueError:
                return 0.0
    return 1.0


def accepts_gzip(request_headers: Mapping[str, str]) -> bool:
    """Whether ``request_headers`` asked the server for gzip.

    A static file server derives Content-Encoding from the filename, so it
    serves a ``.tar.gz`` as its own untouched bytes under
    ``Content-Encoding: gzip``. Decoding that yields a bare tar, which no
    published digest covers, so only a coding the request asked for may be
    undone.
    """
    folded = {name.lower(): value for name, value in request_headers.items()}
    gzip_listed = False
    wildcard_allowed = False
    for entry in folded.get("accept-encoding", "").split(","):
        name, _, params = entry.partition(";")
        coding = name.strip().lower()
        if coding in _GZIP_CODINGS:
            gzip_listed = True
            if _quality(params) > 0:
                return True
        elif coding == "*" and _quality(params) > 0:
            wildcard_allowed = True

    # An explicit refusal overrides the wildcard in either order (RFC 9110 §12.5.3).
    return wildcard_allowed and not gzip_listed


def decode_body(body: bytes, content_encoding: str | None) -> bytes:
    """Return ``body`` decoded per ``content_encoding``.

    Transports fetch bodies undecoded and decode them here: the HTTP
    libraries' own gzip decoders accept a stream cut before its trailer
    and hand back a silent prefix under a 200, while :func:`gzip.decompress`
    checks the trailer (CRC and length) and turns the truncation into
    :class:`ContentDecodingError`.

    Only gzip is handled, the one coding the transports advertise; any
    other coding passes through untouched. An empty body also passes
    through: a bodiless response (a 304) may still carry the
    representation's Content-Encoding.
    """
    if not body or content_encoding is None:
        return body
    if content_encoding.strip().lower() not in _GZIP_CODINGS:
        return body

    try:
        return gzip.decompress(body)
    except (EOFError, zlib.error, gzip.BadGzipFile) as exc:
        msg = f"gzip response body is truncated or corrupt: {exc}"
        raise ContentDecodingError(msg) from exc


def raise_for_error_status(status: int, url: str) -> None:
    """Raise :class:`HttpError` for a 4xx/5xx ``status``.

    A 4xx response outside the retry policy raises :class:`UnserveableUrlError`
    so callers can distinguish a terminal refusal from an exhausted retry.
    """
    if status < _HTTP_BAD_REQUEST:
        return

    msg = f"HTTP {status} for {url_for_diagnostic(url)}"
    if status < _HTTP_SERVER_ERROR and status not in RETRY_STATUSES:
        raise UnserveableUrlError(msg)

    raise HttpError(msg)


def request_failure(url: str, cause: Exception) -> HttpError:
    """Report a failed GET without credentials from the requested URL."""
    display_url = url_for_diagnostic(url)
    detail = str(cause)

    # Some backends repeat the requested URL in the exception detail.
    if url and display_url != url:
        detail = detail.replace(url, display_url)

    return HttpError(f"GET {display_url} failed: {detail}")
