"""Lock finalization passes independently converted emitted sets to validation."""

from __future__ import annotations

import itertools

import pytest
from packaging.markers import Marker
from packaging.markers import Marker as ExternalMarker
from packaging.pylock import Package
from packaging.utils import canonicalize_name
from packaging.version import Version

from nab_markersets.conversions import PreparedMarkerSets
from nab_markersets.markersets import DecisionStore, MarkerSet
from nab_project.lockfile import disjointness
from nab_project.lockfile._emission import markers
from nab_provider.conflict_kind import KIND_EXTRA


@pytest.fixture
def conversions(monkeypatch: pytest.MonkeyPatch) -> list[str | Marker | ExternalMarker]:
    """Observe the real factory without replacing its results or failures."""
    calls: list[str | Marker | ExternalMarker] = []
    original = MarkerSet.from_marker

    def observed(
        _cls: type[MarkerSet], marker: str | Marker | ExternalMarker
    ) -> MarkerSet:
        calls.append(marker)
        return original(marker)

    monkeypatch.setattr(MarkerSet, "from_marker", classmethod(observed))
    return calls


def test_finalizer_hands_off_the_emitted_and_fallback_sets(
    conversions: list[str | Marker | ExternalMarker],
) -> None:
    owner = PreparedMarkerSets()
    raw = Marker('sys_platform == "linux" and os_name == "posix"')
    within = MarkerSet.from_marker('os_name == "posix"')
    emitted = markers.finalize_marker(raw, within, prepared_sets=owner)
    assert emitted is not None
    assert str(emitted) != str(raw)
    before = len(conversions)
    assert owner.convert(emitted).evaluate({"sys_platform": "linux", "os_name": "nt"})
    assert not owner.convert(emitted).evaluate(
        {"sys_platform": "win32", "os_name": "nt"}
    )
    assert len(conversions) == before

    raw = Marker('extras == "unused"')
    assert markers.finalize_marker(raw, MarkerSet.full(), prepared_sets=owner) is raw
    before = len(conversions)
    assert owner.convert(raw).is_empty()
    assert len(conversions) == before


def test_final_assembly_hands_off_the_complete_gated_marker(
    conversions: list[str | Marker | ExternalMarker],
) -> None:
    owner = PreparedMarkerSets()
    parts = [
        markers.GatedMarker(Marker('sys_platform == "linux"'), ((KIND_EXTRA, "a"),)),
        markers.GatedMarker(Marker('sys_platform == "win32"'), ((KIND_EXTRA, "b"),)),
    ]
    marker = markers.finalize_parts(
        parts, MarkerSet.full(), "demo", {}, DecisionStore(), prepared_sets=owner
    )
    assert marker is not None
    before = len(conversions)
    converted = owner.convert(marker)
    assert converted.evaluate({"sys_platform": "linux", "extras": frozenset({"a"})})
    assert not converted.evaluate({"sys_platform": "linux", "extras": frozenset({"b"})})
    assert converted.evaluate({"sys_platform": "win32", "extras": frozenset({"b"})})
    assert not converted.evaluate({"sys_platform": "win32", "extras": frozenset({"a"})})
    assert len(conversions) == before


@pytest.mark.parametrize("environment", [None, 'sys_platform == "linux"'])
def test_package_selector_and_conflict_condition_both_apply(
    environment: str | None,
) -> None:
    parts = [
        markers.GatedMarker(
            Marker(environment) if environment is not None else None,
            ((KIND_EXTRA, "cli"),),
            Marker('"cpu" in extras and "gpu" not in extras'),
        )
    ]
    marker = markers.finalize_parts(
        parts, MarkerSet.full(), "demo", {}, DecisionStore()
    )
    assert marker is not None
    emitted = MarkerSet.from_marker(marker)
    names = ("cli", "cpu", "gpu")
    for system, flags in itertools.product(
        ("linux", "win32"), itertools.product((False, True), repeat=len(names))
    ):
        selected = frozenset(
            name for name, present in zip(names, flags, strict=True) if present
        )
        expected = {"cli", "cpu"} <= selected and "gpu" not in selected
        expected = expected and (environment is None or system == "linux")
        assert (
            emitted.evaluate({"sys_platform": system, "extras": selected}) == expected
        )


def test_single_condition_is_finalized_with_its_environment() -> None:
    within = MarkerSet.from_marker(
        'python_version == "3.12" or python_version == "3.13"'
    )
    environment = Marker('python_version == "3.13"')
    condition = Marker('"docs" in dependency_groups or "lint" in dependency_groups')
    parts = [markers.GatedMarker(environment, (), condition)]

    emitted = markers.finalize_parts(parts, within, "demo", {}, DecisionStore())

    assert emitted is not None
    assert str(emitted) == str(markers.finalize_marker(emitted, within))


def test_absent_marker_is_full_for_disjointness_with_a_handoff() -> None:
    packages = [
        Package(name=canonicalize_name("demo"), version=Version("1.0")),
        Package(
            name=canonicalize_name("demo"),
            version=Version("2.0"),
            marker=Marker('sys_platform == "linux"'),
        ),
    ]
    environments = {"linux": {"sys_platform": "linux"}}
    with pytest.raises(disjointness.DisjointnessError) as fresh:
        disjointness.validate_marker_disjointness(
            packages, environments=environments, extras=(), groups=()
        )
    with pytest.raises(disjointness.DisjointnessError) as prepared:
        disjointness.validate_marker_disjointness(
            packages,
            environments=environments,
            extras=(),
            groups=(),
            prepared_sets=PreparedMarkerSets(),
        )
    assert prepared.value.args == fresh.value.args
