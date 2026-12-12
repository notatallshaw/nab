"""A dependency clause reuses the singleton already recorded for its decision."""

from __future__ import annotations

import pytest

from nab_resolver._search.report import format_error
from nab_resolver.errors import ResolutionError
from nab_resolver.ranges import Range
from nab_resolver.resolver import Resolver
from nab_resolver.types import RangeFactory, RangeProtocol

from ..solver_fixtures import DictProvider, FlaggedRange


def _recording_factory(
    factory: type[RangeFactory[int]], constructions: list[int]
) -> type[RangeFactory[int]]:
    """Construct the real ranges and count calls to their singleton factory."""

    class RecordingFactory:
        @classmethod
        def full(cls) -> RangeProtocol[int]:
            return factory.full()

        @classmethod
        def empty(cls) -> RangeProtocol[int]:
            return factory.empty()

        @classmethod
        def singleton(cls, version: int, /) -> RangeProtocol[int]:
            constructions.append(version)
            return factory.singleton(version)

    return RecordingFactory


@pytest.mark.parametrize("factory", [Range, FlaggedRange])
@pytest.mark.parametrize("dependency", [None, "bar", "foo"])
@pytest.mark.parametrize("widen", [False, True])
def test_decision_constructs_one_singleton(
    factory: type[RangeFactory[int]],
    dependency: str | None,
    widen: bool,
) -> None:
    dependencies = {} if dependency is None else {dependency: factory.full()}
    provider = DictProvider(
        {"foo": {2: dependencies}, "bar": {1: {}}},
        widened=factory.full() if widen else None,
    )
    constructions: list[int] = []
    resolver = Resolver(
        provider, range_type=_recording_factory(factory, constructions), root_version=0
    )

    result = resolver.resolve({"foo": factory.full()})

    assert result == ({"foo": 2, "bar": 1} if dependency == "bar" else {"foo": 2})
    # The virtual root and foo each construct their own singleton.
    assert constructions.count(0) == 1
    assert constructions.count(2) == 1


def test_self_dependency_rules_out_the_incompatible_part_of_the_span() -> None:
    versions = {v: {"foo": Range.less_than(2)} for v in (1, 2, 3)}
    provider = DictProvider({"foo": versions}, widened=Range.full())
    constructions: list[int] = []
    resolver = Resolver(
        provider, range_type=_recording_factory(Range, constructions), root_version=0
    )

    result = resolver.resolve({"foo": Range.full()})

    assert result == {"foo": 1}
    assert resolver.stats.conflicts == 1
    assert constructions.count(3) == 1
    assert 2 not in constructions
    assert constructions.count(1) == 1


def test_widened_self_dependency_reports_the_observed_version() -> None:
    provider = DictProvider(
        {"foo": {3: {"foo": Range.at_most(1)}}}, widened=Range.greater_than(1)
    )
    resolver = Resolver(provider)

    with pytest.raises(ResolutionError) as failure:
        resolver.resolve({"foo": Range.full()})

    assert "foo 3 depends on foo (-inf, 1]" in str(failure.value)
    assert "all selectable releases in foo (1, +inf)" in str(failure.value)
    proof = failure.value.incompatibility
    assert proof is not None
    assert "foo 3 depends on foo (-inf, 1]" in format_error(proof)
