"""Render the project graph consumed by uv sync and uv run."""

from __future__ import annotations

from collections import defaultdict
from functools import reduce
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlencode, urlsplit

from packaging.markers import Marker
from packaging.utils import canonicalize_name
from packaging.version import Version

from nab_index.file_urls import is_file_url, parse_file_url
from nab_markersets.markersets import (
    DecisionStore,
    MarkerSet,
    intersect_markers,
    union_markers,
)
from nab_provider.requirements.expand import (
    expand_extra_requirements,
    iter_group_requirements,
)

from ... import toml_io
from ...conflicts import ConflictPolicy
from ...paths import relative_lock_path
from ...project_input.document import InputFormat, read_input_document
from ...project_input.pyproject import (
    build_system_requires,
    dependency_groups,
    expand_group_extras,
    project_dependencies,
    project_name,
    project_optional_dependencies,
)
from ...project_input.workspace import workspace_document
from .._emission.markers import finalize_marker
from ..errors import LockValidationError
from ..model import drop_workspace_pins
from .common import file_digest
from .projection import project_packages
from .saved import uv_project_identity, write_native_document

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from packaging.pylock import Package, PackageArchive, PackageSdist, PackageWheel
    from packaging.requirements import Requirement
    from typing_extensions import NotRequired, Required, TypedDict

    from nab_provider.sources.model import LocalSource

    from ..model import LockInput, TargetLock
    from .projection import ProjectedPackage

    _UvArtifact = dict[str, str | int | None]

    class _UvRequirement(TypedDict, total=False, closed=True):
        name: Required[str]
        specifier: str
        path: str
        url: str
        extras: list[str]
        marker: str
        editable: str
        virtual: str

    class _UvReference(TypedDict, total=False, closed=True):
        name: Required[str]
        version: str
        source: dict[str, str]
        extra: list[str]
        marker: str

    _UvMetadata = TypedDict(
        "_UvMetadata",
        {
            "requires-dist": list[_UvRequirement],
            "provides-extras": list[str],
            "requires-dev": dict[str, list[_UvRequirement]],
        },
        total=False,
        closed=True,
    )

    class _UvFiles(TypedDict):
        source: dict[str, str]
        sdist: NotRequired[_UvArtifact]
        wheels: NotRequired[list[_UvArtifact]]

    class _UvDistribution(_UvFiles, closed=True): ...

    _UvPackageOptions = TypedDict(
        "_UvPackageOptions",
        {
            "dependencies": list[_UvReference],
            "optional-dependencies": dict[str, list[_UvReference]],
            "dev-dependencies": dict[str, list[_UvReference]],
            "resolution-markers": list[str],
            "metadata": _UvMetadata,
        },
        total=False,
    )

    class _UvPackage(_UvFiles, _UvPackageOptions, closed=True):
        name: str
        version: str


def _uv_package_setting(document: Mapping[str, object], path: Path) -> bool | None:
    """Return an explicit package choice from one uv project declaration."""
    tool = document.get("tool", {})
    settings: object = tool.get("uv", {}) if isinstance(tool, dict) else {}
    if not isinstance(settings, dict):
        msg = f"{path}: [tool.uv] must be a table"
        raise LockValidationError(msg)

    package = settings.get("package")
    if package is not None and not isinstance(package, bool):
        msg = f"{path}: tool.uv.package must be a boolean"
        raise LockValidationError(msg)

    return package


def read_uv_packages(
    path: Path,
    local_sources: Sequence[LocalSource],
    *,
    input_format: InputFormat = InputFormat.PROJECT,
) -> dict[str, bool]:
    """Import uv's package choices for the root and configured local sources."""
    root = read_input_document(path, input_format=input_format)
    root_path = path.resolve()
    packages: dict[str, bool] = {}
    for source in local_sources:
        directory = Path(source.path)
        if source.subdirectory is not None:
            directory /= source.subdirectory

        member_path = directory / "pyproject.toml"
        if member_path.resolve() == root_path:
            member = root
        else:
            try:
                member = toml_io.load_path(member_path)
            except FileNotFoundError:
                continue
        if (setting := _uv_package_setting(member, member_path)) is not None:
            packages[canonicalize_name(source.name)] = setting

    name = project_name(root)
    if name and (setting := _uv_package_setting(root, path)) is not None:
        packages[canonicalize_name(name)] = setting
    return packages


def _artifact(
    file: PackageWheel | PackageSdist, directory: Path, registry_path: Path | None
) -> _UvArtifact:
    """Preserve the artifact location relative to its serving index."""
    data: _UvArtifact
    if file.path is None:
        data = {"url": file.url}
    elif registry_path is not None:
        data = {"path": relative_lock_path(directory / file.path, registry_path)}
    else:
        data = {"url": (directory / file.path).resolve().as_uri()}

    data["hash"] = file_digest(file.filename, file.hashes)
    if file.size is not None:
        data["size"] = file.size
    if file.upload_time is not None:
        data["upload-time"] = file.upload_time.isoformat().removesuffix("+00:00") + "Z"
    return data


def _distribution(
    package: Package, directory: Path, *, package_setting: bool | None
) -> _UvDistribution:
    """Encode the resolved source and the files available from that source."""
    if package.directory:
        local = package.directory
        path = Path(local.path)
        if local.subdirectory is not None:
            path /= local.subdirectory
        kind = "editable" if local.editable is True else "directory"
        if package_setting is not None:
            kind = "editable" if package_setting else "virtual"
        return {"source": {kind: path.as_posix()}}

    if package.vcs:
        vcs = package.vcs
        if vcs.type != "git":
            msg = (
                f"uv cannot install {package.name} from {vcs.type}. "
                "Use --format pdm or a Git source."
            )
            raise LockValidationError(msg)

        # uv stores the requested revision in the query and the commit in the fragment.
        parameters = {}
        if vcs.requested_revision is not None:
            parameters["rev"] = vcs.requested_revision
        if vcs.subdirectory is not None:
            parameters["subdirectory"] = vcs.subdirectory

        parsed = urlsplit(vcs.url or "")
        query = "&".join(filter(None, (parsed.query, urlencode(parameters))))
        return {
            "source": {
                "git": parsed._replace(query=query, fragment=vcs.commit_id).geturl()
            }
        }

    if package.archive:
        return _archive(package.archive, package.name, directory)

    return _registry(package, directory)


def _archive(archive: PackageArchive, name: str, directory: Path) -> _UvDistribution:
    """Uv locates path archives at their source, and registry files at their index."""
    url = archive.url or ""
    filename = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    artifact: _UvArtifact = {"hash": file_digest(name, archive.hashes)}
    if is_file_url(url):
        if archive.subdirectory is not None and Path(archive.subdirectory).parts:
            msg = (
                f"uv builds {name} from the archive root for a path source and cannot "
                f"select local archive subdirectory {archive.subdirectory!r}. "
                "Serve the archive over HTTPS or use --format pdm."
            )
            raise LockValidationError(msg)

        source = {"path": relative_lock_path(parse_file_url(url), directory)}
        artifact["filename"] = filename
    else:
        source = {"url": url}
        artifact["url"] = url
        if archive.subdirectory is not None:
            source["subdirectory"] = archive.subdirectory

    if filename.endswith(".whl"):
        return {"source": source, "wheels": [artifact]}

    return {"source": source, "sdist": artifact}


def _registry(package: Package, directory: Path) -> _UvDistribution:
    """Store wheel and sdist paths relative to the index that serves them."""
    index = package.index or ""
    registry_path = parse_file_url(index) if is_file_url(index) else None
    registry = (
        relative_lock_path(registry_path, directory)
        if registry_path is not None
        else index.rstrip("/")
    )

    data: _UvDistribution = {"source": {"registry": registry}}
    if package.sdist:
        data["sdist"] = _artifact(package.sdist, directory, registry_path)
    if package.wheels is not None:
        data["wheels"] = [
            _artifact(wheel, directory, registry_path) for wheel in package.wheels
        ]
    return data


def _requirement(req: Requirement) -> _UvRequirement:
    """Record the root input uv compares with the manifest during a lock check."""
    data: _UvRequirement = {"name": canonicalize_name(req.name)}
    if req.specifier:
        data["specifier"] = str(req.specifier)
    if req.url is not None:
        if is_file_url(req.url):
            data["path"] = parse_file_url(req.url).as_posix()
        else:
            data["url"] = req.url

    if req.extras:
        data["extras"] = sorted(req.extras)
    if req.marker:
        data["marker"] = str(req.marker)
    return data


def _requests(
    target: TargetLock, parent: str
) -> Iterator[tuple[str, tuple[str, ...], tuple[str, ...]]]:
    """Yield child names, requested child extras and activating parent extras."""
    by_parent = target.dependency_requirements
    declarations = by_parent.get(parent) if by_parent is not None else None

    # The package graph omits self edges. A request such as pkg[all] can
    # activate pkg[test], including dependencies reachable only through test.
    for record in target.self_extra_requirements.get(parent, ()):
        yield parent, record.dependency_extras, record.required_for_parent_extras

    for child in target.dependencies.get(parent, ()):
        records = declarations.get(child, ()) if declarations is not None else ()
        if not records:
            yield child, (), ()
        for record in records:
            yield child, record.dependency_extras, record.required_for_parent_extras


class _PackageGraph:
    """Index each resolved row by target, retaining distinct sources of one name."""

    def __init__(
        self, lock: LockInput, directory: Path, project: str, excluded: frozenset[str]
    ) -> None:
        self.excluded = excluded
        self.regions: dict[frozenset[str], Marker | None] = {}
        self.lock = lock
        self.project = project

        self.packages = project_packages(lock, directory)
        self.marker_scope: MarkerSet | None = None
        self.marker_decisions = DecisionStore()
        # uv's synthetic extra markers can be true for several conflict members.
        if lock.environments and not any(
            t.target.selection for t in lock.targets.values()
        ):
            self.marker_scope = reduce(
                MarkerSet.union,
                map(MarkerSet.from_marker, lock.environments),
                MarkerSet.empty(),
            )

        self.rows: list[_UvPackage] = [
            {
                "name": p.name,
                "version": str(p.version),
                **_distribution(
                    p.source, directory, package_setting=lock.uv_packages.get(p.name)
                ),
            }
            for p in self.packages
        ]

        # A name can resolve to a different source or version on each target.
        self.workspace_sources: dict[str, dict[str, str]] = {}
        self.by_target: dict[tuple[str, str], int] = {}
        self.by_name: dict[str, list[int]] = defaultdict(list)
        for i, package in enumerate(self.packages):
            self.by_name[package.name].append(i)
            if (
                lock.workspace_version_overrides
                and package.name in lock.workspace_version_overrides
            ):
                source = self.rows[i]["source"]
                if "editable" in source or "virtual" in source:
                    self.workspace_sources[package.name] = source
            for label in package.labels:
                self.by_target[label, package.name] = i

    def root_declaration(self, req: Requirement) -> _UvRequirement:
        """Record the editable source for a substituted workspace requirement."""
        data = _requirement(req)
        name = data["name"]
        source = self.workspace_sources.get(name)
        if (
            source is not None
            and name not in self.excluded
            and not (req.url or req.specifier)
        ):
            if "editable" in source:
                data["editable"] = source["editable"]
            if "virtual" in source:
                data["virtual"] = source["virtual"]
        return data

    def reference(
        self, index: int, extras: tuple[str, ...], marker: Marker | None
    ) -> _UvReference:
        """Qualify references only when the name identifies more than one row."""
        row = self.rows[index]
        ref: _UvReference = {"name": row["name"]}
        if len(self.by_name[row["name"]]) > 1:
            ref["version"] = row["version"]
            ref["source"] = row["source"]

        if extras:
            ref["extra"] = list(extras)
        if marker is not None:
            ref["marker"] = str(marker)
        return ref

    def target_marker(self, label: str) -> Marker:
        """Include the uv conflict member when two forks share a platform."""
        target = self.lock.targets[label].target
        declarations = self.lock.target_environments
        if declarations is not None and label in declarations:
            text = declarations[label]
        else:
            text = target.environment_marker_string

        marker = Marker(text)

        # uv encodes a selected conflict member in the extra marker variable.
        for kind, member in target.selection:
            token = f"{kind}-{len(self.project)}-{self.project}-{member}"
            marker = intersect_markers(marker, Marker(f'extra == "{token}"'))
        return marker

    def environment(self, labels: set[str], all_labels: set[str]) -> Marker | None:
        """Choose the resolved environments in which an edge is traversable."""
        if labels == all_labels:
            return None

        key = frozenset(labels)
        if key in self.regions:
            return self.regions[key]

        marker: Marker | None = union_markers(
            self.target_marker(label) for label in labels
        )
        # uv checks supported-markers before evaluating dependency edges.
        if self.marker_scope is not None:
            marker = finalize_marker(
                marker, self.marker_scope, store=self.marker_decisions
            )

        self.regions[key] = marker
        return marker

    def endpoints(
        self, label: str, child: str, extras: tuple[str, ...]
    ) -> Iterator[tuple[int, tuple[str, ...]]]:
        """Follow omitted members until an edge reaches an installed distribution."""
        if child not in self.excluded:
            yield self.by_target[label, child], extras
            return

        # A workspace cycle can revisit a member with a different requested extra.
        pending = [(child, extras)]
        seen: set[tuple[str, tuple[str, ...]]] = set()
        target = self.lock.targets[label]
        while pending:
            name, requested = pending.pop()
            if (name, requested) in seen:
                continue

            seen.add((name, requested))

            if name not in self.excluded:
                yield self.by_target[label, name], requested
                continue

            # Only forward edges enabled by the incoming request.
            for dependency, dep_extras, parent_extras in _requests(target, name):
                if not parent_extras or not set(parent_extras).isdisjoint(requested):
                    pending.append((dependency, dep_extras))

    def attach_edges(self, parent: ProjectedPackage, row: _UvPackage) -> None:
        """Collect the dependency edges active in each target and parent extra."""
        by_extra: dict[str, dict[tuple[int, tuple[str, ...]], set[str]]] = defaultdict(
            lambda: defaultdict(set)
        )
        # Group identical edges before constructing their environment marker.
        for label in parent.labels:
            for name, requested, parent_extras in _requests(
                self.lock.targets[label], parent.name
            ):
                for key in self.endpoints(label, name, requested):
                    for extra in parent_extras or ("",):
                        by_extra[extra][key].add(label)

        all_labels = set(parent.labels)
        for extra, edges in sorted(by_extra.items()):
            refs = [
                self.reference(i, requested, self.environment(labels, all_labels))
                for (i, requested), labels in sorted(edges.items())
            ]
            if extra:
                row.setdefault("optional-dependencies", {})[extra] = refs
            else:
                row["dependencies"] = refs

    def _root_choices(
        self, requirement: Requirement
    ) -> dict[tuple[int, tuple[str, ...]], set[str]]:
        """Find the installed endpoints of a project requirement in each target."""
        choices: dict[tuple[int, tuple[str, ...]], set[str]] = defaultdict(set)
        requested = tuple(sorted(requirement.extras))
        for index in self.by_name.get(canonicalize_name(requirement.name), ()):
            package = self.packages[index]
            if not requirement.specifier.contains(package.version, prereleases=True):
                continue

            if package.name not in self.excluded:
                choices[index, requested].update(package.labels)
                continue

            for label in package.labels:
                for key in self.endpoints(label, package.name, requested):
                    choices[key].add(label)
        return choices

    def root_edges(self, requirements: Sequence[Requirement]) -> list[_UvReference]:
        guards: dict[tuple[int, tuple[str, ...]], set[Marker | None]] = defaultdict(set)
        all_labels = set(self.lock.targets)
        for requirement in requirements:
            for key, labels in self._root_choices(requirement).items():
                guard = self.environment(labels, all_labels)
                if requirement.marker:
                    guard = intersect_markers(guard, requirement.marker)
                guards[key].add(guard)

        # Several workspace paths can lead to the same installed dependency.
        # uv needs a single edge even if it simplifies two guards to the same marker.
        return [
            self.reference(i, extras, union_markers(markers))
            for (i, extras), markers in guards.items()
        ]

    def locked_rows(self) -> list[_UvPackage]:
        """Emit resolved packages with their install edges and fork markers."""
        retained = []
        for package, row in zip(self.packages, self.rows, strict=True):
            if package.name in self.excluded:
                continue

            self.attach_edges(package, row)
            if len(self.by_name[package.name]) > 1:
                row["resolution-markers"] = sorted(
                    {str(self.target_marker(label)) for label in package.labels}
                )
            retained.append(row)
        return retained


def _group_inputs(
    lock: LockInput, document: Mapping[str, object], main: Sequence[Requirement]
) -> dict[str, list[Requirement]]:
    """Collect named groups, including configured runtime and build roots."""
    groups = dependency_groups(document)
    declared = {canonicalize_name(name) for name in groups}
    selected = tuple(
        name for name in lock.active_groups if canonicalize_name(name) in declared
    )

    result = dict(iter_group_requirements(groups, selected))
    if lock.base_group is not None:
        result[lock.base_group] = list(main)
    if lock.build_group is not None:
        result[lock.build_group] = build_system_requires(
            document, Path("pyproject.toml")
        )
    return result


def _root_source(
    document: Mapping[str, object], *, package: bool | None, path: str = "."
) -> dict[str, str]:
    """Use Nab's override when set, or infer the root type from the build system."""
    if package is None:
        package = "build-system" in document
    return {"editable" if package else "virtual": path}


def _resolved_root(
    graph: _PackageGraph,
    document: Mapping[str, object],
    directory: Path,
    project_dir: Path,
) -> _UvPackage | None:
    """Reuse a resolved pin for this checkout when uv also needs it as a root."""
    indices = graph.by_name.get(graph.project)
    if not indices or graph.project in graph.excluded:
        return None

    # uv finds the project root by name, even when dependency edges have sources.
    if len(indices) == 1:
        row = graph.rows[indices[0]]
        source = row["source"]
        path = (
            source.get("editable") or source.get("directory") or source.get("virtual")
        )
        if path is not None and (directory / path).resolve() == project_dir.resolve():
            row["source"] = _root_source(
                document, package=graph.lock.uv_packages.get(graph.project), path=path
            )
            return row

    msg = (
        "uv cannot lock the project and a separate package "
        f"both named {graph.project!r}. "
        "Use this checkout as a local source if it satisfies the requirements, "
        "or use a lock format that omits the root project."
    )
    raise LockValidationError(msg)


def _workspace_manifest(
    graph: _PackageGraph, document: Mapping[str, object], directory: Path
) -> dict[str, object]:
    """Use native manifest roots for a workspace without a root project."""
    members = graph.lock.workspace_members
    for name in members:
        indices = graph.by_name.get(name, [])
        if name in graph.excluded or len(indices) != 1:
            msg = f"uv needs exactly one row for workspace member {name!r}"
            raise LockValidationError(msg)

        row = graph.rows[indices[0]]
        source = row["source"]
        path = source.get("editable", source.get("virtual"))
        if path is None:
            msg = f"uv needs a local workspace source for {name!r}"
            raise LockValidationError(msg)

        member = toml_io.load_path(directory / path / "pyproject.toml")
        row["source"] = _root_source(
            member, package=graph.lock.uv_packages.get(name), path=path
        )
        if name in graph.workspace_sources:
            graph.workspace_sources[name] = row["source"]

    manifest: dict[str, object] = {"members": list(members)}
    groups = _group_inputs(graph.lock, document, ())
    if groups:
        manifest["dependency-groups"] = {
            group: [graph.root_declaration(req) for req in requirements]
            for group, requirements in groups.items()
        }
    if graph.lock.default_groups:
        manifest["default-groups"] = list(graph.lock.default_groups)
    return manifest


def _root_version(document: Mapping[str, object]) -> str:
    """Read the root package version without changing its recorded text."""
    project = toml_io.require_table(document.get("project", {}), "[project]")
    version = project.get("version", "0")
    if not isinstance(version, str):
        msg = "uv lock requires a string value for project.version"
        raise LockValidationError(msg)

    try:
        Version(version)
    except ValueError as exc:
        msg = f"invalid project.version for uv lock: {version!r}"
        raise LockValidationError(msg) from exc

    return version


def _project_root(
    graph: _PackageGraph,
    document: Mapping[str, object],
    main: Sequence[Requirement],
    root: _UvPackage | None,
) -> _UvPackage:
    """Record runtime, optional and development requirements on the root project."""
    if root is None:
        root = {
            "name": graph.project,
            "version": _root_version(document),
            "source": _root_source(
                document, package=graph.lock.uv_packages.get(graph.project)
            ),
        }
    if graph.lock.base_group is None and (refs := graph.root_edges(main)):
        root.setdefault("dependencies", refs)

    # uv uses declared requirements to check freshness and resolved edges to install.
    metadata: _UvMetadata = {}
    declarations = [graph.root_declaration(req) for req in main]
    optional = project_optional_dependencies(
        document, require_static=bool(graph.lock.extras)
    )
    for extra in graph.lock.extras:
        reqs = expand_extra_requirements(
            optional, graph.project, [extra], bind_extra_markers=True
        )
        root.setdefault("optional-dependencies", {})[extra] = graph.root_edges(reqs)
        for req in reqs:
            value = graph.root_declaration(req)
            marker = intersect_markers(req.marker, Marker(f'extra == "{extra}"'))
            declarations.append({**value, "marker": str(marker)})

    if declarations:
        metadata["requires-dist"] = declarations
    if graph.lock.extras:
        metadata["provides-extras"] = list(graph.lock.extras)

    for group, reqs in _group_inputs(graph.lock, document, main).items():
        group_roots = (
            reqs
            if group in (graph.lock.base_group, graph.lock.build_group)
            else expand_group_extras(reqs, graph.project, optional)
        )
        root.setdefault("dev-dependencies", {})[group] = graph.root_edges(group_roots)
        metadata.setdefault("requires-dev", {})[group] = [
            graph.root_declaration(req) for req in reqs
        ]

    if metadata:
        root["metadata"] = metadata
    return root


def write_uv_lock(
    lock_input: LockInput,
    document: Mapping[str, object],
    *,
    project_dir: Path,
    output_path: Path | None = None,
    reproduce: bool = False,
    script: bool = False,
    build_requirements: bool = False,
    excluded_workspace: frozenset[str] = frozenset(),
) -> str:
    """Write a uv project or script lock with dependency edges and artifact hashes."""
    name = canonicalize_name(project_name(document) or project_dir.resolve().name)
    directory = output_path.parent if output_path else project_dir
    graph = _PackageGraph(lock_input, directory, name, excluded_workspace)

    project = toml_io.require_table(document.get("project", {}), "[project]")
    requires_python = lock_input.requires_python or project.get("requires-python") or ""
    result: dict[str, object] = {
        "version": 1,
        "revision": 5,
        "requires-python": requires_python,
    }
    if lock_input.environments:
        # uv uses resolution markers to carry the matrix into text exports.
        if graph.marker_scope is not None:
            result["resolution-markers"] = [str(union_markers(lock_input.environments))]
        result["supported-markers"] = [
            str(marker) for marker in lock_input.environments
        ]

    # uv can exclude a pair of extras, but a minimum selection permits both.
    conflicts = [
        [
            {"package": name, member.kind.value: member.name}
            for member in conflict.members
        ]
        for conflict in lock_input.conflicts
        if conflict.policy is not ConflictPolicy.AT_LEAST_ONE
    ]
    if conflicts:
        result["conflicts"] = conflicts

    original_document = document
    if graph.workspace_sources and not script:
        document = workspace_document(document, frozenset(graph.workspace_sources))

    workspace_root = (
        not script
        and not build_requirements
        and "project" not in document
        and bool(lock_input.workspace_members)
    )
    if workspace_root:
        result["manifest"] = _workspace_manifest(graph, document, directory)

    project_root = (
        None
        if script or workspace_root
        else _resolved_root(graph, document, directory, project_dir)
    )
    retained = graph.locked_rows()

    # A script has manifest requirements instead of a root distribution.
    if not workspace_root:
        main = (
            build_system_requires(document, project_dir / "pyproject.toml")
            if build_requirements
            else project_dependencies(document)
        )
        if script:
            result["manifest"] = {"requirements": [_requirement(req) for req in main]}
        else:
            root = _project_root(graph, document, main, project_root)
            if project_root is None:
                retained.append(root)

    result["package"] = sorted(retained, key=lambda row: (row["name"], row["version"]))
    return write_native_document(
        result,
        drop_workspace_pins(lock_input, excluded_workspace),
        format_name="uv",
        project_identity=uv_project_identity(original_document),
        output_path=output_path,
        reproduce=reproduce,
    )
