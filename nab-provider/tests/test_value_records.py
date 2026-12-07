"""Factory defaults for explicit record constructors."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from nab_provider.value import FACTORY, FactoryDefault, factory_value


def test_factories_allocate_only_omitted_values() -> None:
    first = factory_value(FACTORY, list[int])
    second = factory_value(FACTORY, list[int])

    assert first == second == []
    assert first is not second
    assert factory_value(first, list[int]) is first
    assert repr(FactoryDefault()) == "<factory>"


@pytest.mark.parametrize(
    ("factory", "expected"),
    [
        (dict[str, int], {}),
        (tuple[int, ...], ()),
        (frozenset[str], frozenset()),
        (lambda: {"seed": 1}, {"seed": 1}),
    ],
)
def test_factories_call_the_supplied_factory(
    factory: Callable[[], object], expected: object
) -> None:
    assert factory_value(FACTORY, factory) == expected
