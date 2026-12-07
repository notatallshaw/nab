"""Constructor defaults allocated on demand."""

from __future__ import annotations

from typing import TYPE_CHECKING, TypeVar

from ._compat import override

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = [
    "FACTORY",
    "FactoryDefault",
    "factory_value",
]

_Value = TypeVar("_Value")


class FactoryDefault:
    """The omitted argument of a constructor that allocates its default."""

    __slots__ = ()

    @override
    def __repr__(self) -> str:
        """Render an omitted argument in a constructor signature."""
        return "<factory>"


FACTORY = FactoryDefault()


def factory_value(
    value: _Value | FactoryDefault, factory: Callable[[], _Value]
) -> _Value:
    """Allocate an omitted default, retaining explicitly supplied values."""
    if isinstance(value, FactoryDefault):
        return factory()
    return value
