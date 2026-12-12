"""Interpret HTTP project-page responses before parsing distribution records."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_index._json_decode",
    "nab_index.simple._pep503",
    "nab_index.urls",
    "nab_provider.errors",
    "packaging.utils",
)

import re
from typing import TYPE_CHECKING

from packaging.utils import canonicalize_name

from nab_provider.errors import MalformedSimpleResponseError
from nab_provider.index.config import SimpleSerialization

from .._json_decode import decode_json
from ..urls import url_for_diagnostic
from ._pep503 import json_listing

if TYPE_CHECKING:
    from nab_provider.index.json_values import JsonValue

    from ..http.transport import HttpResponse

HTTP_NOT_FOUND = 404


def listing_url(index_url: str, package: str) -> str:
    """Return the Simple API project URL for a normalized index root."""
    return f"{index_url}{canonicalize_name(package)}/"


# Prefer JSON to HTML during negotiation. The HTML pin also accepts text/html,
# the PEP 691 alias for the original HTML media type.
_ACCEPT: dict[SimpleSerialization, str] = {
    SimpleSerialization.NEGOTIATE: (
        "application/vnd.pypi.simple.v1+json, "
        "application/vnd.pypi.simple.v1+html;q=0.2, "
        "text/html;q=0.01"
    ),
    SimpleSerialization.JSON: "application/vnd.pypi.simple.v1+json",
    SimpleSerialization.HTML: "application/vnd.pypi.simple.v1+html, text/html;q=0.01",
}


def simple_accept_header(serialization: SimpleSerialization) -> str:
    """Return the ``Accept`` header for a listing request under ``serialization``."""
    return _ACCEPT[serialization]


def is_html_listing(content_type: str | None) -> bool:
    """Return True when a Content-Type names an HTML Simple-API serialization.

    Covers :pep:`503`'s ``text/html`` and :pep:`691`'s
    ``application/vnd.pypi.simple.vN+html``.
    """
    if content_type is None:
        return False

    media_type = content_type.partition(";")[0].strip().lower()
    return media_type == "text/html" or media_type.endswith("+html")


# RFC 9112 5.2: a receiver replaces a line fold with a space before reading the
# field value. h11 does it for httpx; http.client, which urllib3 uses, does not.
_OBS_FOLD = re.compile(r"[\r\n]+[ \t]+")


# RFC 9110 5.3: repeated field lines combine into one comma-separated value only
# where the field is defined as a list. Cache-Control is the only such field read
# here.
_LIST_VALUED_FIELDS = frozenset({"cache-control"})


def header_value(response: HttpResponse, key: str) -> str | None:
    """Case-insensitive header lookup, returning an unfolded field value.

    Repeated lines of a list-valued field are joined in order; for any other
    field the first line is the value.

    A response can expose a plain mapping, so match field names case-insensitively.
    """
    headers = response.headers
    target = key.lower()
    lines = [value for name, value in headers.items() if name.lower() == target]
    if not lines:
        return None

    value = ", ".join(lines) if target in _LIST_VALUED_FIELDS else lines[0]
    return _OBS_FOLD.sub(" ", value)


def malformed_listing_error(
    index_url: str, package: str, detail: str
) -> MalformedSimpleResponseError:
    """Report a malformed listing without showing index URL credentials."""
    index = url_for_diagnostic(index_url)
    return MalformedSimpleResponseError(
        f"{index} served a malformed Simple-API response for {package!r}: {detail}"
    )


def listing_body(
    response: HttpResponse,
    index_url: str,
    package: str,
    serialization: SimpleSerialization,
) -> bytes:
    """Return a listing response's body as PEP 691 JSON bytes.

    The served Content-Type picks the decoder. An HTML page is re-serialized
    so the parser and the cache only ever see one shape; any other body is
    passed through untouched. A pinned index that answers in the other
    serialization raises instead.

    An HTML page's hrefs resolve against the URL that served the page, which
    is not the requested one when the index redirected.
    """
    body = response.content
    content_type = header_value(response, "content-type")
    is_html = is_html_listing(content_type)

    if serialization is not SimpleSerialization.NEGOTIATE and is_html != (
        serialization is SimpleSerialization.HTML
    ):
        raise serialization.mismatch_error(
            url_for_diagnostic(index_url), package, content_type, served_html=is_html
        )

    if not is_html:
        return body

    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise malformed_listing_error(
            index_url, package, "HTML body is not valid UTF-8"
        ) from exc

    try:
        return json_listing(text, response.url)
    except ValueError as exc:
        raise malformed_listing_error(index_url, package, str(exc)) from exc


def decode_listing_json(body: bytes, index_url: str, package: str) -> JsonValue:
    """Decode a project's response and report malformed JSON at the index boundary."""
    try:
        return decode_json(body)
    except ValueError as exc:
        raise malformed_listing_error(index_url, package, f"body is {exc}") from exc
