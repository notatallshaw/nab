"""Produce Poetry's project lock from a finished resolution."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

from packaging.markers import Marker

from nab_candidates.records import replace_record
from nab_index.file_urls import is_file_url, parse_file_url
from nab_markersets.markersets import MarkerSet, intersect_markers, union_markers
from nab_provider.requirements.expand import expand_extra_requirements
from nab_provider.targets.markers import intractable_as_error

from ...paths import relative_lock_path
from ...project_input.pyproject import project_name, project_optional_dependencies
from .._emission.markers import finalize_marker
from ..errors import LockValidationError
from .common import (
    configuration_table,
    distribution_files,
    file_digest,
    install_contexts,
    project_content_hash,
    tool_configuration,
)
from .projection import project_packages
from .saved import write_native_document

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path
    from typing import TypedDict

    from packaging.pylock import Package
    from typing_extensions import NotRequired

    from ..model import LockInput
    from .projection import ProjectedPackage

    class _PoetrySource(TypedDict):
        files: list[dict[str, str]]
        develop: NotRequired[bool]
        source: NotRequired[Mapping[str, str | None]]


def poetry_content_hash(
    document: Mapping[str, object], *, import_tool_settings: bool = False
) -> str:
    """Compute Poetry's freshness hash, including legacy Poetry declarations."""
    project = configuration_table(document.get("project", {}), "[project]")
    relevant = {
        key: project[key]
        for key in ("requires-python", "dependencies", "optional-dependencies")
        if key in project
    }
    groups = document.get("dependency-groups", {})

    poetry = tool_configuration(document, "poetry") if import_tool_settings else {}
    legacy = ("dependencies", "source", "extras", "dev-dependencies")
    settings = {key: poetry[key] for key in (*legacy, "group") if key in poetry}

    # Poetry hashes legacy-only dependencies without a containing tool.poetry table.
    if relevant or groups:
        content: dict[str, object] = {"tool": {"poetry": settings}}
        if relevant:
            content["project"] = relevant
        if groups:
            content["dependency-groups"] = groups
    else:
        content = {**dict.fromkeys(legacy), **settings}

    return project_content_hash(content, "Poetry")


def _source(
    package: Package, repositories: Mapping[str, str], lock_dir: Path
) -> _PoetrySource:
    """Select the source that Poetry's installer will open for this release."""
    fields: _PoetrySource
    if package.directory is not None:
        directory = package.directory
        source = {"type": "directory", "url": directory.path}
        fields = {"develop": bool(directory.editable), "files": []}
        subdirectory = directory.subdirectory
    elif package.vcs is not None:
        vcs = package.vcs
        if vcs.type != "git":
            msg = (
                f"Poetry cannot install {package.name} from {vcs.type}. "
                "Use --format pdm or a Git source."
            )
            raise LockValidationError(msg)
        if vcs.url is None or vcs.url == "":
            msg = f"Poetry needs a Git repository URL for {package.name}"
            raise LockValidationError(msg)

        source = {
            "type": "git",
            "url": vcs.url,
            "reference": vcs.requested_revision or vcs.commit_id,
            "resolved_reference": vcs.commit_id,
        }
        fields = {"files": []}
        subdirectory = vcs.subdirectory
    elif package.archive is not None:
        archive = package.archive
        if (
            archive.subdirectory is not None
            and PurePosixPath(archive.subdirectory).parts
        ):
            msg = (
                f"Poetry builds {package.name} from the archive root and cannot select "
                f"archive subdirectory {archive.subdirectory!r}. Use --format pdm "
                "or publish an archive rooted at the package."
            )
            raise LockValidationError(msg)

        url = archive.url or ""
        filename = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
        if is_file_url(url):
            path = relative_lock_path(parse_file_url(url), lock_dir)
            source = {"type": "file", "url": path}
        else:
            source = {"type": "url", "url": url}

        return {
            "source": source,
            "files": [
                {"file": filename, "hash": file_digest(filename, archive.hashes)}
            ],
        }
    else:
        return _registry_source(package, repositories)

    if subdirectory is not None:
        source["subdirectory"] = subdirectory

    fields["source"] = source
    return fields


def _registry_source(
    package: Package, repositories: Mapping[str, str]
) -> _PoetrySource:
    """Select the configured Poetry repository or the only available artifact."""
    artifacts = list(distribution_files(package))
    result: _PoetrySource = {
        "files": [
            {
                "file": artifact.filename,
                "hash": file_digest(artifact.filename, artifact.hashes),
            }
            for artifact in artifacts
        ]
    }

    index = (package.index or "").rstrip("/")
    if index in repositories:
        result["source"] = {
            "type": "legacy",
            "url": index,
            "reference": repositories[index],
        }
    elif index != "https://pypi.org/simple":
        if len(artifacts) != 1:
            msg = (
                f"declare {index!r} in tool.poetry.source for {package.name} "
                "and enable import-poetry-settings"
            )
            raise LockValidationError(msg)

        # A single artifact can be installed without a named Poetry repository.
        artifact = artifacts[0]
        result["source"] = (
            {"type": "file", "url": artifact.path}
            if artifact.path is not None
            else {"type": "url", "url": artifact.url}
        )
    return result


def _selection(
    package: ProjectedPackage,
    groups: tuple[str, ...],
    extras: tuple[str, ...],
    coverage: Marker | None,
) -> dict[str, bool | list[str] | dict[str, str]]:
    """Translate the package's reachability into one marker per Poetry group."""
    markers: dict[str, list[Marker | None]] = {}
    optional = True
    for kind, name, condition in install_contexts(
        package.marker, base=groups[0], groups=groups, extras=extras
    ):
        marker = Marker(condition) if condition is not None else None
        # Poetry represents project extras as markers within its main group.
        if kind == "extra":
            group = "main"
            marker = intersect_markers(marker, f'extra == "{name}"')
        else:
            optional = False
            group = name

        markers.setdefault(group, []).append(marker)

    conditions = {}
    for group, alternatives in markers.items():
        marker = union_markers(alternatives)
        if coverage is not None:
            marker = intersect_markers(marker, coverage)
        if marker is not None:
            conditions[group] = str(marker)

    result: dict[str, bool | list[str] | dict[str, str]] = {
        "optional": optional,
        "groups": sorted(markers),
    }
    if conditions:
        result["markers"] = conditions
    return result


def _repositories(document: Mapping[str, object]) -> dict[str, str]:
    """Read named repositories that supply an explicit index URL."""
    sources = tool_configuration(document, "poetry").get("source", [])
    if not isinstance(sources, list):
        msg = "tool.poetry.source must be an array"
        raise LockValidationError(msg)

    repositories: dict[str, str] = {}
    for number, value in enumerate(sources, start=1):
        where = f"tool.poetry.source[{number}]"
        source = configuration_table(value, where)
        if "url" not in source:
            continue

        url, name = source["url"], source.get("name")
        if not isinstance(url, str) or not isinstance(name, str):
            msg = f"{where} needs a string name and URL"
            raise LockValidationError(msg)

        repositories[url.rstrip("/")] = name

    return repositories


def write_poetry_lock(
    lock_input: LockInput,
    document: Mapping[str, object],
    *,
    project_dir: Path,
    output_path: Path | None = None,
    reproduce: bool = False,
    import_tool_settings: bool = False,
) -> str:
    """Write Poetry 2.1 installation groups, source references and input hash."""
    base = lock_input.base_group or "main"
    groups = tuple(dict.fromkeys((base, *lock_input.active_groups)))

    repositories = _repositories(document) if import_tool_settings else {}

    directory = output_path.parent if output_path else project_dir
    packages = project_packages(replace_record(lock_input, base_group=base), directory)

    # Poetry has no lock-wide environment filter. Compact coverage once, then
    # conjoin it with each group's marker without analyzing the combined formula.
    coverage = (
        finalize_marker(union_markers(lock_input.environments), MarkerSet.full())
        if lock_input.environments
        else None
    )
    rows = []
    with intractable_as_error():
        for package in packages:
            row = {
                "name": package.name,
                "version": str(package.version),
                "description": "",
                "python-versions": str(package.source.requires_python or "*"),
                **_selection(package, groups, lock_input.extras, coverage),
                **_source(package.source, repositories, directory),
            }
            if package.source.dependencies is not None:
                row["dependencies"] = {
                    dep["name"]: "*" for dep in package.source.dependencies
                }
            rows.append(row)

    content_hash = poetry_content_hash(
        document, import_tool_settings=import_tool_settings
    )
    data: dict[str, object] = {
        "package": rows,
        "metadata": {
            "lock-version": "2.1",
            "python-versions": lock_input.requires_python or "*",
            "content-hash": content_hash,
        },
    }

    if lock_input.extras:
        optional = project_optional_dependencies(document)
        name = project_name(document)
        # Poetry validates requested extras against the names in this table.
        extra_roots = {}
        for extra in lock_input.extras:
            requirements = expand_extra_requirements(optional, name, [extra])
            extra_roots[extra] = sorted(
                {requirement.name for requirement in requirements}
            )
        data["extras"] = extra_roots

    return write_native_document(
        data,
        lock_input,
        format_name="poetry",
        project_identity=content_hash,
        output_path=output_path,
        reproduce=reproduce,
    )
