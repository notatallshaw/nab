"""Native candidate selection against wheel metadata and saved preferences."""

from functools import partial

import pytest
from packaging.ranges import VersionRange
from packaging.requirements import Requirement
from packaging.version import Version

from nab_candidates.release_search import PythonFileResolution
from nab_provider.errors import MissingExtraError, YankAdmissionRequiredError
from nab_provider.policy import ExtrasMode
from nab_provider.provider import Provider
from nab_provider.requirements.inputs import ProxyConstraints
from nab_provider.targets.model import ResolveTarget
from nab_provider.testing import (
    FakeFetchPort,
    make_coordinator,
    make_metadata,
    make_wheel,
)
from nab_provider.yanked import search as yanked_resolution
from nab_provider.yanked.catalogue import Candidate, ProviderCandidateCatalogue
from nab_provider.yanked.files import mark_yanked
from nab_provider.yanked.search import YankSearchProvider
from nab_resolver.errors import ResolutionInvariantError, ResolutionLimitError
from nab_resolver.resolver import DEFAULT_MAX_ITERATIONS
from nab_resolver.types import RootRequirement


def test_absent_root_extra_is_repeatable_with_a_constrained_listing() -> None:
    port = make_coordinator(
        [
            mark_yanked(make_wheel("1"), reason="withdrawn"),
            make_wheel("2"),
            make_wheel("3"),
        ],
        metadata_by_version={
            "1": make_metadata("pkg", "1", provides_extra=("feature",)),
            "2": make_metadata("pkg", "2"),
            "3": make_metadata("pkg", "3"),
        },
    )
    factory = partial(
        Provider,
        port,
        defer_yanked=True,
        root_extras={("pkg", "feature")},
        constraints={"pkg": Requirement("pkg>=2").specifier.to_range()},
    )
    files = ProviderCandidateCatalogue(factory(), factory, preferences={})
    candidate = Candidate("pkg[feature]", Version("3"), yanked=False)

    for _ in range(2):
        with pytest.raises(MissingExtraError, match="does not provide extra 'feature'"):
            files.prepare(candidate)

    assert {file.version for file in files.facts} == {Version("2"), Version("3")}
    assert not any(file.yanked for file in files.facts)


@pytest.mark.parametrize("offline", [False, True])
def test_only_a_final_rejection_can_rule_out_a_requested_extra(
    *, offline: bool
) -> None:
    older_wheel = make_wheel("1")
    port = make_coordinator([older_wheel, make_wheel("2")], auto_metadata=True)
    factory = partial(
        Provider, port, defer_yanked=True, root_extras={("pkg", "feature")}
    )
    files = ProviderCandidateCatalogue(factory(), factory, preferences={})
    url = older_wheel.metadata_url
    assert url is not None
    candidate = Candidate("pkg[feature]", Version("2"), yanked=False)
    older = Candidate("pkg", Version("1"), yanked=False)

    if offline:
        port.index.record_offline_metadata_miss("pkg", "1", url)
        port.index.store_metadata("pkg", "1", None, metadata_url=url)
        assert files.prepare(candidate) is None
        assert older in files.unavailable
    else:
        port.index.store_metadata("pkg", "1", "invalid metadata", metadata_url=url)
        with pytest.raises(MissingExtraError, match="does not provide extra 'feature'"):
            files.prepare(candidate)
        assert files.facts[older] is None


def test_prepared_release_search_honors_base_constraints_on_extra_queries() -> None:
    port = make_coordinator(
        [make_wheel("1"), make_wheel("2")],
        metadata_by_version={
            v: make_metadata("pkg", v, provides_extra=("feature",)) for v in ("1", "2")
        },
    )
    factory = partial(
        Provider, port, defer_yanked=True, extras_mode=ExtrasMode.BACKTRACK
    )
    files = ProviderCandidateCatalogue(factory(), factory, preferences={})
    allowed = VersionRange.singleton(Version("1"))
    considered: list[Candidate] = []

    solution = PythonFileResolution.from_catalogue(
        files,
        {"pkg[feature]": VersionRange.full()},
        (),
        ProxyConstraints({"pkg": allowed}),
        on_candidate_considered=considered.append,
        try_live=True,
    ).solve()

    assert all(file.version == Version("1") for file in solution.candidates.values())
    assert [file.package for file in considered] == ["pkg[feature]", "pkg"]


def native_search(
    port: FakeFetchPort,
    *packages: str,
    preferences: dict[str, Version] | None = None,
    constraints: dict[str, VersionRange] | None = None,
) -> YankSearchProvider:
    bounds = dict.fromkeys(packages, VersionRange.full())
    preferences = {} if preferences is None else preferences
    constraints = {} if constraints is None else constraints
    factory = partial(
        Provider,
        port,
        target=ResolveTarget.for_host(),
        root_requirements=bounds,
        constraints=constraints,
        preferences=preferences,
        defer_yanked=True,
        extras_mode=ExtrasMode.BACKTRACK,
    )
    return YankSearchProvider.from_requirements(
        factory(),
        factory,
        [RootRequirement(name, allowed) for name, allowed in bounds.items()],
        [Requirement(name) for name in packages],
        constraints,
        preferences=preferences,
    )


def test_native_fallback_can_change_runtime_to_keep_newest_plugin() -> None:
    latest = 8
    plugins = [make_wheel(str(v), package="plugin") for v in range(1, latest + 1)]
    runtimes = [make_wheel(str(v), package="runtime") for v in (1, 2)]
    metadata = {}
    for wheel in plugins:
        assert wheel.metadata_url is not None
        metadata[wheel.metadata_url] = make_metadata(
            "plugin", wheel.version, "runtime==1"
        )
    for wheel in runtimes:
        assert wheel.metadata_url is not None
        metadata[wheel.metadata_url] = make_metadata("runtime", wheel.version)

    yanked = mark_yanked(make_wheel("3", package="runtime"), reason="withdrawn")
    port = make_coordinator(
        listings={"runtime": [yanked, *runtimes], "plugin": plugins},
        metadata_by_url=metadata,
    )
    search = native_search(port, "runtime", "plugin")

    with pytest.raises(YankAdmissionRequiredError) as blocked:
        search.catalogue.provider.get_dependencies("runtime", Version("3"))
    pins, _ = search.resolve(withdrawal=blocked.value)

    assert pins == {"runtime": Version("1"), "plugin": Version(str(latest))}


def test_native_admission_reuses_a_repeated_yanked_requirement() -> None:
    app = make_wheel("1", package="app")
    live = make_wheel("1", package="dep")
    yanked = mark_yanked(make_wheel("2", package="dep"), reason="withdrawn")
    assert app.metadata_url is not None
    assert live.metadata_url is not None
    assert yanked.metadata_url is not None
    rounds = []

    for report_withdrawal in (False, True):
        port = make_coordinator(
            listings={"app": [app], "dep": [yanked, live]},
            metadata_by_url={
                app.metadata_url: make_metadata("app", "1", "dep==2"),
                live.metadata_url: make_metadata("dep", "1"),
                yanked.metadata_url: make_metadata("dep", "2"),
            },
        )
        search = native_search(port, "app")
        withdrawal = None
        if report_withdrawal:
            with pytest.raises(YankAdmissionRequiredError) as blocked:
                search.catalogue.provider.get_dependencies("dep", Version("2"))
            withdrawal = blocked.value

        pins, _ = search.resolve(withdrawal=withdrawal)

        assert pins == {"app": Version("1"), "dep": Version("2")}
        rounds.append(search.stats.rounds)

    assert rounds[0] == rounds[1]


def test_reused_yank_search_counts_prepared_metadata_once() -> None:
    app = make_wheel("1", package="app")
    dep = mark_yanked(make_wheel("2", package="dep"), reason="withdrawn")
    port = make_coordinator(
        listings={"app": [app], "dep": [dep]},
        metadata_by_version={
            "1": make_metadata("app", "1", "dep==2"),
            "2": make_metadata("dep", "2"),
        },
    )
    search = native_search(port, "app")

    pins, provider = search.resolve()
    assert pins == {"app": Version("1"), "dep": Version("2")}
    calls = provider.stats.get_dependencies_calls
    assert calls == 2

    repeated, reused = search.resolve()

    assert repeated == pins
    assert reused.stats.get_dependencies_calls == calls


@pytest.mark.parametrize(
    ("live_version", "constrained", "expected_rounds"),
    [("2", False, 10), ("1.0", False, 8), ("2", True, 8)],
)
def test_native_release_trial_checks_the_original_yanked_release(
    live_version: str, *, constrained: bool, expected_rounds: int
) -> None:
    app = make_wheel("1", package="app")
    dep = mark_yanked(make_wheel("2", package="dep"), reason="withdrawn")
    old = mark_yanked(make_wheel("1", package="other"), reason="withdrawn")
    live = make_wheel(live_version, package="other")
    assert app.metadata_url is not None
    assert dep.metadata_url is not None
    port = make_coordinator(
        listings={"app": [app], "dep": [dep], "other": [old, live]},
        metadata_by_url={
            app.metadata_url: make_metadata("app", "1", "dep==2"),
            dep.metadata_url: make_metadata("dep", "2"),
        },
    )
    constraints = (
        {"other": Requirement("other==1").specifier.to_range()} if constrained else {}
    )
    search = native_search(port, "app", constraints=constraints)
    with pytest.raises(YankAdmissionRequiredError) as blocked:
        search.catalogue.provider.get_dependencies("other", Version("1"))

    pins, _ = search.resolve(withdrawal=blocked.value)

    assert pins == {"app": Version("1"), "dep": Version("2")}
    assert search.stats.rounds == expected_rounds


def checkpoint_search() -> YankSearchProvider:
    app = make_wheel("2", package="app")
    dep = make_wheel("1", package="dep")
    assert app.metadata_url is not None
    assert dep.metadata_url is not None
    withdrawn = mark_yanked(make_wheel("3", package="app"), reason="withdrawn")
    port = make_coordinator(
        listings={"app": [withdrawn, app], "dep": [dep]},
        metadata_by_url={
            app.metadata_url: make_metadata("app", "2", "dep"),
            dep.metadata_url: make_metadata("dep", "1"),
        },
    )
    return native_search(port, "app")


@pytest.mark.parametrize(
    ("checkpoint", "budget", "rounds"),
    [
        (2, DEFAULT_MAX_ITERATIONS, 7),
        (3, DEFAULT_MAX_ITERATIONS, 6),
        (4, 5, 5),
        (5, 5, 5),
    ],
)
def test_native_checkpoint_keeps_the_live_plan(
    monkeypatch: pytest.MonkeyPatch, checkpoint: int, budget: int, rounds: int
) -> None:
    monkeypatch.setattr(yanked_resolution, "_RELEASE_CHECKPOINT", checkpoint)
    search = checkpoint_search()
    search.admission.remaining = budget

    with pytest.raises(YankAdmissionRequiredError) as blocked:
        search.catalogue.provider.get_dependencies("app", Version("3"))
    pins, _ = search.resolve(withdrawal=blocked.value)

    assert pins == {"app": Version("2"), "dep": Version("1")}
    assert search.stats.rounds == rounds


def test_native_checkpoint_rejects_work_outside_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def overrun(_session: PythonFileResolution[Candidate], budget: int) -> int:
        return budget + 1

    monkeypatch.setattr(yanked_resolution, "_RELEASE_CHECKPOINT", 2)
    monkeypatch.setattr(
        yanked_resolution._NativeResolution, "release_checkpoint", overrun
    )
    search = checkpoint_search()

    with pytest.raises(YankAdmissionRequiredError) as blocked:
        search.catalogue.provider.get_dependencies("app", Version("3"))

    with pytest.raises(ResolutionInvariantError):
        search.resolve(withdrawal=blocked.value)


def test_direct_candidate_selection_cannot_read_with_an_exhausted_budget() -> None:
    port = make_coordinator([make_wheel("1")], auto_metadata=True)
    search = native_search(port, "pkg")
    search.admission.remaining = 0

    with pytest.raises(ResolutionLimitError):
        search.select()

    assert not search.catalogue.candidates
    assert not search.catalogue.facts


def test_exhausted_preferred_trial_does_not_expand_file_listings() -> None:
    app = make_wheel("1", package="app")
    assert app.metadata_url is not None
    port = make_coordinator(
        listings={
            "app": [app],
            "dep": [make_wheel("1", package="dep"), make_wheel("2", package="dep")],
        },
        metadata_by_url={app.metadata_url: make_metadata("app", "1", "dep>=2")},
    )
    search = native_search(
        port, "app", preferences={"app": Version("1"), "dep": Version("1")}
    )
    for name in ("app", "dep"):
        search.catalogue.provider.fetch_versions(name)
    search.admission.remaining = 1

    with pytest.raises(ResolutionLimitError):
        search.resolve()

    assert search.admission.remaining == 0
    assert not search.catalogue.candidates


def test_cached_lock_preference_avoids_expanding_other_file_choices() -> None:
    port = make_coordinator([make_wheel("2"), make_wheel("1")], auto_metadata=True)
    search = native_search(port, "pkg", preferences={"pkg": Version("1")})
    search.catalogue.provider.fetch_versions("pkg")

    pins, _ = search.resolve()

    assert pins == {"pkg": Version("1")}
    assert not search.catalogue.candidates
    assert {candidate.version for candidate in search.catalogue.facts} == {Version("1")}


@pytest.mark.parametrize("preferred", ["1", "1.0"])
def test_cached_preference_reads_the_live_file_label(preferred: str) -> None:
    port = make_coordinator(
        [mark_yanked(make_wheel("1"), reason="withdrawn"), make_wheel("1.0")],
        auto_metadata=True,
    )
    search = native_search(port, "pkg", preferences={"pkg": Version(preferred)})
    search.catalogue.provider.fetch_versions("pkg")
    # A single live file needs three rounds, including its metadata decision.
    search.admission.remaining = 3

    pins, _ = search.resolve()

    assert str(pins["pkg"]) == "1.0"
    if preferred == "1.0":
        assert not search.catalogue.candidates


def test_saved_prerelease_uses_the_native_admission_policy() -> None:
    port = make_coordinator([make_wheel("2rc1"), make_wheel("1")], auto_metadata=True)
    search = native_search(port, "pkg", preferences={"pkg": Version("2rc1")})
    search.catalogue.provider.fetch_versions("pkg")

    pins, _ = search.resolve()

    assert pins == {"pkg": Version("1")}
