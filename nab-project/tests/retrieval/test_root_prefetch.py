"""Known root constraints filter guesses while required requests remain available."""

from __future__ import annotations

import hashlib
from collections.abc import Callable

import httpx
import pytest
import respx
from packaging.ranges import VersionRange
from packaging.specifiers import SpecifierSet
from packaging.version import Version

from nab_index.http.httpx import HttpxAsyncTransport
from nab_project.fetch.coordinator import FetchCoordinator
from nab_provider.fetch_port import PrefetchSettings
from nab_provider.provider import Provider
from nab_provider.testing import make_metadata
from nab_resolver.resolver import Resolver


def _routes(
    router: respx.Router,
    package: str = "pkg",
    versions: tuple[str, ...] = ("1.0", "2.0"),
    requires: tuple[str, ...] = (),
) -> tuple[respx.Route, ...]:
    """Serve releases with observable sidecars for their requirements."""
    files = []
    routes = []
    for version in versions:
        filename = f"{package}-{version}-py3-none-any.whl"
        url = f"https://files.example/{filename}"
        metadata = make_metadata(package, version, *requires).encode()
        files.append(
            {
                "filename": filename,
                "url": url,
                "hashes": {"sha256": "a" * 64},
                "core-metadata": {"sha256": hashlib.sha256(metadata).hexdigest()},
            }
        )
        routes.append(
            router.get(url + ".metadata").mock(
                return_value=httpx.Response(200, content=metadata)
            )
        )
    router.get(f"https://pypi.org/simple/{package}/").mock(
        return_value=httpx.Response(200, json={"files": files})
    )
    return tuple(routes)


def test_root_pin_does_not_prefetch_an_excluded_release() -> None:
    with respx.mock(assert_all_called=False) as router:
        needed, excluded = _routes(router)
        roots = {"pkg": SpecifierSet("==1.0").to_range()}
        with FetchCoordinator(HttpxAsyncTransport()) as coordinator:
            provider = Provider(coordinator, root_requirements=roots)
            resolver = Resolver(
                provider, range_type=VersionRange, root_version=Version("0")
            )
            result = resolver.solve(roots)
            assert result.pins == {"pkg": Version("1.0")}

    assert needed.call_count == 1
    assert not excluded.called


@pytest.mark.parametrize("requirement", ["", ">=1.0"])
def test_constraint_pin_bounds_single_and_batched_prefetch(requirement: str) -> None:
    roots = {"pkg": SpecifierSet(requirement).to_range()}
    constraints = {"pkg": SpecifierSet("==1.0").to_range()}
    with respx.mock(assert_all_called=False) as router:
        needed, excluded = _routes(router)
        with FetchCoordinator(HttpxAsyncTransport()) as coordinator:
            provider = Provider(
                coordinator, root_requirements=roots, constraints=constraints
            )
            resolver = Resolver(
                provider, range_type=VersionRange, root_version=Version("0")
            )
            result = resolver.solve(roots, constraints)

    assert result.pins == {"pkg": Version("1.0")}
    assert needed.call_count == 1
    assert not excluded.called


def test_speculative_filters_are_snapshots_and_do_not_filter_demand() -> None:
    with respx.mock(assert_all_called=False) as router:
        needed, excluded = _routes(router)
        filters: dict[str, Callable[[str], bool]] = {"pkg": lambda _: False}
        with FetchCoordinator(HttpxAsyncTransport()) as coordinator:
            coordinator.set_metadata_prefetch_filters(filters)
            filters.clear()
            assert coordinator.request_listing("pkg").wait(timeout=5)
            url = "https://files.example/pkg-1.0-py3-none-any.whl.metadata"
            assert coordinator.request_metadata("pkg", "1.0", url).wait(timeout=5)
            assert coordinator.index.has_metadata("pkg", "1.0", url)

    assert needed.call_count == 1
    assert not excluded.called


@pytest.mark.parametrize("late_pin", [False, True])
def test_transitive_bounds_guide_prefetch_but_do_not_restrict_demand(
    late_pin: bool,
) -> None:
    with respx.mock(assert_all_called=False) as router:
        needed, first_guess, outside_bounds = _routes(
            router, versions=("1.0", "2.0", "3.0")
        )
        requires = ("pkg>=1,<2",)
        if late_pin:
            _routes(router, "pin", ("1.0",), ("pkg==1.0",))
            requires = ("pkg>=1,<3", "pin==1.0")
        _routes(router, "parent", ("1.0",), requires)

        roots = {"parent": SpecifierSet("==1.0").to_range()}
        with FetchCoordinator(
            HttpxAsyncTransport(),
            prefetch_settings=PrefetchSettings(lookahead_versions=0),
        ) as coordinator:
            provider = Provider(coordinator, root_requirements=roots)
            resolver = Resolver(
                provider, range_type=VersionRange, root_version=Version("0")
            )
            result = resolver.solve(roots)

    assert result.pins["pkg"] == Version("1.0")
    assert needed.call_count == 1
    assert not outside_bounds.called
    if late_pin:
        assert result.pins["pin"] == Version("1.0")
    else:
        assert not first_guess.called
