"""Bind dependency inputs to local files or hash-verified archive declarations."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from nab_index.archive.files import read_archive_files, source_relative_path
from nab_index.archive.sdist import verify_sdist_hash
from nab_index.cache import dependency_inputs
from nab_index.urls import strip_userinfo
from nab_provider.digest import is_hex_digest
from nab_provider.sources.archive import ArchiveRequest

from .dependencies import dependency_input_requirements
from .errors import InputChangedError
from .prepared import LocalInputSnapshot

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

__all__ = ["DependencySourceReader"]

_SHA256_HEX_LENGTH = 64


def _archive_input(declaration: Mapping[str, object]) -> tuple[ArchiveRequest, str]:
    """Validate the archive location and immutable source identity."""
    url = declaration.get("url")
    digest = declaration.get("sha256")
    if not isinstance(url, str) or not isinstance(digest, str):
        msg = "remote dependency inputs need a URL and SHA-256 hash"
        raise TypeError(msg)
    if len(digest) != _SHA256_HEX_LENGTH or not is_hex_digest(digest):
        msg = "dependency input SHA-256 must contain 64 hexadecimal digits"
        raise ValueError(msg)
    digest = digest.lower()
    if "#" in url:
        msg = "use sha256 and projects.path instead of archive URL fragments"
        raise ValueError(msg)
    request = ArchiveRequest.parse(url)
    return request, digest


class DependencySourceReader:
    """Read declarations without keeping whole source trees in the cache."""

    def __init__(
        self,
        root: Path,
        cache_dir: Path | None,
        fetch: Callable[[str], bytes],
        *,
        offline: bool = False,
    ) -> None:
        """Keep cache and network policy for one input preparation operation."""
        self._root = root.absolute()
        self._cache_dir = (
            None if cache_dir is None else cache_dir / dependency_inputs.BUCKET
        )
        self._fetch = fetch
        self._offline = offline
        self._local_inputs: dict[Path, LocalInputSnapshot] = {}

    @property
    def local_inputs(self) -> tuple[LocalInputSnapshot, ...]:
        """Expose the local declaration files this reader has checked."""
        return tuple(self._local_inputs.values())

    def requirements(
        self,
        source: Mapping[str, object],
        selection: Mapping[str, object],
    ) -> list[str]:
        """Read selected declarations from one local or hash-pinned source."""
        return dependency_input_requirements(
            selection, self._bind(source), root=self._root
        )

    def _bind(self, declaration: Mapping[str, object]) -> Callable[[str], str]:
        """Bind one declared source; fetching remains lazy until a file is needed."""
        if unknown := declaration.keys() - {"path", "url", "sha256"}:
            msg = f"unknown input source keys: {sorted(unknown)}"
            raise ValueError(msg)
        local = declaration.get("path")
        if local is not None:
            if not isinstance(local, str):
                msg = "dependency input path must be a string"
                raise TypeError(msg)
            if "url" in declaration or "sha256" in declaration:
                msg = "dependency input path cannot be combined with URL/hash"
                raise ValueError(msg)

            root = self._root / local
            return partial(_read_local_input, root, root.resolve(), self._local_inputs)

        request, digest = _archive_input(declaration)
        return self._archive_reader(request, digest)

    def _archive_reader(
        self, request: ArchiveRequest, digest: str
    ) -> Callable[[str], str]:
        """Share one verified archive across the files read from this source."""
        url = request.url
        verified_archive: bytes | None = None

        def read_archive(relative: str) -> str:
            nonlocal verified_archive
            relative = source_relative_path(relative)
            if self._cache_dir is not None:
                cached = dependency_inputs.read_text(self._cache_dir, digest, relative)
                if cached is not None:
                    return cached
            if self._offline:
                msg = (
                    f"dependency input {strip_userinfo(url)}: {relative} is not cached"
                )
                raise ValueError(msg)
            if verified_archive is None:
                data = self._fetch(request.url)
                verify_sdist_hash(data, ("sha256", digest))
                verified_archive = data

            text = read_archive_files(verified_archive, [relative])[relative]
            if self._cache_dir is not None:
                dependency_inputs.write_text(self._cache_dir, digest, relative, text)
            return text

        return read_archive


def _read_local_input(
    root: Path,
    resolved_root: Path,
    inputs: dict[Path, LocalInputSnapshot],
    relative: str,
) -> str:
    """Read a declaration within its source tree and remember how it was addressed."""
    path = root / source_relative_path(relative)
    resolved = path.resolve()
    if not resolved.is_relative_to(resolved_root):
        msg = f"dependency input file escapes {resolved_root}"
        raise ValueError(msg)

    text = resolved.read_text(encoding="utf-8")
    snapshot = LocalInputSnapshot(path, resolved, text)
    if inputs.setdefault(path, snapshot) != snapshot:
        msg = f"project inputs changed while locking: {path}"
        raise InputChangedError(msg)

    return text
