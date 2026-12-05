"""Proxy defaults remain universal and live choices avoid yank-scope lookups."""

from __future__ import annotations

from cProfile import Profile
from functools import partial

import pytest
from packaging.ranges import VersionRange
from packaging.requirements import Requirement
from packaging.version import Version

from nab_candidates.admission import AdmissionScope
from nab_candidates.file_search import FileMetadataKey, YankAdmissionKey
from nab_provider.provider import Provider
from nab_provider.testing import make_coordinator, make_metadata, make_wheel
from nab_provider.yank_catalogue import Candidate
from nab_provider.yanked_resolution import YankSearchProvider, _AdmissionRequiredError
from nab_provider.yanking import mark_yanked
from nab_resolver.errors import ResolutionLimitError
from nab_resolver.ranges import Range
from nab_resolver.types import RootRequirement


def proxy(*, scope: AdmissionScope[Candidate] | None = None) -> YankSearchProvider:
    """Construct an actual query without fetching remote metadata."""
    factory = partial(Provider, make_coordinator())
    if scope is None:
        scope = AdmissionScope()
    return YankSearchProvider(
        factory(), factory, (), (), {}, preferences={}, scope=scope
    )


@pytest.mark.parametrize("yanked", [False, True])
@pytest.mark.parametrize("live_only", [False, True])
@pytest.mark.parametrize("fixed", [False, True])
def test_eligibility_keeps_scope_and_fixed_choices(
    *, yanked: bool, live_only: bool, fixed: bool
) -> None:
    candidate = Candidate("dep[x]", Version("1"), yanked=yanked)
    scope = AdmissionScope(
        live=frozenset({"dep"}) if live_only else frozenset(),
        fixed=(Candidate("dep[x]", Version("2"), yanked=yanked),) if fixed else (),
    )
    search = proxy(scope=scope)

    with Profile() as profile:
        eligible = search.eligible(candidate)

    assert eligible is (not fixed and not (yanked and live_only))
    if not yanked:
        assert not any(
            entry.code is Candidate.base.fget.__code__ for entry in profile.getstats()
        )
    if not fixed:
        assert not any(
            entry.code is Candidate.__eq__.__code__ for entry in profile.getstats()
        )


def test_native_file_search_keeps_the_fixed_candidate() -> None:
    fixed, newer = (
        Candidate("dep", Version(version), yanked=False) for version in ("1", "2")
    )
    search = proxy(scope=AdmissionScope(fixed=(fixed,)))
    search.catalogue.candidates["dep"] = (newer, fixed)

    token = search.choose_version("dep", Range.full())

    assert token is not None
    assert search.items[token] == fixed


def test_encoded_defaults_do_not_narrow_after_an_intersection() -> None:
    search = proxy()
    choices = tuple(
        Candidate("dep", Version(str(version)), yanked=False) for version in (1, 2)
    )
    search.catalogue.candidates["dep"] = choices
    narrow = Requirement("dep==1").specifier.to_range()
    universal = Requirement("dep").specifier.to_range()

    with Profile() as profile:
        first = search.encode_range("dep", narrow)
        second = search.encode_range("dep", universal)

    assert {item.version for token, item in search.items.items() if token in first} == {
        Version("1")
    }
    assert {
        item.version for token, item in search.items.items() if token in second
    } == {
        Version("1"),
        Version("2"),
    }
    assert not any(
        entry.code is VersionRange.full.__func__.__code__
        for entry in profile.getstats()
    )


def test_narrowing_returned_proof_choices_does_not_change_defaults() -> None:
    search = proxy()
    candidate = Candidate("dep", Version("1"), yanked=True)
    token = search.identify(candidate)
    package = YankAdmissionKey(token)
    dependencies = search.get_dependencies("dep", token)
    dependencies[package] &= Range.singleton(1)

    again = search.get_dependencies("dep", token)

    assert 1 in dependencies[package]
    assert 2 not in dependencies[package]
    assert 1 in again[package]
    assert 2 in again[package]


def test_search_limit_does_not_authorize_fallback() -> None:
    port = make_coordinator(
        [
            mark_yanked(make_wheel("2+z", package="dep"), reason="withdrawn"),
            make_wheel("2+a", package="dep"),
        ],
        package="dep",
        auto_metadata=True,
    )
    requirement = Requirement("dep==2+z")
    allowed = requirement.specifier.to_range()
    factory = partial(
        Provider, port, root_requirements={"dep": allowed}, defer_yanked=True
    )
    search = YankSearchProvider(
        factory(),
        factory,
        [RootRequirement("dep", allowed)],
        [requirement],
        {},
        preferences={},
    )
    search.admission.remaining = 1

    with pytest.raises(ResolutionLimitError):
        search.resolve()

    assert not port.calls_to("request_metadata")
    assert not port.calls_to("request_metadata_batch")


def test_live_dependencies_recheck_a_withdrawn_only_requirement() -> None:
    app_wheel = make_wheel("1", package="app")
    pin_wheel = make_wheel("1", package="pin")
    app_url = app_wheel.metadata_url
    pin_url = pin_wheel.metadata_url
    assert app_url is not None
    assert pin_url is not None
    port = make_coordinator(
        listings={
            "app": [app_wheel],
            "pin": [pin_wheel],
            "dep": [mark_yanked(make_wheel("2", package="dep"), reason="withdrawn")],
            "support": [make_wheel("1", package="support")],
        },
        metadata_by_url={
            app_url: make_metadata("app", "1", "dep"),
            pin_url: make_metadata("pin", "1", "support==1", "dep==2"),
        },
    )
    requirements = [Requirement("app"), Requirement("pin")]
    ranges = {req.name: req.specifier.to_range() for req in requirements}
    roots = [RootRequirement(name, allowed) for name, allowed in ranges.items()]
    factory = partial(Provider, port, root_requirements=ranges, defer_yanked=True)
    search = YankSearchProvider(
        factory(), factory, roots, requirements, {}, preferences={}
    )
    search.live_trial = True
    app = search.catalogue.choices("app")[0]
    pin = search.catalogue.choices("pin")[0]
    search.catalogue.prepare(app)
    app_token = search.identify(app)
    proxy = FileMetadataKey(app_token)

    search.receive_decision_scan_hint({}, {"app": app_token})
    assert search.get_dependencies(proxy, 0)["dep"].is_empty

    search.receive_decision_scan_hint(
        {}, {"app": app_token, "pin": search.identify(pin)}
    )
    with pytest.raises(_AdmissionRequiredError) as blocked:
        search.get_dependencies(proxy, 0)

    assert blocked.value.candidate == Candidate("dep", Version("2"), yanked=True)
