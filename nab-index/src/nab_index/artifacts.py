"""Keys shared by artifact readers and their consumers."""

from __future__ import annotations

__lazy_modules__ = ("hashlib", "packaging.utils", "packaging.version")

from functools import lru_cache
from hashlib import sha256

from packaging.utils import canonicalize_version
from packaging.version import Version


def sdist_artifact_key(version: str, url: str) -> str:
    """Key an sdist by its normalized version and archive URL."""
    version = canonicalize_version(version)
    return "artifact-" + sha256(f"{version}\0{url}".encode()).hexdigest()


@lru_cache(maxsize=65536)
def intern_version(version_str: str) -> Version:
    """Return a shared :class:`Version` for ``version_str``.

    The same version string recurs across a project's per-platform
    wheels, so sharing the parsed object saves the PEP 440 regex walk on
    every duplicate.  ``Version`` is immutable in ``packaging``, so the
    shared instance is safe.
    """
    return Version(version_str)
