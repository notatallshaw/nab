"""Pytest fixtures shared by the Nab workspace suites."""

# ruff: noqa: INP001 - This file also serves as tests/conftest.py in the project sdist.
from __future__ import annotations

import errno
import io
import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Generic, TypeVar
from unittest.mock import DEFAULT, patch

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from contextlib import AbstractContextManager
    from types import TracebackType
    from typing import IO, Concatenate, ParamSpec

    from typing_extensions import Self

    _FileOptions = ParamSpec("_FileOptions")
    _FileName = TypeVar("_FileName")
    _FileResult = TypeVar("_FileResult")

_Contents = TypeVar("_Contents", str, bytes)


class _CappedHandle(Generic[_Contents]):
    """A writable file handle that stops accepting content past a budget."""

    def __init__(self, handle: IO[_Contents], budget: int) -> None:
        self._handle = handle
        self._budget = budget

    def write(self, payload: _Contents) -> int:
        if len(payload) > self._budget:
            self._handle.write(payload[: self._budget])
            self._handle.flush()
            self._budget = 0
            msg = os.strerror(errno.ENOSPC)
            raise OSError(errno.ENOSPC, msg)

        self._budget -= len(payload)
        return self._handle.write(payload)

    def flush(self) -> None:
        self._handle.flush()

    def fileno(self) -> int:
        return self._handle.fileno()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        self._handle.close()


def _limited_open(
    open_file: Callable[_FileOptions, IO[_Contents]], budget: int
) -> Callable[_FileOptions, IO[_Contents] | _CappedHandle[_Contents]]:
    def limited(
        *args: _FileOptions.args, **kwargs: _FileOptions.kwargs
    ) -> IO[_Contents] | _CappedHandle[_Contents]:
        handle = open_file(*args, **kwargs)
        if "w" not in handle.mode:
            return handle

        return _CappedHandle(handle, budget)

    return limited


@contextmanager
def _cap_writes(budget: int) -> Generator[None, None, None]:
    # Python 3.10 binds its opener inside pathlib. Route both entry points
    # through the same function so a file gets exactly one budget.
    limited = _limited_open(io.open, budget)
    with patch.object(io, "open", limited), patch.object(Path, "open", limited):
        yield


@contextmanager
def _refuse_over_nested(payload: bytes) -> Generator[None, None, None]:
    def refuse(raw: str | bytes | bytearray, **_options: object) -> object:
        if raw == payload:
            msg = "maximum recursion depth exceeded while decoding a JSON array"
            raise RecursionError(msg)

        return DEFAULT

    with patch.object(json, "loads", wraps=json.loads, side_effect=refuse):
        yield


@contextmanager
def _record_parses() -> Generator[list[str], None, None]:
    # nab-resolver and nab-provider run against this conftest without nab-project
    # installed, so the import cannot sit at module scope.
    from nab_project import toml_io  # noqa: PLC0415

    parsed: list[str] = []
    real_loads = toml_io.loads

    def recording_loads(text: str | bytes) -> dict[str, object]:
        parsed.append(text.decode() if isinstance(text, bytes) else text)
        return real_loads(text)

    with patch.object(toml_io, "loads", recording_loads):
        yield parsed


def _denying(
    target: Path,
    operation: Callable[Concatenate[_FileName, _FileOptions], _FileResult],
) -> Callable[Concatenate[_FileName, _FileOptions], _FileResult]:
    denied = os.fspath(target)

    def checked(
        path: _FileName, *args: _FileOptions.args, **kwargs: _FileOptions.kwargs
    ) -> _FileResult:
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) == denied:
            raise PermissionError(errno.EACCES, "Permission denied", denied)

        return operation(path, *args, **kwargs)

    return checked


@contextmanager
def _deny_open(target: Path) -> Generator[None, None, None]:
    with patch.object(Path, "open", _denying(target, Path.open)):
        yield


@contextmanager
def _deny_access(target: Path) -> Generator[None, None, None]:
    with (
        patch.object(os, "stat", _denying(target, os.stat)),
        patch.object(Path, "stat", _denying(target, Path.stat)),
        _deny_open(target),
    ):
        yield


@pytest.fixture
def deny_open() -> Callable[[Path], AbstractContextManager[None]]:
    """Refuse to open one file while still allowing its presence check."""
    return _deny_open


@pytest.fixture
def refuse_over_nested() -> Callable[[bytes], AbstractContextManager[None]]:
    """Make the JSON decoder raise ``RecursionError`` for the given bytes."""
    return _refuse_over_nested


@pytest.fixture
def record_parses() -> Callable[[], AbstractContextManager[list[str]]]:
    """Record each document passed to ``toml_io.loads`` inside the block."""
    return _record_parses


@pytest.fixture
def deny_access() -> Callable[[Path], AbstractContextManager[None]]:
    """Make stat and open raise ``EACCES`` for one path on every platform.

    Python 3.10 captures the stat function inside pathlib, so patch both
    ``Path.stat`` and ``os.stat``.
    """
    return _deny_access


@pytest.fixture
def cap_writes() -> Callable[[int], AbstractContextManager[None]]:
    """Raise ``ENOSPC`` after the byte or character limit for each file."""
    return _cap_writes


@pytest.fixture
def oversized_integer() -> str:
    """Return a decimal integer literal too long for ``int()`` to convert.

    tomli builds a TOML integer with ``int()``, which CPython caps at
    ``sys.get_int_max_str_digits()`` digits, so a literal this long fails the
    parse without being a syntax error.
    """
    get_limit = getattr(sys, "get_int_max_str_digits", None)
    if get_limit is None:
        pytest.skip("requires an interpreter integer conversion limit")
    limit = get_limit()
    assert isinstance(limit, int)
    if not limit:
        pytest.skip("requires an enabled interpreter integer conversion limit")
    return "1" * (limit + 1)


@pytest.fixture
def over_nested_marker() -> str:
    """Return a PEP 508 marker nested past what the interpreter can parse.

    The parser spends two frames per parenthesised level, so nesting to the
    recursion limit overflows the stack from any starting depth.
    """
    depth = sys.getrecursionlimit()
    return "(" * depth + "os_name == 'posix'" + ")" * depth
