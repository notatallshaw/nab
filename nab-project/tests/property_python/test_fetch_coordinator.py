"""Exercise the fetch queue with concurrent requests, delays and index errors.

Wait for every reply and check it against the requested file. A missing
reply would block resolution indefinitely. Duplicates, including listing
prefetches, must reach the index at most once per artifact.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Literal, NoReturn

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from nab_index.fetch import RangeMetadataResult, RangeOutcome
from nab_project._compat import override
from nab_project.fetch.coordinator import FetchCoordinator
from nab_provider.index.files import SdistFile, WheelFile
from nab_provider.index.listing import ListingResult
from nab_provider.index.store import sdist_artifact_key
from nab_provider.testing import make_sdist, make_wheel

if TYPE_CHECKING:
    from packaging.utils import NormalizedName

    from nab_provider.index.store import InMemoryIndex

pytestmark = pytest.mark.property

PACKAGES = ["alpha", "beta", "gamma"]
VERSIONS = ["1.0", "2.0", "3.0"]
DELAYS = [0.0, 0.001, 0.003]

EVENT_TIMEOUT = 15.0

# Each example spins up a real fetcher thread, so the example budget
# stays small to keep the file fast.
COORDINATOR_SETTINGS = settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

FileRequestKind = Literal["metadata", "range", "sdist", "sdist-archive"]
RequestKey = tuple[Literal["listing"], str] | tuple[FileRequestKind, str, str]
ResponsePlan = dict[RequestKey, tuple[Literal["ok", "err"], float]]
FetchAction = tuple[FileRequestKind | Literal["batch", "listing"], str, str]


def _metadata_url(package: str, version: str) -> str:
    return make_wheel(version, package=package).url + ".metadata"


def _sdist_url(package: str, version: str) -> str:
    return make_sdist(version, package=package).url


class FakeClient:
    """Stands in for the index client inside the fetcher loop."""

    def __init__(
        self, plan: ResponsePlan, listing_has_metadata: dict[str, bool]
    ) -> None:
        self.plan = plan
        self.listing_has_metadata = listing_has_metadata
        self.calls: Counter[RequestKey] = Counter()
        self.closed = False

    async def _respond(self, key: RequestKey) -> None:
        # Only the event loop writes the counter. Tests read it after shutdown.
        self.calls[key] += 1
        mode, delay = self.plan.get(key, ("ok", 0.0))

        if delay:
            await asyncio.sleep(delay)
        if mode == "err":
            msg = f"boom {key}"
            raise RuntimeError(msg)

    async def get_listing(self, package: str) -> ListingResult:
        await self._respond(("listing", package))
        has_metadata = self.listing_has_metadata.get(package, False)
        files: list[WheelFile | SdistFile] = [
            make_wheel(version, package=package, has_metadata=has_metadata)
            for version in VERSIONS
        ]
        files.append(make_sdist(VERSIONS[0], package=package))
        return ListingResult(files)

    async def get_metadata_text(
        self,
        package: str,
        version: str,
        metadata_url: str,
        metadata_hash: tuple[str, str] | None = None,
    ) -> str:
        assert metadata_url == _metadata_url(package, version)
        await self._respond(("metadata", package, version))
        return f"META:{package}:{version}"

    async def get_range_metadata(
        self,
        package: str,
        version: str,
        wheel_url: str,
        canonical_name: NormalizedName,
        wheel_hashes: tuple[tuple[str, str], ...] = (),
    ) -> RangeMetadataResult:
        assert canonical_name == package
        assert wheel_url == make_wheel(version, package=package).url
        await self._respond(("range", package, version))
        return RangeMetadataResult(f"RANGE:{package}:{version}", RangeOutcome.PARTIAL)

    async def get_sdist_files(
        self,
        package: str,
        version: str,
        sdist_url: str,
        sdist_hashes: tuple[tuple[str, str], ...] = (),
    ) -> tuple[str, str]:
        assert sdist_url == _sdist_url(package, version)
        await self._respond(("sdist", package, version))
        return (
            f"PKGINFO:{package}:{version}",
            f'[project]\nname = "{package}"\nversion = "{version}"\n',
        )

    async def get_sdist_archive(
        self,
        package: str,
        version: str,
        sdist_url: str,
        sdist_hashes: tuple[tuple[str, str], ...] = (),
    ) -> bytes:
        assert sdist_url == _sdist_url(package, version)
        await self._respond(("sdist-archive", package, version))
        return f"BYTES:{package}:{version}".encode()

    async def aclose(self) -> None:
        self.closed = True


class FakeTransport:
    """Stands in for the HTTP transport the fetcher closes on shutdown.

    A direct-archive fetch is the only one that reads the transport, and no
    action below requests one, so a recorded GET is a routing bug.
    """

    def __init__(self) -> None:
        self.closed = False
        self.gets: list[str] = []

    async def get(self, url: str, *, headers: dict[str, str] | None = None) -> NoReturn:
        self.gets.append(url)
        msg = f"unexpected transport GET: {url}"
        raise AssertionError(msg)

    async def aclose(self) -> None:
        self.closed = True


class _ErrorCollector(logging.Handler):
    """Collects ERROR records as formatted text, so tracebacks survive."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.messages: list[str] = []

    @override
    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(self.format(record))


@contextmanager
def _fetcher_errors() -> Generator[list[str], None, None]:
    """Collect the fetcher thread's ERROR logs for the block.

    A crash makes the next request raise, but nothing follows shutdown, so a
    fault on that path reaches the log and nowhere else.
    """
    handler = _ErrorCollector()
    fetch_logger = logging.getLogger(FetchCoordinator.__module__)
    fetch_logger.addHandler(handler)
    try:
        yield handler.messages
    finally:
        fetch_logger.removeHandler(handler)


class FakeClientCoordinator(FetchCoordinator):
    """Coordinator whose fetcher loop talks to a :class:`FakeClient`."""

    def __init__(self, fake_client: FakeClient, transport: FakeTransport) -> None:
        super().__init__(transport=transport)
        self._fake_client = fake_client

    @override
    def _build_client(self) -> FakeClient:
        return self._fake_client


_FILE_REQUESTS: tuple[FileRequestKind, ...] = (
    "metadata",
    "range",
    "sdist",
    "sdist-archive",
)
actions = st.lists(
    st.tuples(
        st.sampled_from(("listing", *_FILE_REQUESTS, "batch")),
        st.sampled_from(PACKAGES),
        st.sampled_from(VERSIONS),
    ),
    min_size=1,
    max_size=12,
)

plans = st.dictionaries(
    st.one_of(
        st.tuples(st.just("listing"), st.sampled_from(PACKAGES)),
        st.tuples(
            st.sampled_from(_FILE_REQUESTS),
            st.sampled_from(PACKAGES),
            st.sampled_from(VERSIONS),
        ),
    ),
    st.tuples(st.sampled_from(["ok", "err"]), st.sampled_from(DELAYS)),
    max_size=12,
)

metadata_flags = st.fixed_dictionaries(dict.fromkeys(PACKAGES, st.booleans()))


def _check_reply(index: InMemoryIndex, key: RequestKey, *, failed: bool) -> None:
    if key[0] == "listing":
        _, package = key
        listing = index.get_listing(package)
        if failed:
            assert listing is None
            assert isinstance(index.get_listing_error(package), RuntimeError)
        else:
            assert listing is not None
            assert [file.version for file in listing] == [*VERSIONS, VERSIONS[0]]
            assert all(file.filename.startswith(f"{package}-") for file in listing)
        return

    kind, package, version = key
    if kind == "sdist-archive":
        source = sdist_artifact_key(version, _sdist_url(package, version))
        archive = index.get_sdist_archive(package, source)
        if failed:
            assert archive is None
            assert isinstance(
                index.get_sdist_archive_error(package, source), RuntimeError
            )
        else:
            assert archive == f"BYTES:{package}:{version}".encode()
        return

    if kind == "sdist":
        slot = sdist_artifact_key(version, _sdist_url(package, version))
        url = None
        expected = f"PKGINFO:{package}:{version}"
        project = None if failed else {"project": {"name": package, "version": version}}
        assert index.get_sdist_pyproject(package, slot) == project
    elif kind == "range":
        slot = version
        url = make_wheel(version, package=package).url
        expected = f"RANGE:{package}:{version}"
        assert index.get_range_outcome(package, version, url) is (
            None if failed else RangeOutcome.PARTIAL
        )
    else:
        slot = version
        url = _metadata_url(package, version)
        expected = f"META:{package}:{version}"

    if failed:
        assert isinstance(index.get_metadata_error(package, slot, url), RuntimeError)
    else:
        assert index.has_metadata(package, slot, url)
        assert index.get_metadata(package, slot, url) == expected


@COORDINATOR_SETTINGS
@given(action_list=actions, plan=plans, has_metadata=metadata_flags)
@example(
    action_list=[
        ("listing", "alpha", "1.0"),
        ("batch", "alpha", "3.0"),
        ("range", "alpha", "3.0"),
        ("range", "alpha", "3.0"),
        ("range", "beta", "3.0"),
        ("sdist", "alpha", "3.0"),
        ("sdist-archive", "alpha", "3.0"),
    ],
    plan={("range", "beta", "3.0"): ("err", 0.0)},
    has_metadata={"alpha": True},
)
def test_every_request_gets_exactly_one_correct_reply(
    action_list: list[FetchAction],
    plan: ResponsePlan,
    has_metadata: dict[str, bool],
) -> None:
    client = FakeClient(plan, has_metadata)
    transport = FakeTransport()
    requested: list[tuple[RequestKey, threading.Event]] = []

    with (
        _fetcher_errors() as errors,
        FakeClientCoordinator(client, transport) as coord,
    ):
        for kind, package, version in action_list:
            if kind == "listing":
                requested.append((("listing", package), coord.request_listing(package)))
                continue

            if kind == "batch":
                item = (package, version, _metadata_url(package, version), None)
                results = coord.request_metadata_batch([item, item])
                assert [(name, release) for name, release, _ in results] == [
                    (package, version)
                ] * 2
                requested.extend(
                    (("metadata", package, version), event) for _, _, event in results
                )
                continue

            if kind == "metadata":
                event = coord.request_metadata(
                    package, version, _metadata_url(package, version)
                )
            elif kind == "range":
                event = coord.request_range_metadata(
                    package, version, make_wheel(version, package=package).url
                )
            elif kind == "sdist":
                event = coord.request_sdist(
                    package, version, _sdist_url(package, version)
                )
            else:
                event = coord.request_sdist_archive(
                    package, version, _sdist_url(package, version)
                )
            requested.append(((kind, package, version), event))

        for key, event in requested:
            assert event.wait(EVENT_TIMEOUT), f"no reply for {key}"
            mode, _ = plan.get(key, ("ok", 0.0))
            _check_reply(coord.index, key, failed=mode == "err")

    # Listing prefetch may add sidecars, but every explicit key must be served.
    assert {key for key, _ in requested} <= client.calls.keys()
    assert all(count == 1 for count in client.calls.values()), client.calls
    assert not errors, "fetcher logged:\n" + "\n".join(errors)
    assert client.closed
    assert transport.closed
    assert not transport.gets
