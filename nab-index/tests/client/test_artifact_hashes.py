"""Decode file and metadata hashes from an index response."""

from __future__ import annotations

import pytest

from nab_index.simple.hashes import parse_hash_table, select_artifact_hash, sidecar_hash

_SHA256 = "a" * 64
_SHA384 = "b" * 96
_SHA512 = "f" * 128
_MD5 = "b" * 32


@pytest.mark.parametrize(
    "table",
    [
        {"sha256": 123},
        {7: _SHA256},
        "sha256:abc",
        {},
        {"sha256": ""},
        {"sha256": "not-a-digest"},
        {"sha256": "0123abcd\nbeef"},
        True,
    ],
)
def test_invalid_entries_provide_no_digest(table: object) -> None:
    hashes = parse_hash_table(table)

    assert hashes == ()
    assert select_artifact_hash(hashes) is None
    assert sidecar_hash(table) is None


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        ({"sha256": _SHA256}, (("sha256", _SHA256),)),
        ({"SHA256": _SHA256.upper()}, (("sha256", _SHA256),)),
        ({"sha256": _SHA256, "md5": _MD5}, (("sha256", _SHA256), ("md5", _MD5))),
        ({"sha256": _SHA256, "md5": 123}, (("sha256", _SHA256),)),
        ({"sha256": "", "sha512": _SHA512}, (("sha512", _SHA512),)),
        ({"sha256": "deadbeef ", "sha512": _SHA512}, (("sha512", _SHA512),)),
    ],
)
def test_file_and_sidecar_keep_usable_hashes(
    table: dict[str, str | int], expected: tuple[tuple[str, str], ...]
) -> None:
    assert parse_hash_table(table) == expected
    assert sidecar_hash(table) == expected[0]


@pytest.mark.parametrize(
    ("hashes", "selected"),
    [
        ((("sha512", _SHA512), ("sha256", _SHA256)), ("sha256", _SHA256)),
        ((("sha512", _SHA512), ("sha384", _SHA384)), ("sha384", _SHA384)),
        ((("sha512", _SHA512),), ("sha512", _SHA512)),
        ((("sha256", ""), ("sha512", _SHA512)), ("sha512", _SHA512)),
        ((("sha256", ""),), None),
        ((("md5", "d" * 32),), None),
        ((), None),
    ],
)
def test_prefer_an_accepted_nonempty_digest(
    hashes: tuple[tuple[str, str], ...], selected: tuple[str, str] | None
) -> None:
    assert select_artifact_hash(hashes) == selected
