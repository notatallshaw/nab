"""Provider-owned deferral follows admission without widening speculation."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest
from packaging.specifiers import SpecifierSet
from packaging.version import Version

from nab_provider._provider.listings.prefetch import prefetch_root_batch
from nab_provider._provider.metadata_resolver import fetch_sdist_metadata
from nab_provider.fetch_port import RangeOutcome, Waitable
from nab_provider.index.files import DistFile
from nab_provider.index.store import InMemoryIndex
from nab_provider.metadata import WheelMetadata
from nab_provider.policy import DecisionOrder, ResolutionStrategy
from nab_provider.provider import Provider
from nab_provider.sources.model import LocalSource
from nab_provider.testing import (
    FakeFetchPort,
    make_coordinator,
    make_metadata,
    make_sdist,
    make_wheel,
    pkg_override,
)

from ..provider_fixtures import PYTHON_312


def no_result(*_args: str) -> None:
    """These cases read only wheel sidecars."""


def serve_metadata(package: str, version: str, _url: str) -> str:
    """Serve real Core Metadata through the native fake fetch boundary."""
    return make_metadata(package, version, provides_extra=("feature",))


class DeferringPort(FakeFetchPort):
    """Offer automatic deferral while retaining the native fetch implementation."""

    def __init__(self, versions: list[str]) -> None:
        index = InMemoryIndex()
        index.store_listing("pkg", [make_wheel(version) for version in versions])
        super().__init__(
            index,
            serve_metadata=serve_metadata,
            serve_sdist=no_result,
            serve_range=no_result,
            serve_archive=no_result,
        )
        index.store_listing_index("pkg", self.indexes[0].name)
        self.defer: Callable[[str], bool] | None = None

    def set_metadata_prefetch_deferral(
        self, defer: Callable[[str], bool] | None
    ) -> bool:
        self.defer = defer
        return defer is not None


class WorkspacePort(DeferringPort):
    def workspace_metadata_while_waiting(
        self, waiter: Waitable, members: Iterator[LocalSource]
    ) -> Iterator[WheelMetadata]:
        pytest.fail("arrival order must not start extra workspace reads")


def test_arrival_order_skips_workspace_lookahead() -> None:
    port = WorkspacePort([])
    provider = Provider(port, decision_order=DecisionOrder.ARRIVAL)
    sdist = make_sdist()

    fetch_sdist_metadata(provider, "pkg", sdist.version, sdist)

    assert len(port.calls_to("request_sdist")) == 1


class RangePrefetchPort(DeferringPort):
    """Accept required-wheel hints at the fake network boundary."""

    def prefetch_required_wheel(
        self, package: str, version: str, url: str, hashes: tuple[tuple[str, str], ...]
    ) -> None:
        self.request_range_metadata(package, version, url, hashes)


@pytest.mark.parametrize(
    ("versions", "specifier", "prereleases", "expected"),
    [
        (["1.0", "2.0b1"], "", None, "1.0"),
        (["1.0", "2.0b1"], ">=2.0b1", None, "2.0b1"),
        (["1.0", "2.0b1"], "", True, "2.0b1"),
        (["2.0b1"], "", None, "2.0b1"),
        (["1.0", "2.0b1"], "", False, "1.0"),
    ],
)
def test_positive_range_prefetches_the_admitted_version(
    versions: list[str],
    specifier: str,
    prereleases: bool | None,
    expected: str,
) -> None:
    port = DeferringPort(versions)
    provider = Provider(port)
    selected = provider.choose_version(
        "pkg", SpecifierSet(specifier, prereleases=prereleases).to_range()
    )
    assert selected is not None
    assert selected == Version(expected)
    assert [call[1] for call in port.calls_to("request_metadata")] == [expected]

    provider.get_dependencies("pkg", selected)
    assert [call[1] for call in port.calls_to("request_metadata")] == [expected]


def test_explicit_refusal_does_not_guess_metadata() -> None:
    port = DeferringPort(["2b1"])
    provider = Provider(port)
    assert (
        provider.choose_version("pkg", SpecifierSet("", prereleases=False).to_range())
        is None
    )
    assert port.calls_to("request_metadata") == []


@pytest.mark.parametrize(("specifier", "expected"), [("", "1"), (">=0.9a1", "0.9a1")])
def test_lowest_uses_the_demand_admission_order(specifier: str, expected: str) -> None:
    port = DeferringPort(["0.9a1", "1", "2b1"])
    provider = Provider(port, resolution_strategy=ResolutionStrategy.LOWEST)
    selected = provider.choose_version("pkg", SpecifierSet(specifier).to_range())
    assert selected is not None
    assert selected == Version(expected)
    assert [call[1] for call in port.calls_to("request_metadata")] == [expected]


def test_tightening_constraints_keeps_one_initial_guess() -> None:
    port = DeferringPort(["1", "2", "3", "4b1"])
    provider = Provider(port)
    versions = provider.fetch_versions("pkg")
    assert port.calls_to("request_metadata") == []

    provider.prefetch_in_range("pkg", versions, SpecifierSet(">=1").to_range())
    provider.prefetch_in_range("pkg", versions, SpecifierSet("<3").to_range())
    assert [call[1] for call in port.calls_to("request_metadata")] == ["3"]

    selected = provider.choose_version("pkg", SpecifierSet("<2").to_range())
    assert selected is not None
    assert selected == Version("1")
    provider.get_dependencies("pkg", selected)
    assert [call[1] for call in port.calls_to("request_metadata")] == ["3", "1"]


def test_extras_proxy_obeys_base_prerelease_admission() -> None:
    port = DeferringPort(["1", "2b1"])
    provider = Provider(port)
    provider.receive_partial_solution_hint(
        {"pkg": SpecifierSet(">=2b1").to_range()}, {}
    )
    extra_range = SpecifierSet("").to_range()
    provider.prioritize("pkg[feature]", extra_range, {})
    assert provider.choose_version("pkg[feature]", extra_range) == Version("2b1")
    assert [call[1] for call in port.calls_to("request_metadata")] == ["2b1"]


def test_legacy_port_keeps_existing_guesses() -> None:
    port = make_coordinator(
        [make_wheel("1.0"), make_wheel("2.0b1")], auto_metadata=True
    )
    provider = Provider(port)
    selected = provider.choose_version("pkg", SpecifierSet("").to_range())
    assert selected is not None
    assert selected == Version("1.0")
    provider.get_dependencies("pkg", selected)
    assert [call[1] for call in port.calls_to("request_metadata")] == ["2.0b1", "1.0"]


def test_default_deferral_declines_prereleases_and_invalid_versions() -> None:
    port = DeferringPort([])
    Provider(port)
    assert port.defer is not None
    assert not port.defer("1.0")
    assert port.defer("2.0rc1")
    assert port.defer("not-a-version")


@pytest.mark.parametrize(
    ("preferred", "specifier", "expected"),
    [("1", "", "1"), ("1", ">=2", "2"), ("0", "", "2")],
)
def test_demand_validates_preferences_before_guessing_metadata(
    preferred: str, specifier: str, expected: str
) -> None:
    port = DeferringPort(["1", "2"])
    provider = Provider(port, preferences={"pkg": Version(preferred)})

    selected = provider.choose_version("pkg", SpecifierSet(specifier).to_range())

    assert selected is not None
    assert selected == Version(expected)
    provider.get_dependencies("pkg", selected)
    assert [call[1] for call in port.calls_to("request_metadata")] == [expected]


def test_known_preference_waits_for_demand() -> None:
    port = DeferringPort(["1", "2"])
    provider = Provider(port, preferences={"pkg": Version("1")})

    provider.fetch_versions("pkg")
    assert port.calls_to("request_metadata") == []

    assert provider.choose_version("pkg", SpecifierSet("").to_range()) == Version("1")
    assert [call[1] for call in port.calls_to("request_metadata")] == ["1"]


def test_lowest_keeps_its_speculative_floor_with_preferences() -> None:
    port = DeferringPort(["1", "2"])
    provider = Provider(
        port,
        preferences={"pkg": Version("2")},
        resolution_strategy=ResolutionStrategy.LOWEST,
    )

    provider.fetch_versions("pkg")
    assert [call[1] for call in port.calls_to("request_metadata")] == ["1"]
    assert provider.choose_version("pkg", SpecifierSet("").to_range()) == Version("1")


def test_overrides_keep_existing_preference_guesses() -> None:
    port = DeferringPort(["1", "2"])
    provider = Provider(
        port,
        preferences={"pkg": Version("1")},
        package_overrides=(pkg_override("other", assume_consistent_metadata=True),),
    )

    assert provider.choose_version("pkg", SpecifierSet("").to_range()) == Version("1")
    assert [call[1] for call in port.calls_to("request_metadata")] == ["2", "1"]


def test_legacy_port_keeps_existing_preference_guesses() -> None:
    port = make_coordinator([make_wheel("1"), make_wheel("2")], auto_metadata=True)
    provider = Provider(port, preferences={"pkg": Version("1")})

    assert provider.choose_version("pkg", SpecifierSet("").to_range()) == Version("1")
    assert [call[1] for call in port.calls_to("request_metadata")] == ["2", "1"]


def test_constrained_root_prefetches_its_only_remote_wheel() -> None:
    wheel = make_wheel("1.0", has_metadata=False, hashes=(("sha256", "a" * 64),))
    port = RangePrefetchPort([])
    port.index.store_listing("pkg", [wheel, make_wheel("2", has_metadata=False)])
    provider = Provider(
        port,
        root_requirements={"pkg": SpecifierSet(">=1").to_range()},
        constraints={"pkg": SpecifierSet("<2").to_range()},
    )

    files = provider.fetch_versions("pkg")
    provider.speculative_prefetch("pkg", files)

    assert port.calls_to("request_range_metadata") == [
        ("pkg", "1.0", wheel.url, wheel.hashes)
    ]

    port.index.store_range_outcome("pkg", "1.0", wheel.url, RangeOutcome.PARTIAL)
    port.index.store_range_metadata(
        "pkg", "1.0", wheel.url, make_metadata("pkg", "1.0", "leaf")
    )

    assert set(provider.get_dependencies("pkg", Version("1.0"))) == {"leaf"}
    assert provider.stats.wheel_metadata_range_fetched == 1
    assert len(port.calls_to("request_range_metadata")) == 1

    later = Provider(port, root_requirements={"pkg": SpecifierSet("==1").to_range()})
    assert set(later.get_dependencies("pkg", Version("1.0"))) == {"leaf"}
    assert later.stats.wheel_metadata_range_fetched == 0
    assert len(port.calls_to("request_range_metadata")) == 1


@pytest.mark.parametrize(
    "alternative",
    [
        make_wheel("2", has_metadata=False),
        make_wheel("1", tag="py312-none-any", has_metadata=False),
        make_sdist("1"),
    ],
    ids=["version", "sibling-wheel", "sdist"],
)
def test_another_root_candidate_leaves_range_reads_to_demand(
    alternative: DistFile,
) -> None:
    port = RangePrefetchPort([])
    port.index.store_listing("pkg", [make_wheel("1", has_metadata=False), alternative])
    provider = Provider(
        port,
        target=PYTHON_312,
        root_requirements={"pkg": SpecifierSet(">=1").to_range()},
    )

    provider.fetch_versions("pkg")

    assert port.calls_to("request_range_metadata") == []


def test_a_partial_solution_can_rule_out_the_only_root_wheel() -> None:
    port = RangePrefetchPort([])
    port.index.store_listing("pkg", [make_wheel("1", has_metadata=False)])
    provider = Provider(port, root_requirements={"pkg": SpecifierSet("==1").to_range()})
    provider.receive_partial_solution_hint({"pkg": SpecifierSet(">1").to_range()}, {})

    provider.fetch_versions("pkg")

    assert port.calls_to("request_range_metadata") == []


def test_literal_root_does_not_prefetch_a_different_wheel_from_demand() -> None:
    bare = make_wheel("1", has_metadata=False)
    sidecar = make_wheel("1.0")
    rows: list[tuple[Version, DistFile]] = [
        (Version("1"), bare),
        (Version("1.0"), sidecar),
    ]
    root = SpecifierSet("===1").to_range()
    port = RangePrefetchPort([])
    provider = Provider(port, root_requirements={"pkg": root})

    prefetch_root_batch(provider, "pkg", rows, root)

    assert port.calls_to("request_range_metadata") == []


def test_deferring_port_without_range_prefetch_keeps_range_reads_on_demand() -> None:
    port = DeferringPort([])
    port.index.store_listing("pkg", [make_wheel("1", has_metadata=False)])
    provider = Provider(port, root_requirements={"pkg": SpecifierSet("==1").to_range()})

    provider.fetch_versions("pkg")

    assert port.calls_to("request_range_metadata") == []
