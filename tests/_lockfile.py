"""Typed checks for the TOML structures written and edited by command tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

from packaging.pylock import Pylock

from nab_project import toml_io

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
    entries = document[key]
    assert isinstance(entries, list)

    return [toml_io.require_table(entry, key) for entry in entries]


def strings(document: Table, key: str) -> list[str]:
    values = document[key]
    assert isinstance(values, list)
    assert all(isinstance(value, str) for value in values)

    return values


def nab_settings(document: Table, *keys: str) -> Table:
    return table(document, "tool", "nab", *keys)


def command_line(document: Table) -> list[str]:
    return strings(nab_settings(document), "command-line")


def pins(document: Table, key: str = "packages") -> dict[str, str]:
    """Read registry pins without normalizing the recorded version text."""
    result: dict[str, str] = {}
    for package in tables(document, key):
        name = package["name"]
        version = package["version"]
        assert isinstance(name, str)
        assert isinstance(version, str)
        result[name] = version
    return result


def wheels(path: Path) -> Iterator[PackageWheel]:
    """Require wheels for every package selected from the test index."""
    lock = Pylock.from_dict(toml_io.load_path(path))
    for package in lock.packages:
        assert package.wheels
        yield from package.wheels
