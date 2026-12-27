"""Stable resolution reports override conflicts in decision order."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from packaging.ranges import VersionRange

from nab_provider.errors import OverrideConflictError
from nab_provider.index.config import DEFAULT_INDEX_NAME
from nab_provider.overrides import IndexOverride
from nab_provider.policy import DecisionOrder, DistPolicy
from nab_provider.provider import Provider
from nab_provider.testing import make_coordinator, make_wheel, pkg_override
from nab_resolver.resolver import Resolver


def _provider(decision_order: DecisionOrder) -> Provider:
    """Build a provider whose resident wheel has conflicting distribution policies."""
    return Provider(
        make_coordinator(listings={"alpha": [make_wheel(package="alpha")]}),
        decision_order=decision_order,
        package_overrides=(pkg_override("alpha", dist_policy=DistPolicy.WHEEL_ONLY),),
        index_overrides={
            DEFAULT_INDEX_NAME: IndexOverride(dist_policy=DistPolicy.WHEEL_ONLY)
        },
    )


@pytest.mark.parametrize("names", [("alpha", "bravo"), ("bravo", "alpha")])
def test_stable_override_error_ignores_hash_seed(names: tuple[str, str]) -> None:
    errors = []
    for seed in (0, 4):
        result = subprocess.run(  # noqa: S603 - run this checked file with a fresh hash seed
            [
                sys.executable,
                "-B",
                str(Path(__file__).with_name("priority_conflict_case.py")),
                *names,
            ],
            env=dict(
                os.environ,
                PYTHONHASHSEED=str(seed),
            ),
            capture_output=True,
            check=True,
            timeout=30,
        )
        errors.append(result.stdout)

    assert errors[0] == errors[1]
    assert errors[0].startswith(
        f"OverrideConflictError: override conflict for {names[0]}==1.0 ".encode()
    )


@pytest.mark.parametrize("decision_order", list(DecisionOrder))
@pytest.mark.parametrize("package", ["alpha", "alpha[feature]"])
def test_override_conflict_remains_fatal(
    decision_order: DecisionOrder, package: str
) -> None:
    provider = _provider(decision_order)
    provider.begin_decision_scan()

    if decision_order is DecisionOrder.STABLE:
        priority = provider.prioritize(
            package, VersionRange.full(), {"alpha": 10}, {"alpha": 10}
        )
        assert priority < (0, 0, False)
        assert provider.is_ready(package)
        assert "alpha" not in provider.versions_cache
    else:
        with pytest.raises(OverrideConflictError, match="override conflict for alpha"):
            provider.prioritize(package, VersionRange.full(), {})

    with pytest.raises(OverrideConflictError, match="override conflict for alpha"):
        provider.choose_version(package, VersionRange.full())


@pytest.mark.parametrize("scenario", ["unavailable-root", "backtracking"])
@pytest.mark.parametrize("package", ["bravo", "bravo[feature]"])
def test_override_conflict_preempts_no_versions(scenario: str, package: str) -> None:
    parent_new = make_wheel("2.0", package="parent")
    parent_old = make_wheel(package="parent")
    bravo = make_wheel(package="bravo")
    requirements = (
        {"parent": VersionRange.full()}
        if scenario == "backtracking"
        else {"alpha": VersionRange.full(), package: VersionRange.full()}
    )

    coordinator = make_coordinator(
        listings={"parent": [parent_new, parent_old], "alpha": [], "bravo": [bravo]},
        metadata_by_url={
            f"{parent_new.url}.metadata": (
                "Metadata-Version: 2.1\nName: parent\nVersion: 2.0\n"
                f"Requires-Dist: alpha\nRequires-Dist: {package}\n\n"
            ),
            f"{parent_old.url}.metadata": (
                "Metadata-Version: 2.1\nName: parent\nVersion: 1.0\n\n"
            ),
            f"{bravo.url}.metadata": (
                "Metadata-Version: 2.1\nName: bravo\nVersion: 1.0\n"
                "Provides-Extra: feature\n\n"
            ),
        },
    )

    provider = Provider(
        coordinator,
        root_requirements=requirements,
        decision_order=DecisionOrder.STABLE,
        package_overrides=(pkg_override("bravo", dist_policy=DistPolicy.WHEEL_ONLY),),
        index_overrides={
            DEFAULT_INDEX_NAME: IndexOverride(dist_policy=DistPolicy.WHEEL_ONLY)
        },
    )
    resolver = Resolver(provider, range_type=VersionRange, root_version="0")

    with pytest.raises(
        OverrideConflictError, match=r"override conflict for bravo==1\.0"
    ):
        resolver.resolve(requirements)
