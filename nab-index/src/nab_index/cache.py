"""On-disk cache for nab-index.

Stores PEP 691 Simple API responses and PEP 658 wheel metadata as
checked records. Buffered atomic replacement avoids cache storage barriers;
a missing or damaged record is fetched again.
The cache is consulted by :class:`CachedAsyncSimpleClient`
before any HTTP transport call.

Current record files start with a format marker and SHA-256 checksum.
The payloads retain the formats below. Source trees are not wrapped.

Layout under ``root``:

    simple-v5/<index>[-<serialization>]/<package>.json    <- PEP 691 JSON body
    simple-v5/<index>[-<serialization>]/<package>.policy  <- {fetched_at, max_age,
                                                              etag, page_url,
                                                              body_digest}
    simple-parsed-v2/<index>[-<serialization>]/<package>.parsed  <- parsed blob
    simple-neg-v1/<index>[-<serialization>]/<package>.neg <- {fetched_at, max_age, etag}
    metadata-v2/<index>/<package>/<url digest>.metadata
    sdist-v3/<index>/<package>/<version>.record  <- pkg_info and pyproject,
                                                    length-prefixed UTF-8
    sdist-v1/<index>/<package>/<version>.json    <- the same pair, as JSON
    dependency-inputs-v1/<archive hash>/<file name digest>.json  <- declaration text

An index pinned to one serialization gets its own listings directory,
since a stored body records nothing about which serialization it came from.

Bump the bucket version when its stored records can no longer be reused.
Older listings and metadata are ignored. The previous binary ``sdist-v2``
and JSON ``sdist-v1`` records are carried forward when the current bucket
misses, since rebuilding them costs an archive download.

When the index serves PEP 503 HTML the stored body is nab's own rendering
of the page. A 304 revalidation keeps the old body, so changing that
rendering also needs the suffix bumped to reach warm caches.

A resolve also caches verified source trees and unpacked wheel files under this root:

    vcs-v1/vcs/<repo key>/<commit sha>/   <- shallow clone
    archive-v2/<archive digest>/          <- extracted archive
    build-wheels-unpacked-v1/<wheel digest>/  <- files verified against wheel RECORD
"""

from __future__ import annotations

__lazy_modules__ = (
    "hashlib",
    "json",
    "nab_index._json_decode",
    "nab_index.atomic",
    "nab_index.parsed_listing",
    "os",
    "pathlib",
    "shutil",
    "stat",
    "time",
)

import hashlib
import io
import json
import logging
import os
import shutil
import stat
import threading
import time
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol

from nab_candidates.records import HashableRecord
from nab_provider.serialization import SimpleSerialization
from nab_provider.value import replace

from . import dependency_input_cache
from ._json_decode import decode_json
from .atomic import atomic_write_chunks
from .parsed_listing import corruption_reason as _parsed_corruption
from .parsed_listing import parse_body_digest

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator, Mapping

logger = logging.getLogger(__name__)
_STORE_FAILURE_LOCK = threading.Lock()

__all__ = [
    "ARCHIVE_BUCKET",
    "UNPACKED_WHEEL_BUCKET",
    "VCS_BUCKET",
    "BuildWheelCache",
    "CacheBackend",
    "CachePolicy",
    "CacheReadEvidence",
    "LockResultCache",
    "NullCache",
    "OfflineError",
    "OnDiskCache",
    "capture_cache_reads",
    "invalidate_cache_reads",
    "is_recognized_bucket",
    "is_sendable_etag",
    "verify_cache_reads",
]


CACHE_VERSION_SIMPLE = "v5"
CACHE_VERSION_SIMPLE_PARSED = "v2"
CACHE_VERSION_SIMPLE_NEG = "v1"
CACHE_VERSION_METADATA = "v2"
CACHE_VERSION_BUILD_METADATA = "v1"
CACHE_VERSION_BUILD_WHEELS = "v1"
CACHE_VERSION_SDIST = "v3"
# Retired bucket of JSON sdist records, read when the current bucket misses
# and rewritten there, since rebuilding one costs an archive download.
_CACHE_VERSION_SDIST_JSON = "v1"
_CACHE_VERSION_SDIST_LEGACY_RECORD = "v2"
CACHE_VERSION_VCS = "v1"
CACHE_VERSION_ARCHIVE = "v2"
_LOCK_RESULTS_BUCKET = "lock-results-v1"

# Buckets of nab-written records. simple-neg-* is covered by the simple- prefix.
ENTRY_BUCKET_PREFIXES = ("simple-", "metadata-", "sdist-")

# These buckets contain files from source trees and wheels. Only the selected
# artifact supplies the metadata needed to validate its individual files.
VCS_BUCKET = f"vcs-{CACHE_VERSION_VCS}"
ARCHIVE_BUCKET = f"archive-{CACHE_VERSION_ARCHIVE}"
UNPACKED_WHEEL_BUCKET = "build-wheels-unpacked-v1"
SOURCE_BUCKETS = (VCS_BUCKET, ARCHIVE_BUCKET, UNPACKED_WHEEL_BUCKET)
_LEGACY_SOURCE_BUCKETS = ("vcs", "archive", "archive-v1")
_RECOGNIZED_SOURCE_BUCKETS = SOURCE_BUCKETS + _LEGACY_SOURCE_BUCKETS

DEFAULT_PYPI_URLS = frozenset(
    [
        "https://pypi.org/simple",
        "http://pypi.org/simple",
    ]
)


_CACHE_RECORD_MAGIC = b"nabcache1\x00"
# SHA-256 stores a 32-byte digest; this is the record format, not a size limit.
_CACHE_RECORD_HEADER_BYTES = len(_CACHE_RECORD_MAGIC) + 32
_CHECKED_RECORD_BUCKETS = frozenset(
    {
        f"simple-{CACHE_VERSION_SIMPLE}",
        f"simple-parsed-{CACHE_VERSION_SIMPLE_PARSED}",
        f"simple-neg-{CACHE_VERSION_SIMPLE_NEG}",
        f"metadata-{CACHE_VERSION_METADATA}",
        f"build-metadata-{CACHE_VERSION_BUILD_METADATA}",
        f"build-wheels-{CACHE_VERSION_BUILD_WHEELS}",
        f"sdist-{CACHE_VERSION_SDIST}",
        _LOCK_RESULTS_BUCKET,
    }
)


class CacheReadEvidence:
    """The checked records and missing paths read during a synchronous resolve."""

    def __init__(self, directory: Path) -> None:
        """Start a proof scoped to one cache directory."""
        self.directory = directory.absolute()
        self.records: dict[str, str | None] = {}
        self.reusable = True

    def record(self, path: str | Path, digest: str | None) -> None:
        """Remember the checked payload or absence of a record."""
        if not self.reusable:
            return

        try:
            relative = Path(path).absolute().relative_to(self.directory).as_posix()
        except ValueError:
            self.reusable = False
            return

        if self.records.setdefault(relative, digest) != digest:
            self.reusable = False


_cache_reads: ContextVar[CacheReadEvidence | None] = ContextVar(
    "cache_reads", default=None
)


@contextmanager
def capture_cache_reads(directory: Path) -> Generator[CacheReadEvidence, None, None]:
    """Observe checked records for the lifetime of a read-only resolve."""
    evidence = CacheReadEvidence(directory)
    token = _cache_reads.set(evidence)
    try:
        yield evidence
    finally:
        _cache_reads.reset(token)


def invalidate_cache_reads() -> None:
    """Decline capture once the solve performs work outside the verified reads."""
    evidence = _cache_reads.get()
    if evidence is not None:
        evidence.reusable = False


def _record_payload(header: bytes, data: bytes) -> bytes | None:
    """Validate a fixed cache header and its complete payload."""
    if len(header) != _CACHE_RECORD_HEADER_BYTES or not header.startswith(
        _CACHE_RECORD_MAGIC
    ):
        return None
    if hashlib.sha256(data).digest() != header[len(_CACHE_RECORD_MAGIC) :]:
        return None
    return data


def _checked_record(path: str | Path) -> tuple[bytes, bytes] | None:
    """Read checked payload bytes without copying them out of a larger buffer."""
    evidence = _cache_reads.get()
    try:
        with open(path, "rb", buffering=0) as handle:  # noqa: PTH123 - whole payload read
            header = handle.read(_CACHE_RECORD_HEADER_BYTES)
            data = handle.read()
    except FileNotFoundError:
        if evidence is not None:
            evidence.record(path, None)
        raise
    except OSError:
        if evidence is not None:
            evidence.reusable = False
        raise

    payload = _record_payload(header, data)
    if payload is None:
        if evidence is not None:
            evidence.reusable = False
        logger.warning(
            "Corrupt cache record %s: checksum invalid; treating as a miss", path
        )
        return None

    if evidence is not None:
        evidence.record(path, header[len(_CACHE_RECORD_MAGIC) :].hex())
    return payload, header


def _read_cache_record(
    path: str | Path, *, expected_digest: str | None = None
) -> bytes | None:
    """Return the checked payload if it also matches the requested digest."""
    result = _checked_record(path)
    if result is None:
        return None

    payload, header = result

    # Reuse the checked header for policy binding instead of hashing the body again.
    if (
        expected_digest is not None
        and header[len(_CACHE_RECORD_MAGIC) :].hex() != expected_digest
    ):
        return None
    return payload


def _atomic_write_record(path: Path, data: bytes) -> bytes:
    """Publish a checked cache record and return its SHA-256 bytes."""
    invalidate_cache_reads()
    checksum = hashlib.sha256(data).digest()
    chunks = (_CACHE_RECORD_MAGIC, checksum, data)
    try:
        atomic_write_chunks(path, chunks, sync=False)
    except FileNotFoundError:
        # Avoid a mkdir attempt for every record in the same directory.
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_chunks(path, chunks, sync=False)
    return checksum


class OfflineError(Exception):
    """Raised when offline mode is set and a needed entry is not cached."""


class CachePolicy(HashableRecord):
    """RFC 9111-style freshness policy for one Simple API entry.

    ``fetched_at`` is the start of the freshness window: when nab received the
    response, less any Age a relaying shared cache reported.

    ``etag`` is the entity tag to revalidate with. A tag nab cannot send back
    in a request header is dropped.

    ``page_url`` is the URL the stored body was retrieved from, the base its
    relative entries resolve against. It is ``None`` for the negative
    sentinel, which has no body, and for an entry cached without it.

    ``body_digest`` is the sha256 hex of the raw body this policy governs, and
    binds a parsed-listing blob to that body. It is ``None`` for an older
    policy or a bodyless negative entry. A stored value that is not 64 hex
    characters is dropped.
    """

    __slots__ = __match_args__ = (
        "fetched_at",
        "max_age",
        "etag",
        "page_url",
        "body_digest",
    )

    fetched_at: Final[int]
    max_age: Final[int]
    etag: Final[str | None]
    page_url: Final[str | None]
    body_digest: Final[str | None]

    def __init__(
        self,
        fetched_at: int,
        max_age: int,
        etag: str | None,
        page_url: str | None = None,
        body_digest: str | None = None,
    ) -> None:
        """Retain the freshness inputs and representation identity for one entry."""
        self.fetched_at = fetched_at
        self.max_age = max_age
        self.etag = etag
        self.page_url = page_url
        self.body_digest = body_digest

    def is_fresh(self, now: int | None = None) -> bool:
        """Return True if the entry is still within its freshness window."""
        current = int(time.time()) if now is None else now
        # A clock adjustment can put a persisted fetch time in the future.
        return 0 <= current - self.fetched_at < self.max_age


def _entry_mode(path: Path, on_error: Callable[[OSError], None] | None) -> int | None:
    """Inspect a cache entry without following links or hiding a failed stat."""
    try:
        return path.lstat().st_mode
    except OSError as exc:
        if on_error is not None:
            on_error(exc)
        return None


def _is_entry_bucket(name: str) -> bool:
    """Whether ``name`` is a bucket of records nab writes and parses."""
    return name in (
        dependency_input_cache.BUCKET,
        f"build-metadata-{CACHE_VERSION_BUILD_METADATA}",
        f"build-wheels-{CACHE_VERSION_BUILD_WHEELS}",
        _LOCK_RESULTS_BUCKET,
    ) or name.startswith(ENTRY_BUCKET_PREFIXES)


def is_recognized_bucket(name: str) -> bool:
    """Whether ``name`` is a bucket directory nab owns under a cache root."""
    return _is_entry_bucket(name) or name in _RECOGNIZED_SOURCE_BUCKETS


def _index_dirname(index_url: str) -> str:
    """Return a stable, filesystem-safe directory name for an index URL."""
    if index_url.rstrip("/") in DEFAULT_PYPI_URLS:
        return "pypi"
    return hashlib.sha256(index_url.encode("utf-8")).hexdigest()[:16]


def _require_single_segment(component: str) -> str:
    """Return ``component`` if it names exactly one path segment.

    Each cache key component becomes one file or directory name under
    the cache root, so it must be a single path segment. A value with
    an embedded separator expands to a nested path, and ``.`` or ``..``
    names a parent, so either would read or write a different file than
    the key describes and return the wrong cache entry.

    Separator syntax follows the running platform: on Windows a backslash
    separates segments and ``C:`` prefixes a drive, while POSIX reads both
    as ordinary filename characters.
    """
    # A string test, not path handling: Path.name would build a path object per call.
    basename = os.path.basename(component)  # noqa: PTH119
    if component in ("", ".", "..") or component != basename:
        msg = f"cache key component is not a single path segment: {component!r}"
        raise ValueError(msg)
    return component


def _add_owner_mode(path: Path, bits: int) -> None:
    """Add ``bits`` to ``path``'s mode, leaving a symlink untouched."""
    if path.is_symlink():
        return
    path.chmod(path.stat().st_mode | bits)


def _make_removable(root: Path) -> None:
    """Give the owner write on ``root`` and everything under it.

    A clone carries read-only packfiles and an extracted archive keeps
    the mode bits the archive declared, so either can leave a tree
    ``rmtree`` cannot take apart. Symlinks are skipped so no chmod lands
    outside the root.
    """
    _add_owner_mode(root, stat.S_IRWXU)

    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames:
            _add_owner_mode(Path(dirpath, name), stat.S_IRWXU)
        for name in filenames:
            _add_owner_mode(Path(dirpath, name), stat.S_IWUSR)


class _RecordStore:
    """Publish checksummed records and report the first write failure."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._store_failed = False

    def _store(self, path: Path, data: bytes) -> bytes | None:
        """Write ``data`` and return its stored checksum, or ``None`` on failure.

        Only the first failure warns.
        """
        try:
            return _atomic_write_record(path, data)
        except OSError as exc:
            with _STORE_FAILURE_LOCK:
                if self._store_failed:
                    return None
                self._store_failed = True
            logger.warning("cannot store cache entries under %s: %s", self._root, exc)
            return None


class LockResultCache(_RecordStore):
    """Store a completed lock and its evidence together as opaque bytes."""

    def __init__(self, root: Path, target: Path) -> None:
        """Bind one result slot to the intended output path."""
        super().__init__(root)
        key = hashlib.sha256(os.fsencode(target.absolute())).hexdigest()
        self._path = root / _LOCK_RESULTS_BUCKET / key

    def read(self) -> bytes | None:
        """Return a checked result, if available."""
        with suppress(OSError):
            return _read_cache_record(self._path)
        return None

    def write(self, value: bytes) -> None:
        """Replace the result with one atomic checked record."""
        self._store(self._path, value)


def _verify_opaque_record(path: Path) -> str | None:
    """Check a stored record without loading its opaque payload into memory."""
    checksum = hashlib.sha256()
    with path.open("rb") as record:
        header = record.read(_CACHE_RECORD_HEADER_BYTES)
        while chunk := record.read(io.DEFAULT_BUFFER_SIZE):
            checksum.update(chunk)

    if header != _CACHE_RECORD_MAGIC + checksum.digest():
        return "cache record checksum invalid"
    return None


class BuildWheelCache(_RecordStore):
    """Verified wheel downloads used to populate isolated build environments."""

    def _path(self, url: str) -> Path:
        key = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return (
            self._root / f"build-wheels-{CACHE_VERSION_BUILD_WHEELS}" / f"{key}.wheel"
        )

    def get(self, url: str, algorithm: str, digest: str) -> bytes | None:
        """Return the wheel only if it matches the current lock's published digest."""
        try:
            checked = _checked_record(self._path(url))
        except OSError:
            return None
        if checked is None:
            return None

        data, header = checked
        actual = (
            header[len(_CACHE_RECORD_MAGIC) :].hex()
            if algorithm == "sha256"
            else hashlib.new(algorithm, data).hexdigest()
        )
        return data if actual == digest else None

    def put(self, url: str, data: bytes) -> None:
        """Publish a downloaded wheel after the caller verifies its artifact hash."""
        self._store(self._path(url), data)


class OnDiskCache(_RecordStore):
    """File-per-key cache for Simple API and wheel metadata.

    Stores are best-effort: a write the filesystem refuses is dropped,
    just as an entry that cannot be read is a miss.
    :meth:`put_simple_parsed` raises instead.
    """

    def __init__(
        self,
        root: Path,
        index_url: str,
        *,
        serialization: SimpleSerialization = SimpleSerialization.NEGOTIATE,
    ) -> None:
        """Create a cache rooted at ``root`` for ``index_url``."""
        super().__init__(root)
        self._index = _index_dirname(index_url)
        simple_index = (
            self._index
            if serialization is SimpleSerialization.NEGOTIATE
            else f"{self._index}-{serialization.value}"
        )
        self._simple_dir = root / f"simple-{CACHE_VERSION_SIMPLE}" / simple_index
        self._parsed_dir = (
            root / f"simple-parsed-{CACHE_VERSION_SIMPLE_PARSED}" / simple_index
        )
        self._neg_dir = root / f"simple-neg-{CACHE_VERSION_SIMPLE_NEG}" / simple_index
        self._metadata_dir = root / f"metadata-{CACHE_VERSION_METADATA}" / self._index
        self._built_metadata_dir = (
            root / f"build-metadata-{CACHE_VERSION_BUILD_METADATA}" / self._index
        )
        self._sdist_dir = root / f"sdist-{CACHE_VERSION_SDIST}" / self._index
        self._sdist_json_dir = root / f"sdist-{_CACHE_VERSION_SDIST_JSON}" / self._index

    def _simple_paths(self, package: str) -> tuple[Path, Path]:
        segment = _require_single_segment(package)
        body = self._simple_dir / f"{segment}.json"
        policy = self._simple_dir / f"{segment}.policy"
        return (body, policy)

    def _parsed_path(self, package: str) -> Path:
        segment = _require_single_segment(package)
        return self._parsed_dir / f"{segment}.parsed"

    def _neg_path(self, package: str) -> Path:
        segment = _require_single_segment(package)
        return self._neg_dir / f"{segment}.neg"

    def _sdist_path(self, package: str, version: str) -> Path:
        package_segment = _require_single_segment(package)
        version_segment = _require_single_segment(version)
        return self._sdist_dir / package_segment / f"{version_segment}.record"

    def _sdist_json_path(self, package: str, version: str) -> Path:
        package_segment = _require_single_segment(package)
        version_segment = _require_single_segment(version)
        return self._sdist_json_dir / package_segment / f"{version_segment}.json"

    def _metadata_file(self, package: str, metadata_url: str) -> str:
        """Return the path of the file holding the sidecar at ``metadata_url``.

        :pep:`658` attaches a sidecar to one file, so the wheels of a version
        each have their own. The URL is digested to keep the key a single
        path segment whatever path shape the index serves.

        A string rather than a ``Path`` because the read side only opens it.
        """
        package_segment = _require_single_segment(package)
        digest = hashlib.sha256(metadata_url.encode("utf-8")).hexdigest()
        return os.path.join(  # noqa: PTH118
            str(self._metadata_dir), package_segment, f"{digest}.metadata"
        )

    def _metadata_path(self, package: str, metadata_url: str) -> Path:
        """Return :meth:`_metadata_file` as a ``Path``."""
        return Path(self._metadata_file(package, metadata_url))

    def get_simple(self, package: str) -> tuple[bytes, CachePolicy] | None:
        """Return ``(body_bytes, policy)`` if cached, else ``None``."""
        body_path, policy_path = self._simple_paths(package)
        try:
            policy_bytes = _read_cache_record(policy_path)
        except OSError:
            return None
        policy = _decode_policy(policy_bytes) if policy_bytes is not None else None

        # Keep corrupt-body reporting even when the policy cannot be decoded.
        try:
            body = _read_cache_record(
                body_path,
                expected_digest=policy.body_digest if policy is not None else None,
            )
        except OSError:
            return None
        if policy_bytes is None:
            return None
        if policy is None:
            logger.warning(
                "Corrupt cache policy %s: not decodable; treating as a miss",
                policy_path,
            )
            return None
        if body is None or policy.body_digest is None:
            return None
        return (body, policy)

    def put_simple(self, package: str, body: bytes, policy: CachePolicy) -> str | None:
        """Write the body and the policy sidecar; return the body's digest.

        The sidecar goes out only once the body has landed, so a dropped
        body write cannot stamp an older body with the new one's ETag and
        freshness window.  The sha256 of ``body`` is stamped into the stored
        policy, overriding any value the caller passed, and returned as the
        binding key for the parsed blob the caller writes next.  A write that
        did not land returns ``None``, so no parsed blob is ever bound to a
        body the store does not hold.
        """
        body_path, policy_path = self._simple_paths(package)
        checksum = self._store(body_path, body)
        if checksum is None:
            return None

        # The stored record already supplies this body's digest.
        digest = checksum.hex()
        policy_bytes = _encode_policy(replace(policy, body_digest=digest))
        if self._store(policy_path, policy_bytes) is None:
            return None
        return digest

    def refresh_simple_policy(self, package: str, policy: CachePolicy) -> None:
        """Replace the policy sidecar without touching the body.

        Called after a 304 Not Modified, where the cached body is still
        valid but the freshness window has slid forward.
        """
        _, policy_path = self._simple_paths(package)
        if policy.body_digest is None:
            previous = self.get_simple_policy(package)
            if previous is not None:
                policy = replace(policy, body_digest=previous.body_digest)
        self._store(policy_path, _encode_policy(policy))

    def get_simple_policy(self, package: str) -> CachePolicy | None:
        """Return the freshness policy for a cached Simple entry, without its body.

        The parsed-cache read path needs only the policy on a hit, so this reads
        the small sidecar without the body. A corrupt policy logs and misses,
        matching :meth:`get_simple`.
        """
        _, policy_path = self._simple_paths(package)
        try:
            policy_bytes = _read_cache_record(policy_path)
        except OSError:
            return None
        if policy_bytes is None:
            return None
        policy = _decode_policy(policy_bytes)
        if policy is None:
            logger.warning(
                "Corrupt cache policy %s: not decodable; treating as a miss",
                policy_path,
            )
        return policy

    def get_simple_parsed(self, package: str) -> bytes | None:
        """Return the opaque parsed-listing blob for ``package``, or ``None``.

        The blob is bytes to this layer; the record codec lives in
        ``parsed_listing``. An absent blob is a silent miss.
        """
        try:
            return _read_cache_record(self._parsed_path(package))
        except OSError:
            return None

    def get_parsed_source(self, package: str) -> tuple[bytes, str] | None:
        """Return the full parsed page and the checksum verified for these bytes."""
        try:
            checked = _checked_record(self._parsed_path(package))
        except OSError:
            return None
        if checked is None:
            return None

        data, header = checked
        return data, header[len(_CACHE_RECORD_MAGIC) :].hex()

    def get_file_filters(self, package: str) -> bytes | None:
        """Read one checked record of prepared candidate views."""
        try:
            return _read_cache_record(
                self._parsed_path(package).with_suffix(".filters")
            )
        except OSError:
            return None

    def put_file_filters(self, package: str, data: bytes) -> None:
        """Replace this package's derived views without changing its full page."""
        self._store(self._parsed_path(package).with_suffix(".filters"), data)

    def get_simple_parsed_size(self, package: str) -> int | None:
        """Return the stored parsed payload size in bytes, excluding its record header.

        A single ``stat`` on the same path :meth:`get_simple_parsed` reads, so a
        caller can size the blob before deciding whether to read and decode it.
        An absent blob is a silent miss.
        """
        try:
            return max(
                0,
                self._parsed_path(package).stat().st_size - _CACHE_RECORD_HEADER_BYTES,
            )
        except OSError:
            return None

    def put_simple_parsed(self, package: str, blob: bytes) -> None:
        """Write the opaque parsed-listing blob for ``package`` atomically.

        A refused write raises ``OSError``.
        """
        _atomic_write_record(self._parsed_path(package), blob)

    def get_metadata(self, package: str, metadata_url: str) -> str | None:
        """Return the cached sidecar text for ``metadata_url``, or ``None``.

        A present file that is not valid UTF-8 is a corrupt entry: logged
        and treated as a miss. An absent file is a silent miss.
        """
        path = self._metadata_file(package, metadata_url)
        return self._read_metadata_text(path)

    @staticmethod
    def _read_metadata_text(path: str | Path) -> str | None:
        try:
            raw = _read_cache_record(path)
        except OSError:
            return None
        if raw is None:
            return None
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            logger.warning(
                "Corrupt cached metadata %s: not valid UTF-8; treating as a miss",
                path,
            )
            return None

    def put_metadata(self, package: str, metadata_url: str, text: str) -> None:
        """Write the sidecar text served at ``metadata_url``. Immutable."""
        self._store(self._metadata_path(package, metadata_url), text.encode("utf-8"))

    def _built_metadata_path(self, package: str, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return (
            self._built_metadata_dir
            / _require_single_segment(package)
            / f"{digest}.metadata"
        )

    def get_built_metadata(self, package: str, key: str) -> str | None:
        """Read backend METADATA for a previously verified archive and build context."""
        return self._read_metadata_text(self._built_metadata_path(package, key))

    def put_built_metadata(self, package: str, key: str, text: str) -> None:
        """Store backend METADATA separately from index-provided wheel sidecars."""
        self._store(self._built_metadata_path(package, key), text.encode("utf-8"))

    def get_sdist_files(
        self, package: str, version: str
    ) -> tuple[str | None, str | None] | None:
        """Return the cached ``(pkg_info, pyproject_toml)`` pair, or ``None`` on miss.

        Written as one record, so a hit is always the complete pair. A hit
        whose ``pyproject_toml`` is ``None`` means the sdist ships no
        pyproject.toml, which is not the same as a miss.
        """
        path = self._sdist_path(package, version)
        try:
            raw = _read_cache_record(path)
        except OSError:
            return self._carry_over_sdist_record(package, version)
        if raw is None:
            return None
        record = _decode_sdist_record(raw)
        if record is None:
            logger.warning(
                "Corrupt sdist cache record %s: not decodable; treating as a miss",
                path,
            )
        return record

    def _carry_over_sdist_record(
        self, package: str, version: str
    ) -> tuple[str | None, str | None] | None:
        """Carry the previous durable record into the checked format."""
        path = (
            self._root
            / f"sdist-{_CACHE_VERSION_SDIST_LEGACY_RECORD}"
            / self._index
            / _require_single_segment(package)
            / f"{_require_single_segment(version)}.record"
        )
        try:
            raw = path.read_bytes()
        except OSError:
            return self._carry_over_json_record(package, version)
        record = _decode_sdist_record(raw)
        if record is None:
            logger.warning(
                "Corrupt sdist cache record %s: not decodable; treating as a miss", path
            )
            return None
        self.put_sdist_files(package, version, *record)
        return record

    def _carry_over_json_record(
        self, package: str, version: str
    ) -> tuple[str | None, str | None] | None:
        """Return a record from the retired JSON bucket, rewriting it in this one.

        Rebuilding an sdist record means downloading the archive again, so a
        cache filled before the format change stays warm. The JSON record is
        left in place, so a downgrade still reads it.
        """
        path = self._sdist_json_path(package, version)
        try:
            raw = path.read_bytes()
        except OSError:
            return None
        try:
            record = _decode_json_sdist_record(raw)
        except ValueError as exc:
            logger.warning("Ignoring corrupt sdist cache record %s (%s)", path, exc)
            return None
        self.put_sdist_files(package, version, *record)
        return record

    def put_sdist_files(
        self,
        package: str,
        version: str,
        pkg_info: str | None,
        pyproject_toml: str | None,
    ) -> None:
        """Write the ``(pkg_info, pyproject_toml)`` pair as one record."""
        self._store(
            self._sdist_path(package, version),
            _encode_sdist_record(pkg_info, pyproject_toml),
        )

    def get_negative(self, package: str) -> CachePolicy | None:
        """Return the freshness policy of a cached name-level 404, or ``None``."""
        neg_path = self._neg_path(package)
        try:
            neg_bytes = _read_cache_record(neg_path)
        except OSError:
            return None
        if neg_bytes is None:
            return None
        policy = _decode_policy(neg_bytes)
        if policy is None:
            logger.warning(
                "Corrupt negative cache entry %s: not decodable; treating as a miss",
                neg_path,
            )
        return policy

    def put_negative(self, package: str, policy: CachePolicy) -> None:
        """Record that ``package`` returned a name-level 404 from this index."""
        self._store(self._neg_path(package), _encode_policy(policy))

    def drop_negative(self, package: str) -> None:
        """Remove any negative entry for ``package``.

        A miss is not an error, and neither is a root that refuses the
        unlink: there is nothing cached to contradict the fresh listing
        the caller just fetched.
        """
        with suppress(OSError):
            self._neg_path(package).unlink(missing_ok=True)

    def _root_children(self) -> list[Path]:
        try:
            return list(self._root.iterdir())
        except FileNotFoundError:
            return []

    def _bucket_dirs(self) -> list[Path]:
        """Return the recognized bucket entries directly under the root.

        Symlinks are included so the caller can decide how to handle one
        rather than following it out of the root.
        """
        return [
            child for child in self._root_children() if is_recognized_bucket(child.name)
        ]

    def _entry_bucket_dirs(self) -> list[Path]:
        """Return the bucket entries holding records nab wrote.

        The source buckets are excluded: they hold upstream files, not
        nab records.
        """
        return [
            child for child in self._root_children() if _is_entry_bucket(child.name)
        ]

    def iter_cache_entries(
        self, *, on_error: Callable[[OSError], None] | None = None
    ) -> Iterator[Path]:
        """Yield each entry file inside the record buckets.

        A symlinked bucket or a symlinked file is skipped, never followed
        out of the tree. If supplied, on_error receives directory read failures.
        """
        try:
            buckets = self._entry_bucket_dirs()
        except OSError as exc:
            if on_error is not None:
                on_error(exc)
            return

        for bucket in buckets:
            mode = _entry_mode(bucket, on_error)
            if mode is None or not stat.S_ISDIR(mode):
                continue
            for dirpath, _dirnames, filenames in os.walk(
                bucket, onerror=on_error, followlinks=False
            ):
                base = Path(dirpath)
                for name in filenames:
                    entry = base / name
                    mode = _entry_mode(entry, on_error)
                    if mode is not None and not stat.S_ISLNK(mode):
                        yield entry

    def read_cache_entry(self, path: Path) -> str | None:
        """Return a corruption reason for a cache entry, or ``None`` if it parses.

        Parses by suffix, matching each kind's read path: ``.policy`` and
        ``.neg`` decode as a policy, ``.metadata`` as UTF-8, ``.record`` as an
        sdist record, ``.wheel`` as a checksummed build wheel, and ``.json``
        as JSON (including retired sdist records). A ``.parsed`` entry holds
        a parsed-listing blob. Lock results are checked as opaque records.
        Unknown suffixes are skipped.
        """
        suffix = path.suffix
        bucket = self._bucket_of(path)
        build_wheel = (
            bucket == f"build-wheels-{CACHE_VERSION_BUILD_WHEELS}"
            and suffix == ".wheel"
        )
        opaque_record = build_wheel or bucket == _LOCK_RESULTS_BUCKET
        if suffix not in _ENTRY_READERS and suffix != ".json" and not opaque_record:
            return None

        try:
            if opaque_record:
                return _verify_opaque_record(path)

            raw = path.read_bytes()
        except OSError as exc:
            return f"unreadable: {exc.strerror or exc}"
        if bucket in _CHECKED_RECORD_BUCKETS:
            payload = _record_payload(
                raw[:_CACHE_RECORD_HEADER_BYTES], raw[_CACHE_RECORD_HEADER_BYTES:]
            )
            if payload is None:
                return "cache record checksum invalid"
            raw = payload
        if suffix == ".json":
            return self._read_json_reason(path, raw)
        return _ENTRY_READERS[suffix](raw)

    def _read_json_reason(self, path: Path, raw: bytes) -> str | None:
        try:
            bucket = self._bucket_of(path)
            if bucket == dependency_input_cache.BUCKET:
                dependency_input_cache.verify_record(
                    path.relative_to(self._root / bucket), raw
                )
            elif bucket.startswith("sdist-"):
                _decode_json_sdist_record(raw)
            else:
                decode_json(raw)
        except ValueError as exc:
            return str(exc)
        return None

    def _bucket_of(self, path: Path) -> str:
        try:
            rel = path.relative_to(self._root)
        except ValueError:  # pragma: no cover - entries always sit under the root
            return ""
        return rel.parts[0] if rel.parts else ""

    def clear_cache(self, *, kind: str = "all") -> list[str]:
        """Remove owned buckets of the selected kind and return their names.

        A symlinked bucket has its link removed, never followed, so a
        target outside the root survives. A recognized-named plain file is
        left in place and not counted.
        """
        removed: list[str] = []
        for bucket in self._bucket_dirs():
            if kind not in ("all", bucket.name) and not bucket.name.startswith(
                f"{kind}-"
            ):
                continue

            try:
                mode = bucket.lstat().st_mode
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(mode):
                bucket.unlink()
            elif stat.S_ISDIR(mode):
                try:
                    shutil.rmtree(bucket)
                except PermissionError:
                    _make_removable(bucket)
                    shutil.rmtree(bucket)
            else:
                continue
            removed.append(bucket.name)
        return removed


# A record is this magic, the two field lengths, a newline, then the fields.
# A change to that shape bumps both this and CACHE_VERSION_SDIST.
_SDIST_MAGIC = b"nabsdist1 "
# Length stored for a file the sdist does not ship. An empty file stores 0.
_SDIST_ABSENT = -1


def _decode_json_sdist_record(raw: bytes) -> tuple[str | None, str | None]:
    """Read the two optional text files from an old JSON sdist cache entry."""
    doc = decode_json(raw)
    if not isinstance(doc, dict) or "pkg_info" not in doc or "pyproject" not in doc:
        msg = "sdist record missing fields"
        raise ValueError(msg)

    return (
        _json_sdist_text(doc["pkg_info"], "pkg_info"),
        _json_sdist_text(doc["pyproject"], "pyproject"),
    )


def _json_sdist_text(value: object, field: str) -> str | None:
    """Read cached file contents, or null if the archive did not contain the file."""
    if value is None or isinstance(value, str):
        return value
    msg = f"sdist record {field} must be text or null"
    raise ValueError(msg)


def _encode_sdist_field(text: str | None) -> tuple[bytes, int]:
    """Return one field's bytes and the length the header stores for it.

    ``surrogatepass`` keeps every ``str`` a caller can store round-tripping,
    including a lone surrogate with no UTF-8 form.
    """
    if text is None:
        return (b"", _SDIST_ABSENT)
    blob = text.encode("utf-8", "surrogatepass")
    return (blob, len(blob))


def _encode_sdist_record(pkg_info: str | None, pyproject: str | None) -> bytes:
    """Encode the pair as a header of byte lengths followed by the two texts."""
    pkg_blob, pkg_len = _encode_sdist_field(pkg_info)
    pyproject_blob, pyproject_len = _encode_sdist_field(pyproject)
    header = f"{pkg_len} {pyproject_len}\n".encode("ascii")
    return b"".join([_SDIST_MAGIC, header, pkg_blob, pyproject_blob])


def _sdist_record_header(raw: bytes) -> tuple[int, int, int] | None:
    """Return the two field lengths and the body offset, or ``None``.

    A length of ``-1`` marks a file the sdist does not ship. Bytes in any
    other format fail the magic rather than misdecoding.
    """
    if not raw.startswith(_SDIST_MAGIC):
        return None
    header_end = raw.find(b"\n", len(_SDIST_MAGIC))
    if header_end < 0:
        return None
    try:
        pkg_len, pyproject_len = (
            int(field) for field in raw[len(_SDIST_MAGIC) : header_end].split(b" ")
        )
    except ValueError:
        return None
    if pkg_len < _SDIST_ABSENT or pyproject_len < _SDIST_ABSENT:
        return None
    return (pkg_len, pyproject_len, header_end + 1)


def _decode_sdist_record(raw: bytes) -> tuple[str | None, str | None] | None:
    """Decode stored sdist-record bytes, or ``None`` when they are not a record.

    A truncated or overlong body is rejected by the total length, so a field
    is only ever decoded from the bytes the writer put in it.
    """
    header = _sdist_record_header(raw)
    if header is None:
        return None
    pkg_len, pyproject_len, pkg_start = header
    pyproject_start = pkg_start + max(pkg_len, 0)
    if len(raw) != pyproject_start + max(pyproject_len, 0):
        return None
    view = memoryview(raw)
    try:
        return (
            _decode_sdist_field(view, pkg_start, pkg_len),
            _decode_sdist_field(view, pyproject_start, pyproject_len),
        )
    except UnicodeDecodeError:
        return None


def _decode_sdist_field(view: memoryview, start: int, length: int) -> str | None:
    """Decode one record field, or ``None`` for a file the sdist does not ship.

    Decodes from a slice of the view, so the field is never copied out of the
    record first.
    """
    if length == _SDIST_ABSENT:
        return None
    return str(view[start : start + length], "utf-8", "surrogatepass")


def _read_sdist_reason(raw: bytes) -> str | None:
    if _decode_sdist_record(raw) is None:
        return "sdist record not decodable"
    return None


def _read_metadata_reason(raw: bytes) -> str | None:
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return "not valid UTF-8"
    return None


def _read_parsed_reason(raw: bytes) -> str | None:
    # Structural decodability only; the digest binding retires a stale-but-valid
    # blob at read time, so verify does not check it. The codec owns the check so
    # verify and the read path agree on what counts as corrupt.
    return _parsed_corruption(raw)


def _read_filter_reason(raw: bytes) -> str | None:
    # The filter codec also consumes this module's cache policy.
    from .prepared_listing import corruption_reason  # noqa: PLC0415

    return corruption_reason(raw)


def _read_policy_reason(raw: bytes) -> str | None:
    return None if _decode_policy(raw) is not None else "policy not decodable"


# These formats can be checked from the record payload alone.
_ENTRY_READERS: dict[str, Callable[[bytes], str | None]] = {
    ".policy": _read_policy_reason,
    ".neg": _read_policy_reason,
    ".parsed": _read_parsed_reason,
    ".filters": _read_filter_reason,
    ".metadata": _read_metadata_reason,
    ".record": _read_sdist_reason,
}


def _encode_policy(policy: CachePolicy) -> bytes:
    doc: dict[str, object] = {
        "fetched_at": policy.fetched_at,
        "max_age": policy.max_age,
        "etag": _policy_etag(policy.etag),
        "page_url": policy.page_url,
    }
    # Emit only when set so an older policy or a bodyless negative entry keeps
    # its previous form; absence decodes back to None.
    if policy.body_digest is not None:
        doc["body_digest"] = policy.body_digest
    return json.dumps(doc).encode("utf-8")


def _policy_page_url(value: object) -> str | None:
    """Page URL from a decoded policy, or None when it is unusable as a base."""
    return value if isinstance(value, str) and value else None


def is_sendable_etag(value: str) -> bool:
    """Whether an entity tag can go back out in a request header.

    Only printable ASCII passes. RFC 9110 8.8.3 admits obs-text in an
    entity-tag, and httpx raises on a non-ASCII request header value; a tag
    read out of a line-folded field carries the fold's CR and LF, which
    RFC 9112 5.2 forbids a sender to generate.
    """
    return value.isascii() and value.isprintable()


def _policy_etag(value: object) -> str | None:
    """Entity tag from a policy, or None when it cannot be sent back."""
    return value if isinstance(value, str) and is_sendable_etag(value) else None


def _decode_policy(policy_bytes: bytes) -> CachePolicy | None:
    """Decode stored policy bytes, or ``None`` when they are not a policy.

    ``json`` decodes a number outside float range (``1e400``, ``Infinity``) to
    an infinity, and ``int()`` on one raises :class:`OverflowError` rather than
    :class:`ValueError`.
    """
    try:
        doc = decode_json(policy_bytes)
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    fetched_at = doc.get("fetched_at")
    max_age = doc.get("max_age")
    if not isinstance(fetched_at, (int, float, str)) or not isinstance(
        max_age, (int, float, str)
    ):
        return None

    try:
        start, lifetime = int(fetched_at), int(max_age)
    except (ValueError, OverflowError):
        return None
    return CachePolicy(
        fetched_at=start,
        max_age=lifetime,
        etag=_policy_etag(doc.get("etag")),
        page_url=_policy_page_url(doc.get("page_url")),
        body_digest=parse_body_digest(doc.get("body_digest")),
    )


def verify_cache_reads(
    directory: Path, records: Mapping[str, str | None]
) -> tuple[int, int] | None:
    """Return the common freshness window while all recorded reads still match."""
    start = 0
    expires: int | None = None
    now = int(time.time())
    for name, expected in records.items():
        relative = Path(name)
        if not relative.parts or relative.anchor or ".." in relative.parts:
            return None

        try:
            result = _checked_record(directory / relative)
        except FileNotFoundError:
            if expected is None:
                continue
            return None
        except OSError:
            return None
        if result is None or result[1][len(_CACHE_RECORD_MAGIC) :].hex() != expected:
            return None

        if relative.suffix in (".policy", ".neg"):
            policy = _decode_policy(result[0])
            if policy is None or not policy.is_fresh(now):
                return None

            start = max(start, policy.fetched_at)
            deadline = policy.fetched_at + policy.max_age
            expires = deadline if expires is None else min(expires, deadline)

    return None if expires is None else (start, expires)


class CacheBackend(Protocol):
    """Protocol shared by :class:`OnDiskCache` and :class:`NullCache`."""

    def get_simple(self, package: str) -> tuple[bytes, CachePolicy] | None:
        """Return ``(body_bytes, policy)`` if cached, else ``None``."""
        ...

    def put_simple(self, package: str, body: bytes, policy: CachePolicy) -> str | None:
        """Store a Simple API body and its freshness policy; return the digest.

        The returned value is the sha256 hex of the body the backend stored,
        the binding key for the parsed-listing blob the caller writes next, or
        ``None`` when the backend stored nothing. A caller writes a parsed blob
        only for a digest it was given, so no derived entry ever claims to
        describe a body the store does not hold.
        """
        ...

    def refresh_simple_policy(self, package: str, policy: CachePolicy) -> None:
        """Update the policy for an existing entry without rewriting the body."""
        ...

    def get_simple_policy(self, package: str) -> CachePolicy | None:
        """Return a Simple entry's freshness policy without its body, or ``None``."""
        ...

    def get_simple_parsed(self, package: str) -> bytes | None:
        """Return the opaque parsed-listing blob for ``package``, or ``None``."""
        ...

    def get_simple_parsed_size(self, package: str) -> int | None:
        """Return the parsed-listing blob's on-disk size in bytes, or ``None``."""
        ...

    def put_simple_parsed(self, package: str, blob: bytes) -> None:
        """Store the opaque parsed-listing blob for ``package``."""
        ...

    def get_metadata(self, package: str, metadata_url: str) -> str | None:
        """Return the cached sidecar text for ``metadata_url``, or ``None``."""
        ...

    def put_metadata(self, package: str, metadata_url: str, text: str) -> None:
        """Store the sidecar text served at ``metadata_url``. Immutable."""
        ...

    def get_sdist_files(
        self, package: str, version: str
    ) -> tuple[str | None, str | None] | None:
        """Return the cached ``(pkg_info, pyproject_toml)`` pair, or ``None``."""
        ...

    def put_sdist_files(
        self,
        package: str,
        version: str,
        pkg_info: str | None,
        pyproject_toml: str | None,
    ) -> None:
        """Store the ``(pkg_info, pyproject_toml)`` pair as one record."""
        ...

    def get_negative(self, package: str) -> CachePolicy | None:
        """Return the freshness policy of a cached name-level 404, or ``None``."""
        ...

    def put_negative(self, package: str, policy: CachePolicy) -> None:
        """Record that ``package`` returned a name-level 404 from this index."""
        ...

    def drop_negative(self, package: str) -> None:
        """Remove any negative entry for ``package``."""
        ...

    def iter_cache_entries(self) -> Iterator[Path]:
        """Yield each entry file inside the record buckets."""
        ...

    def read_cache_entry(self, path: Path) -> str | None:
        """Return a corruption reason for a cache entry, or ``None`` if it parses."""
        ...

    def clear_cache(self) -> list[str]:
        """Remove the recognized bucket directories, returning the names removed."""
        ...


class NullCache:
    """No-op cache backend used when persistence is disabled.

    Lets :class:`CachedAsyncSimpleClient` be used unconditionally so
    the call site does not branch on whether a cache is configured.
    Each method is a docstring-only stub: gets implicitly return
    ``None`` (a permanent miss) and puts implicitly do nothing.
    Argument names match :class:`CacheBackend` for Protocol conformance.
    """

    def get_simple(self, package: str) -> tuple[bytes, CachePolicy] | None:
        """Return ``None`` (always a miss)."""

    def put_simple(self, package: str, body: bytes, policy: CachePolicy) -> None:
        """Discard the entry; return ``None`` since no body was stored.

        A disabled cache holds nothing for a parsed blob to describe, so the
        caller skips building one rather than encoding records into a store
        that would drop them.
        """

    def refresh_simple_policy(self, package: str, policy: CachePolicy) -> None:
        """Discard the policy refresh."""

    def get_simple_policy(self, package: str) -> CachePolicy | None:
        """Return ``None`` (always a miss)."""

    def get_simple_parsed(self, package: str) -> bytes | None:
        """Return ``None`` (always a miss)."""

    def get_simple_parsed_size(self, package: str) -> int | None:
        """Return ``None`` (always a miss)."""

    def put_simple_parsed(self, package: str, blob: bytes) -> None:
        """Discard the entry."""

    def get_metadata(self, package: str, metadata_url: str) -> str | None:
        """Return ``None`` (always a miss)."""

    def put_metadata(self, package: str, metadata_url: str, text: str) -> None:
        """Discard the entry."""

    def get_sdist_files(
        self, package: str, version: str
    ) -> tuple[str | None, str | None] | None:
        """Return ``None`` (always a miss)."""

    def put_sdist_files(
        self,
        package: str,
        version: str,
        pkg_info: str | None,
        pyproject_toml: str | None,
    ) -> None:
        """Discard the entry."""

    def get_negative(self, package: str) -> CachePolicy | None:
        """Return ``None`` (always a miss)."""

    def put_negative(self, package: str, policy: CachePolicy) -> None:
        """Discard the entry."""

    def drop_negative(self, package: str) -> None:
        """Do nothing."""

    def iter_cache_entries(self) -> Iterator[Path]:
        """Yield nothing (no persistent entries)."""
        return iter(())

    def read_cache_entry(self, path: Path) -> str | None:
        """Return ``None`` (a disabled cache never holds a corrupt entry)."""

    def clear_cache(self) -> list[str]:
        """Return an empty list (nothing to remove)."""
        return []
