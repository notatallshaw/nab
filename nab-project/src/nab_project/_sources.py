"""Materialising the local, VCS and archive sources a project declares.

The I/O half: it fetches the tree a declaration names and reads its metadata,
handing the tree to a :pep:`517` backend when the static read yields nothing
and the policy permits it.  :mod:`nab_provider._provider.sources` validates the
declarations and turns one materialised tree into a synthetic listing.

Sources are read through
:meth:`~nab_provider.fetch_port.FetchPort.materialize_source`.
"""

from __future__ import annotations

__lazy_modules__ = (
    "functools",
    "hashlib",
    "nab_index",
    "nab_index.atomic",
    "nab_index.cache",
    "nab_index.client",
    "nab_project._build.cache",
    "nab_project._build.source_tree",
    "nab_project._resolve.cache",
    "nab_project.paths",
    "nab_provider.archive",
    "nab_provider.errors",
    "nab_provider.metadata",
    "nab_provider.policy",
    "nab_provider.project_requirements",
    "nab_provider.records",
    "nab_provider.vcs_request",
    "nab_resolver.diagnostics",
    "os",
    "packaging.utils",
    "pathlib",
    "shutil",
    "stat",
    "tempfile",
    "urllib.parse",
)

import hashlib
import os
import shutil
import stat
import tempfile
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, Protocol
from urllib.parse import unquote, urlsplit

from packaging.utils import canonicalize_name, parse_sdist_filename

from nab_index import vcs
from nab_index.atomic import atomic_write_text
from nab_index.cache import OnDiskCache
from nab_index.client import extract_sdist_archive, verify_sdist_hash
from nab_provider.archive import ArchiveRequest
from nab_provider.errors import SourceBuildPolicyError, UnsupportedSdistError
from nab_provider.metadata import metadata_deps_are_static, parse_metadata
from nab_provider.policy import (
    BuildPolicy,
    LocalSource,
    SourceMaterialization,
    VcsSource,
)
from nab_provider.project_requirements import (
    parse_project_requires_python,
    project_with_static_requires_python,
    require_string_list,
)
from nab_provider.records import ACCEPTED_HASH_ALGORITHMS
from nab_provider.vcs_request import FULL_GIT_SHA_RE, VcsCloneError, VcsRequest
from nab_resolver.diagnostics import error_message

from ._build.cache import BuildMetadataEntry
from ._build.source_tree import source_tree_digest
from ._resolve.cache import current_cache
from .paths import PathState, path_state, realpath

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    from nab_index.transport import AsyncHttpTransport
    from nab_provider.fetch_port import FetchPort
    from nab_provider.metadata import WheelMetadata
    from nab_provider.policy import ArchiveSource, SourceRequest
    from nab_provider.vcs_request import VcsClone

    from ._resolve.cache import ResolveCache
    from .inputs import ResolveInputs

# The archive names everything under _TREE_DIR, so the cache's own bookkeeping
# sits beside that directory rather than inside it.
_TREE_DIR = "tree"
_COMPLETE_MARKER = ".nab-complete"
_HASHES_MARKER = ".nab-hashes"
_ROOT_MARKER = ".nab-root"


class _BackendReader(Protocol):
    """Read metadata and optionally capture the backend's original text."""

    def __call__(
        self,
        path: Path,
        /,
        *,
        on_metadata: Callable[[WheelMetadata, str], None] | None = None,
    ) -> WheelMetadata: ...


class _SourceCopyError(Exception):
    """Raised when a cached source cannot be copied for a backend build."""


class _CopyWithHardlinks:
    """Copy regular files while retaining source hard-link groups."""

    def __init__(self) -> None:
        self._destinations: dict[tuple[int, int], Path] = {}

    def __call__(self, source: str, destination: str) -> str:
        source_path = Path(source)
        source_stat = source_path.stat(follow_symlinks=False)
        if source_stat.st_nlink <= 1 or not stat.S_ISREG(source_stat.st_mode):
            return shutil.copy2(source_path, destination)

        key = (source_stat.st_dev, source_stat.st_ino)
        existing = self._destinations.get(key)
        if existing is None:
            copied = shutil.copy2(source_path, destination)
            self._destinations[key] = Path(copied)
            return copied

        os.link(existing, destination)
        return destination


@contextmanager
def _source_for_build(
    path: Path, persistent_root: Path | None
) -> Generator[Path, None, None]:
    """Yield the matching path in a disposable copy of a persistent source tree."""
    if persistent_root is None:
        yield path
        return

    relative_path = path.relative_to(persistent_root)
    try:
        temporary = tempfile.TemporaryDirectory(
            prefix="nab-source-build-", ignore_cleanup_errors=True
        )
    except OSError as exc:
        msg = f"could not create a temporary build tree for {persistent_root}: {exc}"
        raise _SourceCopyError(msg) from exc

    with temporary as temporary_path:
        try:
            build_root = shutil.copytree(
                persistent_root,
                Path(temporary_path) / persistent_root.name,
                symlinks=True,
                copy_function=_CopyWithHardlinks(),
            )
        except (OSError, RecursionError) as exc:
            # copytree recurses per directory level, so a deep tree exhausts the stack.
            detail = (
                "nested too deeply to copy"
                if isinstance(exc, RecursionError)
                else str(exc)
            )
            msg = f"could not copy cached source tree at {persistent_root}: {detail}"
            raise _SourceCopyError(msg) from exc
        yield build_root / relative_path


def materialize_source(
    port: FetchPort,
    request: SourceRequest,
    build_config: ResolveInputs | None,
    *,
    transport_factory: Callable[[], AsyncHttpTransport] | None = None,
) -> SourceMaterialization:
    """Materialise ``request``'s declared source and read its metadata.

    Dispatches on the declaration's type: a directory is read where it stands,
    a repository is cloned, an archive downloaded and extracted; all three end
    at the same directory read.
    """
    source = request.source
    if isinstance(source, LocalSource):
        return _materialize_local(
            request,
            source,
            build_config,
            port=port,
            transport_factory=transport_factory,
        )
    if isinstance(source, VcsSource):
        return _materialize_vcs(
            request,
            source,
            build_config,
            port=port,
            transport_factory=transport_factory,
        )
    return _materialize_archive(
        request, source, build_config, port=port, transport_factory=transport_factory
    )


def _materialize_local(
    request: SourceRequest,
    source: LocalSource,
    build_config: ResolveInputs | None,
    *,
    port: FetchPort,
    transport_factory: Callable[[], AsyncHttpTransport] | None = None,
) -> SourceMaterialization:
    """Read metadata from the directory ``source`` names."""
    path = Path(source.path)
    if source.subdirectory:
        path = path / source.subdirectory
    metadata = extract_source_metadata(
        path,
        descriptor=source.descriptor,
        policy=request.build_policy,
        kind="local",
        offline=port.offline,
        build_config=build_config,
        tree=source,
        transport_factory=transport_factory,
    )
    return SourceMaterialization(path=path, metadata=metadata, commit_sha=None)


def _prepare_vcs_clone(
    cache_dir: Path,
    request: VcsRequest,
    *,
    require_pin: bool,
    offline: bool,
    cache: ResolveCache | None,
) -> VcsClone:
    if (
        cache is None
        or request.scheme != "git"
        or require_pin
        or FULL_GIT_SHA_RE.fullmatch(request.ref)
    ):
        return vcs.prepare_clone(
            cache_dir, request, require_pin=require_pin, offline=offline
        )

    # Projects in different subdirectories share the repository's ref selection.
    key = (request.repo_url, request.ref or "HEAD")
    if (sha := cache.git_refs.get(key)) is not None:
        request = VcsRequest(
            request.scheme, request.repo_url, sha, request.subdirectory
        )
    clone = vcs.prepare_clone(cache_dir, request, require_pin=False, offline=offline)
    if sha is None:
        cache.git_refs[key] = clone.commit_sha
    return clone


class _CachedSourceTree(NamedTuple):
    """A verified checkout or archive whose backend must run on a copy."""

    root: Path
    build_entry: BuildMetadataEntry | None
    archive: ArchiveRequest | None = None

    def sdist_metadata(self, document: Mapping[str, object]) -> WheelMetadata | None:
        """Read final resolution fields from the root of a standard sdist."""
        if self.archive is None or self.archive.subdirectory:
            return None

        # A declared tarball can also be an arbitrary source tree. Match the
        # sdist filename to the single directory returned by extraction.
        info = self.root / "PKG-INFO"
        try:
            filename = unquote(urlsplit(self.archive.url).path.rsplit("/", 1)[-1])
            if (
                filename != f"{self.root.name}.tar.gz"
                or filename.count("-") != 1
                or not (self.root / "pyproject.toml").is_file()
                or not stat.S_ISREG(info.lstat().st_mode)
            ):
                return None

            name, version = parse_sdist_filename(filename)
            metadata = parse_metadata(info.read_bytes())
        except (OSError, ValueError):
            return None

        # Keep release components such as 1 and 1.0 distinct.
        if (
            canonicalize_name(metadata.name) != name
            or str(metadata.version) != str(version)
            or not metadata_deps_are_static(metadata)
            or metadata.dynamic.intersection({"metadata-version", "name", "version"})
        ):
            return None

        if "requires-python" in metadata.dynamic:
            project = project_with_static_requires_python(document, name)
            if project is None or not _matches_archive_fields(project, metadata):
                return None

            metadata.requires_python = parse_project_requires_python(
                project.get("requires-python")
            )
        return metadata


def _matches_archive_fields(
    project: Mapping[str, object], metadata: WheelMetadata
) -> bool:
    """Check the identity and dependency fields taken from PKG-INFO."""
    dynamic = require_string_list(project.get("dynamic", []), "[project].dynamic")
    expected_version = None if "version" in dynamic else str(metadata.version)
    if "name" in dynamic or project.get("version") != expected_version:
        return False

    # Even dynamic dependency tables can contain static entries. Let the build
    # policy handle those instead of reconciling two requirement lists here.
    return (
        project.get("dependencies", []) == []
        and project.get("optional-dependencies", {}) == {}
        and (not metadata.requires_dist or "dependencies" in dynamic)
        and (not metadata.provides_extra or "optional-dependencies" in dynamic)
    )


def _declared_build_entry(
    source: VcsSource | ArchiveSource, *, commit: str | None = None
) -> BuildMetadataEntry | None:
    """Use the run's cache directory after the source identity has been verified."""
    if not source.cache_built_metadata:
        return None

    scope = current_cache.get()
    if scope is None or scope.directory is None:
        return None

    # The declared URL includes the subdirectory and any archive hashes.
    identity = (source.url,) if commit is None else (source.url, commit)
    return BuildMetadataEntry(
        OnDiskCache(scope.directory, source.url), source.name, identity
    )


def _materialize_vcs(
    request: SourceRequest,
    source: VcsSource,
    build_config: ResolveInputs | None,
    *,
    port: FetchPort,
    transport_factory: Callable[[], AsyncHttpTransport] | None = None,
) -> SourceMaterialization:
    """Clone ``source`` and read the checkout the same way as a directory."""
    if request.vcs_cache_dir is None:
        msg = (
            f"vcs source {source.name!r} declared but no"
            f" vcs_cache_dir was supplied to Provider"
        )
        raise UnsupportedSdistError(msg)

    cache = current_cache.get()
    try:
        parsed = VcsRequest.parse(source.url)
        clone = _prepare_vcs_clone(
            request.vcs_cache_dir,
            parsed,
            require_pin=request.require_pin,
            offline=port.offline,
            cache=cache,
        )
    except VcsCloneError as exc:
        report = error_message(exc).prefixed(f"vcs source {source.name!r}: ")
        raise UnsupportedSdistError(report) from exc

    # The cache dir can be relative, and a file URI needs an absolute path.
    root = clone.path.resolve()
    path = root
    if clone.subdirectory:
        try:
            path = (root / clone.subdirectory).resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            msg = f"{source.descriptor}: cannot resolve the source subdirectory"
            raise UnsupportedSdistError(msg) from exc
        if not path.is_relative_to(root):
            msg = f"{source.descriptor}: source subdirectory leaves the checkout"
            raise UnsupportedSdistError(msg)

    key = (path, clone.commit_sha, request.build_policy, source.cache_built_metadata)
    metadata = cache.vcs_metadata.get(key) if cache is not None else None
    if metadata is None:
        metadata = extract_source_metadata(
            path,
            descriptor=source.descriptor,
            policy=request.build_policy,
            kind="vcs",
            offline=port.offline,
            build_config=build_config,
            transport_factory=transport_factory,
            tree=_CachedSourceTree(
                root, _declared_build_entry(source, commit=clone.commit_sha)
            ),
        )
        if cache is not None:
            cache.vcs_metadata[key] = metadata

    return SourceMaterialization(
        path=path, metadata=metadata, commit_sha=clone.commit_sha
    )


def _has_no_project_file(path: Path) -> bool:
    """Whether ``path`` gives a :pep:`517` backend nothing to invoke.

    Tests the same states as ``_build.runner._read_pyproject``, so a tree
    refused here and one the build path gives up on are described in the
    same words.
    """
    return (
        path_state(path / "pyproject.toml") is PathState.ABSENT
        and not path_state(path / "setup.py").should_read
    )


def extract_source_metadata(
    path: Path,
    *,
    descriptor: str,
    policy: BuildPolicy,
    kind: str,
    offline: bool,
    build_config: ResolveInputs | None,
    tree: _CachedSourceTree | LocalSource | None = None,
    transport_factory: Callable[[], AsyncHttpTransport] | None = None,
) -> WheelMetadata:
    """Read directory metadata under the backend ``policy``.

    ``kind`` is ``"local"`` for :class:`LocalSource` directories (admitted at
    :attr:`BuildPolicy.BUILD_LOCAL` and above); ``"vcs"`` for :class:`VcsSource`
    clones and ``"archive"`` for extracted :class:`ArchiveSource` trees both
    build only at :attr:`BuildPolicy.BUILD_REMOTE`, like a remote sdist.

    ``tree`` identifies the cached clone or extracted archive, or the declared
    local source. A standard sdist can supply final core metadata. Dynamic
    builds receive a disposable copy of a cached tree. Local-source builds
    use the caller's path.

    An unreadable ``pyproject.toml`` is a read failure at every policy level,
    since the build path cannot read it either.  A tree holding neither a
    ``pyproject.toml`` nor a ``setup.py`` is refused the same way: no policy
    level gives the backend anything to invoke.
    """
    # Imported in-function so tests can patch the module attribute, and to keep
    # the hook runner and wheel installer off the import
    # path of a resolve that never invokes a backend.
    from . import build_backend
    from .build_backend import BuildBackendError

    try:
        document = build_backend.read_source_pyproject(path)
    except BuildBackendError as exc:
        report = error_message(exc).prefixed(f"{descriptor}: ")
        raise UnsupportedSdistError(report) from exc

    metadata = build_backend.static_metadata_from_document(document)
    remote = tree if isinstance(tree, _CachedSourceTree) else None
    if metadata is None and remote is not None:
        metadata = remote.sdist_metadata(document)
    if metadata is not None:
        return metadata

    if _has_no_project_file(path):
        msg = f"{descriptor}: no pyproject.toml or setup.py at {path}"
        raise UnsupportedSdistError(msg)

    minimum = BuildPolicy.BUILD_LOCAL if kind == "local" else BuildPolicy.BUILD_REMOTE
    if policy not in (minimum, BuildPolicy.BUILD_REMOTE):
        msg = (
            f"{descriptor} at {path} has dynamic metadata; building requires"
            f" build-policy '{minimum.value}' but the effective policy is"
            f" '{policy.value}'"
        )
        raise SourceBuildPolicyError(msg)

    try:
        extract = partial(
            build_backend.extract_metadata,
            config=build_config,
            transport_factory=transport_factory,
            offline=offline,
        )
        if kind == "local" and build_config is not None:
            return _local_backend_metadata(path, extract, offline=offline, tree=tree)

        if remote is not None and remote.build_entry is not None:
            cached = remote.build_entry.read()
            if cached is not None:
                return cached

            extract = partial(extract, on_metadata=remote.build_entry.store)

        with _source_for_build(
            path, remote.root if remote is not None else None
        ) as build_path:
            return extract(build_path)
    except (BuildBackendError, _SourceCopyError) as exc:
        report = error_message(exc).prefixed(f"{descriptor}: ")
        raise UnsupportedSdistError(report) from exc


def _local_backend_metadata(
    path: Path,
    build: _BackendReader,
    *,
    offline: bool,
    tree: _CachedSourceTree | LocalSource | None,
) -> WheelMetadata:
    """Build once per local checkout after the target has permitted the build."""
    cache = current_cache.get()
    if cache is None:
        return build(path)

    path = realpath(path)
    try:
        directory = path.stat()
    except OSError:
        # Let the backend report the normal error if the source has disappeared.
        return build(path)

    # A different checkout may have replaced the directory at the same path.
    key = (path, directory.st_dev, directory.st_ino, offline)
    metadata = cache.local_metadata.get(key)
    if metadata is None:
        if (
            not offline
            and cache.directory is not None
            and isinstance(tree, LocalSource)
            and tree.cache_built_metadata
        ):
            metadata = _cached_local_build(
                path, source=tree, cache_dir=cache.directory, extract=build
            )
        else:
            metadata = build(path)
        cache.local_metadata[key] = metadata
    return metadata


def _cached_local_build(
    path: Path, *, source: LocalSource, cache_dir: Path, extract: _BackendReader
) -> WheelMetadata:
    """Use cached metadata only while the declared source contents match."""
    root = realpath(Path(source.path))
    if not path.is_relative_to(root) or realpath(cache_dir).is_relative_to(root):
        return extract(path)

    digest = source_tree_digest(root)
    if digest is None:
        return extract(path)

    uri = path.as_uri()
    entry = BuildMetadataEntry(
        OnDiskCache(cache_dir, uri),
        source.name,
        ("local-content-v1", uri, digest),
    )
    saved = entry.read()
    if saved is not None:
        return saved

    def store(metadata: WheelMetadata, text: str) -> None:
        if source_tree_digest(root) == digest:
            entry.store(metadata, text)

    return extract(path, on_metadata=store)


def _fetch_archive_bytes(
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


def _prepare_archive_tree(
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
    if _is_published(target) and declared <= _verified_hashes(target):
        return _extracted_root(target), parsed

    data = _fetch_archive_bytes(request.package, source, parsed, port=port)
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


def _is_published(target: Path) -> bool:
    """Whether ``target`` holds a completed, usable extraction.

    An unreadable marker or missing recorded root makes the entry a cache miss.
    """
    return (
        path_state(target / _COMPLETE_MARKER) is PathState.FILE
        and _cached_archive_root(target) is not None
    )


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

    The record is written with the completion marker, so a tree whose record is
    missing or unreadable covers nothing and is refetched rather than trusted.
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


# Extraction (this function and _extract_archive) is excluded from coverage: a
# cold archive needs the PEP 706 tar data filter (Python 3.10.12+), and
# setup-python has no such build for macOS-arm64 or Windows, where it installs
# 3.10.11 (python.org shipped no 3.10 installer past it).  The extraction tests
# skip there.  The cache-hit test and the download-and-verify guards sit in
# _prepare_archive_tree and _fetch_archive_bytes above, gated on every runner.
# Remove the pragmas when that 3.10 cell is dropped or 3.10 reaches EOL
# (2026-10).
def _materialize_archive(
    request: SourceRequest,
    source: ArchiveSource,
    build_config: ResolveInputs | None,
    *,
    port: FetchPort,
    transport_factory: Callable[[], AsyncHttpTransport] | None = None,
) -> SourceMaterialization:  # pragma: no cover (tar data filter)
    """Materialise ``source`` from its extracted tree, downloading if needed.

    Every hash ``source`` declares is checked: against the downloaded bytes in
    :func:`_fetch_archive_bytes`, or against the record the extraction left when
    the cached tree is reused.  The extracted tree then takes the same path as a
    LocalSource.
    """
    root, parsed = _prepare_archive_tree(request, source, port=port)

    path = root / parsed.subdirectory if parsed.subdirectory else root
    metadata = extract_source_metadata(
        path,
        descriptor=source.descriptor,
        policy=request.build_policy,
        kind="archive",
        offline=port.offline,
        build_config=build_config,
        transport_factory=transport_factory,
        tree=_CachedSourceTree(root, _declared_build_entry(source), archive=parsed),
    )
    return SourceMaterialization(path=path, metadata=metadata, commit_sha=None)


def _extract_archive(
    cache_dir: Path,
    digest: str,
    data: bytes,
    verified: tuple[tuple[str, str], ...],
) -> Path:  # pragma: no cover (tar data filter; see _materialize_archive)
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

    if not _is_published(target):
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
                if not _is_published(target):
                    shutil.rmtree(target, ignore_errors=True)
                    with suppress(OSError):
                        tmp.rename(target)
                if not _is_published(target):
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
