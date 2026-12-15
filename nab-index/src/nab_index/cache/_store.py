"""Store and manage the index's file-per-key caches."""

from __future__ import annotations

__lazy_modules__ = (
    "hashlib",
    "nab_index._json_decode",
    "nab_index.cache._parsed_listing",
    "nab_index.cache._policy",
    "nab_index.cache._records",
    "nab_index.cache._sdist",
    "os",
    "pathlib",
    "shutil",
    "stat",
)

import hashlib
import logging
import os
import shutil
import stat
import threading
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

from .._json_decode import decode_json
from ..simple.config import SimpleSerialization
from . import _parsed_listing, dependency_inputs
from ._policy import decode_policy, encode_policy
from ._records import (
    RECORD_HEADER_BYTES,
    read_checked_record,
    read_record,
    record_checksum,
    verify_opaque_record,
    write_record,
)
from ._sdist import decode_json_sdist_record, decode_sdist_record, encode_sdist_record

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from ._policy import CachePolicy

logger = logging.getLogger("nab_index.cache")
_STORE_FAILURE_LOCK = threading.Lock()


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


class OfflineError(Exception):
    """Raised when offline mode is set and a needed entry is not cached."""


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
        dependency_inputs.BUCKET,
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
            return write_record(path, data)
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
            return read_record(self._path)
        return None

    def write(self, value: bytes) -> None:
        """Replace the result with one atomic checked record."""
        self._store(self._path, value)


def _verified_artifact(path: Path, algorithm: str, digest: str) -> bytes | None:
    """Require the current published digest even when the cache checksum matches."""
    try:
        checked = read_checked_record(path)
    except OSError:
        return None
    if checked is None:
        return None

    data, checksum = checked
    actual = (
        checksum.hex()
        if algorithm == "sha256"
        else hashlib.new(algorithm, data).hexdigest()
    )
    return data if actual == digest else None


class BuildWheelCache(_RecordStore):
    """Verified wheel downloads used to populate isolated build environments."""

    def _path(self, url: str) -> Path:
        key = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return (
            self._root / f"build-wheels-{CACHE_VERSION_BUILD_WHEELS}" / f"{key}.wheel"
        )

    def get(self, url: str, algorithm: str, digest: str) -> bytes | None:
        """Return the wheel only if it matches the current lock's published digest."""
        return _verified_artifact(self._path(url), algorithm, digest)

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
            policy_bytes = read_record(policy_path)
        except OSError:
            return None
        policy = decode_policy(policy_bytes) if policy_bytes is not None else None

        # Keep corrupt-body reporting even when the policy cannot be decoded.
        try:
            body = read_record(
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
        policy_bytes = encode_policy(policy.with_body_digest(digest))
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
                policy = policy.with_body_digest(previous.body_digest)
        self._store(policy_path, encode_policy(policy))

    def get_simple_policy(self, package: str) -> CachePolicy | None:
        """Return the freshness policy for a cached Simple entry, without its body.

        The parsed-cache read path needs only the policy on a hit, so this reads
        the small sidecar without the body. A corrupt policy logs and misses,
        matching :meth:`get_simple`.
        """
        _, policy_path = self._simple_paths(package)
        try:
            policy_bytes = read_record(policy_path)
        except OSError:
            return None
        if policy_bytes is None:
            return None
        policy = decode_policy(policy_bytes)
        if policy is None:
            logger.warning(
                "Corrupt cache policy %s: not decodable; treating as a miss",
                policy_path,
            )
        return policy

    def get_simple_parsed(self, package: str) -> bytes | None:
        """Return the opaque parsed listing for ``package``, or ``None``.

        The blob is bytes to this layer; the record codec lives in
        ``parsed_listing``. An absent blob is a silent miss.
        """
        try:
            return read_record(self._parsed_path(package))
        except OSError:
            return None

    def get_parsed_source(self, package: str) -> tuple[bytes, str] | None:
        """Return the full parsed page and the checksum verified for these bytes."""
        try:
            checked = read_checked_record(self._parsed_path(package))
        except OSError:
            return None
        if checked is None:
            return None

        data, checksum = checked
        return data, checksum.hex()

    def get_file_filters(self, package: str) -> bytes | None:
        """Read one checked record of prepared candidate views."""
        try:
            return read_record(self._parsed_path(package).with_suffix(".filters"))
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
                self._parsed_path(package).stat().st_size - RECORD_HEADER_BYTES,
            )
        except OSError:
            return None

    def put_simple_parsed(self, package: str, blob: bytes) -> None:
        """Write the opaque parsed listing for ``package`` atomically.

        A refused write raises ``OSError``.
        """
        write_record(self._parsed_path(package), blob)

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
            raw = read_record(path)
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

    def get_build_sdist(
        self, package: str, source_key: str, digest: tuple[str, str]
    ) -> bytes | None:
        """Read a source archive for a build if it still matches the index."""
        path = self._sdist_path(package, source_key).with_suffix(".archive")
        return _verified_artifact(path, *digest)

    def put_build_sdist(self, package: str, source_key: str, data: bytes) -> None:
        """Cache verified source bytes separately from the extracted metadata."""
        path = self._sdist_path(package, source_key).with_suffix(".archive")
        self._store(path, data)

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
            raw = read_record(path)
        except OSError:
            return self._carry_over_sdist_record(package, version)
        if raw is None:
            return None
        record = decode_sdist_record(raw)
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
        record = decode_sdist_record(raw)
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
            record = decode_json_sdist_record(raw)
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
            encode_sdist_record(pkg_info, pyproject_toml),
        )

    def get_negative(self, package: str) -> CachePolicy | None:
        """Return the freshness policy of a cached name-level 404, or ``None``."""
        neg_path = self._neg_path(package)
        try:
            neg_bytes = read_record(neg_path)
        except OSError:
            return None
        if neg_bytes is None:
            return None
        policy = decode_policy(neg_bytes)
        if policy is None:
            logger.warning(
                "Corrupt negative cache entry %s: not decodable; treating as a miss",
                neg_path,
            )
        return policy

    def put_negative(self, package: str, policy: CachePolicy) -> None:
        """Record that ``package`` returned a name-level 404 from this index."""
        self._store(self._neg_path(package), encode_policy(policy))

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
        sdist record, ``.wheel`` and ``.archive`` as build inputs, and ``.json``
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
        build_sdist = bucket == f"sdist-{CACHE_VERSION_SDIST}" and suffix == ".archive"
        opaque_record = build_wheel or build_sdist or bucket == _LOCK_RESULTS_BUCKET
        reader = _entry_reader(suffix)
        if reader is None and suffix != ".json" and not opaque_record:
            return None

        try:
            if opaque_record:
                return verify_opaque_record(path)

            raw = path.read_bytes()
        except OSError as exc:
            return f"unreadable: {exc.strerror or exc}"
        if bucket in _CHECKED_RECORD_BUCKETS:
            header, raw = raw[:RECORD_HEADER_BYTES], raw[RECORD_HEADER_BYTES:]
            if record_checksum(header, raw) is None:
                return "cache record checksum invalid"
        return self._read_json_reason(path, raw) if reader is None else reader(raw)

    def _read_json_reason(self, path: Path, raw: bytes) -> str | None:
        try:
            bucket = self._bucket_of(path)
            if bucket == dependency_inputs.BUCKET:
                dependency_inputs.verify_record(
                    path.relative_to(self._root / bucket), raw
                )
            elif bucket.startswith("sdist-"):
                decode_json_sdist_record(raw)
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


def _read_sdist_reason(raw: bytes) -> str | None:
    if decode_sdist_record(raw) is None:
        return "sdist record not decodable"
    return None


def _read_metadata_reason(raw: bytes) -> str | None:
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return "not valid UTF-8"
    return None


def _read_policy_reason(raw: bytes) -> str | None:
    return None if decode_policy(raw) is not None else "policy not decodable"


def _entry_reader(suffix: str) -> Callable[[bytes], str | None] | None:
    # Verify structure here. The read path checks binding to the current response.
    if suffix == ".parsed":
        return _parsed_listing.corruption_reason
    if suffix == ".filters":
        # Only filter verification needs the provider's file selection machinery.
        from .prepared_listing import corruption_reason  # noqa: PLC0415

        return corruption_reason

    return _ENTRY_READERS.get(suffix)


# These formats can be checked from the record payload alone.
_ENTRY_READERS: dict[str, Callable[[bytes], str | None]] = {
    ".policy": _read_policy_reason,
    ".neg": _read_policy_reason,
    ".metadata": _read_metadata_reason,
    ".record": _read_sdist_reason,
}
