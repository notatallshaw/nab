"""Value semantics for index records with explicit constructors."""

from __future__ import annotations

from typing import ClassVar

from ._compat import override


class Record:  # noqa: PLW1641 - Mutable results are unhashable.
    """Compare the declared fields, leaving derived caches out of the value."""

    __slots__ = ()
    __match_args__: ClassVar[tuple[str, ...]] = ()
    __record_fields__: ClassVar[tuple[str, ...] | None] = None

    @classmethod
    def record_fields(cls) -> tuple[str, ...]:
        """Yanked files include the withdrawal reason outside positional matches."""
        return (
            cls.__match_args__
            if cls.__record_fields__ is None
            else cls.__record_fields__
        )

    def _values(self) -> tuple[object, ...]:
        return tuple(getattr(self, name) for name in self.record_fields())

    @override
    def __eq__(self, other: object) -> bool:
        if type(other) is not type(self):
            return NotImplemented

        return self._values() == other._values()

    @override
    def __repr__(self) -> str:
        fields = ", ".join(
            f"{name}={getattr(self, name)!r}" for name in self.record_fields()
        )
        return f"{type(self).__qualname__}({fields})"


class HashableRecord(Record):
    """Index records whose declared values are hashable."""

    __slots__ = ()

    @override
    def __hash__(self) -> int:
        return hash(self._values())
