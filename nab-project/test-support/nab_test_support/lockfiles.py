"""Read and edit the original TOML tables in saved lock and project tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

from packaging.pylock import Pylock

from nab_project import toml_io
from nab_provider.requirements.project import require_string_list

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from packaging.pylock import PackageWheel

    Table = dict[str, object]


def table(document: Table, *keys: str) -> Table:
    """Return the original table so tests can edit declarations in place."""
    for key in keys:
        document = toml_io.require_table(document[key], key)
    return document


def tables(document: Table, key: str) -> list[Table]:
    """Collect the original rows, preserving the order in the document."""
    entries = document[key]
    # The writer uses tuples for some arrays before it emits TOML.
    if not isinstance(entries, (list, tuple)):
        msg = f"{key} must be an array of tables"
        raise TypeError(msg)

    return [toml_io.require_table(entry, key) for entry in entries]


def only_table(document: Table, key: str) -> Table:
    """Require a single row before changing it in the original document."""
    (row,) = tables(document, key)
    return row


def string(document: Table, key: str) -> str:
    """Read the exact string recorded in the document."""
    value = document[key]
    if not isinstance(value, str):
        msg = f"{key} must be a string"
        raise TypeError(msg)

    return value


def strings(document: Table, key: str) -> list[str]:
    """Read an array of strings from the document."""
    return require_string_list(document[key], key)


def nab_settings(document: Table, *keys: str) -> Table:
    """Find a table under the nab settings or provenance block."""
    return table(document, "tool", "nab", *keys)


def command_line(document: Table) -> list[str]:
    """Read the command recorded when the lock was created."""
    return strings(nab_settings(document), "command-line")


def named_packages(document: Table, key: str = "packages") -> dict[str, Table]:
    """Index rows for a fixture that expects one release per package."""
    result: dict[str, Table] = {}
    for package in tables(document, key):
        name = string(package, "name")
        if name in result:
            msg = f"expected one pin for {name}, found another"
            raise ValueError(msg)

        result[name] = package
    return result


def pins(document: Table, key: str = "packages") -> dict[str, str]:
    """Read registry pins without normalizing the recorded version text."""
    return {
        name: string(package, "version")
        for name, package in named_packages(document, key).items()
    }


def wheels(path: Path) -> Iterator[PackageWheel]:
    """Require wheels for every package selected from the test index."""
    lock = Pylock.from_dict(toml_io.load_path(path))
    for package in lock.packages:
        if not package.wheels:
            msg = f"missing wheels for {package.name}"
            raise ValueError(msg)

        yield from package.wheels
