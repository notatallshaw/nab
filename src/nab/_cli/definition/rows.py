"""Define the typed row classes used by :mod:`nab._cli.definition.options`.

Type checkers see the value passed to a command. At runtime the builder reads
the row object itself from the table.
"""

from __future__ import annotations

from types import GenericAlias
from typing import TYPE_CHECKING, Generic, TypeVar, cast

from ..._compat import override
from .model import UNSET

if TYPE_CHECKING:
    import enum
    from collections.abc import Callable
    from typing import Any, TypedDict

    from typing_extensions import NotRequired, Unpack

    from .model import Scope, Unset

    class _Description(TypedDict):
        help: str
        docs: NotRequired[str]

    class _CommandOptions(_Description, total=False):
        on: tuple[str, ...]


_ArgumentValue = TypeVar("_ArgumentValue")
_ConfigValue = TypeVar("_ConfigValue")


class Layer(Generic[_ConfigValue]):
    """Configuration hooks and a built-in default with the same value type.

    The type parameter checks the hooks and default; the builder does
    not read it. ``sample`` supplies a token for free-form values, and
    ``label`` overrides the inferred display type.
    """

    __slots__ = ("label", "parse", "rdefault", "render", "sample")

    def __class_getitem__(cls, item: object) -> type[Layer[_ConfigValue]]:
        """Hand the class back: the parameter is the checker's alone."""
        return cls

    def __init__(
        self,
        *,
        rdefault: _ConfigValue,
        parse: Callable[[object, str], _ConfigValue],
        render: Callable[[_ConfigValue], str],
        label: str = "",
        sample: str = "",
    ) -> None:
        """Record the ladder half of one row."""
        self.rdefault = rdefault
        self.parse = parse
        self.render = render
        self.label = label
        self.sample = sample


class Row:
    """What every row holds once its table has named it.

    ``kind`` is the parser's word for how the option is read, and the empty
    string on a key with no command line at all.
    """

    kind = ""

    __slots__ = (
        "action",
        "alias",
        "argument_type",
        "default",
        "docs",
        "env",
        "environ",
        "help",
        "key",
        "mirrors",
        "name",
        "needed",
        "negatable",
        "on",
        "opened_by",
        "required",
        "scope",
        "short",
        "under",
    )

    def __init__(self, *, help: str, docs: str = "") -> None:  # noqa: A002 - the declaration keyword
        """Initialize the common fields before a row sets its own options."""
        self.help = help
        self.docs = docs
        self.name = ""
        self.scope: Scope | None = None
        self.on: tuple[str, ...] = ()
        self.under = ""
        self.opened_by = ""
        self.needed = False

        # Layer pairs the parser, renderer and default before the builder
        # collects rows for settings of different types.
        self.key: Layer[Any] | None = None
        self.argument_type: object = None
        self.default: object = UNSET
        self.mirrors: type[enum.Enum] | None = None
        self.short = ""
        self.negatable = False
        self.required = False
        self.env = False
        self.action = False
        self.alias = ""
        self.environ: tuple[str, ...] = ()

    def __set_name__(self, owner: type, name: str) -> None:
        """Take the row's long name from the attribute it is bound to."""
        self.name = name.replace("_", "-")

    @override
    def __repr__(self) -> str:
        """Name the row, so a refusal says which one broke."""
        return f"{type(self).__name__}({self.name!r})"


class _RowAlias(GenericAlias):
    """Runtime alias for a subscripted CLI row class."""

    def __call__(self, **options: Unpack[_CommandOptions]) -> Row:
        """Construct a row with the type argument used in its declaration."""
        # _TypedRow creates this alias. At each declaration the checker sees
        # the concrete constructor, including its row-specific keywords.
        row_type = cast("type[_TypedRow[object]]", self.__origin__)
        row = row_type(**options)
        (row.argument_type,) = self.__args__
        return row


class _Argument(Row, Generic[_ArgumentValue]):
    """Expose the command's value type without changing runtime attribute access."""

    __slots__ = ()

    if TYPE_CHECKING:

        def __get__(self, obj: object, owner: type | None = None) -> _ArgumentValue: ...


class _TypedRow(_Argument[_ArgumentValue]):
    """A row whose argument type is used by the checker and the CLI builder."""

    __slots__ = ()

    def __init__(
        self, *, on: tuple[str, ...] = (), **description: Unpack[_Description]
    ) -> None:
        """Record any command restriction that overrides the table default."""
        super().__init__(**description)
        self.on = on

    def __class_getitem__(cls, item: object) -> _RowAlias:
        """Bind the argument type while keeping the row constructor."""
        return _RowAlias(cls, item)


class Count(_Argument[int]):
    """A repeatable flag whose value is how many times it was written."""

    kind = "count"
    __slots__ = ()

    def __init__(
        self,
        *,
        short: str = "",
        environ: tuple[str, ...] = (),
        **description: Unpack[_Description],
    ) -> None:
        """Start counting occurrences from zero."""
        super().__init__(**description)
        self.short = short
        self.default = 0
        self.environ = environ


class Switch(_Argument[bool]):
    """A flag that stores a constant."""

    kind = "flag"
    __slots__ = ()

    def __init__(
        self,
        *,
        default: bool,
        short: str = "",
        on: tuple[str, ...] = (),
        negatable: bool = False,
        action: bool = False,
        environ: tuple[str, ...] = (),
        **description: Unpack[_Description],
    ) -> None:
        """Record the value used when the switch is absent."""
        super().__init__(**description)
        self.default = default
        self.short = short
        self.on = on
        self.negatable = negatable
        self.action = action
        self.environ = environ


class Eager(_Argument[bool]):
    """A flag acted on before anything else is parsed."""

    kind = "eager"
    __slots__ = ()

    def __init__(
        self,
        *,
        short: str = "",
        **description: Unpack[_Description],
    ) -> None:
        """Leave the early action disabled until the flag is present."""
        super().__init__(**description)
        self.short = short
        self.default = False


class Tri(_Argument[bool | None]):
    """A flag with a negation, absent until one of the two is written."""

    kind = "tri"
    __slots__ = ()

    def __init__(
        self,
        *,
        key: Layer[_ConfigValue] | None = None,
        on: tuple[str, ...] = (),
        env: bool = False,
        negatable: bool = True,
        **description: Unpack[_Description],
    ) -> None:
        """Leave an absent boolean to the lower configuration layers."""
        super().__init__(**description)
        self.key = key
        self.on = on
        self.env = env
        self.negatable = negatable


class Toggle(Tri):
    """A layered boolean with ordinary positive and negative flag forms."""

    kind = "flag"
    __slots__ = ()


class Value(_TypedRow[_ArgumentValue]):
    """An option that reads one token, of the type parameter's type."""

    kind = "value"
    __slots__ = ()

    def __init__(
        self,
        *,
        default: _ArgumentValue | Unset = UNSET,
        short: str = "",
        key: Layer[_ConfigValue] | None = None,
        env: bool = False,
        mirrors: type[enum.Enum] | None = None,
        action: bool = False,
        alias: str = "",
        environ: tuple[str, ...] = (),
        **options: Unpack[_CommandOptions],
    ) -> None:
        """Bind a scalar default to its declared argument type."""
        super().__init__(**options)
        self.default = default
        self.short = short
        self.key = key
        self.env = env
        self.mirrors = mirrors
        self.action = action
        self.alias = alias
        self.environ = environ


class Many(_TypedRow[tuple[_ArgumentValue, ...]]):
    """A repeatable option: one occurrence contributes one value.

    The name is plural and the flag is its singular, so ``constraints``
    spells ``--project-constraint``.
    """

    kind = "append"
    __slots__ = ()

    def __init__(
        self,
        *,
        key: Layer[_ConfigValue] | None = None,
        action: bool = False,
        alias: str = "",
        **options: Unpack[_CommandOptions],
    ) -> None:
        """Accumulate one value per occurrence into a tuple."""
        super().__init__(**options)
        self.key = key
        self.default = ()
        self.action = action
        self.alias = alias


class Star(_TypedRow[tuple[_ArgumentValue, ...]]):
    """An option that takes every token up to the next flag."""

    kind = "star"
    __slots__ = ()

    def __init__(
        self,
        *,
        key: Layer[_ConfigValue] | None = None,
        env: bool = False,
        **options: Unpack[_CommandOptions],
    ) -> None:
        """Use an empty tuple when no tokens are supplied."""
        super().__init__(**options)
        self.default = ()
        self.key = key
        self.env = env


class Items(Star[_ArgumentValue]):
    """A token run read as a list of tables: a bare token opens one.

    ``opened_by`` is the item's identifying key, so a bare token is
    shorthand for ``<opened_by>=<token>``; writing that key out opens an
    item too, which is how an id containing ``=`` is given.  Every other
    ``KEY=VALUE`` token sets a key on the item before it.
    """

    __slots__ = ()

    def __init__(
        self,
        *,
        opened_by: str,
        **options: Unpack[_CommandOptions],
    ) -> None:
        """Record the key that starts each item."""
        super().__init__(key=None, env=False, **options)
        self.opened_by = opened_by


class Item(Items[_ArgumentValue]):
    """A token run read as one table rather than a list of them.

    A second bare token would open a second item on a key that holds one,
    so it is refused rather than dropped.
    """

    __slots__ = ()


class Pairs(Star[_ArgumentValue]):
    """A token run read as one free-key table: every token is ``KEY=VALUE``."""

    __slots__ = ()


class Operand(_TypedRow[_ArgumentValue]):
    """A positional word.  It has no flag, so it takes no short name."""

    kind = "positional"
    __slots__ = ()

    def __init__(
        self,
        *,
        default: _ArgumentValue | Unset = UNSET,
        **options: Unpack[_CommandOptions],
    ) -> None:
        """Use the declared default for an omitted positional argument."""
        super().__init__(**options)
        self.default = default


class Verb(_TypedRow[_ArgumentValue]):
    """A required positional word out of a fixed set."""

    kind = "verb"
    __slots__ = ()

    def __init__(
        self,
        **options: Unpack[_CommandOptions],
    ) -> None:
        """Require a command verb."""
        super().__init__(**options)
        self.required = True


class Key(Row):
    """A configuration key with no command line at all."""

    __slots__ = ()

    def __init__(
        self,
        layer: Layer[_ConfigValue],
        **description: Unpack[_Description],
    ) -> None:
        """Associate the setting with its configuration hooks."""
        super().__init__(**description)
        self.key = layer
