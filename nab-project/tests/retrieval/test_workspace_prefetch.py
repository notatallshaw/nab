"""Overlap index reads with a required source download."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import respx
from packaging.ranges import VersionRange
from packaging.specifiers import SpecifierSet
from packaging.version import Version

from nab_index.http.httpx import HttpxAsyncTransport
from nab_project.fetch.coordinator import FetchCoordinator
from nab_provider.index.store import sdist_artifact_key
from nab_provider.provider import Provider
from nab_provider.sources.model import LocalSource
from nab_provider.targets.model import ResolveTarget
from nab_provider.targets.tags import PlatformSpec
from nab_provider.testing import make_metadata, make_sdist


def member(root: Path, name: str, fields: str) -> LocalSource:
    path = root / name
    path.mkdir()
    (path / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\n{fields}\n', encoding="utf-8"
    )
    return LocalSource(name, str(path), workspace_member_path=name)


@respx.mock
def test_workspace_listing_starts_before_sdist_finishes(tmp_path: Path) -> None:
    sources = [
        member(tmp_path, "too-new", 'version="1"\nrequires-python=">=3.13"'),
        member(tmp_path, "outside", 'version="2"\ndependencies=["wrong-version"]'),
        member(
            tmp_path,
            "app",
            """version = "1"
dependencies = [
    "other @ https://example.org/other.zip",
    "unused; python_version < '3'",
    "too-new",
]
[project.optional-dependencies]
docs = ["sphinx>=6", "sphinx<9"]
tests = ["pytest"]
""",
        ),
    ]
    roots = {source.name: VersionRange.full() for source in sources}
    roots["outside"] = SpecifierSet("<2").to_range()
    route = respx.get("https://pypi.org/simple/sphinx/").respond(json={"files": []})
    fetched = threading.Event()
    sdist = make_sdist()
    key = sdist_artifact_key(sdist.version, sdist.url)
    metadata = make_metadata("pkg", "1.0", metadata_version="2.4")

    with (
        FetchCoordinator(HttpxAsyncTransport(), on_fetch=fetched.set) as coordinator,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        provider = Provider(
            coordinator,
            target=ResolveTarget.for_declared(
                python_version="3.11", spec=PlatformSpec("linux_x86_64")
            ),
            root_requirements=roots,
            root_extras={("app", "docs")},
            local_sources=sources,
        )
        provider.versions_cache["pkg"] = [(Version("1.0"), sdist)]

        # Hold the source request open until a workspace listing arrives.
        coordinator.index.get_or_create_pending(("sdist", "pkg", key))
        result = pool.submit(provider.get_dependencies, "pkg", Version("1.0"))
        try:
            assert fetched.wait(timeout=5)
            assert route.call_count == 1
            assert not result.done()
        finally:
            coordinator.index.store_sdist_metadata("pkg", key, metadata)

        assert result.result() == {}
        assert provider.speculative_listings == {
            "sphinx": SpecifierSet(">=6,<9").to_range()
        }
        assert not provider.consulted_markers


def test_workspace_scan_resumes_only_while_waiting(tmp_path: Path) -> None:
    members = iter(
        [
            member(tmp_path, "broken", "version = ["),
            member(tmp_path, "dynamic", 'dynamic = ["version"]'),
            member(tmp_path, "one", 'version = "1"'),
            member(tmp_path, "two", 'version = "1"'),
        ]
    )
    waiter = threading.Event()
    with FetchCoordinator(HttpxAsyncTransport()) as coordinator:
        scan = coordinator.workspace_metadata_while_waiting(waiter, members)
        assert next(scan).name == "one"
        waiter.set()
        assert list(scan) == []

        later = coordinator.workspace_metadata_while_waiting(threading.Event(), members)
        assert [metadata.name for metadata in later] == ["two"]


def test_offline_skips_workspace_prefetch(tmp_path: Path) -> None:
    source = member(tmp_path, "app", 'version = "1"')
    with FetchCoordinator(HttpxAsyncTransport(), offline=True) as coordinator:
        scan = coordinator.workspace_metadata_while_waiting(
            threading.Event(), iter([source])
        )
        assert list(scan) == []


@respx.mock
def test_busy_fetcher_leaves_members_for_the_next_download(tmp_path: Path) -> None:
    source = member(tmp_path, "app", 'version = "1"')
    members = iter([source])
    release = threading.Event()

    def respond(request: httpx.Request) -> httpx.Response:
        assert release.wait(timeout=5)
        return httpx.Response(200, json={"files": []})

    respx.get("https://pypi.org/simple/busy/").mock(side_effect=respond)
    with FetchCoordinator(HttpxAsyncTransport(), max_concurrency=1) as coordinator:
        pending = coordinator.request_listing("busy")
        try:
            assert not pending.is_set()
            scan = coordinator.workspace_metadata_while_waiting(pending, members)
            assert list(scan) == []
            assert next(members) is source
        finally:
            release.set()

        assert pending.wait(timeout=5)
