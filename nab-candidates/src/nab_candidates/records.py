"""Field-based equality and hashing for candidate identities and metadata records."""

from __future__ import annotations

from collections.abc import Hashable
from reprlib import recursive_repr
from typing import ClassVar, Protocol, TypeVar

from ._compat import override

__all__ = [
    "CandidateIdentity",
    "HashableRecord",
    "Record",
    "record_fields",
    "replace_record",
]


class CandidateIdentity(Hashable, Protocol):
    """A hashable file choice with a stable project key and release label."""

    __slots__ = ()

    @property
    def package(self) -> str:
        """Return the solver key, including any selected extras."""
        ...

    @property
    def base(self) -> str:
        """Return the project identifier without its extras."""
        ...

    @property
    def label(self) -> str:
        """Return the release text used in diagnostics."""
        ...

    @property
    def yanked(self) -> bool:
        """Return whether the file requires permission from an exact pin."""
        ...


class _CopyableRecord(Protocol):
    """The constructor information shared by candidate and index records."""

    @classmethod
    def record_fields(cls) -> tuple[str, ...]: ...


class Record:  # noqa: PLW1641 - Mutable records are intentionally unhashable.
    """A value whose constructor and field names are written by its owner."""

    __slots__ = ()
    __record_fields__: ClassVar[tuple[str, ...] | None] = None
    __match_args__: ClassVar[tuple[str, ...]] = ()
    __record_compare_fields__: ClassVar[tuple[str, ...] | None] = None
    __record_repr_fields__: ClassVar[tuple[str, ...] | None] = None
    __record_init_fields__: ClassVar[tuple[str, ...] | None] = None

    @classmethod
    def record_fields(cls) -> tuple[str, ...]:
        """Return the declared fields, including an explicitly empty selection."""
        return (
            cls.__match_args__
            if cls.__record_fields__ is None
            else cls.__record_fields__
        )

    def _comparison_values(self) -> tuple[object, ...]:
        """Read the fields participating in equality and hashing."""
        names = self.__record_compare_fields__
        if names is None:
            names = self.__record_fields__
            if names is None:
                names = self.__match_args__

        return tuple([getattr(self, name) for name in names])

    @override
    def __eq__(self, other: object) -> bool:
        """Compare same-type records by their selected fields."""
        if not isinstance(other, Record) or type(other) is not type(self):
            return NotImplemented

        return self._comparison_values() == other._comparison_values()

    @override
    @recursive_repr()
    def __repr__(self) -> str:
        """Render the record's visible fields."""
        names = self.__record_repr_fields__
        if names is None:
            names = record_fields(self)
        values = ", ".join(f"{name}={getattr(self, name)!r}" for name in names)
        return f"{type(self).__qualname__}({values})"


class HashableRecord(Record):
    """A record whose comparison fields support hashing.

    Owners declare fixed fields with ``Final``; no runtime write guard is installed.
    """

    __slots__ = ()

    @override
    def __hash__(self) -> int:
        """Hash the fields used by equality."""
        return hash(self._comparison_values())


def record_fields(value: _CopyableRecord | type[_CopyableRecord]) -> tuple[str, ...]:
    """Return the fields a record exposes for inspection."""
    return value.record_fields()


_RecordType = TypeVar("_RecordType", bound=_CopyableRecord)


def replace_record(value: _RecordType, /, **changes: object) -> _RecordType:
    """Reconstruct a record with changes to its declared constructor arguments."""
    fields = record_fields(value)
    init_fields = value.__record_init_fields__ if isinstance(value, Record) else None
    if init_fields is None:
        init_fields = fields
    else:
        for name in changes:
            if name not in init_fields and name in fields:
                msg = (
                    f"field {name} is declared with init=False, "
                    "it cannot be specified with replace()"
                )
                raise ValueError(msg)

    # Constructors can take inputs that equality and repr intentionally omit.
    for name in init_fields:
        if name not in changes:
            changes[name] = getattr(value, name)

    # pyrefly: ignore[no-any-return-explicit] - 1.5.3 infers bare type.
    return type(value)(**changes)
