"""Value and copy contracts shared by explicit record constructors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import InitVar, dataclass, field

import pytest

from nab_candidates.records import Record
from nab_provider.value import (
    FACTORY,
    FactoryDefault,
    factory_value,
    field_names,
    is_record,
    replace,
)


class MutableData(Record):
    """A mutable record with a defaulted integer field."""

    __match_args__ = ("value",)
    value: int

    def __init__(self, value: int = 0) -> None:
        """Retain the supplied integer."""
        self.value = value


@dataclass
class StandardData:
    """An existing dataclass remains usable with the copy helper."""

    value: int
    double: int = field(init=False)

    def __post_init__(self) -> None:
        """Compute the field excluded from construction."""
        self.double = self.value * 2


def test_replace_copies_an_explicit_record() -> None:
    value = MutableData(2)

    copied = replace(value, value=5)

    assert copied is not value
    assert copied.value == 5
    assert value.value == 2


def test_replace_recomputes_a_dataclass_derived_field() -> None:
    value = StandardData(2)

    assert replace(value) == value

    updated = replace(value, value=5)

    assert updated.value == 5
    assert updated.double == 10

    with pytest.raises(ValueError, match="init=False"):
        replace(value, double=10)
    with pytest.raises(TypeError):
        replace(value, unknown=10)


def test_replace_retains_a_dataclass_initializer() -> None:
    @dataclass
    class InstalledPackage:
        requirement: InitVar[str] = ""
        name: str = field(init=False)

        def __post_init__(self, requirement: str) -> None:
            self.requirement = requirement
            self.name = requirement.partition("==")[0]

    package = InstalledPackage("pip==25")
    assert replace(package).name == "pip"
    assert replace(package, requirement="wheel==1").name == "wheel"


@pytest.mark.parametrize(
    "value", [MutableData, StandardData, MutableData(), StandardData(1)]
)
def test_field_names_and_recognition_support_both_kinds(value: object) -> None:
    assert is_record(value)
    assert field_names(value)[0] == "value"


@pytest.mark.parametrize("value", [object(), object, 1])
def test_non_records_are_refused(value: object) -> None:
    assert not is_record(value)

    with pytest.raises(TypeError):
        field_names(value)
    with pytest.raises(TypeError):
        replace(value)


@pytest.mark.parametrize("value", [MutableData, StandardData])
def test_copy_requires_an_instance(value: type[object]) -> None:
    with pytest.raises(TypeError):
        replace(value)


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
