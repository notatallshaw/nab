"""Verify and publish cached trees for declared source archives."""

from __future__ import annotations

__lazy_modules__ = (
    "hashlib",
    "nab_index.archive.extract",
    "nab_index.archive.sdist",
    "nab_index.atomic",
    "nab_project.paths",
    "nab_provider.errors",
    "nab_provider.index.hashes",
    "nab_provider.sources.archive",
    "os",
    "pathlib",
    "shutil",
    "tempfile",
)

import hashlib
import os
import shutil
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

from nab_index.archive.extract import extract_sdist_archive
from nab_index.archive.sdist import verify_sdist_hash
from nab_index.atomic import atomic_write_text
from nab_provider.errors import UnsupportedSdistError
from nab_provider.index.hashes import ACCEPTED_HASH_ALGORITHMS
from nab_provider.sources.archive import ArchiveRequest

from ..paths import PathState, path_state

if TYPE_CHECKING:
    from nab_provider.fetch_port import FetchPort
    from nab_provider.sources.model import ArchiveSource, SourceRequest


# Keep cache records beside the payload directory so archive paths cannot
# collide with them.
_TREE_DIR = "tree"
_COMPLETE_MARKER = ".nab-complete"
_HASHES_MARKER = ".nab-hashes"
_ROOT_MARKER = ".nab-root"


def fetch_archive_bytes(
    package: str,
    source: ArchiveSource,
    request: ArchiveRequest,
    *,
    port: FetchPort,
) -> bytes:
    """Return the hash-verified bytes of ``source``'s archive.

    Raises before returning if the fetch recorded a failure, produced no
    bytes, or the bytes fail their hash.  The port reads the declared URL
    without verifying it, so every declared hash is checked here.
    """
    digest = request.hashes[0][1]
    index = port.index

    event = port.request_direct_archive(package, digest, request.url)
    event.wait()

    failure = index.get_sdist_archive_error(package, digest)
    if failure is not None:
        msg = f"archive source {source.name!r}: {failure}"
        raise UnsupportedSdistError(msg) from failure

    data = index.get_sdist_archive(package, digest)
    if data is None:
        msg = f"archive source {source.name!r}: download from {request.url} failed"
        raise UnsupportedSdistError(msg)

    for pinned_hash in request.hashes:
        verify_sdist_hash(data, pinned_hash)

    return data


def prepare_archive_tree(
    request: SourceRequest,
    source: ArchiveSource,
    *,
    port: FetchPort,
) -> tuple[Path, ArchiveRequest]:
    """Return the extracted tree's root and the parsed request for ``source``.

    The cached tree is reused with no download, offline runs included, only
    when the record left at extraction covers every hash this resolve
    declares.  Otherwise the archive is downloaded and checked against the
    whole declaration, so adding a hash re-verifies.
    """
    cache_dir = request.archive_cache_dir
    if cache_dir is None:
        msg = (
            f"archive source {source.name!r} declared but no"
            f" archive_cache_dir was supplied to Provider"
        )
        raise UnsupportedSdistError(msg)

    parsed = ArchiveRequest.parse(source.url)

    # The version is unknown until the tree is extracted, so key the cache by
    # the first declared digest: unique and known up-front.  The fragment
    # only carries accepted algorithms, so every pair is verifiable.
    digest = parsed.hashes[0][1]
    target = cache_dir / digest

    declared = set(parsed.hashes)
    root = _published_archive_root(target)
    if root is not None and declared <= _verified_hashes(target):
        return root, parsed

    data = fetch_archive_bytes(request.package, source, parsed, port=port)
    root = _extract_archive(cache_dir, digest, data, parsed.hashes)
    if not declared <= _verified_hashes(target):
        # A previous extraction or a concurrent publisher recorded fewer hashes.
        _complete_archive_hash_record(target, data, parsed.hashes)

    return root, parsed


def _complete_archive_hash_record(
    target: Path, data: bytes, verified: tuple[tuple[str, str], ...]
) -> None:
    """Record every supported digest so concurrent updates agree."""
    hashes = dict(verified)
    for algorithm in ACCEPTED_HASH_ALGORITHMS:
        if algorithm not in hashes:
            hashes[algorithm] = hashlib.new(algorithm, data).hexdigest()

    record = "\n".join(f"{algo}={hashes[algo]}" for algo in ACCEPTED_HASH_ALGORITHMS)
    # A read-only cache can still serve the archive verified by this call.
    with suppress(OSError):
        atomic_write_text(target / _HASHES_MARKER, record)


def _published_archive_root(target: Path) -> Path | None:
    """Return the root of a completed, usable extraction."""
    if path_state(target / _COMPLETE_MARKER) is not PathState.FILE:
        return None

    return _cached_archive_root(target)


def _cached_archive_root(target: Path) -> Path | None:
    """Return the recorded archive root, or ``None`` for an unusable entry."""
    try:
        encoded_name = (target / _ROOT_MARKER).read_text(encoding="ascii")
        root_name = os.fsdecode(bytes.fromhex(encoded_name))
    except (OSError, UnicodeDecodeError, ValueError):
        return None

    if root_name in {".", ".."} or Path(root_name).name != root_name:
        return None

    root = target / _TREE_DIR
    if root_name:
        root /= root_name
    if path_state(root) is not PathState.DIRECTORY:
        return None

    return root.resolve()


def _verified_hashes(target: Path) -> set[tuple[str, str]]:
    """Return the hashes the tree at ``target`` was verified against.

    A missing or unreadable record leaves no verified hashes and triggers a
    fresh download.
    """
    record = target / _HASHES_MARKER
    try:
        lines = record.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return set()

    return {
        (algorithm, hex_digest)
        for algorithm, _, hex_digest in (line.partition("=") for line in lines)
    }


# Cold extraction needs the tar data filter that some Python 3.10 builds lack.
def _extract_archive(
    cache_dir: Path,
    digest: str,
    data: bytes,
    verified: tuple[tuple[str, str], ...],
) -> Path:  # pragma: no cover (tar data filter)
    """Extract ``data`` under ``cache_dir`` keyed by ``digest``; return the root.

    The archive's payload is published at ``_TREE_DIR`` inside the entry, with
    a wrapping root retained below it. No archive-chosen name reaches the
    entry's top level.

    ``verified`` names the hashes the caller checked ``data`` against, recorded
    beside the completion marker so a later resolve reuses the tree only for a
    declaration those hashes cover.

    Idempotent: a tree another run published between the caller's cache check
    and this call is reused.  A fresh extraction lands in a temporary sibling
    and is renamed into place once its completion marker is written, so the
    cache path never holds a partial tree.
    """
    target = cache_dir / digest

    if _published_archive_root(target) is None:
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = Path(
                tempfile.mkdtemp(dir=cache_dir, prefix=f"{digest}.", suffix=".tmp")
            )
        except OSError as exc:
            raise _cache_write_error(exc) from exc

        try:
            unpacked = tmp / "unpacked"
            unpacked.mkdir()

            try:
                root = extract_sdist_archive(data, unpacked, allow_zip=False)
            except ValueError as exc:
                msg = f"archive could not be extracted: {exc}"
                raise UnsupportedSdistError(msg) from exc

            # Keep the archive's basename below a fixed payload directory so
            # it cannot collide with the cache's bookkeeping.
            root_name = "" if root == unpacked.resolve() else root.name
            tree = tmp / _TREE_DIR
            if root_name:
                tree.mkdir()
                root.replace(tree / root_name)
            else:
                root.replace(tree)
            with suppress(FileNotFoundError):
                unpacked.rmdir()

            record = "\n".join(
                f"{algorithm}={hex_digest}" for algorithm, hex_digest in verified
            )
            (tmp / _HASHES_MARKER).write_text(record, encoding="utf-8")
            (tmp / _ROOT_MARKER).write_text(
                os.fsencode(root_name).hex(), encoding="ascii"
            )
            (tmp / _COMPLETE_MARKER).touch()

            try:
                tmp.rename(target)
            except OSError as exc:
                # The cache path is taken.  A marker there means another run
                # got there first; without one it is a partial left by an
                # interrupted run.
                if _published_archive_root(target) is None:
                    shutil.rmtree(target, ignore_errors=True)
                    with suppress(OSError):
                        tmp.rename(target)
                if _published_archive_root(target) is None:
                    msg = f"extracted archive could not be moved into place: {exc}"
                    raise UnsupportedSdistError(msg) from exc
        except OSError as exc:
            raise _cache_write_error(exc) from exc
        finally:
            # A successful rename leaves nothing here; any other exit, an
            # interrupt included, would leak the temp tree.
            shutil.rmtree(tmp, ignore_errors=True)

    return _extracted_root(target)


def _cache_write_error(exc: OSError) -> UnsupportedSdistError:
    """Return the error for an archive-cache write that failed with ``exc``."""
    return UnsupportedSdistError(f"archive cache entry could not be written: {exc}")


def _extracted_root(target: Path) -> Path:
    """Return the source root inside the extracted tree at ``target``."""
    root = _cached_archive_root(target)
    if root is None:
        msg = "extracted archive cache entry is incomplete"
        raise UnsupportedSdistError(msg)

    return root
