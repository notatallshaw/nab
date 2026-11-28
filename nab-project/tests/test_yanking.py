"""Yank admission through the project engine and actual provider."""

from __future__ import annotations

from collections.abc import Sequence
from functools import partial
from itertools import permutations
from typing import TYPE_CHECKING, Any
from unittest.mock import ANY, patch

if TYPE_CHECKING:
    from nab_project.resolve import TargetResult
    from nab_provider.resolver_inputs import MarkerHolds

import sys

import pytest
from packaging.ranges import VersionRange
from packaging.requirements import Requirement
from packaging.version import Version

from nab_candidates.lookahead import LOOKAHEAD_ABORT_THRESHOLD
from nab_project.inputs import ResolveInputs
from nab_project.lockfile import IndexPin, build_pylock
from nab_project.resolve import build_lock_input, resolve_with_coordinator
from nab_provider import yanked_resolution
from nab_provider.errors import MissingExtraError, YankAdmissionRequiredError
from nab_provider.marker_holds import dependency_marker_holds
from nab_provider.overrides import PackageOverride
from nab_provider.policy import BuildPolicy, DistPolicy, ExtrasMode, MetadataPolicy
from nab_provider.preference import PreferenceScope
from nab_provider.priority import CONFLICT_THRESHOLD, CULPRIT_DEMOTE_THRESHOLD
from nab_provider.provider import Provider, ResolutionStrategy
from nab_provider.records import SdistFile
from nab_provider.resolver_inputs import ProxyConstraints, build_resolver_inputs
from nab_provider.tags import PlatformSpec
from nab_provider.target import Matrix, ResolveTarget
from nab_provider.testing import FakeFetchPort, make_sdist, pkg_override
from nab_provider.vcs_admission import VcsConfig
from nab_provider.yank_preference import IncompletePreferenceError
from nab_provider.yanked_resolution import MetadataProxy, YankProxyProvider
from nab_provider.yanking import mark_yanked
from nab_resolver import decide
from nab_resolver.errors import (
    ResolutionError,
    ResolutionInvariantError,
    ResolutionLimitError,
    ResolutionStalledError,
    ResolutionTerminatedError,
)
from nab_resolver.ranges import Range
from nab_resolver.resolver import Resolver
from nab_resolver.types import Incompatibility, IncompatibilityCause
from nab_test_support.coordinator import make_coordinator

from .yanked_releases import ReleaseExtras, ReleaseRow, make_release_coordinator


def run_graph(
    releases: Sequence[ReleaseRow],
    roots: Sequence[str],
    *,
    targets: Sequence[ResolveTarget] | None = None,
    constraints: Sequence[str] = (),
    provided_extras: ReleaseExtras | None = None,
    resolution: ResolutionStrategy | None = None,
    overrides: Sequence[PackageOverride] = (),
    marker_holds: MarkerHolds | None = None,
    include_dependency_requirements: bool = False,
) -> tuple[list[TargetResult], FakeFetchPort]:
    """Resolve the fixture through the same entry point as the CLI."""
    port = make_release_coordinator(releases, provided_extras)
    result = resolve_with_coordinator(
        port,
        [ResolveTarget.for_host()] if targets is None else targets,
        [Requirement(req) for req in roots],
        inputs=ResolveInputs(
            constraints=tuple(constraints), package_overrides=tuple(overrides)
        ),
        resolution_strategy=resolution,
        marker_holds=marker_holds,
        include_dependency_requirements=include_dependency_requirements,
    )
    return result.target_results, port


def _requested_metadata(port: FakeFetchPort, package: str, version: str) -> bool:
    """Check individual requests and every item submitted in a metadata batch."""
    requests = port.calls_to("request_metadata")
    for (items,) in port.calls_to("request_metadata_batch"):
        assert isinstance(items, list)
        requests.extend(items)
    return any(call[:2] == (package, version) for call in requests)


@pytest.mark.parametrize("parents", [("early", "late"), ("late", "early")])
@pytest.mark.parametrize("withdrawn", [False, True])
def test_withdrawn_side_dependency_keeps_prerelease_order(
    parents: tuple[str, str], *, withdrawn: bool
) -> None:
    (result,), _ = run_graph(
        [
            ("app", "1", False, [*parents, "side==1"]),
            ("early", "1", False, ["lib>=1rc1"]),
            ("late", "1", False, ["lib>=1"]),
            ("side", "1", withdrawn, []),
            ("lib", "1", False, []),
            ("lib", "2rc1", False, []),
        ],
        ["app"],
    )
    assert result.success, result.error
    assert result.pins["lib"] == Version("2rc1")


def test_rejected_parent_does_not_keep_prereleases_enabled() -> None:
    (result,), _ = run_graph(
        [
            ("app", "1", False, ["parent", "side==1"]),
            ("parent", "2", False, ["lib>=1rc1", "missing"]),
            ("parent", "1", False, ["lib>=1"]),
            ("side", "1", True, []),
            ("lib", "1", False, []),
            ("lib", "2rc1", False, []),
        ],
        ["app"],
    )
    assert result.success, result.error
    assert result.pins["parent"] == Version("1")
    assert result.pins["lib"] == Version("1")


@pytest.mark.parametrize(
    ("roots", "succeeds"),
    [
        (("app",), True),
        (("dep>=2", "app"), False),
        (("app", "dep>=2"), False),
        (("dep==2", "app"), True),
        (("app", "dep==2"), True),
    ],
)
def test_transitive_pin_may_need_an_explicit_input_pin(
    roots: Sequence[str], succeeds: bool
) -> None:
    results, _ = run_graph(
        [("app", "1", False, ["dep==2"]), ("dep", "2", True, [])], roots
    )
    assert results[0].success is succeeds, results[0].error
    if succeeds:
        assert {name: str(version) for name, version in results[0].pins.items()} == {
            "app": "1",
            "dep": "2",
        }


def test_unpinned_yank_is_not_prepared() -> None:
    results, port = run_graph([("dep", "2", True, [])], ["dep"])
    assert not results[0].success
    assert not port.calls_to("request_metadata")
    assert not port.calls_to("request_metadata_batch")


def test_yanked_fallback_preserves_collected_dependency_requirements() -> None:
    results, _ = run_graph(
        [("app", "1", False, ["dep==2"]), ("dep", "2", True, [])],
        ["app"],
        include_dependency_requirements=True,
    )
    selected = results[0]
    assert selected.success, selected.error
    declarations = selected.dependency_requirements()["app"]["dep"]
    assert len(declarations) == 1
    assert declarations[0].requirement_text == "dep==2"
    assert declarations[0].dependency_specifier == "==2"


def test_rejected_parent_does_not_leave_permission() -> None:
    results, _ = run_graph(
        [
            ("app", "2", False, ["dep==2", "missing"]),
            ("app", "1", False, ["dep>=2"]),
            ("dep", "2", True, []),
        ],
        ["app"],
    )
    assert not results[0].success


@pytest.mark.parametrize(("root", "success"), [("app", False), ("app==2", True)])
def test_yanked_cycle_needs_input_permission(root: str, success: bool) -> None:
    results, _ = run_graph(
        [("app", "2", True, ["dep==2"]), ("dep", "2", True, ["app==2"])], [root]
    )
    assert results[0].success is success


def test_live_dependencies_fail_before_yanked_fallback() -> None:
    results, _ = run_graph(
        [("dep", "2+live", False, ["missing"]), ("dep", "2", True, [])], ["dep==2"]
    )
    assert results[0].success, results[0].error
    assert str(results[0].pins["dep"]) == "2"


def test_live_file_at_same_version_fails_before_yanked_alternative() -> None:
    results, _ = run_graph(
        [("dep", "2", False, ["missing"]), ("dep", "2", True, [])], ["dep==2"]
    )
    assert results[0].success, results[0].error
    assert str(results[0].pins["dep"]) == "2"


@pytest.mark.parametrize(
    ("root", "live", "withdrawn", "expected"),
    [
        ("dep===2.0", "2.0", "2", "2.0"),
        ("dep===2.0", "2", "2.0", "2.0"),
        ("dep==2", "2.0", "2", "2.0"),
    ],
)
def test_yanked_alias_keeps_arbitrary_equality(
    root: str, live: str, withdrawn: str, expected: str
) -> None:
    results, _ = run_graph(
        [("dep", live, False, []), ("dep", withdrawn, True, [])], [root]
    )
    assert results[0].success, results[0].error
    assert str(results[0].pins["dep"]) == expected


@pytest.mark.parametrize(
    ("spec", "succeeds"),
    [("dep==2.*", False), ("dep>=2,<=2", False), ("dep==2,>=1", True)],
)
def test_only_original_exact_syntax_admits(spec: str, succeeds: bool) -> None:
    results, _ = run_graph([("dep", "2", True, [])], [spec])
    assert results[0].success is succeeds


def test_constraint_pin_admits_a_required_package() -> None:
    results, _ = run_graph([("dep", "2", True, [])], ["dep"], constraints=["dep==2"])
    assert results[0].success, results[0].error


def test_unused_constraint_does_not_start_a_yanked_cycle() -> None:
    results, port = run_graph(
        [("app", "2", True, ["dep==2"]), ("dep", "2", True, ["app==2"])],
        ["app"],
        constraints=["dep==2"],
    )
    assert not results[0].success
    assert not port.calls_to("request_metadata")
    assert not port.calls_to("request_metadata_batch")


def test_inactive_marker_does_not_admit_a_yank() -> None:
    results, _ = run_graph(
        [
            ("app", "1", False, ['dep==2; python_version < "2"', "dep>=2"]),
            ("dep", "2", True, []),
        ],
        ["app"],
    )
    assert not results[0].success


@pytest.mark.parametrize(
    ("roots", "succeeds"),
    [(("app",), False), (("app[x]",), True), (("app[x]", "dep==2"), True)],
)
def test_an_active_extra_can_supply_the_exact_pin(
    roots: Sequence[str], succeeds: bool
) -> None:
    results, _ = run_graph(
        [
            ("app", "1", False, ['dep==2; extra == "x"', "dep>=2"]),
            ("dep", "2", True, []),
        ],
        roots,
        provided_extras={("app", "1", False): ("x",)},
    )
    assert results[0].success is succeeds


@pytest.mark.parametrize("pinned", [False, True])
def test_late_extra_pin_may_need_an_explicit_input_pin(pinned: bool) -> None:
    results, _ = run_graph(
        [
            ("app", "1", False, ['dep==2; extra == "x"', "dep>=2"]),
            ("other", "1", False, ["app[x]"]),
            ("dep", "2", True, []),
        ],
        ["app", "other", *(["dep==2"] if pinned else [])],
        provided_extras={("app", "1", False): ("x",)},
    )
    assert results[0].success is pinned, results[0].error


def test_mixed_files_elsewhere_do_not_hide_an_absent_root_extra() -> None:
    releases: list[ReleaseRow] = [
        ("gate", "2", True, []),
        ("gate", "2", False, []),
        ("gate", "1", False, []),
        ("library", "1", False, []),
        ("library", "2", False, []),
        ("library", "3", False, []),
    ]

    with pytest.raises(MissingExtraError, match="does not provide extra 'absent'"):
        run_graph(releases, ["gate==2", "library[absent]"])


def test_an_older_file_can_supply_the_missing_root_extra() -> None:
    (result,), _ = run_graph(
        [
            ("gate", "2", True, []),
            ("gate", "2", False, []),
            ("gate", "1", False, []),
            ("library", "1", False, []),
            ("library", "2", False, []),
            ("library", "3", False, []),
        ],
        ["gate==2", "library[feature]"],
        provided_extras={("library", "1", False): ("feature",)},
    )

    assert result.success, result.error
    assert result.pins == {"gate": Version("2"), "library": Version("1")}


def test_withdrawn_artifact_can_supply_the_required_extra() -> None:
    results, _ = run_graph(
        [("app", "2", False, []), ("app", "2", True, [])],
        ["app[x]==2"],
        provided_extras={("app", "2", True): ("x",)},
    )
    assert results[0].success, results[0].error


def test_yank_does_not_suppress_a_live_prerelease() -> None:
    results, _ = run_graph(
        [("dep", "2", True, []), ("dep", "3rc1", False, [])], ["dep"]
    )
    assert results[0].success, results[0].error
    assert str(results[0].pins["dep"]) == "3rc1"


def test_final_rejection_still_allows_live_prerelease_fallback() -> None:
    results, _ = run_graph(
        [
            ("app", "1", False, ["dep"]),
            ("dep", "2", False, ["missing"]),
            ("dep", "3rc1", False, []),
            ("dep", "4", True, []),
        ],
        ["app"],
    )
    assert results[0].success, results[0].error
    assert str(results[0].pins["dep"]) == "3rc1"


def test_admission_does_not_cross_targets() -> None:
    targets = [
        ResolveTarget.for_host().with_marker_overrides({"sys_platform": platform})
        for platform in ("linux", "win32")
    ]
    results, _ = run_graph(
        [
            ("app", "1", False, ['dep==2; sys_platform == "linux"', "dep>=2"]),
            ("dep", "2", True, []),
        ],
        ["app"],
        targets=targets,
    )
    assert [result.success for result in results] == [True, False]


def test_root_marker_callback_is_not_evaluated_again() -> None:
    results, _ = run_graph(
        [("dep", "2", True, [])],
        ['dep==2; python_version < "2"'],
        marker_holds=lambda _marker, _environment: True,
    )
    assert results[0].success, results[0].error


def test_lowest_strategy_is_preserved() -> None:
    results, _ = run_graph(
        [
            ("app", "1", False, ["dep==2"]),
            ("app", "2", False, ["dep==2"]),
            ("dep", "2", True, []),
        ],
        ["app"],
        resolution=ResolutionStrategy.LOWEST,
    )
    assert results[0].success, results[0].error
    assert str(results[0].pins["app"]) == "1"


def test_withdrawn_sibling_is_tried_before_downgrading_its_parent() -> None:
    results, _ = run_graph(
        [
            ("app", "2", False, ["dep==2"]),
            ("app", "1", False, ["dep==1"]),
            ("dep", "2", False, ["missing"]),
            ("dep", "2", True, []),
            ("dep", "1", False, []),
        ],
        ["app"],
    )
    assert results[0].success, results[0].error
    assert {name: str(version) for name, version in results[0].pins.items()} == {
        "app": "2",
        "dep": "2",
    }


@pytest.mark.parametrize(
    ("original", "replacement", "succeeds"),
    [
        ("dep>=2", "dep==2", True),
        ("dep==2", "dep>=2", False),
    ],
)
def test_effective_metadata_supplies_the_pin(
    original: str, replacement: str, succeeds: bool
) -> None:
    override = pkg_override("app", dependencies=(Requirement(replacement),))
    results, _ = run_graph(
        [("app", "1", False, [original]), ("dep", "2", True, [])],
        ["app"],
        overrides=[override],
    )
    assert results[0].success is succeeds


def test_inactive_constraint_does_not_admit() -> None:
    results, _ = run_graph(
        [("dep", "2", True, [])], ["dep"], constraints=['dep==2; python_version < "2"']
    )
    assert not results[0].success


def test_unpinned_yank_keeps_the_requested_extra_error() -> None:
    releases: list[ReleaseRow] = [
        ("gate", "2", True, []),
        ("gate", "1", False, []),
        ("library", "1", False, []),
        ("library", "2", False, []),
        ("library", "3", False, []),
    ]

    with pytest.raises(MissingExtraError, match="does not provide extra 'absent'"):
        run_graph(releases, ["gate", "library[absent]"])


def test_withdrawn_alternative_can_wait_for_a_propagated_range() -> None:
    port = make_release_coordinator(
        [
            ("adapter", "3", False, ["shared<2"]),
            ("adapter", "2", False, ["shared<2"]),
            ("adapter", "1", True, []),
            ("shared", "2", False, []),
            ("shared", "1", False, []),
        ]
    )
    provider = Provider(port, defer_yanked=True)
    provider.receive_partial_solution_hint(
        {"shared": Requirement("shared>=2").specifier.to_range()},
        {"parent": Version("1")},
    )

    selected = provider.choose_version("adapter", VersionRange.full())

    assert selected == Version("3")
    assert provider.get_dependencies("adapter", selected) == {
        "shared": Requirement("shared<2").specifier.to_range()
    }
    assert not provider.consume_pending_clauses()
    assert not _requested_metadata(port, "adapter", "1")


def test_withdrawn_alternative_still_needs_admission_after_a_decision() -> None:
    port = make_release_coordinator(
        [
            ("adapter", "2", False, ["shared<2"]),
            ("adapter", "1", True, []),
            ("shared", "2", False, []),
        ]
    )
    provider = Provider(port, defer_yanked=True)
    provider.receive_partial_solution_hint({}, {"shared": Version("2")})

    with pytest.raises(YankAdmissionRequiredError) as raised:
        provider.choose_version("adapter", VersionRange.full())

    assert raised.value.package == "adapter"
    assert raised.value.version == Version("1")
    assert not _requested_metadata(port, "adapter", "1")


def test_live_file_at_a_mixed_release_keeps_its_normal_preference() -> None:
    (result,), port = run_graph(
        [
            ("app", "3", True, []),
            ("app", "2", False, []),
            ("app", "2", True, ["missing"]),
            ("app", "1", False, []),
        ],
        ["app"],
    )

    assert result.success, result.error
    assert result.pins == {"app": Version("2")}
    assert not _requested_metadata(port, "app", "3")


def _withdrawn_blocker_releases(*fallback_dependencies: str) -> list[ReleaseRow]:
    releases: list[ReleaseRow] = [
        ("app", "1", False, ["lib"]),
        ("lib", "3", False, []),
        ("lib", "2", True, []),
        ("lib", "1", False, ["missing"]),
        ("plugin", "1", False, list(fallback_dependencies)),
    ]
    releases.extend(("plugin", str(v), False, ["lib<3"]) for v in range(2, 6))
    return releases


def test_live_alternative_after_a_withdrawn_blocker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A live solution should need no rounds from the separate admission search.
    monkeypatch.setattr(yanked_resolution, "_MAX_SOLVER_ROUNDS", 1)

    releases = [
        *_withdrawn_blocker_releases("other==1"),
        ("other", "1", False, []),
        ("other", "2", True, []),
    ]
    (result,), _ = run_graph(releases, ["app", "plugin"])

    assert result.pins == {
        "app": Version("1"),
        "plugin": Version("1"),
        "lib": Version("3"),
        "other": Version("1"),
    }


def test_failed_live_search_retries_with_a_pin_from_an_older_parent() -> None:
    (result,), _ = run_graph(_withdrawn_blocker_releases("lib==2"), ["app", "plugin"])

    assert result.pins == {
        "app": Version("1"),
        "plugin": Version("1"),
        "lib": Version("2"),
    }


def test_a_pin_from_another_parent_can_keep_the_newest_plugin() -> None:
    releases = [
        *_withdrawn_blocker_releases(),
        ("grant", "1", False, []),
        ("grant", "2", False, ["lib==2"]),
        ("grant", "3", False, ["lib<3"]),
    ]

    (result,), _ = run_graph(releases, ["app", "plugin", "grant"])

    assert result.pins == {
        "app": Version("1"),
        "plugin": Version("5"),
        "grant": Version("2"),
        "lib": Version("2"),
    }


@pytest.mark.parametrize("case", ["unread-parent", "declared-range", "mixed-release"])
def test_withdrawn_choice_needs_evidence_for_a_live_alternative(case: str) -> None:
    releases = [
        *_withdrawn_blocker_releases(),
        ("peer", "1", False, ["lib>=2,<3"]),
        ("unrelated", "1", False, []),
    ]
    if case == "mixed-release":
        releases.append(("lib", "2", False, []))
    port = make_release_coordinator(releases)
    full = VersionRange.full()
    provider = Provider(
        port, root_requirements={"app": full, "plugin": full}, defer_yanked=True
    )
    provider.get_dependencies("app", Version("1"))
    provider.get_dependencies("lib", Version("3"))
    provider.receive_partial_solution_hint({}, {"lib": Version("3")})
    assert provider.choose_version("plugin", full) == Version("5")
    assert provider.consume_force_backtrack_targets() == ["lib"]

    if case != "unread-parent":
        provider.get_dependencies("peer", Version("1"))
    provider.get_dependencies("unrelated", Version("1"))
    provider.receive_partial_solution_hint(
        {}, dict.fromkeys(("app", "peer", "unrelated"), Version("1"))
    )
    with (
        pytest.raises(YankAdmissionRequiredError),
        provider.postpone_withdrawn_blockers(()),
    ):
        provider.choose_version("lib", VersionRange.singleton(Version("2")))

    assert not _requested_metadata(port, "lib", "2")


def test_search_limit_does_not_authorize_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(yanked_resolution, "_MAX_SOLVER_ROUNDS", 1)
    results, port = run_graph(
        [("dep", "2+z", True, []), ("dep", "2+a", False, [])], ["dep==2+z"]
    )
    assert not results[0].success
    assert isinstance(results[0].error, ResolutionLimitError)
    assert not _requested_metadata(port, "dep", "2+z")


@pytest.mark.parametrize(
    "error_type",
    [ResolutionLimitError, ResolutionInvariantError, ResolutionStalledError],
)
@pytest.mark.parametrize("boundary", ["project", "proxy"])
@pytest.mark.parametrize("has_diagnostic", [False, True])
def test_termination_is_not_retried_as_a_yank_conflict(
    error_type: type[ResolutionTerminatedError],
    boundary: str,
    has_diagnostic: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    diagnostic = (
        Incompatibility([], cause=IncompatibilityCause.NO_VERSIONS)
        if has_diagnostic
        else None
    )
    error = error_type("resolution stopped", diagnostic)
    calls = 0

    def stopped_resolve(self: Resolver[Any, Any], *_args: Any, **_kwargs: Any) -> Any:
        """Expose withdrawal state, then simulate termination at the solver boundary."""
        nonlocal calls
        calls += 1
        if isinstance(self.provider, Provider):
            self.provider.fetch_versions("dep")
            self.provider.yank_admissions = {("dep", Version("2")): ()}
            self.provider.get_dependencies("dep", Version("2"))
            self.provider.yank_admissions = {}
            assert self.provider.has_withdrawn_alternative()
        raise error

    monkeypatch.setattr(Resolver, "resolve", stopped_resolve)
    releases: list[ReleaseRow] = [
        ("dep", "2", False, []),
        ("dep", "2", True, []),
    ]
    if boundary == "project":
        results, _ = run_graph(releases, ["dep==2"])
        assert not results[0].success
        assert results[0].error is error
    else:
        search = graph_search(releases, ["dep==2"])
        with pytest.raises(error_type) as caught:
            search.resolve()
        assert caught.value is error

    assert calls == 1


def test_proxy_error_without_a_conflict_report_is_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = ResolutionError("provider did not supply a conflict report")

    def stopped_resolve(*_args: Any, **_kwargs: Any) -> Any:
        """Simulate a provider stopping without a solver conflict proof."""
        raise error

    monkeypatch.setattr(Resolver, "resolve", stopped_resolve)
    search = graph_search([("dep", "2", False, [])], ["dep==2"])
    with pytest.raises(IncompletePreferenceError) as caught:
        search.resolve()
    assert caught.value.__cause__ is error
    assert not search.catalogue.facts


def test_unknown_offline_listing_does_not_certify_fallback() -> None:
    port = make_release_coordinator(
        [("dep", "2+live", False, ["missing"]), ("dep", "2", True, [])]
    )
    port.index.store_listing("missing", [], offline_miss=True)
    result = resolve_with_coordinator(
        port, [ResolveTarget.for_host()], [Requirement("dep==2")]
    )
    assert not result.success
    assert "missing offline" in str(result.target_results[0].error)
    assert not _requested_metadata(port, "dep", "2")


def test_deep_admission_uses_no_recursive_solver_stack() -> None:
    count = 220
    releases = [
        (f"p{i}", "1", i == count - 1, [f"p{i + 1}==1"] if i + 1 < count else [])
        for i in range(count)
    ]
    port = make_release_coordinator(releases)
    target = ResolveTarget.for_host()
    roots = [Requirement("p0")]
    prepared = build_resolver_inputs(
        roots,
        VcsConfig(),
        environment=target.marker_env,
        marker_holds=dependency_marker_holds,
    )
    factory = partial(
        Provider,
        port,
        target=target,
        root_requirements=prepared.ranges,
        defer_yanked=True,
    )
    search = YankProxyProvider(
        factory(), factory, prepared.roots, roots, ProxyConstraints({}), preferences={}
    )
    original_limit = sys.getrecursionlimit()
    try:
        sys.setrecursionlimit(180)
        pins, _ = search.resolve()
    finally:
        sys.setrecursionlimit(original_limit)
    assert len(pins) == count


def test_live_artifact_wins_without_reading_withdrawn_metadata(
    caplog: pytest.LogCaptureFixture,
) -> None:
    results, port = run_graph(
        [("dep", "2", False, []), ("dep", "2", True, ["missing"])],
        ["dep==2"],
    )
    assert results[0].success, results[0].error
    lock = results[0].lock
    assert lock is not None
    pin = lock.pins["dep"]
    assert isinstance(pin, IndexPin)
    assert [wheel.url for wheel in pin.wheels] == [
        "https://example.test/dep-2-False.whl"
    ]
    assert all(
        "True.whl" not in str(call) for call in port.calls_to("request_metadata")
    )
    assert "Selected yanked" not in caplog.text


def test_success_reports_the_selected_withdrawal_reason(
    caplog: pytest.LogCaptureFixture,
) -> None:
    results, _ = run_graph([("dep", "2", True, [])], ["dep==2"])
    assert results[0].success, results[0].error
    assert "Selected yanked files for dep==2: withdrawn" in caplog.text


def test_failed_resolution_does_not_report_a_selected_yank(
    caplog: pytest.LogCaptureFixture,
) -> None:
    results, _ = run_graph([("dep", "2", True, ["missing"])], ["dep==2"])
    assert not results[0].success
    assert "Selected yanked" not in caplog.text


def withdrawn_sdist() -> SdistFile:
    """Return the withdrawn archive used to test preparation and install policy."""
    file = mark_yanked(
        SdistFile(
            filename="dep-2.tar.gz",
            url="https://example.test/dep-2.tar.gz",
            version="2",
            requires_python=None,
            upload_time=None,
            hashes=(("sha256", "a" * 64),),
        ),
        reason="broken source release",
    )
    assert isinstance(file, SdistFile)
    return file


def test_unpinned_sdist_is_never_downloaded_or_built() -> None:
    port = make_coordinator(listings={"dep": [withdrawn_sdist()]})
    result = resolve_with_coordinator(
        port, [ResolveTarget.for_host()], [Requirement("dep")]
    )
    assert not result.success
    for request in ("request_sdist", "request_sdist_archive", "build_sdist_metadata"):
        assert not port.calls_to(request)


@pytest.mark.parametrize(("root", "succeeds"), [("dep", False), ("dep==2", True)])
def test_source_install_requires_permission_for_the_install_artifact(
    root: str,
    succeeds: bool,
) -> None:
    wheel_port = make_release_coordinator([("dep", "2", False, [])])
    live = wheel_port.index.get_listing("dep")
    assert live is not None
    port = make_coordinator(
        listings={"dep": [*live, withdrawn_sdist()]},
        metadata_text="Metadata-Version: 2.2\nName: dep\nVersion: 2\n\n",
        sdist_pkg_info="Metadata-Version: 2.2\nName: dep\nVersion: 2\n\n",
    )
    result = resolve_with_coordinator(
        port,
        [ResolveTarget.for_host()],
        [Requirement(root)],
        inputs=ResolveInputs(
            dist_policy=DistPolicy.SDIST_ONLY,
            metadata_policy=MetadataPolicy.PREFER_WHEEL,
        ),
    )
    assert result.success is succeeds
    if succeeds:
        lock = result.target_results[0].lock
        assert lock is not None
        pin = lock.pins["dep"]
        assert isinstance(pin, IndexPin)
        assert pin.sdist is not None
        assert pin.sdist.url == "https://example.test/dep-2.tar.gz"
        assert not pin.wheels
    else:
        assert not port.calls_to("request_sdist")
        assert not port.calls_to("request_sdist_archive")


def test_yanked_fallback_keeps_equivalent_wheel_metadata_for_source_install() -> None:
    port = make_release_coordinator(
        [("pkg", "1", False, []), ("helper", "1", True, [])]
    )
    files = port.index.get_listing("pkg")
    assert files is not None
    port.index.store_listing("pkg", [*files, make_sdist("1.0", package="pkg")])

    result = resolve_with_coordinator(
        port,
        [ResolveTarget.for_host()],
        [Requirement("pkg==1"), Requirement("helper==1")],
        inputs=ResolveInputs(
            build_policy=BuildPolicy.NEVER,
            package_overrides=(
                pkg_override(
                    "pkg",
                    dist_policy=DistPolicy.SDIST_ONLY,
                    metadata_policy=MetadataPolicy.PREFER_WHEEL,
                ),
            ),
        ),
    )

    selected = result.target_results[0]
    assert selected.success, selected.error
    assert selected.pins == {"pkg": Version("1.0"), "helper": Version("1")}
    assert selected.lock is not None

    pin = selected.lock.pins["pkg"]
    assert isinstance(pin, IndexPin)
    assert pin.sdist is not None
    assert pin.sdist.filename == "pkg-1.0.tar.gz"
    assert not pin.wheels


@pytest.mark.parametrize("wheel_yanked", [False, True])
@pytest.mark.parametrize("universal", [False, True])
def test_yanked_source_uses_preferred_wheel_metadata_without_building(
    wheel_yanked: bool, universal: bool
) -> None:
    port = make_release_coordinator(
        [("dep", "2", wheel_yanked, ["leaf==1"]), ("leaf", "1", False, [])]
    )
    files = port.index.get_listing("dep")
    assert files is not None
    port.index.store_listing("dep", [*files, withdrawn_sdist()])

    targets = (
        Matrix(
            python=">=3.11,<3.13",
            platforms=(PlatformSpec("linux_x86_64"),),
        ).expand()
        if universal
        else [ResolveTarget.for_host()]
    )

    result = resolve_with_coordinator(
        port,
        targets,
        [Requirement("dep==2")],
        inputs=ResolveInputs(
            build_policy=BuildPolicy.NEVER,
            package_overrides=(
                pkg_override(
                    "dep",
                    dist_policy=DistPolicy.SDIST_ONLY,
                    metadata_policy=MetadataPolicy.PREFER_WHEEL,
                ),
            ),
        ),
    )

    assert result.success, [target.error for target in result.target_results]
    for selected in result.target_results:
        assert selected.pins == {"dep": Version("2"), "leaf": Version("1")}
        assert selected.lock is not None

        pin = selected.lock.pins["dep"]
        assert isinstance(pin, IndexPin)
        assert pin.sdist is not None
        assert pin.sdist.url == "https://example.test/dep-2.tar.gz"
        assert not pin.wheels

    assert not port.calls_to("build_sdist_metadata")


def test_rejected_live_metadata_still_splits_the_universal_lock() -> None:
    port = make_release_coordinator(
        [
            ("dep", "2+live", False, ['missing; python_full_version < "3.12.4"']),
            ("dep", "2", True, []),
        ]
    )
    inputs = ResolveInputs(requires_python=">=3.12,<3.13")
    targets = Matrix(
        python=">=3.12,<3.13",
        platforms=(PlatformSpec("linux_x86_64"),),
    ).expand()
    result = resolve_with_coordinator(
        port,
        targets,
        [Requirement("dep==2")],
        inputs=inputs,
    )
    assert result.success
    assert {
        target.target.python_full_version: str(target.pins["dep"])
        for target in result.target_results
    } == {"3.12.0": "2", "3.12.4": "2+live"}

    lock = build_pylock(build_lock_input(result, inputs=inputs))
    lock.validate()
    for micro, expected in (("3.12.1", "2"), ("3.12.5", "2+live")):
        environment = {**targets[0].marker_env, "python_full_version": micro}
        active = [
            package
            for package in lock.packages
            if package.marker is None or package.marker.evaluate(environment)
        ]
        assert [(str(package.name), str(package.version)) for package in active] == [
            ("dep", expected)
        ]


def graph_search(
    releases: Sequence[ReleaseRow],
    roots: Sequence[str],
    *,
    extras_mode: ExtrasMode = ExtrasMode.BACKTRACK,
    preferences: dict[str, Version] | None = None,
) -> YankProxyProvider:
    """Create a real provider search for admission-proof and metadata-boundary tests."""
    port = make_release_coordinator(releases)
    target = ResolveTarget.for_host()
    requirements = [Requirement(root) for root in roots]
    prepared = build_resolver_inputs(
        requirements,
        VcsConfig(),
        environment=target.marker_env,
        marker_holds=dependency_marker_holds,
    )
    factory = partial(
        Provider,
        port,
        target=target,
        root_requirements=prepared.ranges,
        defer_yanked=True,
        extras_mode=extras_mode,
        preferences=preferences or {},
    )
    return YankProxyProvider(
        factory(),
        factory,
        prepared.roots,
        requirements,
        ProxyConstraints({}),
        preferences=preferences or {},
    )


def test_using_compact_tokens_keeps_the_public_metadata_dependency_exact() -> None:
    search = graph_search([("app", "1", False, [])], ["app"])
    selected = search.run_query(PreferenceScope(), live_trial=True)
    token = search.identify(selected["app"])

    dependencies = search.get_dependencies("app", token)

    assert dependencies[MetadataProxy(token)] == Range.singleton(0)


def test_native_fallback_reconsiders_a_release_blocking_multiple_wheels() -> None:
    releases: list[ReleaseRow] = [
        ("runtime", "3", True, []),
        ("runtime", "2", False, []),
        ("runtime", "1", False, []),
    ]
    latest = 2 * LOOKAHEAD_ABORT_THRESHOLD
    releases.extend(
        ("plugin", str(version), False, ["runtime==1"])
        for version in range(1, latest + 1)
    )
    search = graph_search(releases, ["runtime", "plugin"])

    with pytest.raises(YankAdmissionRequiredError) as blocked:
        search.catalogue.provider.get_dependencies("runtime", Version("3"))
    pins, _ = search.resolve(withdrawal=blocked.value)

    assert pins == {"runtime": Version("1"), "plugin": Version(str(latest))}
    prepared = [file for file in search.catalogue.facts if file.package == "plugin"]
    assert len(prepared) <= LOOKAHEAD_ABORT_THRESHOLD


def test_direct_candidate_selection_cannot_read_with_an_exhausted_budget() -> None:
    search = graph_search([("dep", "1", False, [])], ["dep"])
    search.preference.remaining = 0

    with pytest.raises(ResolutionLimitError):
        search.select()

    assert not search.catalogue.candidates
    assert not search.catalogue.facts


def test_exhausted_preferred_trial_does_not_expand_file_listings() -> None:
    search = graph_search(
        [
            ("app", "1", False, ["dep>=2"]),
            ("dep", "1", False, []),
            ("dep", "2", False, []),
        ],
        ["app"],
        preferences={"app": Version("1"), "dep": Version("1")},
    )
    for name in ("app", "dep"):
        search.catalogue.provider.fetch_versions(name)
    search.preference.remaining = 1

    with pytest.raises(ResolutionLimitError):
        search.resolve()

    assert search.preference.remaining == 0
    assert not search.catalogue.candidates


def test_cached_lock_preference_avoids_expanding_other_file_choices() -> None:
    search = graph_search(
        [("dep", "2", False, []), ("dep", "1", False, [])],
        ["dep"],
        preferences={"dep": Version("1")},
    )
    search.catalogue.provider.fetch_versions("dep")

    pins, _ = search.resolve()

    assert pins == {"dep": Version("1")}
    assert not search.catalogue.candidates
    assert {candidate.version for candidate in search.catalogue.facts} == {Version("1")}


@pytest.mark.parametrize("preferred", ["1", "1.0"])
def test_cached_preference_reads_the_live_file_label(preferred: str) -> None:
    search = graph_search(
        [("dep", "1", True, []), ("dep", "1.0", False, [])],
        ["dep"],
        preferences={"dep": Version(preferred)},
    )
    search.catalogue.provider.fetch_versions("dep")
    # A single live file needs three rounds, including its metadata decision.
    search.preference.remaining = 3

    pins, _ = search.resolve()

    assert str(pins["dep"]) == "1.0"
    if preferred == "1.0":
        assert not search.catalogue.candidates


def test_saved_prerelease_uses_the_native_admission_policy() -> None:
    search = graph_search(
        [("dep", "2rc1", False, []), ("dep", "1", False, [])],
        ["dep"],
        preferences={"dep": Version("2rc1")},
    )
    search.catalogue.provider.fetch_versions("dep")

    pins, _ = search.resolve()

    assert pins == {"dep": Version("1")}


def test_requested_metadata_proxy_requires_a_prepared_candidate() -> None:
    search = graph_search([("dep", "2", True, [])], ["dep==2"])
    candidate = search.catalogue.choices("dep")[0]
    proxy = MetadataProxy(search.identify(candidate))
    with pytest.raises(
        ResolutionInvariantError, match="dep==2 without prepared metadata"
    ):
        search.get_dependencies(proxy, 0)


@pytest.mark.parametrize(
    "failure",
    [
        ResolutionError("host could not read the package listing"),
        ResolutionError(""),
        ResolutionError(
            "host dependency conflict",
            Incompatibility([], cause=IncompatibilityCause.NO_VERSIONS),
        ),
        ResolutionLimitError("host work limit"),
    ],
    ids=["listing-error", "empty-message", "unrelated-proof", "work-limit"],
)
def test_root_listing_failure_cannot_certify_that_no_solution_exists(
    failure: ResolutionError,
) -> None:
    search = graph_search([], ["missing"])
    port = search.catalogue.provider.coordinator
    assert isinstance(port, FakeFetchPort)

    def fail_listing(package: str, _speculative: bool) -> None:
        assert package == "missing"
        raise failure

    port.override("request_listing", fail_listing)
    with pytest.raises(ResolutionError) as caught:
        search.resolve()
    if isinstance(failure, ResolutionTerminatedError):
        assert caught.value is failure
    else:
        assert isinstance(caught.value, IncompletePreferenceError)
        expected = "yanked dependency resolution is incomplete"
        assert str(caught.value) == (
            f"{expected}: {failure}" if str(failure) else expected
        )
        assert caught.value.__cause__ is failure


def test_live_trial_uses_conflict_evidence_before_retrying_a_plugin() -> None:
    search = graph_search(
        [
            ("app", "1", False, ["leaf==1"]),
            ("app", "3", False, ["leaf"]),
            ("plugin", "2", False, ["app<3"]),
            ("plugin", "3", False, ["leaf>=2"]),
            ("leaf", "1", False, []),
        ],
        ["app", "plugin"],
    )
    # Reading the implicated candidates' dependencies needs 20 rounds.
    # Retrying plugin 3 after switching to app 1 would exhaust this budget.
    search.preference.remaining = 20

    pins, _ = search.resolve()

    assert pins == {"app": Version("1"), "plugin": Version("2"), "leaf": Version("1")}


@pytest.mark.parametrize("roots", list(permutations(("leaf", "app", "plugin"))))
@pytest.mark.parametrize("noise_versions", [3, 5])
def test_unpinned_yank_does_not_exhaust_unrelated_choice_products(
    roots: Sequence[str], noise_versions: int
) -> None:
    live_versions = CONFLICT_THRESHOLD + 1
    releases: list[ReleaseRow] = [
        ("leaf", "2", False, []),
        ("leaf", "1", False, []),
        ("app", str(live_versions + 1), True, []),
        ("plugin", "1", False, [f"noise{i}" for i in range(3)]),
    ]
    releases.extend(
        ("app", str(version), False, ["leaf<2"])
        for version in range(1, live_versions + 1)
    )
    releases.extend(
        (f"noise{i}", str(version), False, [])
        for i in range(3)
        for version in range(1, noise_versions + 1)
    )
    search = graph_search(releases, roots)
    search.preference.remaining = 300

    pins, _ = search.resolve()

    assert pins == {
        "leaf": Version("1"),
        "app": Version(str(live_versions)),
        "plugin": Version("1"),
        **{f"noise{i}": Version(str(noise_versions)) for i in range(3)},
    }
    assert not any(candidate.withdrawn for candidate in search.catalogue.facts)


@pytest.mark.parametrize("roots", list(permutations(("leaf", "app", "plugin"))))
@pytest.mark.parametrize("noise_versions", [3, 5, 7])
def test_live_trial_avoids_unpermitted_yank_choice_products(
    roots: Sequence[str], noise_versions: int
) -> None:
    releases: list[ReleaseRow] = [
        ("leaf", "2", False, []),
        ("leaf", "1", False, []),
        ("app", "2", True, []),
        ("app", "1", False, ["leaf<2"]),
        ("plugin", "1", False, [f"noise{i}" for i in range(3)]),
    ]
    releases.extend(
        (f"noise{i}", str(version), False, [])
        for i in range(3)
        for version in range(1, noise_versions + 1)
    )
    search = graph_search(releases, roots)
    search.preference.remaining = 50

    pins, _ = search.resolve()

    assert pins == {
        "leaf": Version("1"),
        "app": Version("1"),
        "plugin": Version("1"),
        **{f"noise{i}": Version(str(noise_versions)) for i in range(3)},
    }
    assert not any(candidate.withdrawn for candidate in search.catalogue.facts)
    assert search.preference.remaining == 50 - search.stats.rounds


@pytest.mark.parametrize(
    ("declaration", "expected"),
    [
        ("dep==2", "2"),
        ("dep===2", "2"),
        ("dep==2.*", "1"),
        ("dep>=2,<=2", "1"),
    ],
)
def test_trial_triggers_only_original_exact_declarations(
    declaration: str, expected: str
) -> None:
    search = graph_search(
        [
            ("app", "2", False, [declaration]),
            ("app", "1", False, ["dep==1"]),
            ("dep", "2", True, []),
            ("dep", "1", False, []),
        ],
        ["app"],
    )
    search.preference.remaining = 100

    pins, _ = search.resolve()

    assert pins == {"app": Version(expected), "dep": Version(expected)}
    assert any(candidate.withdrawn for candidate in search.catalogue.facts) == (
        expected == "2"
    )
    assert search.preference.remaining == 100 - search.stats.rounds


def test_live_trial_revisits_shared_dependency_before_trying_old_prerelease() -> None:
    search = graph_search(
        [
            ("app", "1", False, ["adapter", "shared"]),
            ("shared", "2", False, []),
            ("shared", "1", False, []),
            ("adapter", "1rc1", False, ["shared<2"]),
            *(
                ("adapter", str(version), False, ["shared<2"])
                for version in range(1, 13)
            ),
        ],
        ["app"],
    )

    pins, _ = search.resolve()

    assert pins == {
        "app": Version("1"),
        "adapter": Version("12"),
        "shared": Version("1"),
    }
    assert not any(
        candidate.package == "adapter" and candidate.version.is_prerelease
        for candidate in search.catalogue.facts
    )


@pytest.mark.parametrize("counter", ["conflict", "culprit"])
def test_proxy_decision_scan_uses_shared_conflict_priorities(counter: str) -> None:
    search = graph_search(
        [("first", "1", False, []), ("second", "1", False, [])],
        ["first", "second"],
    )
    resolver = Resolver(search)
    resolver.solution.derive("first", Range.full(), positive=True, cause=None)
    resolver.solution.derive("second", Range.full(), positive=True, cause=None)
    resolver.root_package_order.update({"first": (0, 0, ""), "second": (0, 1, "")})
    if counter == "conflict":
        resolver.stats.package_conflict_counts["second"] = CONFLICT_THRESHOLD
    else:
        resolver.stats.package_culprit_counts["first"] = CULPRIT_DEMOTE_THRESHOLD

    assert decide.choose_package_to_decide(resolver) == "second"


def test_missing_offline_metadata_cannot_certify_live_failure() -> None:
    search = graph_search(
        [
            ("dep", "3", False, []),
            ("dep", "2+live", False, []),
            ("dep", "2", True, []),
        ],
        ["dep==2"],
    )
    index = search.catalogue.provider.coordinator.index
    url = "https://example.test/dep-2+live-False.whl.metadata"
    index.record_offline_metadata_miss("dep", "2+live", url)
    index.store_metadata("dep", "2+live", None, metadata_url=url)
    with pytest.raises(ResolutionError, match="metadata.*missing offline"):
        search.resolve()
    assert not any(candidate.withdrawn for candidate in search.catalogue.facts)


def test_missing_extra_rejects_a_candidate_without_enabling_its_pin() -> None:
    search = graph_search(
        [
            ("app", "1", False, ["dep==2"]),
            ("dep", "2", True, []),
        ],
        ["app[x]"],
    )
    candidate = search.catalogue.choices("app[x]")[0]
    assert search.catalogue.prepare(candidate) is None
    assert "does not provide extra" in search.catalogue.rejections[candidate].message
    assert not any(candidate.withdrawn for candidate in search.catalogue.facts)
    with pytest.raises(ResolutionError) as caught:
        search.resolve()
    assert caught.value.verbose_message is not None
    assert "does not provide extra" in caught.value.verbose_message


def test_proxy_conflicts_stop_independent_choice_permutations() -> None:
    releases: list[ReleaseRow] = [
        (f"noise{i}", str(version), False, []) for i in range(5) for version in (1, 2)
    ]
    releases.extend(
        [
            ("app", "1", False, ["left", "right"]),
            ("left", "1", False, ["leaf==1"]),
            ("right", "1", False, ["leaf==2"]),
            ("leaf", "1", False, []),
            ("leaf", "2", False, []),
            ("withdrawn", "1", True, []),
        ]
    )
    search = graph_search(
        releases, [*(f"noise{i}" for i in range(5)), "app", "withdrawn==1"]
    )
    with pytest.raises(ResolutionError):
        search.resolve()
    assert search.stats.rounds < 500


def test_offline_metadata_miss_does_not_hide_a_cached_live_solution() -> None:
    search = graph_search(
        [
            ("dep", "2+z", False, []),
            ("dep", "2+a", False, []),
            ("dep", "2", True, []),
        ],
        ["dep==2"],
    )
    index = search.catalogue.provider.coordinator.index
    url = "https://example.test/dep-2+z-False.whl.metadata"
    index.record_offline_metadata_miss("dep", "2+z", url)
    index.store_metadata("dep", "2+z", None, metadata_url=url)

    pins, _ = search.resolve()
    assert pins == {"dep": Version("2+a")}
    assert not any(candidate.withdrawn for candidate in search.catalogue.facts)


def test_offline_listing_miss_does_not_hide_an_alternative_live_parent() -> None:
    search = graph_search(
        [
            ("app", "2", False, ["missing"]),
            ("app", "1", False, ["dep==2"]),
            ("dep", "2", True, []),
        ],
        ["app"],
    )
    search.catalogue.provider.coordinator.index.store_listing(
        "missing", [], offline_miss=True
    )
    pins, _ = search.resolve()
    assert pins == {"app": Version("1"), "dep": Version("2")}
    assert "missing" in search.catalogue.missing_listings


def test_incomplete_proofs_and_cached_contexts_remain_incomplete() -> None:
    search = graph_search([("app", "1", True, ["missing"])], ["app==1"])
    search.catalogue.provider.coordinator.index.store_listing(
        "missing", [], offline_miss=True
    )
    search.catalogue.prepare(search.catalogue.choices("app")[0])
    with pytest.raises(ResolutionError, match="missing offline"):
        search.resolve()
    assert "missing" in search.catalogue.missing_listings
    with pytest.raises(ResolutionError, match="missing offline"):
        search.resolve()


def test_unavailable_withdrawn_file_does_not_hide_another_admitted_file() -> None:
    search = graph_search(
        [
            ("dep", "2+z", True, []),
            ("dep", "2+a", True, []),
        ],
        ["dep==2"],
    )
    index = search.catalogue.provider.coordinator.index
    url = "https://example.test/dep-2+z-True.whl.metadata"
    index.record_offline_metadata_miss("dep", "2+z", url)
    index.store_metadata("dep", "2+z", None, metadata_url=url)
    unavailable = search.catalogue.choices("dep")[0]
    pins, _ = search.resolve()
    assert pins == {"dep": Version("2+a")}
    reads = search.catalogue.provider.stats.get_dependencies_calls
    assert search.catalogue.prepare(unavailable) is None
    assert search.catalogue.provider.stats.get_dependencies_calls == reads


def mark_offline_metadata(
    search: YankProxyProvider, package: str, version: str
) -> None:
    """Remove one fixture response and record why its live metadata is unavailable."""
    index = search.catalogue.provider.coordinator.index
    url = f"https://example.test/{package}-{version}-False.whl.metadata"
    index.record_offline_metadata_miss(package, version, url)
    index.store_metadata(package, version, None, metadata_url=url)


def test_live_trial_preserves_a_complete_alternative_after_an_offline_miss() -> None:
    search = graph_search(
        [
            ("app", "2", False, ["dep"]),
            ("app", "1", False, []),
            ("dep", "1", False, []),
        ],
        ["app"],
    )
    mark_offline_metadata(search, "dep", "1")

    with patch.object(search, "run_query", wraps=search.run_query) as query:
        pins, _ = search.resolve()

    assert pins == {"app": Version("1")}
    assert search.catalogue.unavailable
    query.assert_called_once_with(ANY, live_trial=True)


@pytest.mark.parametrize("offline", [False, True])
def test_live_trial_failure_does_not_retry_admission(offline: bool) -> None:
    search = graph_search(
        [("app", "1", False, ["dep"]), ("dep", "1", True, [])],
        ["app"],
    )
    if offline:
        search.catalogue.provider.coordinator.index.store_listing(
            "dep", [], offline_miss=True
        )

    with (
        patch.object(search, "run_query", wraps=search.run_query) as query,
        pytest.raises(ResolutionError) as caught,
    ):
        search.resolve()

    assert isinstance(caught.value, IncompletePreferenceError) is offline
    if offline:
        assert "missing offline" in str(caught.value)
    query.assert_called_once_with(ANY, live_trial=True)
    assert not any(candidate.withdrawn for candidate in search.catalogue.facts)


@pytest.mark.parametrize("remaining", [0, 1])
def test_live_trial_respects_the_shared_round_limit(remaining: int) -> None:
    search = graph_search([("app", "1", False, [])], ["app"])
    search.preference.remaining = remaining

    with pytest.raises(ResolutionLimitError):
        search.resolve()

    assert search.stats.rounds == remaining
    assert not search.catalogue.facts
    if not remaining:
        assert not search.catalogue.candidates


def test_changing_parents_does_not_disprove_missing_live_metadata() -> None:
    search = graph_search(
        [
            ("app", "2", False, ["dep==2", "zhelper"]),
            ("app", "1", False, ["dep==2"]),
            ("dep", "2+live", False, []),
            ("dep", "2", True, []),
            ("zhelper", "1", False, ["missing"]),
        ],
        ["app"],
    )
    mark_offline_metadata(search, "dep", "2+live")
    with pytest.raises(ResolutionError, match="missing offline"):
        search.resolve()
    assert not any(candidate.withdrawn for candidate in search.catalogue.facts)


def test_offline_independent_root_cannot_justify_another_yank() -> None:
    search = graph_search(
        [
            ("a", "1", False, []),
            ("a", "1", True, []),
            ("b", "1", False, []),
            ("b", "1", True, []),
        ],
        ["a==1", "b==1"],
    )
    mark_offline_metadata(search, "b", "1")
    with pytest.raises(ResolutionError, match="missing offline"):
        search.resolve()
    assert not any(candidate.withdrawn for candidate in search.catalogue.facts)


def test_new_pin_can_exclude_an_unavailable_live_version() -> None:
    search = graph_search(
        [
            ("app", "2", False, ["dep>=2", "zhelper"]),
            ("app", "1", False, ["dep==2"]),
            ("dep", "3", False, []),
            ("dep", "2", True, []),
            ("zhelper", "1", False, ["missing"]),
        ],
        ["app"],
    )
    mark_offline_metadata(search, "dep", "3")
    pins, _ = search.resolve()
    assert pins == {"app": Version("1"), "dep": Version("2")}


def test_independent_choice_cannot_disprove_an_offline_live_alternative() -> None:
    search = graph_search(
        [
            ("dep", "2+live", False, ["helper", "feature==2"]),
            ("dep", "2", True, []),
            ("helper", "2", False, []),
            ("helper", "1", False, ["feature==1"]),
            ("feature", "1", False, []),
            ("feature", "2", False, []),
        ],
        ["dep==2", "helper"],
    )
    mark_offline_metadata(search, "helper", "2")
    with pytest.raises(ResolutionError, match="incomplete"):
        search.resolve()
    assert not any(candidate.withdrawn for candidate in search.catalogue.facts)


def test_declaring_parent_can_exclude_an_offline_alternative() -> None:
    search = graph_search(
        [
            ("helper", "2", False, []),
            ("helper", "1", False, ["dep==2", "feature==1"]),
            ("dep", "2+live", False, ["feature==2"]),
            ("dep", "2", True, []),
            ("feature", "1", False, []),
            ("feature", "2", False, []),
        ],
        ["helper"],
    )
    mark_offline_metadata(search, "helper", "2")
    pins, _ = search.resolve()
    assert pins == {
        "helper": Version("1"),
        "dep": Version("2"),
        "feature": Version("1"),
    }


def test_new_parent_inherits_a_previously_missing_dependency() -> None:
    search = graph_search(
        [
            ("app", "2", False, ["leaf==2"]),
            ("app", "1", False, ["dep==2"]),
            ("dep", "2+live", False, ["leaf==2"]),
            ("dep", "2", True, []),
            ("leaf", "2", False, []),
        ],
        ["app"],
    )
    mark_offline_metadata(search, "leaf", "2")
    with pytest.raises(ResolutionError, match="missing offline"):
        search.resolve()
    assert not any(candidate.withdrawn for candidate in search.catalogue.facts)


def test_new_parent_can_require_a_different_known_dependency() -> None:
    search = graph_search(
        [
            ("app", "2", False, ["leaf==2"]),
            ("app", "1", False, ["dep==2"]),
            ("dep", "2+live", False, ["leaf==1"]),
            ("dep", "2", True, []),
            ("leaf", "2", False, []),
            ("leaf", "1", False, ["missing"]),
        ],
        ["app"],
    )
    mark_offline_metadata(search, "leaf", "2")
    pins, _ = search.resolve()
    assert pins == {"app": Version("1"), "dep": Version("2")}


def test_live_dependencies_are_specific_to_the_release() -> None:
    search = graph_search(
        [
            ("app", "2", False, ["new"]),
            ("app", "1", False, ["old"]),
            ("new", "1", False, []),
            ("old", "1", False, []),
        ],
        ["app"],
    )
    search.live_trial = True
    newest, oldest = search.catalogue.choices("app")
    for candidate in (newest, oldest):
        search.catalogue.prepare(candidate)

    new = MetadataProxy(search.identify(newest))
    old = MetadataProxy(search.identify(oldest))
    search.get_dependencies(new, 0).clear()

    assert set(search.get_dependencies(new, 0)) == {"new"}
    assert set(search.get_dependencies(old, 0)) == {"old"}


def test_live_dependencies_recheck_a_withdrawn_only_requirement() -> None:
    search = graph_search(
        [
            ("app", "1", False, ["dep"]),
            ("pin", "1", False, ["dep==2"]),
            ("dep", "2", True, []),
        ],
        ["app", "pin"],
    )
    search.live_trial = True
    app = search.catalogue.choices("app")[0]
    pin = search.catalogue.choices("pin")[0]
    search.catalogue.prepare(app)
    app_token = search.identify(app)
    proxy = MetadataProxy(app_token)
    search.receive_decision_scan_hint({}, {"app": app_token})

    assert search.get_dependencies(proxy, 0)["dep"].is_empty

    search.receive_decision_scan_hint(
        {}, {"app": app_token, "pin": search.identify(pin)}
    )
    with pytest.raises(yanked_resolution._AdmissionRequiredError):
        search.get_dependencies(proxy, 0)


def test_candidate_queries_do_not_prepare_or_conflate_artifacts() -> None:
    search = graph_search([("dep", "2", False, []), ("dep", "2", True, [])], ["dep==2"])
    allowed = search.encode_range("dep", VersionRange.full())
    tokens = tuple(search.identify(c) for c in search.catalogue.choices("dep"))
    assert len(tokens) == 2
    assert all(token in allowed for token in tokens)
    assert search.has_satisfying_version("dep", allowed)
    assert not search.has_satisfying_version("dep", Range.empty())
    assert not search.catalogue.facts
    assert not search.catalogue.provider.coordinator.calls_to("request_metadata")


def test_permission_proofs_retain_the_complete_ancestor_path() -> None:
    search = graph_search(
        [
            ("root", "1", False, ["helper"]),
            ("helper", "1", False, ["dep==2"]),
            ("dep", "2", True, []),
        ],
        ["root"],
    )
    decisions = {}
    for name in ("root", "helper", "dep"):
        candidate = search.catalogue.choices(name)[0]
        if name != "dep":
            search.catalogue.prepare(candidate)
        decisions[name] = search.identify(candidate)
    search.receive_decision_scan_hint(
        {name: Range.singleton(token) for name, token in decisions.items()}, decisions
    )
    proxy, proofs = next(iter(search.proofs.items()))
    support, version = next(iter(proofs.items()))
    assert {search.items[token].package for token in support} == {"root", "helper"}
    dependencies = search.get_dependencies(proxy, version)
    assert set(dependencies) == {"root", "helper"}

    search.receive_decision_scan_hint({}, {})
    assert search.get_dependencies(proxy, version) == dependencies
    assert not search.is_ready(MetadataProxy(proxy.candidate))


def test_cached_cyclic_metadata_cannot_supply_initial_permission() -> None:
    search = graph_search(
        [("app", "2", True, ["dep==2"]), ("dep", "2", True, ["app==2"])], ["app"]
    )
    for package in ("app", "dep"):
        search.catalogue.prepare(search.catalogue.choices(package)[0])
    with pytest.raises(ResolutionError, match="yanked-file policy"):
        search.resolve()
    assert not search.proofs


@pytest.mark.parametrize("roots", [("app", "dep>=2"), ("dep>=2", "app")])
@pytest.mark.parametrize("pinned", [False, True])
def test_closed_live_frontier_does_not_search_for_an_undiscovered_pin(
    roots: Sequence[str], pinned: bool
) -> None:
    results, _ = run_graph(
        [
            ("app", "2", False, ["dep>=2"]),
            ("app", "1", False, ["dep==2"]),
            ("dep", "2", True, []),
        ],
        roots,
        constraints=["dep==2"] if pinned else [],
    )
    assert results[0].success is pinned, results[0].error
    if pinned:
        assert results[0].pins == {"app": Version("2"), "dep": Version("2")}


@pytest.mark.parametrize("roots", [("app", "parent==1"), ("parent==1", "app")])
def test_selected_parent_can_supply_a_pin_in_either_root_order(
    roots: tuple[str, str],
) -> None:
    results, port = run_graph(
        [
            ("app", "1", False, ["leaf"]),
            ("parent", "1", False, ["leaf==2"]),
            ("leaf", "3", True, []),
            ("leaf", "2", True, []),
        ],
        roots,
    )

    assert results[0].success, results[0].error
    assert results[0].pins == {
        "app": Version("1"),
        "parent": Version("1"),
        "leaf": Version("2"),
    }
    assert not _requested_metadata(port, "leaf", "3")


@pytest.mark.parametrize("offline", [False, True])
def test_unusable_selected_parent_metadata_does_not_grant_permission(
    *, offline: bool
) -> None:
    search = graph_search(
        [
            ("app", "1", False, ["leaf"]),
            ("parent", "1", False, ["leaf==2"]),
            ("leaf", "2", True, []),
        ],
        ["app", "parent==1"],
    )
    index = search.catalogue.provider.coordinator.index
    url = "https://example.test/parent-1-False.whl.metadata"
    if offline:
        index.record_offline_metadata_miss("parent", "1", url)
    index.store_metadata("parent", "1", None, metadata_url=url)

    with pytest.raises(ResolutionError) as caught:
        search.resolve()

    assert isinstance(caught.value, IncompletePreferenceError) is offline
    assert not any(candidate.withdrawn for candidate in search.catalogue.facts)


def test_rejected_witness_does_not_remove_an_independent_pin() -> None:
    results, _ = run_graph(
        [
            ("app", "2", False, ["dep==2", "missing"]),
            ("app", "1", False, ["dep>=2"]),
            ("other", "1", False, ["helper"]),
            ("helper", "1", False, ["dep==2"]),
            ("dep", "2", True, []),
        ],
        ["app", "other"],
    )
    assert results[0].success, results[0].error
    assert results[0].pins == {
        "app": Version("1"),
        "other": Version("1"),
        "helper": Version("1"),
        "dep": Version("2"),
    }


@pytest.mark.parametrize(
    ("budget", "error_type"),
    [(2, ResolutionLimitError), (100_000, IncompletePreferenceError)],
)
def test_offline_dependency_cycles_are_bounded(
    budget: int,
    error_type: type[ResolutionError],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(yanked_resolution, "_MAX_SOLVER_ROUNDS", budget)
    search = graph_search(
        [
            ("a", "1", False, ["b", "c"]),
            ("a", "1", True, []),
            ("b", "1", False, ["c", "leaf"]),
            ("c", "1", False, ["b", "leaf"]),
            ("leaf", "1", False, []),
        ],
        ["a==1"],
    )
    mark_offline_metadata(search, "leaf", "1")
    with pytest.raises(error_type):
        search.resolve()
    assert not any(candidate.withdrawn for candidate in search.catalogue.facts)
    assert search.stats.rounds <= budget


@pytest.mark.parametrize("roots", tuple(permutations(("b", "a==1", "c==1"))))
def test_live_file_can_downgrade_an_independent_root(roots: Sequence[str]) -> None:
    search = graph_search(
        [
            ("a", "1", False, ["b==1"]),
            ("a", "1", True, []),
            ("b", "2", False, []),
            ("b", "1", False, []),
            ("c", "1", True, []),
        ],
        roots,
    )
    pins, provider = search.resolve()
    assert pins == {"a": Version("1"), "b": Version("1"), "c": Version("1")}
    assert not any(file.yanked for file in provider.dist_files_for("a", Version("1")))
    assert not any(
        candidate.withdrawn and candidate.base == "a"
        for candidate in search.catalogue.facts
    )


@pytest.mark.parametrize("roots", tuple(permutations(("b", "app", "c==1"))))
def test_late_parent_preserves_live_preference(roots: Sequence[str]) -> None:
    search = graph_search(
        [
            ("app", "1", False, ["a==1"]),
            ("a", "1", False, ["b==1"]),
            ("a", "1", True, []),
            ("b", "2", False, []),
            ("b", "1", False, []),
            ("c", "1", True, []),
        ],
        roots,
    )
    pins, provider = search.resolve()
    assert pins["b"] == Version("1")
    assert not any(file.yanked for file in provider.dist_files_for("a", Version("1")))
    assert not any(
        candidate.withdrawn and candidate.base == "a"
        for candidate in search.catalogue.facts
    )


def test_live_preference_keeps_a_hard_independent_pin() -> None:
    search = graph_search(
        [
            ("a", "1", False, ["b==1"]),
            ("a", "1", True, []),
            ("b", "1", False, []),
            ("b", "2", False, []),
        ],
        ["b==2", "a==1"],
    )
    pins, provider = search.resolve()
    assert pins["b"] == Version("2")
    assert all(file.yanked for file in provider.dist_files_for("a", Version("1")))


def test_live_preference_keeps_the_declaring_parent() -> None:
    search = graph_search(
        [
            ("app", "2", False, ["a==2"]),
            ("app", "1", False, ["a==1"]),
            ("a", "2", True, []),
            ("a", "1", False, []),
        ],
        ["app"],
    )
    pins, _ = search.resolve()
    assert pins == {"app": Version("2"), "a": Version("2")}


@pytest.mark.parametrize("roots", [("a==1", "b==1"), ("b==1", "a==1")])
def test_live_preference_does_not_exchange_which_root_is_yanked(
    roots: Sequence[str],
) -> None:
    search = graph_search(
        [
            ("a", "1", False, ["c==1"]),
            ("a", "1", True, []),
            ("b", "1", False, ["c==2"]),
            ("b", "1", True, []),
            ("c", "1", False, []),
            ("c", "2", False, []),
        ],
        roots,
    )
    _, provider = search.resolve()
    assert (
        sum(
            any(file.yanked for file in provider.dist_files_for(name, Version("1")))
            for name in ("a", "b")
        )
        == 1
    )


@pytest.mark.parametrize("roots", [("a==1", "b==1"), ("b==1", "a==1")])
def test_impossible_independent_live_context_does_not_prepare_another_yank(
    roots: Sequence[str],
) -> None:
    search = graph_search(
        [
            ("a", "1", False, []),
            ("a", "1", True, []),
            ("b", "1", False, ["x", "y"]),
            ("b", "1", True, []),
            ("x", "1", False, ["z==1"]),
            ("y", "1", False, ["z==2"]),
            ("z", "1", False, []),
            ("z", "2", False, []),
        ],
        roots,
    )
    _, provider = search.resolve()
    assert not any(file.yanked for file in provider.dist_files_for("a", Version("1")))
    assert not any(
        candidate.withdrawn and candidate.base == "a"
        for candidate in search.catalogue.facts
    )


def test_scoped_live_proof_with_unknown_metadata_stays_incomplete() -> None:
    search = graph_search(
        [
            ("a", "1", False, ["b==1"]),
            ("a", "1", True, []),
            ("b", "2", False, []),
            ("b", "1", False, []),
        ],
        ["b", "a==1"],
    )
    index = search.catalogue.provider.coordinator.index
    url = "https://example.test/b-1-False.whl.metadata"
    index.record_offline_metadata_miss("b", "1", url)
    index.store_metadata("b", "1", None, metadata_url=url)
    with pytest.raises(ResolutionError, match="incomplete"):
        search.resolve()
    assert not any(candidate.withdrawn for candidate in search.catalogue.facts)


def test_cached_facts_wait_for_their_solver_dependency_clauses() -> None:
    search = graph_search(
        [
            ("a", "1", False, []),
            ("c", "1", False, ["a==2"]),
            ("c", "1", True, []),
        ],
        ["c==1", "a"],
    )
    pins, provider = search.resolve()
    assert pins == {"c": Version("1"), "a": Version("1")}
    assert all(file.yanked for file in provider.dist_files_for("c", Version("1")))


def test_many_independent_downgrades_do_not_require_forced_backtracking() -> None:
    releases: list[ReleaseRow] = [("c", "1", True, [])]
    roots = []
    for index in range(65):
        first, second = f"a{index}", f"b{index}"
        releases.extend(
            [
                (first, "1", False, [second + "==1"]),
                (first, "1", True, []),
                (second, "2", False, []),
                (second, "1", False, []),
            ]
        )
        roots.append(second)
    roots.extend(f"a{index}==1" for index in range(65))
    roots.append("c==1")
    search = graph_search(releases, roots)
    pins, _ = search.resolve()
    assert all(pins[f"b{index}"] == Version("1") for index in range(65))
    assert not any(
        candidate.withdrawn and candidate.base != "c"
        for candidate in search.catalogue.facts
    )


@pytest.mark.parametrize(
    ("roots", "constraints", "source"),
    [
        (["dep==2"], [], "input pin dep==2"),
        (["dep"], ["dep==2"], "input pin dep==2"),
        (["app"], [], "app==1 requires dep==2"),
    ],
)
def test_selected_yank_warning_names_the_admitting_declaration(
    roots: list[str],
    constraints: list[str],
    source: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    results, _ = run_graph(
        [("app", "1", False, ["dep==2"]), ("dep", "2", True, [])],
        roots,
        constraints=constraints,
    )
    assert results[0].success
    assert (
        f"Selected yanked files for dep==2: withdrawn (admitted by {source})"
        in caplog.text
    )


def test_extra_yank_warning_names_the_active_extra_declaration(
    caplog: pytest.LogCaptureFixture,
) -> None:
    results, _ = run_graph(
        [("app", "1", False, ['dep==2; extra == "x"']), ("dep", "2", True, [])],
        ["app[x]"],
        provided_extras={("app", "1", False): ("x",)},
    )
    assert results[0].success
    assert 'admitted by app[x]==1 requires dep==2; extra == "x"' in caplog.text


def test_yanked_cycle_warning_uses_grounded_declarations(
    caplog: pytest.LogCaptureFixture,
) -> None:
    results, _ = run_graph(
        [("a", "1", True, ["b==1"]), ("b", "1", True, ["a==1"])],
        ["a==1"],
    )
    assert results[0].success
    assert (
        "Selected yanked files for a==1: withdrawn (admitted by input pin a==1)"
        in caplog.text
    )
    assert (
        "Selected yanked files for b==1: withdrawn (admitted by a==1 requires b==1)"
        in caplog.text
    )


@pytest.mark.parametrize("withdrawn_dependencies", [[], ["missing"]])
def test_target_stats_include_every_scoped_solver_call(
    withdrawn_dependencies: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: list[tuple[int, int, int, int]] = []
    original = Resolver.resolve

    def recorded_resolve(
        resolver: Resolver[Any, Any],
        *args: Any,
        **kwargs: Any,
    ) -> dict[Any, Any]:
        """Snapshot real counters before the project aggregates completed searches."""
        try:
            return original(resolver, *args, **kwargs)
        finally:
            stats = resolver.stats
            observed.append(
                (stats.rounds, stats.decisions, stats.conflicts, stats.backjumps)
            )

    monkeypatch.setattr(Resolver, "resolve", recorded_resolve)
    results, _ = run_graph(
        [
            ("dep", "2+local", False, ["missing"]),
            ("dep", "2", True, withdrawn_dependencies),
        ],
        ["dep==2"],
    )
    result = results[0]
    assert result.success is (not withdrawn_dependencies)
    assert len(observed) > 1
    expected = tuple(sum(values) for values in zip(*observed, strict=True))
    assert (
        result.rounds,
        result.decisions,
        result.conflicts,
        result.backjumps,
    ) == expected
