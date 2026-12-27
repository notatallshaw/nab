"""Download every distribution referenced by a finished resolve.

Consumes a :class:`~nab_project.lockfile.model.LockInput` and writes every
recorded wheel, sdist, and direct-URL archive into a target directory,
verifying the recorded hash.  Local and VCS pins are skipped: their
contents live elsewhere on disk and the lockfile carries no ``sha256``
for them.  An artefact with a local ``file://`` URL (a find-links
index entry or a direct-URL archive) is copied from its on-disk path
rather than fetched over HTTP.

Use as a one-shot from the CLI ``nab download`` command, or
programmatically after :func:`~nab_project.resolve.build_lock_input`.
"""

from __future__ import annotations

__lazy_modules__ = (
    "asyncio",
    "concurrent.futures",
    "contextvars",
    "hashlib",
    "itertools",
    "nab_index.atomic",
    "nab_index.simple.client",
    "nab_index.simple.local",
    "nab_project._concurrency",
    "nab_project._hashes",
    "nab_project.lockfile",
    "nab_project.lockfile.errors",
    "nab_provider.errors",
    "pathlib",
    "posixpath",
    "urllib.parse",
)

import asyncio
import hashlib
import logging
import posixpath
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

from nab_candidates.records import HashableRecord, Record, replace_record
from nab_index.atomic import atomic_write
from nab_index.file_urls import parse_file_url
from nab_index.simple.client import AsyncSimpleClient
from nab_provider.errors import HttpError

from ._concurrency import validate_max_concurrency
from ._hashes import file_hexdigest
from .lockfile.errors import MissingHashError
from .lockfile.model import ArchivePin, IndexPin, LocalPin, LockInput, VcsPin

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Iterable, Iterator
    from typing import TypeVar

    from nab_index.cache import BuildWheelCache
    from nab_index.http.transport import AsyncHttpTransport

    from .lockfile.model import PinShape, SdistArtifact, WheelArtifact

    _YieldedValue = TypeVar("_YieldedValue")
    _SentValue = TypeVar("_SentValue")
    _OperationResult = TypeVar("_OperationResult")

__all__ = [
    "DownloadEntry",
    "DownloadError",
    "DownloadResult",
    "download_lock",
    "iter_artifacts",
    "run_download",
]


logger = logging.getLogger(__name__)


class DownloadError(Exception):
    """An artefact could not be fetched or verified."""


class DownloadEntry(HashableRecord):
    """One artefact to fetch into the output directory.

    ``hash_algo`` is one of ``sha256``, ``sha384``, ``sha512`` and
    ``digest`` is the recorded hex digest under that algorithm.
    The downloader verifies against the first acceptable algorithm the
    index published, preferring sha256 over sha384 over sha512.

    ``local_path`` is set for an artefact read from disk instead of
    fetched over ``url``: a wheel or sdist from a local ``file://``
    (find-links) index, or a direct-URL archive whose ``url`` is
    ``file://``.
    """

    __slots__ = __match_args__ = (
        "package",
        "version",
        "filename",
        "url",
        "hash_algo",
        "digest",
        "local_path",
    )

    package: Final[str]
    version: Final[str]
    filename: Final[str]
    url: Final[str]
    hash_algo: Final[str]
    digest: Final[str]
    local_path: Final[Path | None]

    def __init__(
        self,
        package: str,
        version: str,
        filename: str,
        url: str,
        hash_algo: str,
        digest: str,
        local_path: Path | None = None,
    ) -> None:
        """Describe a selected artifact and its expected integrity."""
        self.package = package
        self.version = version
        self.filename = filename
        self.url = url
        self.hash_algo = hash_algo
        self.digest = digest
        self.local_path = local_path


class DownloadResult(Record):
    """Summary of a download run."""

    __slots__ = __match_args__ = ("written", "skipped")

    written: tuple[Path, ...]
    skipped: tuple[Path, ...]

    def __init__(self, written: tuple[Path, ...], skipped: tuple[Path, ...]) -> None:
        """Separate newly written files from existing verified files."""
        self.written = written
        self.skipped = skipped


def iter_artifacts(
    lock_input: LockInput, *, prefer_local: bool = False
) -> Iterator[DownloadEntry]:
    """Yield every downloadable artefact referenced by ``lock_input``.

    Yield each URL once across all targets, skipping local and VCS pins.
    Before yielding anything, raise :class:`DownloadError` for a missing
    digest or conflicting hashes for the same URL.
    With ``prefer_local``, keep a local copy advertised by any target.
    """
    by_url: dict[str, DownloadEntry] = {}
    for label in sorted(lock_input.targets):
        for canonical, pin in sorted(lock_input.targets[label].pins.items()):
            for entry in _entries_for_pin(canonical, pin):
                first = by_url.get(entry.url)
                by_url[entry.url] = _merge_download(
                    first, entry, prefer_local=prefer_local
                )

    yield from by_url.values()


def _merge_download(
    first: DownloadEntry | None, entry: DownloadEntry, *, prefer_local: bool
) -> DownloadEntry:
    """Keep the first filename and require both records to identify the same bytes."""
    if first is None:
        return entry

    if first.hash_algo != entry.hash_algo or first.digest != entry.digest:
        if first.url == entry.url:
            msg = (
                f"{entry.package}=={entry.version}: conflicting hashes for "
                f"{entry.filename!r} at the same URL. Check that all targets "
                "use the same file and hash algorithm."
            )
        else:
            msg = (
                "artefacts collide on casefold-equivalent output filenames"
                f" {first.filename!r} and {entry.filename!r}, but their entries"
                " record different hash identities."
                " Download them to separate directories."
            )
        raise DownloadError(msg)

    if prefer_local and first.local_path is None and entry.local_path is not None:
        return replace_record(entry, filename=first.filename)

    return first


def _download_digest(
    artifact: ArchivePin | SdistArtifact | WheelArtifact,
) -> tuple[str, str]:
    try:
        return artifact.primary_digest
    except MissingHashError as exc:
        raise DownloadError(str(exc)) from exc


def _entries_for_pin(canonical: str, pin: PinShape) -> Iterable[DownloadEntry]:
    # Index and archive pins carry a downloadable, hash-verified URL; local and
    # VCS pins live elsewhere on disk and carry no hash, so they are skipped.
    if isinstance(pin, IndexPin):
        yield from _iter_index_pin(canonical, pin)
    elif isinstance(pin, ArchivePin):
        algo, digest = _download_digest(pin)
        parts = urlsplit(pin.url)
        local_path = parse_file_url(pin.url) if parts.scheme == "file" else None
        yield DownloadEntry(
            package=canonical,
            version=pin.version,
            filename=posixpath.basename(parts.path),
            url=pin.url,
            hash_algo=algo,
            digest=digest,
            local_path=local_path,
        )
    elif isinstance(pin, (LocalPin, VcsPin)):
        return
    else:  # pragma: no cover - exhaustive
        msg = f"unknown pin shape: {pin!r}"
        raise TypeError(msg)


def _iter_index_pin(canonical: str, pin: IndexPin) -> Iterable[DownloadEntry]:
    for artifact in chain((pin.sdist,), pin.wheels):
        if artifact is None:
            continue

        algorithm, digest = _download_digest(artifact)
        yield DownloadEntry(
            package=canonical,
            version=pin.version,
            filename=artifact.filename,
            url=artifact.url,
            hash_algo=algorithm,
            digest=digest,
            local_path=artifact.local_path,
        )


def _coalesce_download_targets(
    artefacts: Iterable[DownloadEntry], *, offline: bool = False
) -> list[DownloadEntry]:
    """Share an output file when names match on a case-insensitive filesystem."""
    by_name: dict[str, DownloadEntry] = {}
    for entry in artefacts:
        key = entry.filename.casefold()
        by_name[key] = _merge_download(by_name.get(key), entry, prefer_local=offline)

    return list(by_name.values())


def run_download(
    operation: Callable[[], Coroutine[_YieldedValue, _SentValue, _OperationResult]],
) -> _OperationResult:
    """Complete an async download on a fresh event loop.

    When the caller already has a running loop, a worker thread runs the
    operation in a copy of the caller's context.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        # A running loop cannot drive a second loop on the same thread.
        context = copy_context()
        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(
                context.run, lambda: asyncio.run(operation())
            ).result()

    return asyncio.run(operation())


def download_lock(
    lock_input: LockInput,
    transport: AsyncHttpTransport,
    output_dir: Path,
    *,
    max_concurrency: int = 8,
    offline: bool = False,
    build_wheel_cache: BuildWheelCache | None = None,
) -> DownloadResult:
    """Download every artefact in ``lock_input`` into ``output_dir``.

    ``max_concurrency`` must allow at least one download.
    Already-present files whose digest matches the recorded
    algorithm are left alone so the command is idempotent.
    Mismatched files are re-fetched and overwritten.  HTTP failures
    and post-download hash mismatches both raise
    :class:`DownloadError` after the fetcher has shut down.

    ``offline`` refuses any artefact that would need an HTTP fetch;
    already-present files and local ``file://`` artefacts are still
    served. Isolated builds may supply a wheel cache to reuse remote wheels that
    match the selected artifact digest.
    """
    try:
        validate_max_concurrency(max_concurrency)
        entries = iter_artifacts(lock_input, prefer_local=offline)
        artefacts = _coalesce_download_targets(entries, offline=offline)
        output_dir.mkdir(parents=True, exist_ok=True)
    except BaseException:
        run_download(transport.aclose)
        raise
    return run_download(
        lambda: _run_downloads(
            artefacts,
            transport,
            output_dir,
            max_concurrency,
            offline=offline,
            build_wheel_cache=build_wheel_cache,
        )
    )


async def _run_downloads(
    artefacts: list[DownloadEntry],
    transport: AsyncHttpTransport,
    output_dir: Path,
    max_concurrency: int,
    *,
    offline: bool,
    build_wheel_cache: BuildWheelCache | None,
) -> DownloadResult:
    """Download concurrently and return the paths written or reused.

    On failure, cancel unfinished entries and close the client before re-raising.
    """
    concurrency_limit = asyncio.Semaphore(max_concurrency)
    client = AsyncSimpleClient(transport)
    written: list[Path] = []
    skipped: list[Path] = []

    async def _download_entry(entry: DownloadEntry) -> None:
        async with concurrency_limit:
            # The filename comes from the index or an archive URL; reject
            # anything but a plain basename so a crafted name cannot escape
            # output_dir on write.
            if not entry.filename or Path(entry.filename).name != entry.filename:
                msg = (
                    f"{entry.package}=={entry.version}:"
                    f" unsafe artefact filename: {entry.filename!r}"
                )
                raise DownloadError(msg)

            target = output_dir / entry.filename
            if _already_present(target, entry.hash_algo, entry.digest):
                skipped.append(target)
                logger.info("skip %s (%s matches)", entry.filename, entry.hash_algo)
                return

            data = await _verified_bytes(
                entry, client, offline=offline, cache=build_wheel_cache
            )
            atomic_write(target, data)
            written.append(target)
            logger.info("wrote %s", target)

    tasks = [asyncio.create_task(_download_entry(entry)) for entry in artefacts]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        # Let cancelled downloads unwind before their shared client closes.
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    finally:
        await client.aclose()

    return DownloadResult(written=tuple(written), skipped=tuple(skipped))


async def _verified_bytes(
    entry: DownloadEntry,
    client: AsyncSimpleClient,
    *,
    offline: bool,
    cache: BuildWheelCache | None,
) -> bytes:
    """Read bytes that match the lock, reusing a verified build wheel when available."""
    if cache is not None and (
        entry.local_path is not None
        or not entry.filename.endswith(".whl")
        or urlsplit(entry.url).scheme not in {"http", "https"}
    ):
        cache = None

    if cache is not None:
        cached = cache.get(entry.url, entry.hash_algo, entry.digest)
        if cached is not None:
            return cached

    data = await _fetch_bytes(entry, client, offline=offline)
    actual = hashlib.new(entry.hash_algo, data).hexdigest()
    if actual != entry.digest:
        msg = (
            f"{entry.package}=={entry.version}: {entry.hash_algo}"
            f" mismatch for {entry.filename}\n"
            f"  expected: {entry.digest}\n"
            f"  actual:   {actual}"
        )
        raise DownloadError(msg)

    if cache is not None:
        cache.put(entry.url, data)
    return data


async def _fetch_bytes(
    entry: DownloadEntry, client: AsyncSimpleClient, *, offline: bool
) -> bytes:
    """Read a local artefact from disk, else fetch it over HTTP.

    ``offline`` refuses the HTTP half rather than fetching.
    """
    if entry.local_path is not None:
        try:
            return entry.local_path.read_bytes()
        except OSError as exc:
            msg = (
                f"{entry.package}=={entry.version}: failed to read"
                f" {entry.filename} from {entry.local_path}: {exc}"
            )
            raise DownloadError(msg) from exc
    if offline:
        msg = (
            f"{entry.package}=={entry.version}: artefact fetch unavailable"
            f" in offline mode ({entry.filename})"
        )
        raise DownloadError(msg)
    try:
        return await client.download(entry.url)
    except HttpError as exc:
        msg = (
            f"{entry.package}=={entry.version}: failed to fetch {entry.filename}: {exc}"
        )
        raise DownloadError(msg) from exc


def _already_present(target: Path, algo: str, expected_digest: str) -> bool:
    try:
        actual = file_hexdigest(target, algo)
    except FileNotFoundError:
        return False

    return actual == expected_digest
