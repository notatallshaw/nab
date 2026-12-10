"""Decode and select file and sidecar digests from index responses."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_provider.digest",
    "sys",
)

import sys

from ..digest import is_hex_digest

__all__ = [
    "ACCEPTED_HASH_ALGORITHMS",
    "parse_hash_table",
    "select_artifact_hash",
    "sidecar_hash",
]


# Verification order; sha256 is pip's hash-checking baseline.
ACCEPTED_HASH_ALGORITHMS: tuple[str, ...] = ("sha256", "sha384", "sha512")


def parse_hash_table(value: object) -> tuple[tuple[str, str], ...]:
    """Return a PEP 691 ``hashes`` table as ``(algorithm, hex_digest)`` pairs.

    PEP 503/691 mandate no case for either half, so both are lowercased here
    and no later comparison has to.  A digest that is not hex can never match a
    file's bytes, so it is dropped.  Algorithm names are interned: they come
    from a tiny fixed vocabulary and repeat once per file.
    """
    if not isinstance(value, dict):
        return ()

    # The common case is a single hash; skip the list build.
    if len(value) == 1:
        ((algo, digest),) = value.items()
        if isinstance(algo, str) and isinstance(digest, str) and is_hex_digest(digest):
            return ((sys.intern(algo.lower()), digest.lower()),)
        return ()

    out: list[tuple[str, str]] = []
    for algo, digest in value.items():
        if isinstance(algo, str) and isinstance(digest, str) and is_hex_digest(digest):
            out.append((sys.intern(algo.lower()), digest.lower()))

    return tuple(out)


def select_artifact_hash(
    hashes: tuple[tuple[str, str], ...],
) -> tuple[str, str] | None:
    """Pick the preferred ``(algo, hex)`` to verify, or ``None`` if none qualify.

    Walks :data:`ACCEPTED_HASH_ALGORITHMS` in order, so sha256 is preferred,
    then sha384, then sha512. An empty set, an empty digest, or only unaccepted
    algorithms (md5) yields ``None``.
    """
    by_algo = {algo.lower(): digest.lower() for algo, digest in hashes}
    for algo in ACCEPTED_HASH_ALGORITHMS:
        digest = by_algo.get(algo)
        if digest:
            return (algo, digest)
    return None


def sidecar_hash(value: object) -> tuple[str, str] | None:
    """Return the ``(algo, hex)`` to verify a PEP 714 metadata value against.

    ``value`` is the entry's ``core-metadata`` / ``dist-info-metadata`` field.
    A bare ``true`` (sidecar exists, no hash), a digest that is not hex, or a
    table with no accepted algorithm yields ``None``.
    """
    if not isinstance(value, dict):
        return None

    published = tuple(
        (algo, digest)
        for algo, digest in value.items()
        if isinstance(algo, str) and isinstance(digest, str) and is_hex_digest(digest)
    )
    return select_artifact_hash(published)
