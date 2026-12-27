from dataclasses import dataclass

import pytest
from packaging.ranges import VersionRange
from packaging.specifiers import SpecifierSet
from packaging.version import Version

from nab_candidates.lookahead import (
    DecisionConflict,
    RangeConflict,
    find_dependency_conflict,
    queue_blocker,
    scan_release_batch,
)
from nab_resolver.ranges import Range


@dataclass
class ScanStats:
    look_ahead_rejections: int = 0


def test_metadata_rejection_does_not_use_a_decision_check() -> None:
    missing, incompatible, usable = (Version(value) for value in ("3", "2", "1"))
    probes: list[tuple[str, Version, bool]] = []
    stats = ScanStats()

    def probe(
        package: str, choice: Version, /, *, check_decisions: bool
    ) -> bool | None:
        probes.append((package, choice, check_decisions))
        if choice == missing:
            return None

        return choice == usable

    result = scan_release_batch(
        "renderer",
        (missing, incompatible, usable),
        probe,
        decision_limit=1,
        stats=stats,
    )

    assert result == (usable, 1, False)
    assert stats.look_ahead_rejections == 2
    assert probes == [
        ("renderer", missing, True),
        ("renderer", incompatible, True),
        ("renderer", usable, False),
    ]


def test_root_requirement_can_reject_a_release_before_a_decision() -> None:
    required = SpecifierSet(">=2").to_range()
    allowed = SpecifierSet("<2").to_range()

    conflict = find_dependency_conflict(
        {"render-lib": required},
        {"render-lib": allowed},
        {"render-lib": Version("1")},
        {},
    )

    assert conflict == RangeConflict("render-lib", required, allowed, root=True)


def test_lookahead_can_check_only_roots_or_also_the_partial_solution() -> None:
    required = SpecifierSet(">=2").to_range()
    compatible = SpecifierSet(">=3").to_range()
    incompatible = SpecifierSet("<2").to_range()
    dependencies = {"renderer": required}

    assert (
        find_dependency_conflict(dependencies, {}, None, {"renderer": incompatible})
        is None
    )
    assert find_dependency_conflict(
        dependencies, {}, {}, {"renderer": incompatible}
    ) == RangeConflict("renderer", required, incompatible, root=False)
    assert find_dependency_conflict(
        dependencies, {}, {"renderer": Version("1")}, {}
    ) == DecisionConflict("renderer", required, Version("1"))
    assert (
        find_dependency_conflict(dependencies, {}, {"renderer": Version("2")}, {})
        is None
    )
    assert (
        find_dependency_conflict(dependencies, {}, {}, {"renderer": compatible}) is None
    )
    assert find_dependency_conflict(dependencies, {}, {}, {}) is None


def test_lookahead_names_the_package_with_an_incompatible_solver_bound() -> None:
    required = SpecifierSet(">=2").to_range()
    held = Range.singleton(Version("1"))

    with pytest.raises(TypeError, match=r"'demo'.*Range.*Use VersionRange"):
        find_dependency_conflict({"demo": required}, {}, {}, {"demo": held})


def test_selected_version_takes_precedence_over_a_foreign_bound() -> None:
    required = SpecifierSet(">=2").to_range()
    selected = Version("1")

    conflict = find_dependency_conflict(
        {"demo": required}, {}, {"demo": selected}, {"demo": Range.full()}
    )

    assert conflict == DecisionConflict("demo", required, selected)


def test_lookahead_rejects_incompatible_prerelease_policies() -> None:
    required = SpecifierSet(">=1", prereleases=True).to_range()
    allowed = SpecifierSet("<2", prereleases=False).to_range()

    with pytest.raises(ValueError, match="different pre-release policies"):
        find_dependency_conflict({"demo": required}, {}, {}, {"demo": allowed})


def test_lookahead_checks_a_self_dependency_against_the_candidate_version() -> None:
    earlier = Version("1")
    later = Version("2")
    required = VersionRange.singleton(later)
    dependencies = {"renderer": required}

    conflict = find_dependency_conflict(
        dependencies, {}, {"renderer": later}, {}, candidate=("renderer", earlier)
    )

    assert conflict == RangeConflict(
        "renderer", required, VersionRange.singleton(earlier), root=False
    )
    assert (
        find_dependency_conflict(
            dependencies, {}, {"renderer": earlier}, {}, candidate=("renderer", later)
        )
        is None
    )


def test_repeated_blocker_is_queued_once_until_consumed_and_bounded_afterwards() -> (
    None
):
    pending: list[str] = []
    counts: dict[str, int] = {}
    queue_blocker("renderer", counts, pending, limit=2)
    queue_blocker("renderer", counts, pending, limit=2)
    assert pending == ["renderer"]
    assert counts == {"renderer": 1}

    pending.clear()
    queue_blocker("renderer", counts, pending, limit=2)
    pending.clear()
    queue_blocker("renderer", counts, pending, limit=2)
    assert pending == []
    assert counts == {"renderer": 2}
