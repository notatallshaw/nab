"""Workspace discovery for member ``pyproject.toml`` files.

A "workspace" is a table of members declared by a project: either
``[tool.nab.workspace]`` in its ``pyproject.toml`` or ``[workspace]`` in
the project-dir ``nab.toml``.  Every member is synthesised into a
:class:`~nab_provider.sources.model.LocalSource`.  The provider then prefers
those local sources over PyPI by canonical name, so a member package
resolves against its in-tree source instead of being fetched from the
index.

A project that declares no workspace of its own walks up to an ancestor
project file that does, in either table. Thus ``nab lock`` invoked
against a member still resolves against the root's members.

Members are listed literally; globs are refused with an error.  Users
coming from other tools that allow globs get a clear migration
message.
"""

from __future__ import annotations

__lazy_modules__ = (
    "nab_project",
    "nab_project.paths",
    "nab_provider.policy",
    "nab_provider.requirements.pep508",
    "nab_resolver.diagnostics",
    "packaging.requirements",
    "packaging.utils",
    "tomli",
)

import logging
from typing import TYPE_CHECKING, Final

import tomli
from packaging.requirements import InvalidRequirement
from packaging.utils import InvalidName, canonicalize_name

from nab_candidates.records import HashableRecord
from nab_provider.requirements.pep508 import parse_requirement
from nab_provider.sources.model import LocalSource, workspace_requirement
from nab_resolver.diagnostics import DiagnosticMessage, Suggestion

from .. import toml_io
from ..paths import PathState, path_state, realpath, resolve_path

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from pathlib import Path


__all__ = [
    "WorkspaceConfig",
    "WorkspaceDiscoveryError",
    "WorkspaceMember",
    "discover_workspace_root",
    "merge_workspace_local_sources",
    "read_workspace_config",
    "read_workspace_members",
    "workspace_document",
    "workspace_local_sources",
]


logger = logging.getLogger(__name__)


class WorkspaceDiscoveryError(ValueError):
    """Raised when a workspace member or root is structurally invalid."""


_PROJECT_TOML = "nab.toml"


def _read_workspace_toml(path: Path) -> Mapping[str, object]:
    """Read a selected workspace root or member and report config errors."""
    try:
        return toml_io.load_path(path)
    except (UnicodeDecodeError, tomli.TOMLDecodeError) as exc:
        msg = f"{path} is not valid TOML: {exc}"
        raise WorkspaceDiscoveryError(msg) from exc
    except OSError as exc:
        msg = f"cannot read {path}: {exc}"
        raise WorkspaceDiscoveryError(msg) from exc


def _workspace_declaration(
    data: Mapping[str, object], project_file: Path
) -> tuple[object, str]:
    """Return the workspace table ``project_file`` declares, and its name.

    A ``pyproject.toml`` spells it ``[tool.nab.workspace]``; the
    project-dir ``nab.toml`` spells it as a top-level ``[workspace]``.
    The value is returned unvalidated, so a malformed table still counts
    as a declaration and errors when its members are read.  ``None``
    means the file declares no workspace.
    """
    if project_file.name == _PROJECT_TOML:
        return data.get("workspace"), "[workspace]"
    nab = toml_io.tool_nab_section(data)
    label = "[tool.nab.workspace]"
    if not isinstance(nab, dict):
        return None, label
    return nab.get("workspace"), label


class WorkspaceMember(HashableRecord):
    """One member path with its runtime version policy."""

    __slots__ = __match_args__ = ("path", "ignore_version_bounds")

    path: Final[str]
    ignore_version_bounds: Final[bool]

    def __init__(self, path: str, *, ignore_version_bounds: bool = False) -> None:
        """Retain the path as declared relative to the workspace root."""
        self.path = path
        self.ignore_version_bounds = ignore_version_bounds


def _parse_member(value: object, where: str) -> str | WorkspaceMember:
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        msg = f"{where} must be a path string or a table, got {value!r}"
        raise WorkspaceDiscoveryError(msg)

    unknown = sorted(set(value) - {"path", "ignore-version-bounds"})
    if unknown:
        msg = f"{where} has unknown keys: {unknown!r}"
        raise WorkspaceDiscoveryError(msg)

    path = value.get("path")
    if not isinstance(path, str):
        msg = f"{where}.path must be a string"
        raise WorkspaceDiscoveryError(msg)

    ignore_version_bounds = value.get("ignore-version-bounds", False)
    if not isinstance(ignore_version_bounds, bool):
        msg = f"{where}.ignore-version-bounds must be a boolean"
        raise WorkspaceDiscoveryError(msg)

    return WorkspaceMember(path, ignore_version_bounds=ignore_version_bounds)


class WorkspaceConfig(HashableRecord):
    """Parsed workspace table with member paths relative to its root."""

    __slots__ = __match_args__ = ("members",)

    members: Final[tuple[str | WorkspaceMember, ...]]

    def __init__(self, members: tuple[str | WorkspaceMember, ...]) -> None:
        """Retain the members in declaration order."""
        self.members = members

    @classmethod
    def from_table(
        cls, value: object, where: str, *, require_members: bool = False
    ) -> WorkspaceConfig:
        """Parse the same declaration whether read directly or inherited."""
        if not isinstance(value, dict):
            msg = f"{where} must be a table, got {type(value).__name__}"
            raise WorkspaceDiscoveryError(msg)

        unknown = sorted(set(value) - {"members"})
        if unknown:
            msg = f"{where} has unknown keys: {unknown!r}; expected 'members'"
            raise WorkspaceDiscoveryError(msg)

        members = value.get("members", None if require_members else [])
        if not isinstance(members, list):
            msg = f"{where}.members must be a list, got {type(members).__name__}"
            raise WorkspaceDiscoveryError(msg)

        return cls(
            tuple(
                _parse_member(entry, f"{where}.members[{i}]")
                for i, entry in enumerate(members)
            )
        )


def _workspace_entries(entries: object, members: frozenset[str]) -> object:
    """Leave group includes and malformed entries for the normal project reader."""
    if not isinstance(entries, list):
        return entries

    result = []
    for original_entry in entries:
        entry = original_entry
        if isinstance(entry, str):
            try:
                requirement = parse_requirement(entry)
            except InvalidRequirement:
                pass
            else:
                local = workspace_requirement(requirement, members)
                if local is not requirement:
                    entry = str(local)
        result.append(entry)
    return result


def workspace_document(
    document: Mapping[str, object], members: frozenset[str]
) -> dict[str, object]:
    """Apply local source substitutions to runtime dependencies, extras and groups."""
    output = dict(document)
    project = document.get("project")
    if isinstance(project, dict):
        project = dict(project)
        output["project"] = project
        if "dependencies" in project:
            project["dependencies"] = _workspace_entries(
                project["dependencies"], members
            )
        optional = project.get("optional-dependencies")
        if isinstance(optional, dict):
            project["optional-dependencies"] = {
                k: _workspace_entries(v, members) for k, v in optional.items()
            }
    groups = document.get("dependency-groups")
    if isinstance(groups, dict):
        output["dependency-groups"] = {
            k: _workspace_entries(v, members) for k, v in groups.items()
        }
    return output


def discover_workspace_root(
    member_pyproject: Path, *, include_member: bool = True
) -> Path | None:
    """Return the project file declaring the workspace for ``member_pyproject``.

    Walks upwards from ``member_pyproject``'s directory for the first
    project file that declares a workspace, checking ``pyproject.toml``
    before ``nab.toml`` in each directory.  Returns that file's path, or
    ``None`` when nothing on the walk declares one.

    The starting directory counts, so ``nab lock`` on a workspace root
    activates discovery too. Pass ``include_member=False`` if the caller
    already checked the supplied project for a workspace. The walk skips
    unreadable and malformed files so a broken sibling cannot hide a
    valid root above it.
    """
    # A symlinked project file uses the configuration beside the link.
    start_dir = realpath(member_pyproject.parent)
    member = start_dir / member_pyproject.name
    for parent in (start_dir, *start_dir.parents):
        for candidate in (parent / "pyproject.toml", parent / _PROJECT_TOML):
            if not include_member and candidate == member:
                continue

            # Opening a named pipe during discovery would wait for a writer.
            if path_state(candidate) is not PathState.FILE:
                continue

            try:
                data = toml_io.load_path(candidate)
            except (OSError, UnicodeDecodeError, tomli.TOMLDecodeError):
                continue

            declared, _label = _workspace_declaration(data, candidate)
            if declared is not None:
                return candidate
    return None


def _read_member(
    member_pyproject: Path, declared_in: str, entry: str
) -> Mapping[str, object]:
    state = path_state(member_pyproject)
    if state is PathState.ABSENT:
        msg = (
            f"{declared_in}: workspace member {entry!r} has no"
            f" pyproject.toml at {member_pyproject}"
        )
        raise WorkspaceDiscoveryError(msg)

    if not state.should_read:
        msg = (
            f"{declared_in}: workspace member {entry!r}:"
            f" {member_pyproject} exists but is not a regular file"
        )
        raise WorkspaceDiscoveryError(msg)

    return _read_workspace_toml(member_pyproject)


def _member_name(
    member_pyproject: Path, member_data: Mapping[str, object]
) -> tuple[str, str]:
    """Read the declared name and its canonical key for member lookup."""
    project_table = member_data.get("project", {})
    if not isinstance(project_table, dict):
        msg = (
            f"{member_pyproject}: workspace member [project] must be a"
            f" table, got {type(project_table).__name__}"
        )
        raise WorkspaceDiscoveryError(msg)

    name = project_table.get("name")
    if not isinstance(name, str) or not name:
        msg = (
            f"{member_pyproject}: workspace member must declare"
            f" [project].name (got {name!r})"
        )
        raise WorkspaceDiscoveryError(msg)

    try:
        canonical = canonicalize_name(name, validate=True)
    except InvalidName as exc:
        msg = (
            f"{member_pyproject}: workspace member [project].name"
            f" {name!r} is not a valid package name"
        )
        raise WorkspaceDiscoveryError(msg) from exc
    return name, canonical


def workspace_local_sources(
    members: Iterable[str | WorkspaceMember],
    *,
    root_dir: Path,
    declared_in: str,
    strict_names: frozenset[str] = frozenset(),
    documents: Mapping[Path, Mapping[str, object]] | None = None,
) -> tuple[LocalSource, ...]:
    """Synthesise a :class:`LocalSource` per declared workspace member.

    ``members`` are the declared paths, resolved against ``root_dir``;
    ``declared_in`` names the declaring file and prefixes the errors.
    Each entry must be a literal path; any entry containing ``*``, ``?``
    or ``[`` raises :class:`WorkspaceDiscoveryError` with a message
    naming the offending entry. Each member must declare a valid
    ``[project].name``. Supply already parsed ``documents`` keyed by
    the resolved member directory joined with ``pyproject.toml``.
    Other members must have a regular ``pyproject.toml`` file.

    Two members declaring the same canonical name raises
    :class:`WorkspaceDiscoveryError`.  The returned tuple preserves
    declaration order, which makes ``nab lock`` output stable when the
    list of members is itself stable.

    Members are marked ``editable``; a workspace member installs
    editably by default, matching uv.  Explicit
    ``[[tool.nab.local-sources]]`` entries default to non-editable.
    """
    ignored: set[str] = set()
    sources: list[tuple[str, str, str]] = []
    seen: dict[str, str] = {}

    for member in members:
        entry = member if isinstance(member, str) else member.path
        if any(ch in entry for ch in "*?["):
            report = DiagnosticMessage(
                (f"{declared_in}: globs in workspace members are not supported in nab"),
                suggestions=(
                    Suggestion(f"list members literally.  Offending entry: {entry!r}"),
                ),
            )
            raise WorkspaceDiscoveryError(report)

        member_dir = resolve_path(root_dir, entry)
        if member_dir is None:
            msg = (
                f"{declared_in}: workspace member {entry!r}"
                " is not a usable filesystem path"
            )
            raise WorkspaceDiscoveryError(msg)

        member_pyproject = member_dir / "pyproject.toml"
        document = documents.get(member_pyproject) if documents is not None else None
        if document is None:
            document = _read_member(member_pyproject, declared_in, entry)

        name, canonical = _member_name(member_pyproject, document)
        if canonical in seen:
            msg = (
                f"{declared_in}: workspace members declare duplicate"
                f" canonical name {canonical!r} via entries {seen[canonical]!r}"
                f" and {entry!r}"
            )
            raise WorkspaceDiscoveryError(msg)

        seen[canonical] = entry
        if (
            isinstance(member, WorkspaceMember)
            and member.ignore_version_bounds
            and canonical not in strict_names
        ):
            ignored.add(canonical)

        sources.append((name, str(member_dir), entry))

    # Every member can depend on the opted-in members by their project names.
    overrides = frozenset(ignored) or None
    return tuple(
        LocalSource(
            name=name,
            path=path,
            editable=True,
            workspace_member_path=entry,
            workspace_version_overrides=overrides,
        )
        for name, path, entry in sources
    )


def read_workspace_config(root_file: Path) -> WorkspaceConfig:
    """Read the workspace settings inherited from an ancestor."""
    root_data = _read_workspace_toml(root_file)
    raw_workspace, label = _workspace_declaration(root_data, root_file)
    return WorkspaceConfig.from_table(raw_workspace, f"{root_file}: {label}")


def read_workspace_members(root_file: Path) -> tuple[LocalSource, ...]:
    """Return the editable sources declared by an ancestor workspace."""
    workspace = read_workspace_config(root_file)
    return workspace_local_sources(
        workspace.members,
        root_dir=root_file.parent,
        declared_in=str(root_file),
    )


def merge_workspace_local_sources(
    explicit: Iterable[LocalSource],
    discovered: Iterable[LocalSource],
) -> tuple[LocalSource, ...]:
    """Combine explicit and workspace-discovered local sources.

    Explicit ``[[tool.nab.local-sources]]`` entries always win.  When a
    discovered member shares a canonical name with an explicit entry,
    the discovered entry is dropped and one INFO log line records the
    shadow so the user can audit what was overridden.  The order is
    explicit entries first, then unshadowed discovered entries in the
    order they were declared.
    """
    explicit_tuple = tuple(explicit)
    explicit_names = {canonicalize_name(s.name) for s in explicit_tuple}
    out = list(explicit_tuple)
    for src in discovered:
        if canonicalize_name(src.name) in explicit_names:
            logger.info(
                "workspace member %r at %s shadowed by explicit"
                " [[tool.nab.local-sources]]",
                src.name,
                src.path,
            )
            continue
        out.append(src)
    return tuple(out)
