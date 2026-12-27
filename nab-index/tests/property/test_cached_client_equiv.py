"""Observational equivalence: ``CachedAsyncSimpleClient`` vs ``AsyncSimpleClient``.

Over identical scripted responses, the cached client must return the same
listings as the uncached client; a warm cache must serve identical results
without any transport call; stale entries revalidated via 304 must equal
the cached parse, via 200 must equal the new body's parse.  PEP 658
metadata is immutable once verified; a hash mismatch must raise and must
not poison the cache.

Also fuzzes ``parse_files`` over random PEP 691 JSON: preserves yank flags,
drops name-mismatched files, lowercases hex digests, never keeps a negative size.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from hypothesis import given
from hypothesis import strategies as st

from nab_index.cache import OnDiskCache
from nab_index.errors import MetadataHashMismatchError
from nab_index.simple._records import parse_files
from nab_index.simple.cached import CachedAsyncSimpleClient
from nab_index.simple.client import AsyncSimpleClient
from nab_index.simple.json_values import JsonObject

from ..http_fixtures import QueueTransport, Response
from .settings import PROPERTY_SETTINGS

pytestmark = [pytest.mark.property, pytest.mark.anyio]

INDEX = "https://idx.example/simple/"


@asynccontextmanager
async def _cached(
    transport: QueueTransport,
) -> AsyncGenerator[tuple[CachedAsyncSimpleClient, OnDiskCache], None]:
    """Give each generated example a clean cache and drain writes before cleanup."""
    with TemporaryDirectory() as directory:
        cache = OnDiskCache(Path(directory), INDEX)
        async with CachedAsyncSimpleClient(transport, cache, INDEX) as client:
            yield client, cache


pkg_names = st.from_regex(r"[a-z][a-z0-9]{0,5}", fullmatch=True)
versions = st.sampled_from(["1.0", "2.0.0", "0.1.dev1", "1!1.0", "1.0+local", "3"])
hex_chars = "0123456789abcdefABCDEF"


@st.composite
def file_entries(draw: st.DrawFn, package: str) -> JsonObject:
    """Generate a PEP 691 wheel, sdist, or invalid file entry."""
    kind = draw(st.integers(min_value=0, max_value=4))
    version = draw(versions)
    name = package if kind < 3 else draw(pkg_names)
    if kind in (0, 3):
        filename = f"{name}-{version}-py3-none-any.whl"
    elif kind in (1, 4):
        filename = f"{name}-{version}.tar.gz"
    else:
        filename = draw(st.text(max_size=20)) + draw(
            st.sampled_from([".whl", ".tar.gz", ".txt"])
        )
    entry: JsonObject = {
        "filename": filename,
        "url": draw(
            st.sampled_from(
                [f"https://files.example/{filename}", filename, f"../pool/{filename}"]
            )
        ),
    }
    if draw(st.booleans()):
        entry["yanked"] = draw(st.sampled_from([True, False, "reason", ""]))
    if draw(st.booleans()):
        entry["hashes"] = {
            "sha256": draw(st.text(alphabet=hex_chars, min_size=4, max_size=16))
        }
    if draw(st.booleans()):
        entry["requires-python"] = ">=3.9"
    if draw(st.booleans()):
        entry["core-metadata"] = draw(st.sampled_from([True, False, {"sha256": "ab"}]))
    if draw(st.booleans()):
        entry["size"] = draw(st.integers(min_value=-5, max_value=10**6))
    return entry


@st.composite
def listings(draw: st.DrawFn) -> tuple[str, list[JsonObject]]:
    """Choose each file independently for a package's project page."""
    package = draw(pkg_names)
    entries = draw(st.lists(file_entries(package), max_size=6))
    return package, entries


def _body(package: str, entries: list[JsonObject]) -> bytes:
    return json.dumps({"name": package, "files": entries}).encode()


@given(data=listings())
@PROPERTY_SETTINGS
async def test_cached_equals_uncached_first_call(
    data: tuple[str, list[JsonObject]],
) -> None:
    """A cold cached client returns exactly what the plain client returns."""
    package, entries = data
    body = _body(package, entries)
    headers = {"Cache-Control": "max-age=10000", "ETag": '"e1"'}
    response = Response(body, headers=headers)
    plain = QueueTransport([response])
    cached = QueueTransport([response])

    async with AsyncSimpleClient(plain, INDEX) as client:
        expected = await client.get_listing(package)
    async with _cached(cached) as (reader, _):
        actual = await reader.get_listing(package)

    assert actual == expected
    assert [url for url, _ in plain.calls] == [f"{INDEX}{package}/"]
    assert [url for url, _ in cached.calls] == [f"{INDEX}{package}/"]


@given(data=listings())
@PROPERTY_SETTINGS
async def test_warm_fresh_cache_serves_identically_without_network(
    data: tuple[str, list[JsonObject]],
) -> None:
    """A fresh entry serves the same files without a second request."""
    package, entries = data
    response = Response(
        _body(package, entries), headers={"Cache-Control": "max-age=10000"}
    )
    transport = QueueTransport([response])

    async with _cached(transport) as (client, _):
        first = await client.get_listing(package)
        second = await client.get_listing(package)

    assert second == first
    assert [url for url, _ in transport.calls] == [f"{INDEX}{package}/"]


@given(data=listings())
@PROPERTY_SETTINGS
async def test_stale_304_revalidation_equals_cached_parse(
    data: tuple[str, list[JsonObject]],
) -> None:
    """A 304 refreshes the saved listing without replacing the response body."""
    package, entries = data
    body = _body(package, entries)
    transport = QueueTransport(
        [
            Response(body, headers={"Cache-Control": "max-age=0", "ETag": '"e1"'}),
            Response(b"", status_code=304, headers={"Cache-Control": "max-age=10000"}),
        ]
    )

    async with _cached(transport) as (client, _):
        first = await client.get_listing(package)
        second = await client.get_listing(package)
        assert len(transport.calls) == 2

        third = await client.get_listing(package)

    assert third == second == first
    assert [url for url, _ in transport.calls] == [f"{INDEX}{package}/"] * 2
    headers = transport.calls[1][1]
    assert headers is not None
    assert headers.get("If-None-Match") == '"e1"'


@given(data=listings(), replacement=st.data())
@PROPERTY_SETTINGS
async def test_stale_200_revalidation_serves_new_body(
    data: tuple[str, list[JsonObject]], replacement: st.DataObject
) -> None:
    """The new body replaces the old listing and supplies the next fresh hit."""
    package, entries = data

    # Generate both pages for the requested project so replacement files can match.
    changed = replacement.draw(st.lists(file_entries(package), max_size=6))
    body = _body(package, changed)
    transport = QueueTransport(
        [
            Response(
                _body(package, entries),
                headers={"Cache-Control": "max-age=0", "ETag": '"e1"'},
            ),
            Response(body, headers={"Cache-Control": "max-age=10000"}),
        ]
    )

    async with _cached(transport) as (client, _):
        await client.get_listing(package)
        second = await client.get_listing(package)
        assert len(transport.calls) == 2

        third = await client.get_listing(package)

    assert third == second
    assert second.files == parse_files(json.loads(body), INDEX, package)
    assert [url for url, _ in transport.calls] == [f"{INDEX}{package}/"] * 2


@given(
    package=pkg_names,
    version=versions,
    text=st.text(max_size=50),
    digest_ok=st.booleans(),
)
@PROPERTY_SETTINGS
async def test_metadata_hash_gate_and_immutability(
    package: str, version: str, text: str, digest_ok: bool
) -> None:
    """A verified sidecar is cached forever; a mismatch raises and caches nothing."""
    body = text.encode()
    good = hashlib.sha256(body).hexdigest()
    bad = ("0" * 64) if good[0] != "0" else ("1" * 64)
    murl = "https://files.example/m.metadata"
    transport = QueueTransport(
        [Response(body), Response(b"CHANGED" if digest_ok else body)]
    )

    async with _cached(transport) as (client, cache):
        if not digest_ok:
            with pytest.raises(MetadataHashMismatchError):
                await client.get_metadata_text(package, version, murl, ("sha256", bad))

            assert cache.get_metadata(package, murl) is None

        actual = await client.get_metadata_text(
            package, version, murl, ("sha256", good)
        )

        assert actual == text
        assert cache.get_metadata(package, murl) == text

        # A later lookup can use the verified copy without another network read.
        assert await client.get_metadata_text(package, version, murl, None) == text

    assert [url for url, _ in transport.calls] == [murl] * (1 if digest_ok else 2)


@given(data=listings())
@PROPERTY_SETTINGS
def test_parse_files_postconditions(data: tuple[str, list[JsonObject]]) -> None:
    """Retain withdrawal state while rejecting foreign names and invalid fields."""
    package, entries = data
    files = parse_files({"name": package, "files": [*entries]}, INDEX, package)
    live_files = parse_files(
        {"name": package, "files": [{**entry, "yanked": False} for entry in entries]},
        INDEX,
        package,
    )

    assert [(file.filename, file.url) for file in files] == [
        (file.filename, file.url) for file in live_files
    ]
    for f in files:
        candidates = [e for e in entries if e["filename"] == f.filename]
        assert any(f.yanked == (e.get("yanked") or False) for e in candidates)
        # Name always matches the queried package (pkg_names are canonical).
        assert f.filename.startswith((package, package.replace("-", "_")))
        for _algo, digest in f.hashes:
            assert digest == digest.lower()
        if f.size is not None:
            assert f.size >= 0
