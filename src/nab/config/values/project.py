"""Read dependency selections, named inputs, and workspace settings."""

from __future__ import annotations

__lazy_modules__ = (
    "nab.config.values.scalars",
    "nab_project",
    "nab_project.project_input.workspace",
    "nab_provider.requirements.pep508",
    "packaging.utils",
)

from types import MappingProxyType
from typing import TYPE_CHECKING

from packaging.utils import InvalidName, canonicalize_name

from nab_project import toml_io
from nab_project.conflicts import (
    ConflictKind,
    ConflictMember,
    ConflictPolicy,
    ConflictSet,
)
from nab_project.project_input.workspace import WorkspaceConfig, WorkspaceDiscoveryError
from nab_provider.requirements.pep508 import parse_requirement

from ..errors import SourceConfigError
from .scalars import parse_enum, parse_string_list, require_string

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


def _require_constraint(key: str, item: str) -> None:
    """Validate one ``constraints`` entry's shape.

    A constraint is a name with an optional specifier and marker; it bounds
    versions but never pulls a package in, so extras and direct-reference
    URLs are rejected here rather than only at resolve.
    """
    try:
        req = parse_requirement(item)
        # a specifier defers parsing its versions; to_range() forces it
        req.specifier.to_range()
    except ValueError as exc:
        msg = f"{key} is not a valid requirement: {exc}"
        raise SourceConfigError(msg) from exc

    if req.extras:
        msg = f"{key} cannot have extras: {item}"
        raise SourceConfigError(msg)

    if req.url is not None:
        msg = f"{key} cannot be a direct reference (URL): {item}"
        raise SourceConfigError(msg)


def parse_constraints(value: object, where: str) -> tuple[str, ...]:
    """Read ``constraints`` as PEP 508 strings, rejecting a direct reference."""
    items = parse_string_list(value, where)
    for i, item in enumerate(items):
        _require_constraint(f"{where}[{i}]", item)
    return items


def parse_default_groups(value: object, where: str) -> tuple[str, ...]:
    """Read ``default-groups`` as the group names a run selects by default."""
    return parse_string_list(value, where)


def parse_input_tables(value: object, where: str) -> Mapping[str, Mapping[str, object]]:
    """Read named declaration tables; their selected contents are checked on use."""
    if not isinstance(value, dict):
        msg = f"{where} must contain named tables"
        raise SourceConfigError(msg)

    result = {}
    for name, item in value.items():
        if not isinstance(name, str) or not toml_io.is_table(item):
            msg = f"{where} must contain named tables"
            raise SourceConfigError(msg)

        try:
            canonical = str(canonicalize_name(name, validate=True))
        except InvalidName as exc:
            msg = f"{where}: invalid name {name!r}"
            raise SourceConfigError(msg) from exc
        if canonical in result:
            msg = f"{where}: duplicate name {canonical!r}"
            raise SourceConfigError(msg)
        result[canonical] = item
    return result


def parse_name(value: object, where: str, kind: str) -> str:
    """Require a valid name and return its canonical form."""
    raw = require_string(where, value)
    try:
        return str(canonicalize_name(raw, validate=True))
    except InvalidName as exc:
        msg = f"{where} {raw!r} is not a valid {kind} name"
        raise SourceConfigError(msg) from exc


def parse_base_group(value: object, where: str) -> str:
    """Normalize the group name for the project's runtime dependencies."""
    return parse_name(value, where, "group")


def parse_build_group(value: object, where: str) -> str:
    """Normalize the group name for the project's build requirements."""
    return parse_name(value, where, "group")


def parse_plan_name(value: object, where: str) -> str:
    """Normalize the name used to select a declared lock plan."""
    return parse_name(value, where, "lock plan")


def parse_workspace(value: object, where: str) -> WorkspaceConfig | None:
    """Read the member paths and version policy without accessing the filesystem."""
    try:
        return WorkspaceConfig.from_table(value, where)
    except WorkspaceDiscoveryError as exc:
        raise SourceConfigError(str(exc)) from exc


def parse_uv_packages(value: object, where: str) -> Mapping[str, bool]:
    """Read editable and virtual choices keyed by canonical package name."""
    if not isinstance(value, dict):
        msg = f"{where} must be a table"
        raise SourceConfigError(msg)

    packages: dict[str, bool] = {}
    for name, package in value.items():
        try:
            key = canonicalize_name(name, validate=True)
        except (InvalidName, TypeError) as exc:
            msg = f"{where}: invalid package name {name!r}"
            raise SourceConfigError(msg) from exc
        if key in packages:
            msg = f"{where}: duplicate package name {key!r}"
            raise SourceConfigError(msg)
        if not isinstance(package, bool):
            msg = f"{where}.{name} must be a boolean"
            raise SourceConfigError(msg)

        packages[key] = package
    return MappingProxyType(packages)


# A declared conflict set must list at least this many members to mean
# anything.  Distinct from ``MIN_ENGAGED_MEMBERS`` (a runtime engagement
# threshold), which happens to be the same number for unrelated reasons.
_MIN_CONFLICT_MEMBERS = 2
_CONFLICT_POLICY_VALUES = {p.value: p for p in ConflictPolicy}
_CONFLICT_SET_KEYS = frozenset({"members", "policy"})


def parse_conflicts(value: object, where: str) -> tuple[ConflictSet, ...]:
    """Parse the optional ``[tool.nab].conflicts`` array.

    Each item is either a bare array of members (uv-compatible; the
    members are mutually exclusive under the default at-most-one
    policy) or a table ``{ members = [...], policy = "..." }`` whose
    ``policy`` value is ``at-most-one`` / ``exactly-one`` /
    ``at-least-one``.  A member is ``{ extra = "NAME" }`` or
    ``{ group = "NAME" }``.
    """
    if not isinstance(value, list):
        msg = f"{where} must be an array of conflict sets, got {type(value).__name__}"
        raise SourceConfigError(msg)

    sets = tuple(_parse_conflict_set(item, where, i) for i, item in enumerate(value))
    _check_conflict_member_uniqueness(sets)
    return sets


def _check_conflict_member_uniqueness(sets: Sequence[ConflictSet]) -> None:
    """Reject a member declared in more than one conflict set."""
    seen: set[ConflictMember] = set()
    for conflict_set in sets:
        for member in conflict_set.members:
            if member in seen:
                msg = (
                    f"conflicts declares {member} in more than one set;"
                    " a member may belong to at most one conflict set"
                )
                raise SourceConfigError(msg)
            seen.add(member)


def _parse_conflict_set(item: object, label: str, index: int) -> ConflictSet:
    where = f"{label}[{index}]"
    if isinstance(item, list):
        return ConflictSet(
            members=_parse_conflict_members(item, where),
            policy=ConflictPolicy.AT_MOST_ONE,
        )
    if isinstance(item, dict):
        unknown = sorted(set(item) - _CONFLICT_SET_KEYS)
        if unknown:
            valid = sorted(_CONFLICT_POLICY_VALUES)
            msg = (
                f"{where}: unknown conflict-set key(s) {unknown!r}; expected a"
                f" table {{ members = [...], policy = '...' }} with policy one of"
                f" {valid!r}, or a bare array of members"
            )
            raise SourceConfigError(msg)
        if "members" not in item:
            msg = f"{where}: a conflict-set table must set 'members'"
            raise SourceConfigError(msg)

        policy = _parse_conflict_policy(item.get("policy"), where)
        return ConflictSet(
            members=_parse_conflict_members(item["members"], f"{where}.members"),
            policy=policy,
        )
    msg = (
        f"{where} must be an array of members or a conflict-set table, got"
        f" {type(item).__name__}"
    )
    raise SourceConfigError(msg)


def _parse_conflict_policy(value: object, where: str) -> ConflictPolicy:
    """Parse the ``policy`` value of a conflict-set table; default at-most-one."""
    return parse_enum(
        value, f"{where}.policy", ConflictPolicy, ConflictPolicy.AT_MOST_ONE
    )


def _parse_conflict_members(value: object, where: str) -> tuple[ConflictMember, ...]:
    if not isinstance(value, list):
        msg = f"{where} must be an array of members, got {type(value).__name__}"
        raise SourceConfigError(msg)

    members = tuple(
        _parse_conflict_member(item, f"{where}[{i}]") for i, item in enumerate(value)
    )
    if len(members) < _MIN_CONFLICT_MEMBERS:
        msg = (
            f"{where} must list at least {_MIN_CONFLICT_MEMBERS} members to be"
            f" a conflict; got {len(members)}"
        )
        raise SourceConfigError(msg)
    if len(set(members)) != len(members):
        msg = f"{where} lists a member more than once"
        raise SourceConfigError(msg)
    return members


def _parse_conflict_member(item: object, where: str) -> ConflictMember:
    if not isinstance(item, dict):
        msg = (
            f"{where} must be a table {{ extra = ... }} or {{ group = ... }},"
            f" got {type(item).__name__}"
        )
        raise SourceConfigError(msg)
    kinds = {k.value for k in ConflictKind}
    unknown = sorted(set(item) - kinds)
    if unknown:
        msg = f"{where}: unknown member key(s) {unknown!r}; expected {sorted(kinds)!r}"
        raise SourceConfigError(msg)
    present = sorted(set(item) & kinds)
    if len(present) != 1:
        msg = f"{where} must name exactly one of {sorted(kinds)!r}, got {present!r}"
        raise SourceConfigError(msg)

    kind = ConflictKind(present[0])
    name = item[present[0]]
    if not isinstance(name, str) or not name:
        msg = f"{where}.{kind.value} must be a non-empty string, got {name!r}"
        raise SourceConfigError(msg)
    try:
        canonical = canonicalize_name(name, validate=True)
    except InvalidName:
        canonical = canonicalize_name(name)
        msg = (
            f"{where}.{kind.value} is not a valid extra/group name: {name!r}"
            f" (canonicalises to {canonical!r})"
        )
        raise SourceConfigError(msg) from None
    return ConflictMember(kind=kind, name=canonical)
