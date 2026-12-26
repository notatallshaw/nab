"""The benchmark harness intersects repeated same-name requirements.

A scenario may list a package both pinned and with a bare extra, e.g.
``inmanta-core==6.0.0`` followed by ``inmanta-core[pytest-inmanta-extensions]``.
The harness must keep the pin, as pip and uv do, not let the bare requirement
widen it back.

It must also enter a requirement's extras in a fixed order, so a multi-extra
root seeds the resolver the same way in every process.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from packaging.ranges import VersionRange
from packaging.requirements import Requirement
from packaging.version import Version

from benchmarks.project._shared import config
from nab_project._compat import override

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.benchmark


def test_repeated_name_keeps_pin() -> None:
    reqs = config.parse_requirements(
        ["inmanta-core==6.0.0", "inmanta-core[pytest-inmanta-extensions]"]
    )
    assert Version("6.0.0") in reqs["inmanta-core"]
    assert Version("4.0.0") not in reqs["inmanta-core"]
    assert reqs["inmanta-core[pytest-inmanta-extensions]"] == VersionRange.full(
        admit_arbitrary=False
    )


class _ReverseOrderedExtras(set[str]):
    """A ``set`` that iterates in reverse-sorted order."""

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(sorted(super().__iter__(), reverse=True))


class _ReverseExtrasRequirement(Requirement):
    """A ``Requirement`` whose extras iterate in reverse-sorted order."""

    def __init__(self, requirement_string: str) -> None:
        super().__init__(requirement_string)
        self.extras = _ReverseOrderedExtras(self.extras)


def test_extras_enter_in_sorted_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "Requirement", _ReverseExtrasRequirement)
    reqs = config.parse_requirements(["pkg[web,api,dev,cli]"])
    assert [name for name in reqs if "[" in name] == [
        "pkg[api]",
        "pkg[cli]",
        "pkg[dev]",
        "pkg[web]",
    ]


def test_equivalent_extra_names_share_one_root() -> None:
    texts = ["demo[Fast_Mode]", "demo[Fast.Mode]", "demo[fast-mode]"]

    roots = config.parse_requirements(texts)

    assert list(roots) == ["demo", "demo[fast-mode]"]
    assert roots.declarations == [Requirement(text) for text in texts]


def test_lockfile_only_sets_are_empty_in_root_markers() -> None:
    inactive = 'skip; "dev" in dependency_groups'
    active = 'keep; "gpu" not in extras'

    roots = config.parse_requirements([inactive, active])

    assert list(roots) == ["keep"]
    assert roots.declarations == [Requirement(active)]
