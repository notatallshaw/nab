"""Parse distribution records and availability from Simple API JSON."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_index.simple._filenames",
    "nab_index.simple._links",
    "nab_index.simple._repository_version",
    "nab_index.simple._response",
    "nab_provider.index.files",
    "packaging.utils",
    "sys",
)

import sys
from typing import TYPE_CHECKING

from packaging.utils import canonicalize_name

from nab_provider.index.files import (
    SdistFile,
    WheelFile,
    defer_hashes,
    rehydrated_wheel,
)
from nab_provider.index.listing import ListingDiagnostics, ListingResult

from ._filenames import is_readable_filename, parse_sdist_filename, parse_wheel_filename
from ._links import listing_base_url, resolve_file_url
from ._repository_version import check_repository_version
from ._response import decode_listing_json, malformed_listing_error

if TYPE_CHECKING:
    from collections.abc import Iterator

    from packaging.utils import NormalizedName

    from nab_provider.index.json_values import JsonValue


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

    :func:`parse_files` drops such an entry, so a page offering only
    these parses to no files at all.  ``index_url``, ``package`` and
    ``page_url`` fix the base a relative entry resolves against.
    """
    base_url = listing_base_url(index_url, package, page_url)
    return any(
        resolve_file_url(raw_url, base_url) is None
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


def parse_listing_bytes(
    body: bytes, index_url: str, package: str, *, page_url: str
) -> ListingResult:
    """Decode a served project page and capture its file availability."""
    data = decode_listing_json(body, index_url, package)
    return parse_listing(data, index_url, package, page_url=page_url)


def parse_listing(
    data: JsonValue, index_url: str, package: str, *, page_url: str | None = None
) -> ListingResult:
    """Parse a decoded listing body, recording what nab could not read in it.

    ``page_url`` is the URL the body was served from, which its relative
    entries resolve against.
    """
    files = parse_files(data, index_url, package, page_url=page_url)
    if files:
        # An ordinary retained file rules out a fully withdrawn page.
        all_yanked = bool(files[0].yanked) and holds_only_yanked(data)
        return ListingResult(files, ListingDiagnostics(all_yanked=all_yanked))

    diagnostics = ListingDiagnostics(
        unreadable_only=holds_unreadable_format(data),
        unreachable_only=holds_unreachable_link(
            data, index_url, package, page_url=page_url
        ),
        all_yanked=holds_only_yanked(data),
        no_usable_file=holds_named_files(data),
    )
    return ListingResult(files, diagnostics)


def parse_files(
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

    Skip entries with a missing filename or unusable URL so other files on the
    page remain available. An invalid body raises
    :class:`~nab_provider.errors.MalformedSimpleResponseError` and stops routing.
    An empty listing lets the router proceed to the next index.
    """
    expected = canonicalize_name(package)
    base_url = listing_base_url(index_url, package, page_url)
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
    from nab_provider.yanked.files import append_yanked_file  # noqa: PLC0415

    return append_yanked_file(
        files, file, reason=reason if isinstance(reason, str) else True
    )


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
    :func:`parse_files`).
    """
    file_url = resolve_file_url(raw_url, base_url)
    if file_url is None:
        return None

    # A JSON boolean must not supply an integer size even though bool subclasses int.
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
