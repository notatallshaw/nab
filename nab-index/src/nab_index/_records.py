"""Value semantics for index records with explicit constructors."""

from __future__ import annotations

from typing import ClassVar

from ._compat import override


class Record:  # noqa: PLW1641 - Mutable results are unhashable.
    """Compare the declared fields, leaving derived caches out of the value."""

    __slots__ = ()
    __match_args__: ClassVar[tuple[str, ...]] = ()
    __record_fields__: ClassVar[tuple[str, ...] | None] = None
    __record_init_fields__: ClassVar[tuple[str, ...] | None] = None

    def fields(self) -> tuple[str, ...]:
        """Yanked files include the withdrawal reason outside positional matches."""
        return self.__record_fields__ or self.__match_args__

    def _values(self) -> tuple[object, ...]:
        return tuple(getattr(self, name) for name in self.fields())

    @override
    def __eq__(self, other: object) -> bool:
        if type(other) is not type(self):
            return NotImplemented

        return self._values() == other._values()

    @override
    def __repr__(self) -> str:
        fields = ", ".join(f"{name}={getattr(self, name)!r}" for name in self.fields())
        return f"{type(self).__qualname__}({fields})"


class HashableRecord(Record):
    """Index records whose declared values are hashable."""

    __slots__ = ()

    @override
    def __hash__(self) -> int:
        return hash(self._values())
