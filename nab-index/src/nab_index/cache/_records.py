"""Checked records and the read evidence used to replay saved locks."""

from __future__ import annotations

__lazy_modules__ = (
    "hashlib",
    "nab_index.atomic",
    "nab_index.cache._policy",
    "pathlib",
    "time",
)

import hashlib
import io
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING

from ..atomic import atomic_write_chunks
from ._policy import decode_policy

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

logger = logging.getLogger("nab_index.cache")


_CACHE_RECORD_MAGIC = b"nabcache1\x00"
# SHA-256 stores a 32-byte digest; this is the record format, not a size limit.
RECORD_HEADER_BYTES = len(_CACHE_RECORD_MAGIC) + 32


class CacheReadEvidence:
    """The checked records and missing paths read during a synchronous resolve."""

    def __init__(self, directory: Path) -> None:
        """Start a proof scoped to one cache directory."""
        self._directory = directory.absolute()
        self.records: dict[str, str | None] = {}
        self._reusable = True

    @property
    def reusable(self) -> bool:
        """Whether the recorded reads can still prove a resolve."""
        return self._reusable

    def invalidate(self) -> None:
        """Decline replay once the solve performs an unverified operation."""
        self._reusable = False

    def _record(self, path: str | Path, digest: str | None) -> None:
        """Remember the checked payload or absence of a record."""
        if not self._reusable:
            return

        try:
            relative = Path(path).absolute().relative_to(self._directory).as_posix()
        except ValueError:
            self._reusable = False
            return

        if self.records.setdefault(relative, digest) != digest:
            self._reusable = False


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
        evidence.invalidate()


def record_checksum(header: bytes, data: bytes) -> bytes | None:
    """Return the checksum when the header and payload match."""
    if len(header) != RECORD_HEADER_BYTES or not header.startswith(_CACHE_RECORD_MAGIC):
        return None

    checksum = header[len(_CACHE_RECORD_MAGIC) :]
    return checksum if hashlib.sha256(data).digest() == checksum else None


def read_checked_record(path: str | Path) -> tuple[bytes, bytes] | None:
    """Read a checked payload and its checksum."""
    evidence = _cache_reads.get()
    try:
        with open(path, "rb", buffering=0) as handle:  # noqa: PTH123 - whole payload read
            header = handle.read(RECORD_HEADER_BYTES)
            data = handle.read()
    except FileNotFoundError:
        if evidence is not None:
            evidence._record(path, None)  # noqa: SLF001 - observe a checked read here
        raise
    except OSError:
        if evidence is not None:
            evidence.invalidate()
        raise

    checksum = record_checksum(header, data)
    if checksum is None:
        if evidence is not None:
            evidence.invalidate()
        logger.warning(
            "Corrupt cache record %s: checksum invalid; treating as a miss", path
        )
        return None

    if evidence is not None:
        evidence._record(path, checksum.hex())  # noqa: SLF001 - checked digest
    return data, checksum


def read_record(
    path: str | Path, *, expected_digest: str | None = None
) -> bytes | None:
    """Return the checked payload if it also matches the requested digest."""
    result = read_checked_record(path)
    if result is None:
        return None

    payload, checksum = result

    # Reuse the checked header for policy binding instead of hashing the body again.
    if expected_digest is not None and checksum.hex() != expected_digest:
        return None

    return payload


def write_record(path: Path, data: bytes) -> bytes:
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


def verify_opaque_record(path: Path) -> str | None:
    """Check a stored record without loading its opaque payload into memory."""
    checksum = hashlib.sha256()
    with path.open("rb") as record:
        header = record.read(RECORD_HEADER_BYTES)
        while chunk := record.read(io.DEFAULT_BUFFER_SIZE):
            checksum.update(chunk)

    if header != _CACHE_RECORD_MAGIC + checksum.digest():
        return "cache record checksum invalid"

    return None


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
            result = read_checked_record(directory / relative)
        except FileNotFoundError:
            if expected is None:
                continue
            return None
        except OSError:
            return None
        if result is None or result[1].hex() != expected:
            return None

        if relative.suffix in (".policy", ".neg"):
            policy = decode_policy(result[0])
            if policy is None or not policy.is_fresh(now):
                return None

            start = max(start, policy.fetched_at)
            deadline = policy.fetched_at + policy.max_age
            expires = deadline if expires is None else min(expires, deadline)

    return None if expires is None else (start, expires)
