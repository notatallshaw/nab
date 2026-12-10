"""Resolve conflicting overrides in a subprocess with a chosen hash seed."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from packaging.ranges import VersionRange

from nab_provider.errors import OverrideConflictError
from nab_provider.index.config import DEFAULT_INDEX_NAME
from nab_provider.overrides import IndexOverride
from nab_provider.policy import DecisionOrder, DistPolicy
from nab_provider.provider import Provider
from nab_provider.testing import make_coordinator, make_wheel, pkg_override
from nab_resolver.resolver import Resolver

if TYPE_CHECKING:
    from collections.abc import Sequence


def conflict_message(names: Sequence[str]) -> str:
    """Resolve conflicting overrides and return the reported error."""
    requirements = {name: VersionRange.full() for name in names}
    listings = {name: [make_wheel("1.0", package=name)] for name in names}
    provider = Provider(
        make_coordinator(listings=listings, auto_metadata=True),
        root_requirements=requirements,
        decision_order=DecisionOrder.STABLE,
        package_overrides=tuple(
            pkg_override(name, dist_policy=DistPolicy.WHEEL_ONLY) for name in names
        ),
        index_overrides={
            DEFAULT_INDEX_NAME: IndexOverride(dist_policy=DistPolicy.WHEEL_ONLY)
        },
    )
    resolver = Resolver(provider, range_type=VersionRange, root_version="0")

    try:
        resolver.resolve(requirements)
    except OverrideConflictError as exc:
        return f"{type(exc).__name__}: {exc}"

    msg = "conflicting overrides were accepted"
    raise AssertionError(msg)


if __name__ == "__main__":
    sys.stdout.write(conflict_message(sys.argv[1:]) + "\n")
