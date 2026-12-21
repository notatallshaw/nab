"""Check saved pins using standard Pylock selections and current declarations."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from packaging.markers import Marker, prepare_environment
from packaging.pylock import (
    Pylock,
    PylockSelectError,
    PylockValidationError,
)
from packaging.utils import canonicalize_name

from nab_index.file_urls import is_file_url, parse_file_url
from nab_provider.conflict_kind import EMPTY_MEMBERSHIP_SETS
from nab_provider.index.hashes import select_artifact_hash
from nab_provider.requirements.pep508 import parse_requirement
from nab_provider.targets.boundaries import micro_boundaries
from nab_provider.targets.environment import classify_dependency, marker_environment
from nab_provider.targets.markers import dependency_marker_holds

from .. import toml_io
from ..build_backend import project_metadata
from ..project_input.document import InputFormat, read_input_document
from ..project_input.plan import plan_project_inputs
from .evidence import (
    LockConsistencyError,
    content_digest,
    read_validation_record,
    selection_inputs_digest,
    validation_digest,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence
    from collections.abc import Set as AbstractSet
    from pathlib import Path

    from packaging.pylock import (
        PackageArchive,
        PackageSdist,
        PackageWheel,
    )
    from packaging.requirements import Requirement
    from packaging.version import Version

    from nab_provider.metadata import WheelMetadata
    from nab_provider.sources.model import LocalSource
    from nab_provider.targets.model import ResolveTarget

    from ..inputs import ResolveInputs
    from ..project_input.plan import ResolveFork
    from ..project_input.prepared import PreparedProjectInput
    from .evidence import InputSnapshot
    from .native.saved import NativeSolution

__all__ = [
    "can_reuse_pylock_document",
    "can_reuse_saved_lock",
    "check_saved_lock",
]


def _check_local_artifacts(lock: Pylock, base: Path) -> None:
    """Mutable files must still match the hashes reviewed in the lock."""
    checked: dict[tuple[Path, str], str] = {}
    for package in lock.packages:
        artifacts: list[PackageWheel | PackageSdist | PackageArchive] = list(
            package.wheels or ()
        )
        artifacts.extend(
            item for item in (package.sdist, package.archive) if item is not None
        )
        for artifact in artifacts:
            path = base / artifact.path if artifact.path is not None else None
            if path is None and artifact.url is not None and is_file_url(artifact.url):
                path = parse_file_url(artifact.url)
            if path is None:
                continue
            if artifact.size is not None and path.stat().st_size != artifact.size:
                message = f"local artifact has unexpected size: {path}"
                raise LockConsistencyError(message)
            selected_hash = select_artifact_hash(tuple(artifact.hashes.items()))
            if selected_hash is None:
                msg = f"no supported hash for local artifact {path}"
                raise LockConsistencyError(msg)
            algorithm, expected = selected_hash
            key = (path, algorithm)
            actual = checked.get(key)
            if actual is None:
                digest = hashlib.new(algorithm)
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(chunk)
                actual = checked[key] = digest.hexdigest()
            if actual != expected:
                msg = f"local artifact changed: {path}"
                raise LockConsistencyError(msg)


def _record(document: Mapping[str, object]) -> Mapping[str, object]:
    """Check that supported fingerprints belong to this standard Pylock document."""
    nab = toml_io.tool_nab_section(document)
    record = read_validation_record(
        nab.get("validation") if isinstance(nab, dict) else None
    )
    if content_digest(document) != record["contents-sha256"]:
        message = "validation record does not match the lock contents"
        raise LockConsistencyError(message)
    return record


def _current_local_metadata(
    current: InputSnapshot, inputs: ResolveInputs
) -> dict[str, WheelMetadata]:
    """Read local declarations that can be checked without provider overrides."""
    metadata = {}
    overrides: dict[str, LocalSource] = {
        canonicalize_name(src.name): src
        for src in inputs.local_sources
        if src.workspace_version_overrides
    }
    for name, project in current["local"].items():
        if any(
            override.name == name
            and (
                override.dependencies is not None
                or override.requires_python is not None
                or override.provides_extra is not None
            )
            for override in inputs.package_overrides
        ):
            message = f"local metadata overrides for {name} require a lock update"
            raise LockConsistencyError(message)

        parsed = project_metadata(project)
        if parsed is None:
            message = f"cannot read static local metadata for {name}"
            raise LockConsistencyError(message)

        source = overrides.get(name)
        metadata[name] = (
            source.dependency_metadata(parsed, current["local"].keys())
            if source is not None
            else parsed
        )
    return metadata


def _fork_selections(
    fork: ResolveFork, base_group: str | None
) -> tuple[set[str], set[str]]:
    """Select the contexts a fork carries in one Pylock environment."""
    contexts = fork.contexts
    members = (
        contexts.selectors if contexts is not None else dict.fromkeys(fork.selection)
    )
    extras = {name for kind, name in members if kind == "extra"}
    groups = {name for kind, name in members if kind == "group"}
    if contexts is not None and contexts.project and base_group is not None:
        groups.add(base_group)
    return extras, groups


def _check_target_slices(
    lock: Pylock | NativeSolution,
    target: ResolveTarget,
    requirements: Sequence[Requirement],
) -> Iterator[ResolveTarget]:
    """Split a target at lock and requirement marker boundaries."""
    if isinstance(lock, Pylock):
        markers = [
            *(lock.environments or ()),
            *(
                package.marker
                for package in lock.packages
                if package.marker is not None
            ),
        ]
    else:
        markers = [marker for row in lock.targets for marker in row.markers]
    markers.extend(req.marker for req in requirements if req.marker is not None)
    if lock.requires_python:
        markers.append(
            Marker(
                " and ".join(
                    f'python_full_version {specifier.operator} "{specifier.version}"'
                    for specifier in sorted(lock.requires_python, key=str)
                )
            )
        )
    for sliced in micro_boundaries(target, markers).slices(target):
        if lock.requires_python is not None and not lock.requires_python.contains(
            sliced.marker_env["python_full_version"], prereleases=True
        ):
            continue
        yield sliced


def _require_version(name: str, versions: Mapping[str, Version | None]) -> Version:
    """Refuse bounds we cannot verify from a stable pin or fresh local metadata."""
    version = versions[name]
    if version is None:
        message = f"cannot verify the version of {name}; regenerate the lock"
        raise LockConsistencyError(message)
    return version


def _check_fixed_solution(
    versions: dict[str, Version | None],
    local: Mapping[str, WheelMetadata],
    roots: Sequence[Requirement],
    constraints: Sequence[Requirement],
    excluded: Sequence[str],
    environment: Mapping[str, str],
    *,
    include_excluded_members: bool = True,
) -> None:
    """Validate current declarations against saved versions."""
    prepared = prepare_environment({**environment, **EMPTY_MEMBERSHIP_SETS})
    reached: dict[str, frozenset[str]] = {}
    versions.update(
        (name, metadata.version) for name, metadata in local.items() if name in versions
    )
    # Build locks reach omitted workspace members through their explicit roots.
    pending = [
        *roots,
        *(
            parse_requirement(name)
            for name in local
            if name in versions or (include_excluded_members and name in excluded)
        ),
    ]
    while pending:
        requirement = pending.pop()
        if requirement.marker is not None and not dependency_marker_holds(
            requirement.marker, environment
        ):
            continue
        name = canonicalize_name(requirement.name)
        metadata = local.get(name)
        if name not in versions:
            if metadata is None or name not in excluded:
                message = f"locked solution is missing {name}"
                raise LockConsistencyError(message)
            versions[name] = metadata.version
        if metadata is not None:
            versions[name] = metadata.version
        if requirement.specifier and not requirement.specifier.contains(
            _require_version(name, versions), prereleases=True
        ):
            message = f"{name}=={versions[name]} does not satisfy {requirement}"
            raise LockConsistencyError(message)
        if metadata is None:
            continue
        extras = reached.get(name, frozenset()) | (
            frozenset(canonicalize_name(extra) for extra in requirement.extras)
            & frozenset(canonicalize_name(extra) for extra in metadata.provides_extra)
        )
        if name in reached and reached[name] == extras:
            continue
        reached[name] = extras
        pending.extend(_active_local_dependencies(metadata, extras, prepared))
    _check_constraints(versions, constraints, environment)


def _active_local_dependencies(
    metadata: WheelMetadata,
    extras: AbstractSet[str],
    environment: dict[str, str | AbstractSet[str]],
) -> Iterator[Requirement]:
    """Evaluate parent extras without carrying their markers onto the child."""
    for dependency in metadata.requires_dist:
        if classify_dependency(dependency.marker, environment, extras) is not None:
            child = parse_requirement(str(dependency))
            child.marker = None
            yield child


def _check_constraints(
    versions: Mapping[str, Version | None],
    constraints: Sequence[Requirement],
    environment: Mapping[str, str],
) -> None:
    """Apply active constraints to the saved selection without adding packages."""
    for constraint in constraints:
        name = canonicalize_name(constraint.name)
        if name not in versions or (
            constraint.marker is not None
            and not dependency_marker_holds(constraint.marker, environment)
        ):
            continue
        if constraint.url is not None:
            message = "URL constraints require a lock update"
            raise LockConsistencyError(message)
        version = _require_version(name, versions)
        if not constraint.specifier.contains(version, prereleases=True):
            message = f"{name}=={version} does not satisfy constraint {constraint}"
            raise LockConsistencyError(message)


def _inputs_unchanged(record: Mapping[str, object], current: InputSnapshot) -> bool:
    """Reject changed selections and check whether all inputs match."""
    if any(project.get("dynamic") for project in current["local"].values()):
        message = "dynamic local metadata requires a lock update"
        raise LockConsistencyError(message)
    if record["all-inputs-sha256"] == validation_digest(current):
        return True
    if record["selection-inputs-sha256"] != selection_inputs_digest(current):
        message = "dependency selections or policy changed; update the lock"
        raise LockConsistencyError(message)
    return False


def _check_saved_inputs(  # noqa: PLR0913 - explicit saved-lock input and selector keywords
    record: Mapping[str, object],
    lock: Pylock | NativeSolution,
    path: Path,
    current: InputSnapshot,
    inputs: ResolveInputs,
    targets: Sequence[ResolveTarget],
    *,
    groups: Sequence[str],
    extras: Sequence[str],
    build_requirements: bool,
    input_format: InputFormat,
    project_input: PreparedProjectInput | None = None,
) -> None:
    """Check input fingerprints and validate changed bounds against the saved pins."""
    if _inputs_unchanged(record, current):
        return

    local = _current_local_metadata(current, inputs)
    plan = plan_project_inputs(
        path,
        inputs,
        targets,
        groups=groups,
        extras=extras,
        build_requirements=build_requirements,
        input_format=input_format,
        project_input=project_input,
    )
    constraints = [parse_requirement(text) for text in current["constraints"]]
    local_requirements = [
        requirement
        for metadata in local.values()
        for requirement in metadata.requires_dist
    ]
    for fork in plan.forks:
        selected_extras, selected_groups = _fork_selections(
            fork, plan.inputs.base_group
        )
        for target in targets:
            for sliced in _check_target_slices(
                lock, target, [*fork.requirements, *constraints, *local_requirements]
            ):
                if isinstance(lock, Pylock):
                    wheels = (
                        wheel
                        for package in lock.packages
                        for wheel in package.wheels or ()
                    )
                    selected = lock.select(
                        environment=marker_environment(sliced.marker_env),
                        tags=sliced.tags.ordered_for_wheels(wheels),
                        extras=selected_extras,
                        dependency_groups=selected_groups,
                    )
                    versions = {str(pkg.name): pkg.version for pkg, _ in selected}
                else:
                    versions = lock.fixed_versions(sliced, fork.selection)
                _check_fixed_solution(
                    versions,
                    local,
                    fork.requirements,
                    constraints,
                    current["excluded"],
                    sliced.marker_env,
                    include_excluded_members=not build_requirements,
                )


def _read_native(
    document: Mapping[str, object],
    format_name: str,
    path: Path,
    input_format: InputFormat,
    project_input: PreparedProjectInput | None,
    *,
    import_tool_settings: bool,
) -> NativeSolution:
    """Check the native consumer's project identity before considering saved pins."""
    from .native.identity import native_project_identity  # noqa: PLC0415 - native files only
    from .native.saved import NativeSolution  # noqa: PLC0415 - native files only

    lock = NativeSolution(document, format_name)
    project = read_input_document(
        path,
        input_format=input_format,
        project_input=project_input if format_name == "uv" else None,
    )
    if lock.project_identity != native_project_identity(
        format_name, project, import_tool_settings=import_tool_settings
    ):
        msg = "the project inputs recorded in the native lock changed; update the lock"
        raise LockConsistencyError(msg)

    return lock


def check_saved_lock(  # noqa: PLR0913 - public keyword API for independent lock inputs and selections
    lockfile: Path,
    path: Path,
    current: InputSnapshot,
    inputs: ResolveInputs,
    targets: Sequence[ResolveTarget],
    *,
    groups: Sequence[str] = (),
    extras: Sequence[str] = (),
    build_requirements: bool = False,
    input_format: InputFormat = InputFormat.PROJECT,
    project_input: PreparedProjectInput | None = None,
    native_format: str | None = None,
    import_tool_settings: bool = False,
) -> None:
    """Validate saved pins without version discovery or a resolver transport."""
    if not lockfile.exists():
        message = f"no lockfile at {lockfile} to check"
        raise LockConsistencyError(message)
    document = toml_io.load_path(lockfile)
    try:
        lock: Pylock | NativeSolution
        if native_format is None:
            lock = Pylock.from_dict(document)
            record = _record(document)
            _check_local_artifacts(lock, lockfile.resolve().parent)
        else:
            lock = _read_native(
                document,
                native_format,
                path,
                input_format,
                project_input,
                import_tool_settings=import_tool_settings,
            )
            record = lock.validation
            lock.verify_files(lockfile.resolve().parent)

        _check_saved_inputs(
            record,
            lock,
            path,
            current,
            inputs,
            targets,
            groups=groups,
            extras=extras,
            build_requirements=build_requirements,
            input_format=input_format,
            project_input=project_input,
        )
    except (
        PylockValidationError,
        PylockSelectError,
        KeyError,
        IndexError,
        TypeError,
        RecursionError,
    ) as exc:
        message = f"cannot verify saved lock: {exc}"
        raise LockConsistencyError(message) from exc


def _http_url(url: str | None) -> bool:
    """Limit source identity checks to remote index artifacts."""
    return url is not None and urlsplit(url).scheme in {"http", "https"}


def _reuse_inputs_supported(current: InputSnapshot, inputs: ResolveInputs) -> bool:
    """Refuse mutable/file sources outside the saved-checker's reuse domain."""
    if (
        inputs.local_sources
        or inputs.vcs_sources
        or inputs.archive_sources
        or current["local"]
    ):
        return False
    if any(not _http_url(index.url) for index in inputs.indexes):
        return False

    # Direct URLs lack the index artifact identities required for reuse.
    requirements = [*current["constraints"]]
    for group in current["roots"].values():
        requirements.extend(group)

    if any(parse_requirement(text).url is not None for text in requirements):
        return False

    return not any(
        requirement.url is not None
        for override in inputs.package_overrides
        for requirement in override.dependencies or ()
    )


def _reuse_artifacts_supported(lock: Pylock) -> bool:
    """Do not reuse validation records whose file identities may be lossy."""
    for package in lock.packages:
        if (
            package.directory is not None
            or package.vcs is not None
            or package.archive is not None
        ):
            return False

        if any(
            wheel.path is not None or not _http_url(wheel.url)
            for wheel in package.wheels or ()
        ):
            return False

        sdist = package.sdist
        if sdist is not None and (sdist.path is not None or not _http_url(sdist.url)):
            return False

    return True


def can_reuse_saved_lock(  # noqa: PLR0913 - mirror the saved checker inputs and selection keywords
    lockfile: Path,
    path: Path,
    current: InputSnapshot,
    inputs: ResolveInputs,
    targets: Sequence[ResolveTarget],
    *,
    groups: Sequence[str] = (),
    extras: Sequence[str] = (),
    build_requirements: bool = False,
    input_format: InputFormat = InputFormat.PROJECT,
    project_input: PreparedProjectInput | None = None,
    native_format: str | None = None,
    import_tool_settings: bool = False,
    document_cache: toml_io.ReadCache | None = None,
) -> bool:
    """Check a saved solution without remote discovery or changing its file."""
    try:
        if not _reuse_inputs_supported(current, inputs):
            return False

        document = toml_io.load_path(lockfile, cache=document_cache)
        saved: Pylock | NativeSolution
        if native_format is None:
            saved = Pylock.from_dict(document)
            record = _record(document)
            if not _reuse_artifacts_supported(saved):
                return False
        else:
            saved = _read_native(
                document,
                native_format,
                path,
                input_format,
                project_input,
                import_tool_settings=import_tool_settings,
            )
            record = saved.validation
            if not saved.reusable:
                return False

        _check_saved_inputs(
            record,
            saved,
            path,
            current,
            inputs,
            targets,
            groups=groups,
            extras=extras,
            build_requirements=build_requirements,
            input_format=input_format,
            project_input=project_input,
        )
    except (
        OSError,
        ValueError,
        LookupError,
        TypeError,
        RecursionError,
        PylockSelectError,
        PylockValidationError,
    ):
        return False

    return True


def can_reuse_pylock_document(
    document: Mapping[str, object],
    current: InputSnapshot,
    inputs: ResolveInputs,
) -> bool:
    """Check a registry-only PEP 751 document against unchanged inputs."""
    try:
        if not _reuse_inputs_supported(current, inputs):
            return False

        record = _record(document)
        return record["all-inputs-sha256"] == validation_digest(
            current
        ) and _reuse_artifacts_supported(Pylock.from_dict(document))
    except (
        OSError,
        ValueError,
        LookupError,
        TypeError,
        RecursionError,
        PylockSelectError,
        PylockValidationError,
    ):
        return False
