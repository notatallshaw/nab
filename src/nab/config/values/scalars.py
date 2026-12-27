"""Parse scalar and list values shared by configuration sources."""

from __future__ import annotations

__lazy_modules__ = (
    "datetime",
    "nab_project",
    "nab_project.lockfile.policy",
    "nab_project.paths",
    "nab_provider.iso8601",
    "nab_provider.policy",
    "packaging.specifiers",
    "pathlib",
    "tomli",
)

import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar, get_args

import tomli
from packaging.specifiers import SpecifierSet

from nab_project import toml_io
from nab_project.lockfile.policy import LockPolicy
from nab_project.paths import is_usable_path_name
from nab_provider.iso8601 import parse_iso_datetime
from nab_provider.policy import (
    BuildPolicy,
    DecisionOrder,
    ResolutionStrategy,
    ResolveMode,
)

from ...flagtypes import HttpBackend, LockFormat
from ..errors import SourceConfigError

if TYPE_CHECKING:
    import enum

    from typing_extensions import TypeIs


DURATION_PATTERN = re.compile(r"^P(\d+)D$")


def parse_string_list(value: object, where: str) -> tuple[str, ...]:
    """Read ``value`` as an array of strings, naming the index of a non-string."""
    if not isinstance(value, list):
        msg = f"{where} must be a list of strings, got {type(value).__name__}"
        raise SourceConfigError(msg)

    out: list[str] = []
    for i, item in enumerate(value):
        if not isinstance(item, str):
            msg = f"{where}[{i}] must be a string, got {type(item).__name__}"
            raise SourceConfigError(msg)
        out.append(item)
    return tuple(out)


def require_string(where: str, value: object) -> str:
    """Read a string without interpreting it as another TOML type."""
    if not isinstance(value, str):
        msg = f"{where} must be a string, got {type(value).__name__}"
        raise SourceConfigError(msg)
    return value


def parse_requires_python(value: object, where: str) -> str | None:
    """Parse ``[tool.nab].requires-python`` as a PEP 440 specifier.

    A declaration, not a target: it is recorded as the lock's top-level
    ``requires-python`` and checked against the resolve target, and the
    target itself comes from ``[tool.nab.environment]`` (the host by
    default).  Stored as the raw specifier string so the lockfile writer
    can pass it straight to :class:`SpecifierSet`.  Raises
    :class:`ConfigError` for invalid specifiers and for well-meaning bare
    versions like ``"3.13"``; those are not valid specifiers and must be
    written ``"==3.13"`` or ``">=3.13"``.
    """
    raw = require_string(where, value)
    try:
        # a specifier defers parsing its versions; to_range() forces it
        SpecifierSet(raw).to_range()
    except ValueError as exc:
        msg = (
            f"{where} must be a PEP 440 specifier, got {raw!r}."
            "  Did you mean ==X.Y or >=X.Y?"
        )
        raise SourceConfigError(msg) from exc
    return raw


def parse_uploaded_prior_to(value: object, where: str, *, anchor: datetime) -> datetime:
    """Parse ``uploaded-prior-to`` (ISO datetime, TOML datetime, or ``P<n>D``).

    Naive datetimes are rejected so lockfiles read identically across
    timezones. ``P<n>D`` (a nab extension) is resolved against
    ``anchor`` so re-locks reproduce the same cutoff.  Callers only reach
    here with a present value (the absent case is handled upstream).
    """
    if isinstance(value, datetime):
        if value.tzinfo is None:
            msg = (
                f"{where} TOML datetime must have an explicit"
                " timezone offset (e.g. ``Z`` or ``+00:00``); got"
                f" {value!r}"
            )
            raise SourceConfigError(msg)
        return value

    if not isinstance(value, str):
        msg = (
            f"{where} must be a TOML offset-date-time, an ISO"
            " 8601 datetime string with timezone, or a 'PnD' duration;"
            f" got {type(value).__name__}"
        )
        raise SourceConfigError(msg)

    duration_match = DURATION_PATTERN.match(value)
    if duration_match is not None:
        # ``int()`` raises ValueError past CPython's int-from-string limit.
        try:
            return anchor - timedelta(days=int(duration_match.group(1)))
        except (OverflowError, ValueError):
            msg = f"{where} duration is too large: {value!r}"
            raise SourceConfigError(msg) from None
    try:
        dt = parse_iso_datetime(value)
    except ValueError as exc:
        msg = (
            f"{where} must be an ISO 8601 datetime with"
            " timezone (e.g. '2026-05-01T00:00:00Z') or a 'PnD'"
            f" duration (e.g. 'P4D'); got {value!r}"
        )
        raise SourceConfigError(msg) from exc
    if dt.tzinfo is None:
        msg = (
            f"{where} ISO datetime must include an explicit"
            " timezone offset (e.g. 'Z' or '+00:00'); got"
            f" {value!r}"
        )
        raise SourceConfigError(msg)
    return dt


def parse_optional_bool(key: str, value: object, *, default: bool) -> bool:
    """Read a boolean table value or use the default when it is absent."""
    if value is None:
        return default
    if not isinstance(value, bool):
        msg = f"{key} must be a boolean, got {type(value).__name__}"
        raise SourceConfigError(msg)
    return value


# The bound is a string so ``enum`` can stay a typing-only import.
_EnumMember = TypeVar("_EnumMember", bound="enum.Enum")


def parse_enum(
    value: object,
    where: str,
    enum_cls: type[_EnumMember],
    default: _EnumMember,
) -> _EnumMember:
    """Read ``value`` as one of ``enum_cls``'s values, or ``default`` when unset."""
    if value is None:
        return default
    if not isinstance(value, str):
        msg = f"{where} must be a string, got {type(value).__name__}"
        raise SourceConfigError(msg)

    try:
        # Spelled through ``__call__`` because zuban reads ``enum_cls(value)``
        # as the functional ``Enum("Name", ...)`` API and asks for a literal.
        return enum_cls.__call__(value)
    except ValueError as exc:
        valid = sorted(m.value for m in enum_cls)
        msg = f"{where} must be one of {valid!r}, got {value!r}"
        raise SourceConfigError(msg) from exc


def parse_bool(value: object, where: str) -> bool:
    """Parse a TOML/env boolean.

    Accepts a real bool (TOML) or one of ``1/0/true/false`` (env,
    case-insensitive).
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true"}:
            return True
        if lowered in {"0", "false"}:
            return False
        msg = f"{where} must be one of 1/0/true/false, got {value!r}"
        raise SourceConfigError(msg)
    msg = f"{where} must be a boolean, got {type(value).__name__}"
    raise SourceConfigError(msg)


def parse_path(value: object, where: str) -> Path:
    """Return the ``cache-dir`` row's value as a path."""
    # A CLI layer already supplies a Path; TOML/env supply a string.
    if isinstance(value, Path):
        return value
    if not isinstance(value, str):
        msg = f"{where} must be a string path, got {type(value).__name__}"
        raise SourceConfigError(msg)
    if not value.strip():
        # An empty NAB_CACHE_DIR would resolve Path("") to the cwd; reject
        # it instead.
        msg = f"{where} must be a non-empty path"
        raise SourceConfigError(msg)
    if not is_usable_path_name(value):
        msg = f"{where} {value!r} is not a usable filesystem path"
        raise SourceConfigError(msg)
    return Path(value)


HTTP_BACKENDS = get_args(HttpBackend)


def _is_http_backend(name: str) -> TypeIs[HttpBackend]:
    return name in HTTP_BACKENDS


def parse_http_backend(value: object, where: str) -> HttpBackend:
    """Read the configured HTTP transport, ignoring surrounding whitespace."""
    backend = require_string(where, value).strip()
    if _is_http_backend(backend):
        return backend

    msg = f"{where} must be one of {list(HTTP_BACKENDS)!r}, got {value!r}"
    raise SourceConfigError(msg)


def parse_lock_policy(value: object, where: str) -> LockPolicy:
    """Read how an existing lockfile participates in locking."""
    return parse_enum(value, where, LockPolicy, LockPolicy.RESOLVE)


def parse_toml_value(value: str, where: str) -> object:
    """Read one TOML value supplied outside a configuration document."""
    try:
        parsed = toml_io.loads("value = " + value)
    except tomli.TOMLDecodeError as exc:
        msg = f"{where}: expected a TOML value: {exc}"
        raise SourceConfigError(msg) from exc

    # Parsing a value must not accept additional TOML assignments.
    if set(parsed) != {"value"}:
        msg = f"{where}: expected one TOML value"
        raise SourceConfigError(msg)

    return parsed["value"]


def parse_run_selection(value: object, where: str) -> tuple[str, ...]:
    """Read selected extras or groups as a TOML array, including in the environment."""
    if isinstance(value, str):
        value = parse_toml_value(value, where)
    return parse_string_list(value, where)


_LOCK_FORMATS = get_args(LockFormat)


def _is_lock_format(value: object) -> TypeIs[LockFormat]:
    return isinstance(value, str) and value in _LOCK_FORMATS


def parse_lock_format(value: object, where: str) -> LockFormat:
    """Read the output format selected for lock generation."""
    if _is_lock_format(value):
        return value

    msg = f"{where} must be one of {_LOCK_FORMATS!r}, got {value!r}"
    raise SourceConfigError(msg)


def parse_positive_int(value: object, where: str) -> int:
    """Read a positive integer from TOML or a command-line value."""
    # TOML supplies an int; env/CLI supply a string.  bool is an int
    # subclass, so reject it explicitly rather than read True as 1.
    if isinstance(value, bool):
        msg = f"{where} must be an integer, got {type(value).__name__}"
        raise SourceConfigError(msg)
    if isinstance(value, int):
        result = value
    elif isinstance(value, str):
        try:
            result = int(value)
        except ValueError as exc:
            msg = f"{where} must be an integer, got {value!r}"
            raise SourceConfigError(msg) from exc
    else:
        msg = f"{where} must be an integer, got {type(value).__name__}"
        raise SourceConfigError(msg)
    if result < 1:
        msg = f"{where} must be at least 1, got {result}"
        raise SourceConfigError(msg)
    return result


def parse_build_requires_depth(value: object, where: str) -> int:
    """Read ``build-requires-depth``: how deep a build environment may nest."""
    # bool is an int subclass, so reject it rather than read True as 1.
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        msg = (
            f"{where} must be a non-negative integer number of nested build"
            f" environments, got {value!r}"
        )
        raise SourceConfigError(msg)
    return value


def parse_mode(value: object, where: str) -> ResolveMode:
    """Read ``mode``: resolve for one environment, or across a matrix."""
    return parse_enum(value, where, ResolveMode, ResolveMode.SPECIFIC)


def parse_resolution(value: object, where: str) -> ResolutionStrategy:
    """Read ``resolution``: which end of a range a candidate is taken from."""
    return parse_enum(value, where, ResolutionStrategy, ResolutionStrategy.HIGHEST)


def parse_build_policy(value: object, where: str) -> BuildPolicy:
    """Read ``build-policy``: when nab may build an sdist.

    The plain last-wins value only. The host-build rule forcing never
    for a declared target runs over the merged config, not here.
    """
    return parse_enum(value, where, BuildPolicy, BuildPolicy.BUILD_LOCAL)


def parse_decision_order(value: object, where: str) -> DecisionOrder:
    """Read ``decision-order``: the order the resolver decides packages in."""
    return parse_enum(value, where, DecisionOrder, DecisionOrder.STABLE)
