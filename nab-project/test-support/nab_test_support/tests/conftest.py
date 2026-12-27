"""Pytest fixtures shared by the Nab workspace suites."""

# ruff: noqa: INP001 - This file also serves as tests/conftest.py in the project sdist.
from __future__ import annotations

import errno
import io
import json
import os
import stat
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Generic, TypeVar, overload
from unittest.mock import DEFAULT, patch

import pytest

from nab_test_support import get_int_max_str_digits

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from contextlib import AbstractContextManager
    from types import TracebackType
    from typing import IO, ParamSpec

    from typing_extensions import Self

    _FileOptions = ParamSpec("_FileOptions")
    _FileResult = TypeVar("_FileResult")

_Contents = TypeVar("_Contents", str, bytes)


class _CappedHandle(Generic[_Contents]):
    """A writable file handle that stops accepting content past a budget."""

    def __init__(self, handle: IO[_Contents], budget: int) -> None:
        self._handle: IO[_Contents] = handle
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


if TYPE_CHECKING:
    _OpenFile = IO[str] | IO[bytes]
    _LimitedFile = _OpenFile | _CappedHandle[str] | _CappedHandle[bytes]


# The same opener handles both modes. Each file keeps its own payload type.
@overload
def _cap_handle(handle: IO[str], budget: int) -> _CappedHandle[str]: ...
@overload
def _cap_handle(handle: IO[bytes], budget: int) -> _CappedHandle[bytes]: ...
def _cap_handle(handle: IO[_Contents], budget: int) -> _CappedHandle[_Contents]:
    return _CappedHandle(handle, budget)


def _limited_open(
    open_file: Callable[_FileOptions, _OpenFile], budget: int
) -> Callable[_FileOptions, _LimitedFile]:
    def limited(
        *args: _FileOptions.args, **kwargs: _FileOptions.kwargs
    ) -> _LimitedFile:
        handle = open_file(*args, **kwargs)
        if not handle.writable():
            return handle

        return _cap_handle(handle, budget)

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


def _on_path(
    target: Path,
    operation: Callable[_FileOptions, _FileResult],
    result: _FileResult | None = None,
) -> Callable[_FileOptions, _FileResult]:
    """Return a fixed result or refuse access to one path, forwarding other calls."""
    selected = os.fspath(target)

    def checked(*args: _FileOptions.args, **kwargs: _FileOptions.kwargs) -> _FileResult:
        # os.stat accepts encoded paths and file descriptors as well as text.
        path = args[0] if args else kwargs.get("path")
        if (
            not isinstance(path, (str, bytes, os.PathLike))
            or os.fsdecode(path) != selected
        ):
            return operation(*args, **kwargs)

        if result is None:
            raise PermissionError(errno.EACCES, "Permission denied", selected)

        return result

    return checked


@contextmanager
def _patch_stat(
    target: Path, result: os.stat_result | None = None
) -> Generator[None, None, None]:
    # Python 3.10 binds os.stat inside pathlib at import time.
    with (
        patch.object(os, "stat", _on_path(target, os.stat, result)),
        patch.object(Path, "stat", _on_path(target, Path.stat, result)),
    ):
        yield


@contextmanager
def _deny_open(target: Path) -> Generator[None, None, None]:
    with patch.object(Path, "open", _on_path(target, Path.open)):
        yield


@contextmanager
def _deny_access(target: Path) -> Generator[None, None, None]:
    with _patch_stat(target), _deny_open(target):
        yield


def _as_fifo(target: Path) -> AbstractContextManager[None]:
    fifo = os.stat_result((stat.S_IFIFO | 0o644, *([0] * 9)))
    return _patch_stat(target, fifo)


@pytest.fixture
def as_fifo() -> Callable[[Path], AbstractContextManager[None]]:
    """Report one path as a named pipe on platforms with or without os.mkfifo."""
    return _as_fifo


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
    """Make stat and open raise ``EACCES`` for one path on every platform."""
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
    limit = get_int_max_str_digits()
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
