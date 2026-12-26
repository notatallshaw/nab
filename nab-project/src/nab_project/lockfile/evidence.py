"""Compact fingerprints for checking a saved solution without choosing new versions."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote, urlsplit, urlunsplit

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

from nab_candidates.records import replace_record
from nab_index.file_urls import is_local_file_authority, parse_file_url
from nab_index.urls import strip_userinfo
from nab_provider.index.config import IndexConfig, SimpleSerialization
from nab_provider.overrides import IndexOverride, PackageOverride
from nab_provider.policy import (
    BuildPolicy,
    DecisionOrder,
    DistPolicy,
    MetadataPolicy,
    ResolutionStrategy,
)
from nab_provider.requirements.expand import (
    expand_extra_requirements,
    iter_group_requirements,
)
from nab_provider.requirements.pep508 import parse_requirement
from nab_provider.requirements.project import require_string_list
from nab_provider.sources.model import ArchiveSource, LocalSource, VcsSource
from nab_provider.sources.vcs_admission import VcsConfig, VcsPolicy
from nab_provider.targets.tags import PlatformSpec

from .. import toml_io
from ..conflicts import ConflictKind, ConflictMember, ConflictPolicy, ConflictSet
from ..project_input.document import InputFormat, read_input_document
from ..project_input.pyproject import (
    InvalidProjectTableError,
    build_system_requires,
    dependency_groups,
    expand_group_extras,
    project_dependencies,
    project_dynamic_fields,
    project_name,
    project_optional_dependencies,
)

if TYPE_CHECKING:
    from typing import TypeAlias, TypedDict

    from typing_extensions import NotRequired

    from nab_provider.targets.model import ResolveTarget

    from ..inputs import ResolveInputs
    from ..project_input.prepared import PreparedProjectInput

    _Encoded: TypeAlias = (
        str | bool | int | float | dict[str, "_Encoded"] | list["_Encoded"] | None
    )
    _LocalInputs = TypedDict(
        "_LocalInputs",
        {
            "name": _Encoded,
            "version": _Encoded,
            "requires-python": _Encoded,
            "dependencies": list[str],
            "optional-dependencies": dict[str, list[str]],
            "has-build-system": bool,
            "dynamic": list[str],
        },
        total=False,
    )
    _TargetInputs = TypedDict(
        "_TargetInputs",
        {
            "environment": dict[str, str],
            "platform": _Encoded,
            "tags-sha256": str,
            "concrete-micro": bool,
            "micro-clauses": list[str],
        },
    )
    InputSnapshot = TypedDict(
        "InputSnapshot",
        {
            "roots": dict[str, list[str]],
            "constraints": list[str],
            "policy-sha256": str,
            "targets": list[_TargetInputs],
            "local": dict[str, _LocalInputs],
            "excluded": list[str],
            "build-requirements": bool,
            "prepared-inputs": NotRequired[_Encoded],
        },
    )

__all__ = [
    "VALIDATION_VERSION",
    "LockConsistencyError",
    "content_digest",
    "local_artifact_digest",
    "make_validation_record",
    "read_validation_record",
    "selection_inputs_digest",
    "snapshot_inputs",
    "validation_digest",
]

# Bump this independently of nab releases for incompatible encoding changes.
VALIDATION_VERSION = 1

# Each default is the value an absent field means in this validation format.
# Keep it fixed if a later release changes the resolver's default.
_REQUIRED = object()
_POLICY_DEFAULTS: dict[str, object] = {
    "archive_sources": (),
    "assume_universal_deps": False,
    "assume_consistent_metadata": False,
    "cache_built_metadata": False,
    "allow_zip_sdists": False,
    "base_group": None,
    "build_group": None,
    "build_policy": BuildPolicy.BUILD_LOCAL,
    "build_requires_depth": 0,
    "conflicts": (),
    "default_groups": (),
    "dist_policy": DistPolicy.WHEEL_OR_SDIST,
    "metadata_policy": MetadataPolicy.MATCH_ARTIFACT,
    "index_overrides": {},
    "indexes": _REQUIRED,
    "local_sources": (),
    "package_overrides": (),
    "requires_python": None,
    "trust_unverified_sdist_deps": False,
    "uploaded_prior_to": None,
    "vcs": _REQUIRED,
    "vcs_sources": (),
    "uv_packages": {},
}
_OVERRIDE_DEFAULTS = {
    "dist_policy": None,
    "metadata_policy": None,
    "dist_trust_unverified_deps": None,
    "assume_universal_deps": None,
    "assume_consistent_metadata": None,
    "cache_built_metadata": None,
    "build_policy": None,
    "allow_zip_sdists": None,
    "uploaded_prior_to": None,
    "uploaded_prior_to_disabled": False,
}
_RECORD_DEFAULTS: dict[type, dict[str, object]] = {
    ArchiveSource: {"name": _REQUIRED, "url": _REQUIRED, "cache_built_metadata": False},
    ConflictMember: {"kind": _REQUIRED, "name": _REQUIRED},
    ConflictSet: {"members": _REQUIRED, "policy": ConflictPolicy.AT_MOST_ONE},
    IndexConfig: {
        "name": _REQUIRED,
        "url": _REQUIRED,
        "serialization": SimpleSerialization.NEGOTIATE,
    },
    IndexOverride: {**_OVERRIDE_DEFAULTS, "assume_fresh_seconds": None},
    LocalSource: {
        "name": _REQUIRED,
        "path": _REQUIRED,
        "editable": False,
        "subdirectory": None,
        "cache_built_metadata": False,
        "workspace_version_overrides": None,
    },
    PackageOverride: {
        **_OVERRIDE_DEFAULTS,
        "requirement": _REQUIRED,
        "name": _REQUIRED,
        "index": None,
        "dependencies": None,
        "requires_python": None,
        "provides_extra": None,
    },
    PlatformSpec: {
        "platform_id": _REQUIRED,
        "libc": "glibc",
        "runs_on_libc": None,
        "runs_on_macos": None,
        "platform_release": "",
        "platform_version": "",
        "free_threaded": False,
        "pypy_abi": None,
        "graalpy_abi": None,
        "android_api_level": None,
    },
    VcsConfig: {
        "policy": VcsPolicy.BLOCK,
        "allowed_schemes": frozenset(),
        "allowed_repos": (),
        "require_pin": True,
    },
    VcsSource: {"name": _REQUIRED, "url": _REQUIRED, "cache_built_metadata": False},
}


def _validation_fields(
    record: object, defaults: Mapping[str, object]
) -> dict[str, object]:
    """Omit options that have the same meaning as an absent field."""
    fields = {}
    for name, default in defaults.items():
        value = getattr(record, name)
        if default is _REQUIRED or value != default:
            fields[name] = value
    return fields


class LockConsistencyError(ValueError):
    """A saved solution cannot satisfy or verify the current inputs."""


def read_validation_record(record: object) -> dict[str, object]:
    """Require a known format before interpreting any producer evidence."""
    if (
        not toml_io.is_table(record)
        or type(version := record.get("version")) is not int
    ):
        msg = "no supported validation record; regenerate the lock"
        raise LockConsistencyError(msg)

    if version != VALIDATION_VERSION:
        msg = (
            f"unsupported lock validation version {version} "
            f"(expected {VALIDATION_VERSION}). Regenerate the lock."
        )
        raise LockConsistencyError(msg)

    return record


def _relative(path: Path, base: Path) -> str:
    """Keep source identities portable with the project that declared them."""
    try:
        return Path(os.path.relpath(path, base)).as_posix()
    except ValueError:
        # Windows paths on different drives have no relative representation.
        return path.as_posix()


def _url(url: str, base: Path) -> str:
    """Remove URL credentials and normalize local source locations."""
    parts = urlsplit(url)
    if parts.scheme == "file" and is_local_file_authority(parts.netloc):
        location = _relative(parse_file_url(url), base)
        # Keep filenames containing spaces inside one PEP 508 URL token.
        location = quote(location, safe="/:", errors="surrogateescape")
        return "file:" + urlunsplit(("", "", location, parts.query, parts.fragment))

    return strip_userinfo(url)


def _requirement(requirement: Requirement, base: Path) -> str:
    """Normalize one declaration without mutating the provider's parsed value."""
    normalized = parse_requirement(str(requirement))
    normalized.name = canonicalize_name(normalized.name)
    normalized.extras = {canonicalize_name(extra) for extra in normalized.extras}
    if normalized.url is not None:
        normalized.url = _url(normalized.url, base)
    return str(normalized)


def _text(value: str, base: Path) -> str:
    """Keep ordinary text and normalize values that carry source URLs."""
    if "://" not in value:
        return value
    if "@" in value.split("://", 1)[0]:
        return _requirement(parse_requirement(value), base)
    return _url(value, base)


def _value(value: object, base: Path) -> _Encoded:
    """Encode owned records at the validation-format boundary."""
    encoded: _Encoded
    if isinstance(value, str):
        encoded = _text(value, base)
    elif value is None or isinstance(value, (bool, int, float)):
        encoded = value
    elif isinstance(
        value,
        (
            BuildPolicy,
            DecisionOrder,
            DistPolicy,
            MetadataPolicy,
            ResolutionStrategy,
            SimpleSerialization,
            VcsPolicy,
            ConflictKind,
            ConflictPolicy,
        ),
    ):
        encoded = value.value
    elif isinstance(value, Requirement):
        encoded = _requirement(value, base)
    elif isinstance(value, (Version, SpecifierSet)):
        encoded = str(value)
    elif isinstance(value, datetime):
        encoded = value.isoformat()
    elif isinstance(value, Path):
        encoded = _relative(value, base)
    else:
        encoded = _collection(value, base)
    return encoded


def _collection(value: object, base: Path) -> _Encoded:
    """Encode record and container fields after scalar normalization."""
    if isinstance(value, Mapping):
        return {
            str(key): _value(item, base)
            for key, item in value.items()
            if item is not None
        }
    if isinstance(value, (set, frozenset)):
        return sorted((_value(item, base) for item in value), key=_json)
    if isinstance(value, (tuple, list)):
        return [_value(item, base) for item in value]

    for record_type, defaults in _RECORD_DEFAULTS.items():
        if isinstance(value, record_type):
            fields = _validation_fields(value, defaults)
            if isinstance(value, LocalSource):
                fields["path"] = _relative(Path(value.path), base)
            return _collection(fields, base)

    message = f"unsupported validation input type: {type(value).__name__}"
    raise TypeError(message)


def _json_default(value: object) -> str:
    if isinstance(value, datetime):
        return datetime.isoformat(value)
    return str(value)


def _json(value: object) -> str:
    """Give hashes one representation regardless of mapping insertion order."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=_json_default,
    )


def local_artifact_digest(path: Path, algorithm: str) -> str:
    """Read a locked file in bounded chunks even when it is a large wheel."""
    digest = hashlib.new(algorithm)
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)

    return digest.hexdigest()


def validation_digest(value: object) -> str:
    """Hash a canonical validation-format value."""
    return hashlib.sha256(_json(value).encode()).hexdigest()


def content_digest(document: Mapping[str, object]) -> str:
    """Bind producer data to standard installer fields."""
    return validation_digest(
        {key: value for key, value in document.items() if key != "tool"}
    )


def _requirements_without_bounds(requirements: Sequence[str]) -> list[str]:
    """Retain dependency identities without their version bounds."""
    result = set()
    for text in requirements:
        requirement = parse_requirement(text)
        requirement.name = canonicalize_name(requirement.name)
        requirement.extras = {canonicalize_name(extra) for extra in requirement.extras}
        requirement.specifier = SpecifierSet()
        result.add(str(requirement))
    return sorted(result)


def selection_inputs_digest(inputs: InputSnapshot) -> str:
    """Hash inputs excluding dependency bounds, constraints and local versions."""
    local = {}
    for name, project in inputs["local"].items():
        fields = {
            key: value
            for key, value in project.items()
            if key not in {"version", "dependencies", "optional-dependencies"}
        }
        local[name] = {
            **fields,
            "dependencies": _requirements_without_bounds(
                project.get("dependencies", [])
            ),
            "optional-dependencies": {
                extra: _requirements_without_bounds(requirements)
                for extra, requirements in project.get(
                    "optional-dependencies", {}
                ).items()
            },
        }
    selection_inputs = {
        key: value
        for key, value in inputs.items()
        if key not in {"roots", "constraints", "local"}
    }
    selection_inputs["roots"] = {
        scope: _requirements_without_bounds(requirements)
        for scope, requirements in inputs["roots"].items()
    }
    selection_inputs["local"] = local
    return validation_digest(selection_inputs)


def _local_metadata_fields(
    project: Mapping[str, object], path: Path, base: Path
) -> _LocalInputs:
    """Keep the declared version, Python bounds, requirements and extras."""
    fields: _LocalInputs = {}
    if "name" in project:
        fields["name"] = _value(project["name"], base)
    if "version" in project:
        fields["version"] = _value(project["version"], base)
    if "requires-python" in project:
        fields["requires-python"] = _value(project["requires-python"], base)

    if "dependencies" in project:
        dependencies = require_string_list(
            project["dependencies"], f"{path}: [project].dependencies"
        )
        fields["dependencies"] = [_text(text, base) for text in dependencies]

    if "optional-dependencies" in project:
        extras = project["optional-dependencies"]
        source = f"{path}: [project.optional-dependencies]"
        if not isinstance(extras, dict):
            message = f"{source} must be a table"
            raise InvalidProjectTableError(message)

        fields["optional-dependencies"] = {
            extra: [
                _text(text, base)
                for text in require_string_list(requirements, f"{source}.{extra}")
            ]
            for extra, requirements in extras.items()
        }
    return fields


def _project_inputs(
    path: Path, base: Path, *, workspace_root_member: bool = False
) -> _LocalInputs:
    """Read local dependency inputs without executing a backend."""
    try:
        data = toml_io.load_path(path)
    except FileNotFoundError:
        return {"dynamic": ["metadata"]}
    project = data.get("project", {})
    if not isinstance(project, dict):
        message = f"{path}: [project] must be a table"
        raise InvalidProjectTableError(message)

    fields = _local_metadata_fields(project, path, base)
    if workspace_root_member:
        fields["has-build-system"] = "build-system" in data

    declared = require_string_list(
        project.get("dynamic", []), f"{path}: [project].dynamic"
    )
    dynamic = set(declared) & (
        fields.keys()
        | {"dependencies", "optional-dependencies", "requires-python", "version"}
    )
    if not dynamic and (
        not isinstance(project.get("name"), str)
        or not isinstance(project.get("version"), str)
    ):
        dynamic.add("metadata")
    if dynamic:
        fields["dynamic"] = sorted(dynamic)
    return fields


def _requirements(requirements: Iterable[Requirement], base: Path) -> list[str]:
    """Canonicalize a conjunction of dependency declarations."""
    return sorted({_requirement(requirement, base) for requirement in requirements})


def snapshot_inputs(  # noqa: PLR0913 - independently selectable project inputs and policies
    path: Path,
    inputs: ResolveInputs,
    targets: Sequence[ResolveTarget],
    *,
    groups: Sequence[str] = (),
    extras: Sequence[str] = (),
    build_requirements: bool = False,
    exclude: frozenset[str] = frozenset(),
    input_format: InputFormat = InputFormat.PROJECT,
    project_input: PreparedProjectInput | None = None,
) -> InputSnapshot:
    """Capture declarations, admission policy, targets and local metadata."""
    # A symlinked input still declares paths relative to its parent.
    base = path.parent.resolve()
    data = read_input_document(
        path, input_format=input_format, project_input=project_input
    )
    workspace_members = (
        inputs.workspace_root_members
        if "project" not in data and not build_requirements
        else ()
    )
    roots: dict[str, list[str]] = {}
    if build_requirements:
        roots["build"] = _requirements(build_system_requires(data, path), base)
    else:
        roots["base"] = (
            _requirements(project_dependencies(data), base)
            if "project" in data
            else list(workspace_members)
        )
        optional = project_optional_dependencies(data, require_static=bool(extras))
        for extra in sorted(extras):
            roots["extra:" + canonicalize_name(extra)] = _requirements(
                expand_extra_requirements(
                    optional, project_name(data), [extra], bind_extra_markers=True
                ),
                base,
            )
        table = dependency_groups(data)
        selected_groups = sorted(
            (set(groups) | set(inputs.default_groups))
            - {inputs.base_group, inputs.build_group}
        )
        group_extras = (
            None
            if "optional-dependencies" in project_dynamic_fields(data)
            else optional
        )
        for group, requirements in iter_group_requirements(table, selected_groups):
            roots["group:" + canonicalize_name(group)] = _requirements(
                expand_group_extras(requirements, project_name(data), group_extras),
                base,
            )
        if inputs.build_group is not None:
            roots["build"] = _requirements(build_system_requires(data, path), base)

    policy = _validation_fields(inputs, _POLICY_DEFAULTS)
    policy["workspace_version_overrides"] = (
        None if build_requirements else inputs.local_workspace_versions
    )
    # Without declarations, both policies refuse every VCS URL.
    if inputs.vcs.policy is VcsPolicy.DECLARED and not inputs.vcs_sources:
        policy["vcs"] = replace_record(inputs.vcs, policy=VcsPolicy.BLOCK)

    local: dict[str, _LocalInputs] = {}
    for source in inputs.local_sources:
        directory = Path(source.path)
        if source.subdirectory is not None:
            directory /= source.subdirectory
        name = canonicalize_name(source.name)
        local[name] = _project_inputs(
            directory / "pyproject.toml",
            base,
            workspace_root_member=name in workspace_members,
        )
    targets_snapshot: list[_TargetInputs] = [
        {
            "environment": dict(target.marker_env),
            "platform": _value(target.platform_spec, base) or {},
            "tags-sha256": target.tags.cache_key,
            "concrete-micro": target.concrete_micro,
            "micro-clauses": list(target.micro_clauses),
        }
        for target in targets
    ]
    snapshot: InputSnapshot = {
        "roots": roots,
        "constraints": _requirements(
            (parse_requirement(text) for text in inputs.constraints), base
        ),
        "policy-sha256": validation_digest(_value(policy, base)),
        "targets": sorted(targets_snapshot, key=_json),
        "local": local,
        "excluded": sorted(exclude),
        "build-requirements": build_requirements,
    }

    if project_input is not None:
        snapshot["prepared-inputs"] = _value(project_input.identity, base)
    return snapshot


def make_validation_record(
    document: Mapping[str, object], inputs: InputSnapshot
) -> dict[str, int | str]:
    """Keep fingerprints while leaving package selections in standard Pylock fields."""
    return {
        "version": VALIDATION_VERSION,
        "all-inputs-sha256": validation_digest(inputs),
        "selection-inputs-sha256": selection_inputs_digest(inputs),
        "contents-sha256": content_digest(document),
    }
