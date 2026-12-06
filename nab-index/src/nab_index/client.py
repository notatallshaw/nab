"""PyPI Simple API client using PEP 691 JSON and PEP 658/714 metadata.

Fetches package listings and wheel/sdist metadata from PyPI. An index that
answers with the PEP 503 HTML serialization instead is read through
:mod:`nab_index._pep503`. Transport-agnostic: any async HTTP client
implementing the :class:`AsyncHttpTransport` protocol can be used.
"""

from __future__ import annotations

__lazy_modules__ = (
    "nab_index._filenames",
    "nab_index._json_decode",
    "nab_index._pep503",
    "nab_index._repository_version",
    "nab_index._simple_media",
    "nab_index.http.transport",
    "nab_index.urls",
    "nab_provider.errors",
    "nab_provider.records",
    "nab_provider.serialization",
    "packaging.utils",
    "sys",
    "urllib.parse",
)

import re
import sys
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

from packaging.utils import canonicalize_name

from nab_provider.errors import MalformedSimpleResponseError
from nab_provider.records import (
    SdistFile,
    WheelFile,
    defer_hashes,
    rehydrated_wheel,
)
from nab_provider.serialization import SimpleSerialization

from ._filenames import (
    is_readable_filename,
    parse_sdist_filename,
    parse_wheel_filename,
    zip_sdist_version,
)
from ._json_decode import decode_json
from ._pep503 import json_listing
from ._repository_version import check_repository_version
from ._simple_media import is_html_listing, simple_accept_header
from ._urljoin import join_url
from .http.transport import IDENTITY_HEADERS, raise_unless_ok
from .urls import url_for_diagnostic

if TYPE_CHECKING:
    from collections.abc import Iterator

    from packaging.utils import NormalizedName
    from typing_extensions import Self

    from ._json_decode import JsonValue
    from .http.transport import AsyncHttpTransport, HttpResponse

__all__ = [
    "DEFAULT_INDEX",
    "AsyncSimpleClient",
    "SdistFile",
    "WheelFile",
    "holds_named_files",
    "holds_unreachable_link",
    "holds_unreadable_format",
    "is_readable_filename",
    "malformed_listing_error",
    "zip_sdist_version",
    "zip_sdist_versions",
]

# The pre-PEP 714 key.  PEP 714 defines no ``data-`` prefixed JSON key,
# so it is never read.
_LEGACY_METADATA_KEY = "dist-info-metadata"


def _listed_entries(data: JsonValue) -> Iterator[dict[str, JsonValue]]:
    """Yield the unyanked file entries a Simple-API body offers.

    A body that is not a list of file entries yields nothing.
    """
    if not isinstance(data, dict):
        return
    raw_files = data.get("files")
    if not isinstance(raw_files, list):
        return

    for file_info in raw_files:
        if isinstance(file_info, dict) and not file_info.get("yanked"):
            yield file_info


def _listed_filenames(data: JsonValue) -> Iterator[str]:
    """Yield the unyanked filenames a Simple-API body offers."""
    for file_info in _listed_entries(data):
        filename = file_info.get("filename")
        if isinstance(filename, str):
            yield filename


def holds_named_files(data: JsonValue) -> bool:
    """Whether a Simple-API body names at least one unyanked file."""
    return next(_listed_filenames(data), None) is not None


def holds_unreachable_link(
    data: JsonValue, index_url: str, package: str, *, page_url: str | None = None
) -> bool:
    """Whether a Simple-API body offers a file behind a URL nab cannot use.

    :func:`_parse_files` drops such an entry, so a page offering only
    these parses to no files at all.  ``index_url``, ``package`` and
    ``page_url`` fix the base a relative entry resolves against.
    """
    base_url = _listing_base_url(index_url, package, page_url)
    return any(
        _resolve_file_url(raw_url, base_url) is None
        for file_info in _listed_entries(data)
        if isinstance(file_info.get("filename"), str)
        and isinstance(raw_url := file_info.get("url"), str)
    )


def holds_unreadable_format(data: JsonValue) -> bool:
    """Whether a Simple-API body offers a file nab cannot read.

    Wheels and ``.tar.gz`` or ``.zip`` sdists are readable; formats such as
    ``.exe`` installers are not.
    """
    return any(
        not is_readable_filename(filename) for filename in _listed_filenames(data)
    )


def zip_sdist_versions(data: JsonValue, package: str) -> frozenset[str]:
    """Versions of ``package`` a Simple-API body offers as ``.zip`` sdists.

    This includes files a listing parser drops for another reason, such as
    an unreachable URL.
    """
    canonical = canonicalize_name(package)
    return frozenset(
        version
        for filename in _listed_filenames(data)
        if (version := zip_sdist_version(filename, canonical)) is not None
    )


def holds_only_yanked(data: JsonValue) -> bool:
    """Whether a Simple-API body served file entries and yanked every one.

    Check the raw entries because the parser can discard a live file whose
    format it cannot read.
    """
    if not isinstance(data, dict):
        return False
    raw_files = data.get("files")
    if not isinstance(raw_files, list):
        return False

    saw_entry = False
    for entry in raw_files:
        if not isinstance(entry, dict):
            continue
        if not entry.get("yanked"):
            return False
        saw_entry = True
    return saw_entry


_HTTP_NOT_FOUND = 404

DEFAULT_INDEX = "https://pypi.org/simple/"


# RFC 9112 5.2: a receiver replaces a line fold with a space before reading the
# field value. h11 does it for httpx; http.client, which urllib3 uses, does not.
_OBS_FOLD = re.compile(r"[\r\n]+[ \t]+")


# RFC 9110 5.3: repeated field lines combine into one comma-separated value only
# where the field is defined as a list. Cache-Control is the only such field read
# here.
_LIST_VALUED_FIELDS = frozenset({"cache-control"})


def _header(response: HttpResponse, key: str) -> str | None:
    """Case-insensitive header lookup, returning an unfolded field value.

    Repeated lines of a list-valued field are joined in order; for any other
    field the first line is the value.

    The :class:`HttpResponse` Protocol only promises a plain
    :class:`Mapping`. Both real transports (httpx, urllib3) return
    case-insensitive header containers, but we don't rely on
    that here so a plain-dict fake also works.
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


def _listing_body(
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
    content_type = _header(response, "content-type")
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


class AsyncSimpleClient:
    """Async PyPI Simple API client.

    Uses an :class:`AsyncHttpTransport` for HTTP, so any async HTTP
    library can be plugged in.
    """

    def __init__(
        self,
        transport: AsyncHttpTransport,
        index_url: str = DEFAULT_INDEX,
    ) -> None:
        """Create a client with the given async HTTP transport."""
        self._transport = transport
        self._index_url = index_url.rstrip("/") + "/"

    async def aclose(self) -> None:
        """Close the underlying transport."""
        await self._transport.aclose()

    async def __aenter__(self) -> Self:
        """Enter the async context manager."""
        return self

    async def __aexit__(self, *args: object) -> None:
        """Exit the async context manager and close the transport."""
        await self.aclose()

    async def get_files(self, package: str) -> list[WheelFile | SdistFile]:
        """Fetch all distribution files for a package.

        A body that will not decode becomes a
        :class:`MalformedSimpleResponseError`, not a raw decode error.
        """
        url = f"{self._index_url}{canonicalize_name(package)}/"
        accept = simple_accept_header(SimpleSerialization.NEGOTIATE)
        response = await self._transport.get(url, headers={"Accept": accept})
        if response.status_code == _HTTP_NOT_FOUND:
            return []
        raise_unless_ok(response, url)
        body = _listing_body(
            response, self._index_url, package, SimpleSerialization.NEGOTIATE
        )

        try:
            data = decode_json(body)
        except ValueError as exc:
            raise malformed_listing_error(
                self._index_url, package, f"body is {exc}"
            ) from exc
        return _parse_files(data, self._index_url, package, page_url=response.url)

    async def get_metadata_text(self, metadata_url: str) -> str:
        """Fetch metadata text from a known PEP 658/714 metadata URL."""
        response = await self._transport.get(metadata_url)
        raise_unless_ok(response, metadata_url)
        return response.text

    async def download(self, url: str) -> bytes:
        """Fetch a distribution artefact (wheel or sdist) as raw bytes."""
        response = await self._transport.get(url, headers=IDENTITY_HEADERS)
        raise_unless_ok(response, url)
        return response.content


def _parse_files(
    data: JsonValue, index_url: str, package: str, *, page_url: str | None = None
) -> list[WheelFile | SdistFile]:
    """Parse distribution files from a Simple API JSON response.

    ``package`` is the package the index was queried for; files whose
    parsed canonical name does not match are dropped.  PyPI hosts a
    handful of legacy sdists with embedded build tags
    (``cffi-1.0.2-2.tar.gz`` and similar) that :func:`parse_sdist_filename`
    interprets as a different project (``cffi-1-0-2`` at version ``2``).
    Without the name check those leak into the listing as a phantom
    version, and show up in the resolved lockfile as ``cffi==2``.

    ``page_url`` is the URL the project page was retrieved from, the base a
    relative entry resolves against. ``None`` falls back to the page URL
    built from ``index_url`` and ``package``.

    Yanked files retain their withdrawal state and optional reason.

    A single malformed *entry* (non-dict, missing string ``filename`` /
    ``url``, or a ``url`` that cannot be used) is skipped so the usable
    entries in the same listing are kept.  A malformed *body* (not a JSON
    object, or a ``files`` value that is not a list) is a broken response,
    not an empty one, so it raises :class:`MalformedSimpleResponseError`
    rather than returning no files: an empty result means "package absent"
    to the multi-index router, which would otherwise fall through to a
    lower-priority index and risk pinning a different version.
    """
    expected = canonicalize_name(package)
    base_url = _listing_base_url(index_url, package, page_url)
    files: list[WheelFile | SdistFile] = []
    if not isinstance(data, dict):
        raise malformed_listing_error(
            index_url, package, f"body is {type(data).__name__}, expected a JSON object"
        )

    meta = data.get("meta")
    if isinstance(meta, dict):
        check_repository_version(meta.get("api-version"), base_url)

    raw_files = data.get("files")
    if not isinstance(raw_files, list):
        raise malformed_listing_error(
            index_url,
            package,
            f"'files' is {type(raw_files).__name__}, expected a list",
        )

    for file_info in raw_files:
        if not isinstance(file_info, dict):
            continue
        filename = file_info.get("filename")
        raw_url = file_info.get("url")
        if not isinstance(filename, str) or not isinstance(raw_url, str):
            continue
        parsed = _parse_file_entry(file_info, filename, raw_url, base_url, expected)
        if parsed is None:
            continue

        # PEP 592: ``true`` or a non-empty reason string means yanked.
        reason = file_info.get("yanked")
        if reason:
            files = _with_yanked_file(files, parsed, reason)
        else:
            files.append(parsed)

    return files


def _with_yanked_file(
    files: list[WheelFile | SdistFile],
    file: WheelFile | SdistFile,
    reason: object,
) -> list[WheelFile | SdistFile]:
    """Retain a withdrawn file without adding storage to ordinary records."""
    # Load withdrawal record classes only when the page contains a yank.
    from nab_provider.yanking import append_yanked_file  # noqa: PLC0415

    return append_yanked_file(
        files, file, reason=reason if isinstance(reason, str) else True
    )


def _listing_base_url(index_url: str, package: str, page_url: str | None) -> str:
    """Return the URL a listing's relative entries resolve against.

    PEP 691: that is the package page, not the index root.
    """
    return page_url if page_url is not None else f"{index_url}{package}/"


def _normalized_url(url: str) -> str:
    """Return ``urlunsplit(urlsplit(url))``, skipping a rebuild that returns ``url``.

    The parse still runs on every URL, so a malformed authority raises the
    same ``ValueError`` as the round trip.  A nonempty netloc reassembles
    as ``[scheme:]//netloc`` plus the remaining parts; when those parts and
    their separators add back up to ``len(url)``, the parse stripped no
    character and dropped no empty ``?``/``#`` marker, leaving an
    upper-cased scheme as the one length-preserving rewrite to rule out.
    """
    parts = urlsplit(url)
    scheme, netloc, path, query, fragment = parts
    if netloc:
        rebuilt_len = len(scheme) + len(netloc) + len(path) + 2
        if scheme:
            rebuilt_len += 1
        if query:
            rebuilt_len += 1 + len(query)
        if fragment:
            rebuilt_len += 1 + len(fragment)
        if rebuilt_len == len(url) and url.startswith(scheme):
            return url
    return urlunsplit(parts)


def _normalized_ascii_http_url(url: str) -> bool:
    """Recognize HTTP URLs whose split round trip cannot change them."""
    if type(url) is not str or not url.isascii():
        return False

    if url.startswith("https://"):
        authority_start = len("https://")
    elif url.startswith("http://"):
        authority_start = len("http://")
    else:
        return False

    return (
        len(url) > authority_start
        and url[authority_start] not in "/?#"
        and "[" not in url
        and "]" not in url
        and "\t" not in url
        and "\r" not in url
        and "\n" not in url
        and not url.endswith(("?", "#"))
        and "?#" not in url
    )


def _resolve_file_url(raw_url: str, base_url: str) -> str | None:
    """Return the entry's absolute URL, or None when it is not usable.

    PEP 691 allows a relative ``url``, which resolves against the package
    page.  ``urlsplit`` rejects a netloc it cannot parse, such as an
    unbalanced bracket in an IPv6 host, and ``encode`` rejects a string
    with no UTF-8 form, such as one holding an unpaired surrogate; both
    signal it with a ``ValueError``.

    ``urlsplit`` deletes a tab, CR or LF anywhere in a URL, so the split
    round trip stores the URL a later parse of the record would yield.
    """
    if _normalized_ascii_http_url(raw_url):
        return raw_url
    try:
        # urljoin resolves a same-scheme URL against the base, which would
        # hand ``https:///pkg.whl`` the base's authority.
        absolute = (
            raw_url
            if raw_url.startswith(("https://", "http://"))
            else join_url(base_url, raw_url)
        )
        file_url = _normalized_url(absolute)

        # Encode only to reject a string with no UTF-8 form.
        file_url.encode()
    except ValueError:
        return None

    return file_url


def _parse_file_entry(
    file_info: dict[str, JsonValue],
    filename: str,
    raw_url: str,
    base_url: str,
    expected: NormalizedName,
) -> WheelFile | SdistFile | None:
    """Build a file record from a validated PEP 691 entry, or None to drop it.

    ``filename`` and ``raw_url`` are the entry's already-validated string
    fields.  ``expected`` is the queried package's canonical name; files
    whose parsed name differs, whose filename packaging does not
    recognise, or whose URL cannot be used are dropped (see
    :func:`_parse_files`).
    """
    file_url = _resolve_file_url(raw_url, base_url)
    if file_url is None:
        return None

    # bool is an int subclass, so reject it explicitly rather than read True as 1.
    raw_size = file_info.get("size")
    size = (
        raw_size
        if isinstance(raw_size, int)
        and not isinstance(raw_size, bool)
        and raw_size >= 0
        else None
    )

    # Ignore non-string fields before they reach the specifier or date parser.
    # Intern Python specifiers because the same few strings recur on many files.
    raw_requires_python = file_info.get("requires-python")
    requires_python = (
        sys.intern(raw_requires_python)
        if isinstance(raw_requires_python, str)
        else None
    )
    raw_upload_time = file_info.get("upload-time")
    upload_time = raw_upload_time if isinstance(raw_upload_time, str) else None

    raw_hashes = file_info.get("hashes")

    wheel_parsed = parse_wheel_filename(filename)
    if wheel_parsed is not None:
        parsed_name, version = wheel_parsed
        if parsed_name != expected:
            return None

        # PEP 714: ``core-metadata`` wins when present, so ``false`` there
        # means no sidecar even if a stale legacy entry lingers.  Its value is
        # ``true`` or the digest table, and both promise ``<file>.metadata``.
        sidecar = (
            file_info["core-metadata"]
            if "core-metadata" in file_info
            else file_info.get(_LEGACY_METADATA_KEY)
        )

        # Leave deferred integrity slots unwritten instead of clearing defaults.
        return rehydrated_wheel(
            filename=filename,
            url=file_url,
            version=version,
            requires_python=requires_python,
            has_metadata=sidecar is True or isinstance(sidecar, dict),
            upload_time=upload_time,
            hashes=raw_hashes if isinstance(raw_hashes, dict) else (),
            size=size,
            metadata_hash=sidecar if isinstance(sidecar, dict) else None,
        )

    sdist_parsed = parse_sdist_filename(filename)
    if sdist_parsed is None:
        return None
    parsed_name, version = sdist_parsed
    if parsed_name != expected:
        return None

    sdist = SdistFile(
        filename=filename,
        url=file_url,
        version=version,
        requires_python=requires_python,
        upload_time=upload_time,
        size=size,
    )
    defer_hashes(sdist, raw_hashes)
    return sdist
