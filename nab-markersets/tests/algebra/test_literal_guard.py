"""Version-limit checks read only version-valued marker variables."""

from __future__ import annotations

from collections import UserDict
from typing import TypeAlias

import pytest

from nab_markersets._algebra import environment, formula
from nab_markersets._compat import override

EnvironmentValue: TypeAlias = str | frozenset[str]


class ObservedEnvironment(UserDict[str, EnvironmentValue]):
    """Record lookups through the same mapping interface as caller environments."""

    def __init__(self, values: dict[str, EnvironmentValue]) -> None:
        self.reads: set[str] = set()
        super().__init__(values)

    @override
    def __getitem__(self, key: str) -> EnvironmentValue:
        """Record the requested key before reading it from the environment."""
        self.reads.add(key)
        return super().__getitem__(key)


@pytest.mark.parametrize(
    "variable",
    [
        "python_version",
        "python_full_version",
        "implementation_version",
        "platform_release",
    ],
)
def test_literal_guard_reads_only_version_values(variable: str) -> None:
    marker = formula.parse(
        f'{variable} >= "1" and sys_platform == "linux"'
        ' and "dev" in dependency_groups and "fast" in extras'
    )
    supplied = ObservedEnvironment(
        {
            variable: "3.12",
            "sys_platform": "linux",
            "dependency_groups": frozenset({"dev"}),
            "extras": frozenset({"fast"}),
        },
    )

    assert environment.prepare_environment(marker, supplied) is supplied
    assert variable in supplied.reads
    assert supplied.reads.isdisjoint({"dependency_groups", "extras", "sys_platform"})
