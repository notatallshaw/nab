"""Assemble CLI flags that set individual configuration table keys.

``build_cli_tables`` records the keys written on the command line.
``fold_cli_table`` overlays them on a table from the project files.
"""

from __future__ import annotations

__lazy_modules__ = (
    "nab._cli.definition.model",
    "nab.config.errors",
    "nab_resolver.diagnostics",
)

from typing import TYPE_CHECKING

from nab_resolver.diagnostics import DiagnosticMessage, Suggestion

from .._cli.definition.model import Opt, Tokens
from .errors import CliTableError
from .registry import SUB_ROWS

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from typing import TypeAlias

    _Scalar: TypeAlias = str | bool
    _Item: TypeAlias = dict[str, _Scalar]
    _TableValue: TypeAlias = _Scalar | list[_Scalar] | _Item | list[_Item]

__all__ = [
    "BY_PARENT",
    "CliTable",
    "build_cli_tables",
    "cli_argument_tokens",
    "cli_table_label",
    "fold_cli_table",
    "render_cli_table",
]

# Sub-rows grouped by their parent table, in declaration order.
BY_PARENT: dict[str, tuple[Opt, ...]] = {
    parent: tuple(row for row in SUB_ROWS if row.under == parent)
    for parent in dict.fromkeys(row.under for row in SUB_ROWS)
}

_BOOLEANS = frozenset({"true", "false"})

_NO_FLAG_ALIASES: dict[str, str] = {}


class _CliKey:
    """One configuration table key set on the command line."""

    __slots__ = ("flag", "key", "tokens", "value")

    def __init__(
        self, key: str, flag: str, tokens: tuple[str, ...], value: _TableValue
    ) -> None:
        """Record a CLI table key."""
        self.key = key
        self.flag = flag
        self.tokens = tokens
        self.value = value

    @property
    def written(self) -> str:
        """Return the tokens as typed."""
        return " ".join(self.tokens)


class CliTable:
    """Table keys set on the command line, in declaration order."""

    __slots__ = ("keys",)

    def __init__(self, keys: tuple[_CliKey, ...]) -> None:
        """Record the keys set on the command line."""
        self.keys = keys

    @property
    def overlay(self) -> dict[str, object]:
        """Return the keys as a configuration table."""
        return {key.key: key.value for key in self.keys}


def build_cli_tables(
    locals_by_param: Mapping[str, object],
    flags: Mapping[str, str] = _NO_FLAG_ALIASES,
) -> dict[str, CliTable]:
    """Collect written sub-flags by parent table.

    ``flags`` supplies aliases such as ``--python`` for environment.python.
    """
    out: dict[str, CliTable] = {}
    for parent, sub_rows in BY_PARENT.items():
        keys = tuple(_cli_keys(sub_rows, locals_by_param, flags))
        if keys:
            out[parent] = CliTable(keys)
    return out


def cli_argument_tokens(value: object, flag: str) -> tuple[str, ...]:
    """Read a scalar or repeated flag from the parser's parameter map."""
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, tuple):
        tokens = tuple(token for token in value if isinstance(token, str))
        if len(tokens) == len(value):
            return tokens

    msg = f"{flag} requires text arguments"
    raise CliTableError(msg)


def _cli_keys(
    sub_rows: Sequence[Opt],
    locals_by_param: Mapping[str, object],
    flags: Mapping[str, str],
) -> list[_CliKey]:
    """Read one table's written sub-flags into its keys, in declaration order."""
    keys: list[_CliKey] = []
    for row in sub_rows:
        param = str(row.cli_param)
        flag = flags.get(param, str(row.cli_flag))
        tokens = cli_argument_tokens(locals_by_param[param], flag)
        if not tokens:
            continue

        keys.append(
            _CliKey(
                key=row.name,
                flag=flag,
                tokens=tokens,
                value=_table_value(row, tokens),
            )
        )
    return keys


def fold_cli_table(
    parent: Opt, table: CliTable, file_raw: Mapping[str, object] | None
) -> dict[str, object]:
    """Overlay CLI keys on the file table.

    Without a file table, all required keys must appear on the command line.
    """
    if file_raw is None:
        _check_needed(parent, table)
        return table.overlay
    return {**file_raw, **table.overlay}


def cli_table_label(parent: Opt) -> str:
    """Return the flag family for a table key."""
    row = BY_PARENT[parent.name][0]
    return str(row.cli_flag).removesuffix(row.name) + "*"


def render_cli_table(table: CliTable) -> str:
    """Render only the keys the command line set, as ``key=tokens``."""
    return ", ".join(f"{key.key}={key.written}" for key in table.keys)


def _check_needed(parent: Opt, table: CliTable) -> None:
    """Reject a CLI table missing required keys and a file fallback."""
    needed = [row for row in BY_PARENT[parent.name] if row.needed]
    named = {key.key for key in table.keys}
    missing = [row for row in needed if row.name not in named]
    if not missing:
        return

    written = [key.flag for key in table.keys]
    missing_flags = [str(row.cli_flag) for row in missing]

    # "both" applies only when the written and missing flags are the required pair.
    required = (
        "both"
        if len(written) + len(missing) == len(needed)
        else _flag_names([str(row.cli_flag) for row in needed])
    )

    msg = (
        f"{_flags_are(written)} set but {_flags_are(missing_flags)} not; the"
        f" project declares no [tool.nab.{parent.name}] for the command line to"
        f" narrow, so {required} are required."
    )
    raise CliTableError(msg)


def _flag_names(flags: Sequence[str]) -> str:
    """Join flag names with ``and``."""
    return " and ".join(flags)


def _flags_are(flags: Sequence[str]) -> str:
    """Name each flag, with the verb that agrees with the count."""
    return f"{_flag_names(flags)} {'is' if len(flags) == 1 else 'are'}"


def _table_value(row: Opt, tokens: tuple[str, ...]) -> _TableValue:
    """Read one sub-flag's tokens into the value its key takes."""
    if row.tokens is Tokens.ITEM:
        return _one_item(row, tokens)
    if row.tokens is Tokens.ITEMS:
        return _items(row, tokens)
    if row.tokens is Tokens.PAIRS:
        return _pairs(row, tokens)
    if row.tokens is Tokens.LIST:
        return [_scalar(token) for token in tokens]
    return _scalar(tokens[0])


def _one_item(row: Opt, tokens: Sequence[str]) -> _Item:
    """Read a token run as the one table its key holds."""
    items = _items(row, tokens)
    if len(items) > 1:
        second = items[1][row.opened_by]
        msg = f"{row.cli_flag} takes one {row.name}, and {second!r} opens a second"
        raise CliTableError(msg)
    return items[0]


def _items(row: Opt, tokens: Sequence[str]) -> list[_Item]:
    """Group a token run into tables, one opened per identifying key.

    A key written twice on one item is refused as TOML would refuse it.
    """
    items: list[_Item] = []
    for token in tokens:
        key, sep, value = token.partition("=")
        if not sep:
            items.append({row.opened_by: _scalar(token)})
        elif key == row.opened_by:
            items.append({row.opened_by: _scalar(value)})
        elif not items:
            report = DiagnosticMessage(
                (
                    f"{row.cli_flag} reads {token!r} as a key on the item before "
                    "it, and no item is open"
                ),
                suggestions=(Suggestion("write the id first"),),
            )
            raise CliTableError(report)
        elif key in items[-1]:
            msg = f"{row.cli_flag} sets {key!r} twice on {items[-1][row.opened_by]!r}"
            raise CliTableError(msg)
        else:
            items[-1][key] = _scalar(value)
    return items


def _pairs(row: Opt, tokens: Sequence[str]) -> _Item:
    """Read a token run as one table, refusing a key written twice as TOML would."""
    table: _Item = {}
    for token in tokens:
        key, sep, value = token.partition("=")
        if not sep:
            msg = f"{row.cli_flag} takes KEY=VALUE tokens, and {token!r} has no '='"
            raise CliTableError(msg)
        if key in table:
            msg = f"{row.cli_flag} sets {key!r} twice"
            raise CliTableError(msg)
        table[key] = _scalar(value)
    return table


def _scalar(text: str) -> _Scalar:
    """Read TOML booleans and leave other tokens as text."""
    if text in _BOOLEANS:
        return text == "true"
    return text
