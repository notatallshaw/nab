"""Tests for the decision scan's frozen view of listing arrival.

``choose_package_to_decide`` builds one sort key per undecided package out of
``prioritize`` and ``is_ready``, and both halves read whether a listing has
landed in the coordinator index.  The fetcher thread writes there while the
scan runs, so without a per-scan freeze two halves of one key, or two keys
compared against each other, can answer from different moments.

The index double below lands a listing on the first read that asks for it,
which is the race a traced resolve caught: the listing arrives between
``prioritize`` and ``is_ready`` for one package.

Freezing that view keeps one scan consistent with itself, but the scans
of two runs can still disagree: what had landed when each scan opened is
a fact about the HTTP cache.  ``decision-order = "stable"`` closes that.
The classes here vary only which listings were already resident;
``nab-project/tests/test_decision_order_engine.py`` runs the engine, where
the config reaches the provider.

The scan is also where the resolver's two search counters reach the sort
key.  Seeding one counter at a time and reading back which package the
scan decides is what tells their two roles apart.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import Mock

from packaging.ranges import VersionRange
from packaging.version import Version

from nab_provider._compat import override
from nab_provider._provider.priority import _NO_LISTING_PRIOR
from nab_provider.index.files import WheelFile
from nab_provider.index.store import InMemoryIndex
from nab_provider.metadata import WheelMetadata
from nab_provider.provider import DecisionOrder, Provider
from nab_provider.sources.model import LocalSource, SourceMaterialization
from nab_provider.testing import FakeFetchPort, make_coordinator, make_wheel
from nab_resolver._search import decide
from nab_resolver.priority import (
    CONFLICT_THRESHOLD,
    CULPRIT_DEMOTE_THRESHOLD,
    TIER_CULPRIT,
    compute_tier,
)
from nab_resolver.resolver import Resolver
from nab_resolver.types import Incompatibility, IncompatibilityCause, Term

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from nab_provider.index.files import SdistFile
    from nab_resolver.types import RangeProtocol


class _ArrivesOnReadIndex(InMemoryIndex):
    """Index whose queued listings land on the first read that asks for them.

    Stands in for the fetcher thread publishing a listing in the middle of a
    decision scan: the read that first misses is the one that makes the next
    read hit.
    """

    def __init__(self, arrivals: Mapping[str, Sequence[WheelFile | SdistFile]]) -> None:
        super().__init__()
        self._arrivals = dict(arrivals)

    @override
    def get_listing(self, package: str) -> list[WheelFile | SdistFile] | None:
        listing = super().get_listing(package)
        queued = self._arrivals.pop(package, None)
        if queued is not None:
            self.store_listing(package, queued)
        return listing


class _ScanRecordingProvider(Provider):
    """Records both halves of every sort key a scan builds, in scan order."""

    def __init__(
        self,
        coordinator: FakeFetchPort,
        decision_order: DecisionOrder | None = None,
    ) -> None:
        if decision_order is None:
            super().__init__(coordinator)
        else:
            super().__init__(coordinator, decision_order=decision_order)

        self.scan_reads: list[tuple[str, int, bool]] = []
        self._matching: dict[str, int] = {}

    @override
    def prioritize(
        self,
        package: str,
        version_range: RangeProtocol[Version],
        conflict_counts: Mapping[str, int],
        culprit_counts: Mapping[str, int] | None = None,
    ) -> tuple[int, int, bool]:
        priority = super().prioritize(
            package, version_range, conflict_counts, culprit_counts
        )
        self._matching[package] = priority[1]
        return priority

    @override
    def is_ready(self, package: str) -> bool:
        ready = super().is_ready(package)
        self.scan_reads.append((package, self._matching[package], ready))
        return ready


def _coordinator(
    arrivals: Mapping[str, Sequence[WheelFile | SdistFile]],
    resident: Mapping[str, Sequence[WheelFile | SdistFile]] | None = None,
) -> FakeFetchPort:
    """Coordinator whose index holds ``resident`` and queues ``arrivals``."""
    coordinator = make_coordinator(None)
    index = _ArrivesOnReadIndex(arrivals)
    for package, files in (resident or {}).items():
        index.store_listing(package, files)
    coordinator.index = index
    return coordinator


def _two_package_resolver(
    *, resident: bool, decision_order: DecisionOrder | None
) -> tuple[Resolver[str, Version], _ScanRecordingProvider]:
    """Resolver over a three-version ``alpha`` and a one-version ``beta``.

    ``resident`` is the only thing that differs between two runs of this
    project against this index: whether ``beta``'s listing had already
    landed when the scan opened, or lands during it.
    """
    beta = [make_wheel(package="beta")]
    resident_listings: dict[str, Sequence[WheelFile | SdistFile]] = {
        "alpha": [
            make_wheel(version, package="alpha") for version in ("1.0", "2.0", "3.0")
        ]
    }
    arrivals: dict[str, Sequence[WheelFile | SdistFile]] = {}
    if resident:
        resident_listings["beta"] = beta
    else:
        arrivals["beta"] = beta

    provider = _ScanRecordingProvider(
        _coordinator(arrivals, resident_listings), decision_order
    )
    resolver: Resolver[str, Version] = Resolver(
        provider, range_type=VersionRange, root_version="0"
    )
    for package in ("alpha", "beta"):
        resolver.solution.derive(
            package, VersionRange.full(), positive=True, cause=_cause()
        )

    return resolver, provider


def _scan_keys(*, resident: bool, decision_order: DecisionOrder) -> dict[str, object]:
    """Return one scan's ``package -> (matching, ready)`` map."""
    resolver, provider = _two_package_resolver(
        resident=resident, decision_order=decision_order
    )
    decide.choose_package_to_decide(resolver)
    return {
        package: (matching, ready) for package, matching, ready in provider.scan_reads
    }


def _decided_first(
    *, resident: bool, decision_order: DecisionOrder | None
) -> str | None:
    """Return the package the scan would decide next."""
    resolver, _ = _two_package_resolver(
        resident=resident, decision_order=decision_order
    )
    return decide.choose_package_to_decide(resolver)


def _counter_resolver() -> Resolver[str, Version]:
    """The same two packages with both listings already resident.

    Nothing is in flight, so both are ready and the sort key comes down to
    the tier the search counters give a package, then its candidate count.
    """
    resolver, _ = _two_package_resolver(
        resident=True, decision_order=DecisionOrder.ARRIVAL
    )
    return resolver


def _cause() -> Incompatibility[str, Version]:
    return Incompatibility(
        [Term("root", VersionRange.full(), positive=True)],
        cause=IncompatibilityCause.DEPENDENCY,
    )


class TestOneKeyHoldsTogether:
    """A listing landing between the two halves of a key is not seen by either."""

    def test_priority_and_readiness_agree_within_a_scan(self) -> None:
        """The half that misses first makes the other half miss too."""
        coordinator = _coordinator({"foo": [make_wheel(package="foo")]})
        provider = Provider(coordinator, decision_order=DecisionOrder.ARRIVAL)
        rng = VersionRange.full()

        provider.begin_decision_scan()
        priority = provider.prioritize("foo", rng, {})

        assert priority[1] == _NO_LISTING_PRIOR
        assert provider.is_ready("foo") is False

    def test_readiness_holds_for_the_rest_of_the_scan(self) -> None:
        """A name seen in flight stays in flight however often it is read."""
        coordinator = _coordinator({"foo": [make_wheel(package="foo")]})
        provider = Provider(coordinator, decision_order=DecisionOrder.ARRIVAL)

        provider.begin_decision_scan()

        assert provider.is_ready("foo") is False
        assert provider.is_ready("foo") is False

        priority = provider.prioritize("foo", VersionRange.full(), {})

        assert priority[1] == _NO_LISTING_PRIOR

    def test_the_extras_proxy_reads_like_its_base(self) -> None:
        """A proxy and its base answer from the same frozen view."""
        coordinator = _coordinator({"foo": [make_wheel(package="foo")]})
        provider = Provider(coordinator, decision_order=DecisionOrder.ARRIVAL)
        rng = VersionRange.full()

        provider.begin_decision_scan()

        assert provider.prioritize("foo[socks]", rng, {})[1] == _NO_LISTING_PRIOR
        assert provider.is_ready("foo[socks]") is False
        assert provider.prioritize("foo", rng, {})[1] == _NO_LISTING_PRIOR
        assert provider.is_ready("foo") is False

    def test_the_next_scan_picks_the_arrival_up(self) -> None:
        """The freeze lasts one scan, so the listing is not lost."""
        coordinator = _coordinator(
            {
                "foo": [
                    make_wheel(package="foo"),
                    make_wheel("2.0", package="foo"),
                ]
            }
        )
        provider = Provider(coordinator, decision_order=DecisionOrder.ARRIVAL)
        rng = VersionRange.full()

        provider.begin_decision_scan()

        assert provider.is_ready("foo") is False

        provider.begin_decision_scan()

        assert provider.is_ready("foo") is True
        assert provider.prioritize("foo", rng, {})[1] == 2


class TestTheArrivalProbe:
    """The probe ``begin_decision_scan`` hands back for in-flight keys."""

    def test_a_name_still_in_flight_denies_the_probe(self) -> None:
        provider = Provider(
            _coordinator({"foo": [make_wheel(package="foo")]}),
            decision_order=DecisionOrder.ARRIVAL,
        )

        probe = provider.begin_decision_scan()

        assert probe is not None
        assert probe("foo") is False

    def test_the_next_scan_probes_the_arrival(self) -> None:
        provider = Provider(
            _coordinator({"foo": [make_wheel(package="foo")]}),
            decision_order=DecisionOrder.ARRIVAL,
        )
        provider.begin_decision_scan()

        assert provider.is_ready("foo") is False

        probe = provider.begin_decision_scan()

        assert probe is not None
        assert probe("foo") is True

    def test_an_extras_proxy_lands_with_the_listing_not_the_cache(self) -> None:
        """Why the probe asks about the base rather than the proxy.

        A proxy's own ``is_ready`` reads its base's ``versions_cache`` entry,
        and ``prioritize`` writes that only once the listing lands, so a probe
        reading it would hold the proxy past the arrival it waits on.
        """
        provider = Provider(
            _coordinator({"foo": [make_wheel(package="foo")]}),
            decision_order=DecisionOrder.ARRIVAL,
        )
        provider.begin_decision_scan()

        assert provider.is_ready("foo") is False

        probe = provider.begin_decision_scan()

        assert probe is not None
        assert probe("foo[socks]") is True
        assert provider.is_ready("foo[socks]") is False

    def test_a_cached_base_lands_without_the_index(self) -> None:
        provider = Provider(_coordinator({}), decision_order=DecisionOrder.ARRIVAL)
        provider.versions_cache["foo"] = [(Version("1.0"), make_wheel(package="foo"))]

        probe = provider.begin_decision_scan()

        assert probe is not None
        assert probe("foo[socks]") is True

    def test_local_extra_reuses_its_key_until_the_source_is_ready(
        self, tmp_path: Path
    ) -> None:
        metadata = WheelMetadata(
            name="local", version=Version("1"), provides_extra=["docs"]
        )
        provider = Provider(
            make_coordinator(
                listings={"registry": [make_wheel(package="registry")]},
                materialize=Mock(
                    return_value=SourceMaterialization(tmp_path, metadata, None)
                ),
            ),
            local_sources=[LocalSource("local", str(tmp_path))],
        )
        resolver: Resolver[str, Version] = Resolver(
            provider, range_type=VersionRange, root_version="0"
        )
        for package in ("local[docs]", "registry"):
            resolver.solution.derive(
                package, VersionRange.full(), positive=True, cause=_cause()
            )

        assert decide.choose_package_to_decide(resolver) == "registry"
        calls = provider.stats.prioritize_calls
        assert decide.choose_package_to_decide(resolver) == "registry"
        assert provider.stats.prioritize_calls == calls

        provider.fetch_versions("local")

        assert decide.choose_package_to_decide(resolver) == "local[docs]"

    def test_stable_probe_shares_local_arrivals_across_names(self) -> None:
        provider = Provider(
            _coordinator({"local-pkg": [make_wheel(package="local-pkg")]}),
            local_sources=[LocalSource("local-pkg", "/unused")],
        )

        # The first read publishes the listing. Both names must wait one scan.
        probe = provider.begin_decision_scan()
        assert probe is not None
        assert not probe("local-pkg")
        assert not probe("Local_Pkg")

        probe = provider.begin_decision_scan()
        assert probe is not None
        assert probe("local-pkg")

    def test_stable_probe_waits_for_cached_versions_only_for_the_extra(self) -> None:
        coordinator = make_coordinator()
        provider = Provider(
            coordinator, local_sources=[LocalSource("local-pkg", "/unused")]
        )
        wheel = make_wheel(package="local-pkg")
        coordinator.index.store_listing("local-pkg", [wheel])

        probe = provider.begin_decision_scan()
        assert probe is not None
        assert probe("Local_Pkg")
        assert not probe("Local_Pkg[docs]")

        provider.versions_cache["local-pkg"] = [(Version("1.0"), wheel)]
        assert probe("Local_Pkg[docs]")

    def test_stable_scan_retries_an_unready_registry_key_with_local_sources(
        self,
    ) -> None:
        provider = Provider(
            make_coordinator(), local_sources=[LocalSource("local", "/unused")]
        )
        probe = provider.begin_decision_scan()

        assert probe is not None
        assert probe("registry")

    def test_stable_registry_only_scan_offers_no_probe(self) -> None:
        """A registry-only scan waits for its listings before choosing."""
        provider = Provider(
            _coordinator({"foo": [make_wheel(package="foo")]}),
            decision_order=DecisionOrder.STABLE,
        )

        assert provider.begin_decision_scan() is None


class TestScanKeysShareOneView:
    """Every key a scan compares is built against one view of what has landed."""

    def _resolver(self) -> tuple[Resolver[str, Version], _ScanRecordingProvider]:
        coordinator = _coordinator(
            {
                "pending-a": [make_wheel(package="pending-a")],
                "pending-b": [make_wheel(package="pending-b")],
            },
            {"arriving": [make_wheel(package="arriving")]},
        )
        provider = _ScanRecordingProvider(coordinator, DecisionOrder.ARRIVAL)
        provider.versions_cache["cached"] = [
            (Version("1.0"), make_wheel(package="cached"))
        ]
        resolver: Resolver[str, Version] = Resolver(
            provider, range_type=VersionRange, root_version="0"
        )
        for package in ("cached", "arriving", "pending-a", "pending-b"):
            resolver.solution.derive(
                package, VersionRange.full(), positive=True, cause=_cause()
            )

        return resolver, provider

    def test_every_key_agrees_with_itself(self) -> None:
        """No package is compared as ready while its matching count says in flight."""
        resolver, provider = self._resolver()

        assert decide.choose_package_to_decide(resolver) is not None

        assert len(provider.scan_reads) == 4
        for package, matching, ready in provider.scan_reads:
            assert ready is (matching != _NO_LISTING_PRIOR), package

    def test_a_package_that_lands_mid_scan_waits_for_the_next_one(self) -> None:
        """The scan's view does not move under it, and the next scan sees the rest."""
        resolver, provider = self._resolver()

        decide.choose_package_to_decide(resolver)
        in_flight = {name for name, _, ready in provider.scan_reads if not ready}
        assert in_flight == {"pending-a", "pending-b"}
        assert all(provider.is_ready(name) is False for name in in_flight)

        provider.scan_reads.clear()
        decide.choose_package_to_decide(resolver)

        assert all(ready for _, _, ready in provider.scan_reads)


class TestStableOrderIgnoresArrival:
    """Under ``stable`` the scan settles a listing rather than ranking its absence."""

    def test_default_ignores_which_listings_had_arrived(self) -> None:
        """The provider default counts listings before choosing either way."""
        warm = _decided_first(resident=True, decision_order=None)
        cold = _decided_first(resident=False, decision_order=None)

        assert warm == cold == "beta"

    def test_a_listing_that_lands_mid_scan_is_counted_now(self) -> None:
        """The count reflects the listing after its in-flight sentinel clears."""
        provider = Provider(
            _coordinator({"foo": [make_wheel(package="foo")]}),
            decision_order=DecisionOrder.STABLE,
        )

        provider.begin_decision_scan()

        assert provider.prioritize("foo", VersionRange.full(), {})[1] == 1
        assert provider.is_ready("foo") is True

    def test_settling_waits_for_the_fetch(self) -> None:
        """The count comes from the wait, not from a second look at the index."""
        provider = Provider(
            make_coordinator(pending_listings={"foo": [make_wheel(package="foo")]}),
            decision_order=DecisionOrder.STABLE,
        )

        provider.begin_decision_scan()

        assert provider.prioritize("foo", VersionRange.full(), {})[1] == 1
        assert provider.is_ready("foo") is True

    def test_a_resident_listing_is_read_without_a_request(self) -> None:
        """Settling costs nothing once the listing is in the index."""
        coordinator = _coordinator({}, {"foo": [make_wheel(package="foo")]})
        provider = Provider(coordinator, decision_order=DecisionOrder.STABLE)

        listing = provider.settled_listing("foo")

        assert listing is not None
        assert [file.filename for file in listing] == ["foo-1.0-py3-none-any.whl"]
        assert not coordinator.calls_to("request_listing")

    def test_a_failed_listing_is_not_requested_again(self) -> None:
        """A fetch that already failed has settled; asking again would not help."""
        coordinator = _coordinator({})
        coordinator.index.store_listing_error("foo", RuntimeError("index is down"))
        provider = Provider(coordinator, decision_order=DecisionOrder.STABLE)

        provider.begin_decision_scan()

        assert (
            provider.prioritize("foo", VersionRange.full(), {})[1] == _NO_LISTING_PRIOR
        )
        assert provider.is_ready("foo") is False
        assert not coordinator.calls_to("request_listing")

    def test_a_listing_that_never_lands_leaves_the_package_in_flight(self) -> None:
        """One wait, then the sentinel: the scan must not spin on a dead fetch."""
        provider = Provider(_coordinator({}), decision_order=DecisionOrder.STABLE)

        provider.begin_decision_scan()

        assert (
            provider.prioritize("foo", VersionRange.full(), {})[1] == _NO_LISTING_PRIOR
        )
        assert provider.is_ready("foo") is False

    def test_the_scan_builds_the_same_keys_whatever_had_landed(self) -> None:
        """Cache warmth is invisible to the sort key."""
        warm = _scan_keys(resident=True, decision_order=DecisionOrder.STABLE)
        cold = _scan_keys(resident=False, decision_order=DecisionOrder.STABLE)

        assert warm == cold == {"alpha": (3, True), "beta": (1, True)}

    def test_the_same_package_is_decided_whatever_had_landed(self) -> None:
        """The package with fewer candidates decides first either way."""
        warm = _decided_first(resident=True, decision_order=DecisionOrder.STABLE)
        cold = _decided_first(resident=False, decision_order=DecisionOrder.STABLE)

        assert warm == cold == "beta"

    def test_arrival_decides_on_what_happened_to_have_landed(self) -> None:
        """Explicit arrival lets cache warmth affect the chosen package."""
        warm = _decided_first(resident=True, decision_order=DecisionOrder.ARRIVAL)
        cold = _decided_first(resident=False, decision_order=DecisionOrder.ARRIVAL)

        assert warm == "beta"
        assert cold == "alpha"


class TestTheSearchCountersReachTheSortKey:
    """The scan ranks on both search counters, each in its own role.

    They pull opposite ways: a package whose own decisions keep being
    discarded is decided first, one blamed for discarding another's is
    decided last.  The scan passes them positionally, so only a scan shows
    each one landing in the role named for it.
    """

    def test_the_candidate_count_decides_with_no_history(self) -> None:
        """Baseline: nothing has conflicted, so fewer candidates wins."""
        assert decide.choose_package_to_decide(_counter_resolver()) == "beta"

    def test_a_runaway_culprit_decides_last(self) -> None:
        """``beta`` blamed for the conflicts drops behind the wider ``alpha``."""
        resolver = _counter_resolver()
        resolver.stats.package_culprit_counts["beta"] = CULPRIT_DEMOTE_THRESHOLD

        assert decide.choose_package_to_decide(resolver) == "alpha"

    def test_a_repeatedly_discarded_package_decides_first(self) -> None:
        """``alpha``'s own discarded decisions lift it past ``beta``."""
        resolver = _counter_resolver()
        resolver.stats.package_conflict_counts["alpha"] = CONFLICT_THRESHOLD

        assert decide.choose_package_to_decide(resolver) == "alpha"


def test_force_backtracked_package_uses_culprit_tier() -> None:
    tier = compute_tier(
        "foo",
        affected_count=0,
        culprit_count=0,
        culprit_counts=None,
        force_backtracked=True,
    )

    assert tier == TIER_CULPRIT
