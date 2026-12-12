"""Compare dependency group preflight with concrete interpreter releases."""

from __future__ import annotations

from itertools import chain
from typing import NamedTuple

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from packaging.requirements import Requirement

from nab_project.project_input.group_conflicts import check_group_disjointness
from nab_provider.targets.model import ResolveTarget
from nab_provider.targets.tags import PlatformSpec
from nab_resolver.errors import ResolutionError

from .strategies import PROPERTY_SETTINGS

pytestmark = pytest.mark.property

_PLATFORM = PlatformSpec("linux_x86_64")
_LAST_CUT = 4


class Pin(NamedTuple):
    package: str
    version: int
    marker: tuple[str, str, int] | None = None

    def requirement(self) -> Requirement:
        text = f"{self.package}=={self.version}"
        if self.marker is not None:
            variable, operator, patch = self.marker
            text += f'; {variable} {operator} "3.12.{patch}"'
        return Requirement(text)


_PINS = st.builds(
    Pin,
    st.sampled_from(("demo", "leaf")),
    st.integers(1, 3),
    st.none()
    | st.tuples(
        st.sampled_from(("python_full_version", "implementation_version")),
        st.sampled_from(("<", ">=", "==")),
        st.integers(1, _LAST_CUT),
    ),
)
_GROUPS = st.dictionaries(
    st.sampled_from(("docs", "dev", "test")),
    st.lists(_PINS, min_size=1, max_size=3),
    min_size=2,
)


def _incompatible_at(pins: list[Requirement], full_version: str) -> bool:
    """Exact requirements disagree when one package needs two distinct pins."""
    versions: dict[str, str] = {}
    for req in pins:
        if req.marker is not None and not req.marker.evaluate(
            {
                "python_full_version": full_version,
                "implementation_version": full_version,
            }
        ):
            continue

        version = str(req.specifier)
        if versions.setdefault(req.name, version) != version:
            return True

    return False


@PROPERTY_SETTINGS
@given(groups=_GROUPS, patch=st.none() | st.integers(0, _LAST_CUT + 1))
@example(
    groups={
        "docs": [Pin("demo", 1)],
        "test": [Pin("demo", 2, ("python_full_version", ">=", 2))],
    },
    patch=None,
)
def test_group_preflight_agrees_with_concrete_patch_releases(
    groups: dict[str, list[Pin]], patch: int | None
) -> None:
    per_group = {
        group: [pin.requirement() for pin in pins] for group, pins in groups.items()
    }
    target = ResolveTarget.for_declared(
        python_version="3.12",
        spec=_PLATFORM,
        python_full_version=None if patch is None else f"3.12.{patch}",
    )
    # With comparisons against final releases, dev0 and the final release
    # cover both sides of each cut. One patch beyond the last cut covers the tail.
    releases = (
        [
            f"3.12.{micro}{suffix}"
            for micro in range(_LAST_CUT + 2)
            for suffix in (".dev0", "")
        ]
        if patch is None
        else [f"3.12.{patch}"]
    )
    pins = list(chain.from_iterable(per_group.values()))
    conflict = any(_incompatible_at(pins, release) for release in releases)

    if conflict:
        with pytest.raises(ResolutionError):
            check_group_disjointness(per_group, [target])
    else:
        check_group_disjointness(per_group, [target])
