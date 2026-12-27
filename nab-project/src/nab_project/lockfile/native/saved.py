"""Saved selection and local artifact evidence for native project locks."""

from __future__ import annotations

__lazy_modules__ = ("hashlib", "nab_index.digest", "nab_project.lockfile.model")

import hashlib
from collections import defaultdict
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import urlsplit

from packaging.markers import Marker
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

from nab_index.atomic import atomic_write_text
from nab_index.digest import is_hex_digest
from nab_index.file_urls import is_file_url, parse_file_url
from nab_provider.index.hashes import ACCEPTED_HASH_ALGORITHMS

from ... import toml_io, toml_writer
from ..._hashes import file_hexdigest
from ...paths import relative_lock_path
from ..errors import LockValidationError
from ..evidence import (
    LockConsistencyError,
    content_digest,
    make_validation_record,
    read_validation_record,
    validation_digest,
)
from ..model import ArchivePin, IndexPin

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Mapping, Sequence
    from typing import TypedDict

    from nab_provider.targets.model import ResolveTarget

    from ..model import LockInput

    class _EncodedTarget(TypedDict):
        environments: list[str]
        selection: tuple[tuple[str, str], ...]
        index: tuple[int, ...]
        archives: tuple[int, ...]
        mutable: tuple[int, ...]

    _EncodedSolution = TypedDict(
        "_EncodedSolution",
        {
            "requires-python": str,
            "targets": list[_EncodedTarget],
            "local-files": dict[str, str],
            "reusable": bool,
        },
    )


class _RowSelection(NamedTuple):
    """Native row numbers selected by a fork, grouped by source mutability."""

    members: tuple[tuple[str, str], ...]
    indices: tuple[int, ...]
    archives: tuple[int, ...]
    mutable: tuple[int, ...]


def _valid_local_digest(algorithm: str, digest: str) -> bool:
    """Check the exact number of hex digits required by the named algorithm."""
    return (
        algorithm in ACCEPTED_HASH_ALGORITHMS
        and len(digest) == 2 * hashlib.new(algorithm).digest_size
        and is_hex_digest(digest)
    )


def _record_local_file(
    files: dict[str, str], name: str, identity: tuple[str, str]
) -> None:
    """Keep one digest per local path, including shared archives."""
    algorithm, digest = identity
    if not _valid_local_digest(algorithm, digest):
        msg = f"invalid {algorithm} digest for local file {name!r}"
        raise LockValidationError(msg)

    saved = f"{algorithm}:{digest}"
    if files.setdefault(name, saved) != saved:
        msg = (
            f"conflicting hashes for local file {name!r}. "
            "Check that every reference uses the same file and hash algorithm."
        )
        raise LockValidationError(msg)


def _saved_artifacts(lock: LockInput, base: Path) -> tuple[dict[str, str], bool]:
    """Retain local file digests and identify locks eligible for remote-index reuse."""
    files: dict[str, str] = {}
    reusable = True
    seen: set[int] = set()

    for target in lock.targets.values():
        for pin in target.pins.values():
            if not isinstance(pin, IndexPin):
                reusable = False
                if isinstance(pin, ArchivePin) and is_file_url(pin.url):
                    name = relative_lock_path(parse_file_url(pin.url), base)
                    _record_local_file(files, name, pin.primary_digest)
                continue

            for artifact in pin.artifacts:
                # Resolved targets can share the same artifact instance.
                if id(artifact) in seen:
                    continue

                seen.add(id(artifact))

                path = artifact.local_path
                if path is None and is_file_url(artifact.url):
                    path = parse_file_url(artifact.url)

                if path is not None:
                    _record_local_file(
                        files, relative_lock_path(path, base), artifact.primary_digest
                    )
                    reusable = False
                elif urlsplit(artifact.url).scheme not in ("https", "http"):
                    reusable = False

    return files, reusable


def _array(value: object, where: str) -> Sequence[object]:
    """Read an array from native TOML data."""
    if not isinstance(value, list):
        message = f"{where} must be an array"
        raise TypeError(message)
    return value


def _text(value: object, where: str) -> str:
    """Read a required string from native TOML data."""
    if not isinstance(value, str):
        message = f"{where} must be a string"
        raise TypeError(message)
    return value


def _package_versions(data: Mapping[str, object]) -> Iterator[tuple[str, Version]]:
    """Read resolved package identities in their recorded row order."""
    for row in _array(data.get("package"), "native lock package"):
        if not isinstance(row, dict):
            message = "native lock package row must be a table"
            raise TypeError(message)

        name, version = row.get("name"), row.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            message = "native lock package rows need a string name and version"
            raise TypeError(message)

        yield name, Version(version)


def _solution(
    lock: LockInput, data: Mapping[str, object], base: Path
) -> _EncodedSolution:
    """Refer to native package rows and retain each distinct selection once."""
    rows = {identity: index for index, identity in enumerate(_package_versions(data))}

    # Multiple environments can share the same native package rows.
    contexts: dict[_RowSelection, set[str]] = defaultdict(set)
    declarations = lock.target_environments or {}

    for label, result in lock.targets.items():
        indices: list[int] = []
        archives: list[int] = []
        mutable: list[int] = []

        for name, pin in result.pins.items():
            index = rows[canonicalize_name(name), Version(pin.version)]
            if isinstance(pin, IndexPin):
                indices.append(index)
            elif isinstance(pin, ArchivePin):
                archives.append(index)
            else:
                mutable.append(index)

        selection = _RowSelection(
            result.target.selection,
            tuple(sorted(indices)),
            tuple(sorted(archives)),
            tuple(sorted(mutable)),
        )
        contexts[selection].add(
            declarations.get(label) or result.target.environment_marker_string
        )

    targets: list[_EncodedTarget] = [
        {
            "environments": sorted(markers),
            "selection": selection.members,
            "index": selection.indices,
            "archives": selection.archives,
            "mutable": selection.mutable,
        }
        for selection, markers in sorted(contexts.items())
    ]

    files, reusable = _saved_artifacts(lock, base)
    return {
        "requires-python": lock.requires_python or "",
        "targets": targets,
        "local-files": files,
        "reusable": reusable,
    }


def uv_project_identity(document: Mapping[str, object]) -> str:
    """Fingerprint the project fields that define the native root and its inputs."""
    project = toml_io.require_table(document.get("project", {}), "[project]")
    keys = (
        "name",
        "version",
        "dynamic",
        "requires-python",
        "dependencies",
        "optional-dependencies",
    )
    root = {key: project[key] for key in keys if key in project}

    return validation_digest(
        {
            "project": root,
            "dependency-groups": document.get("dependency-groups", {}),
            "build-system": document.get("build-system"),
            # Preserve the identity of locks generated without uv settings.
            "uv": {},
        }
    )


def _inline_field(format_name: str, path: tuple[str, ...]) -> bool:
    """Use each lockfile's native layout for compact records within a section."""
    match path:
        case ("package", "files"):
            return format_name in {"pdm", "poetry"}
        case (
            ("package", "source" | "sdist" | "wheels")
            | ("manifest", "requirements")
            | ("package", "metadata", "requires-dist")
            | ("package", "metadata", "requires-dev", _)
            | ("package", "optional-dependencies" | "dev-dependencies", _)
        ):
            return format_name == "uv"
        case _:
            return False


def write_native_document(
    data: dict[str, object],
    lock: LockInput,
    *,
    format_name: str,
    project_identity: str,
    output_path: Path | None,
    reproduce: bool,
) -> str:
    """Bind nab's checks to the native fields the consumer will install."""
    if reproduce:
        if output_path is None:
            msg = "--reproduce requires a lockfile path"
            raise LockValidationError(msg)

        # Compare only fields the native installer reads.
        try:
            committed = toml_io.load_path(output_path)
        except (OSError, ValueError) as exc:
            msg = f"--reproduce: cannot read {output_path}: {exc}"
            raise LockValidationError(msg) from exc

        if content_digest(data) != content_digest(committed):
            msg = f"--reproduce: lockfile {output_path} is out of date"
            raise LockValidationError(msg)

        return ""

    if lock.provenance is not None or lock.validation_inputs is not None:
        producer: dict[str, object] = {}
        if lock.provenance is not None:
            producer.update(lock.provenance.to_block())

        if lock.validation_inputs is not None:
            base = output_path.parent if output_path is not None else Path.cwd()
            solution = _solution(lock, data, base)

            # Bind the native document and its target selections independently.
            record = make_validation_record(data, lock.validation_inputs)
            record.update(
                {
                    "format": format_name,
                    "project": project_identity,
                    "solution-sha256": validation_digest(solution),
                }
            )
            producer.update(validation=record, solution=solution)
        data["tool"] = {"nab": producer}

    text = toml_writer.dumps(data, inline=partial(_inline_field, format_name))
    if output_path is not None:
        atomic_write_text(output_path, text)
    return text


class _SavedTarget(NamedTuple):
    """Environment coverage and the pins recorded for one install selection."""

    markers: tuple[Marker, ...]
    members: frozenset[tuple[str, str]]
    selected: Mapping[str, Version | None]
    preferred: Mapping[str, Version]


def _selected_packages(
    row: Mapping[str, object], field: str, packages: Sequence[tuple[str, Version]]
) -> dict[str, Version]:
    """Resolve one category of package references from a saved target."""
    selected: dict[str, Version] = {}
    where = f"native lock target {field}"
    for index in _array(row.get(field), where):
        if type(index) is not int or index < 0:
            message = f"{where} needs non-negative package indices"
            raise ValueError(message)

        name, version = packages[index]
        selected[name] = version
    return selected


def _members(row: Mapping[str, object]) -> frozenset[tuple[str, str]]:
    """Read the group and extra pairs selecting a conflict fork."""
    members = set()
    where = "native lock target selection"
    for value in _array(row.get("selection"), where):
        kind, name = _array(value, where)
        members.add((_text(kind, where), _text(name, where)))
    return frozenset(members)


class _DecodedSolution(NamedTuple):
    requires_python: SpecifierSet
    reusable: bool
    local_files: dict[str, tuple[str, str]]
    targets: tuple[_SavedTarget, ...]
    known_packages: frozenset[str]


def _local_digest(name: str, value: object) -> tuple[str, str]:
    """Decode the native algorithm and digest before reading any local files."""
    raw = _text(value, f"native lock digest for {name!r}")
    algorithm, _, digest = raw.lower().partition(":")
    if not _valid_local_digest(algorithm, digest):
        msg = f"invalid native lock digest for {name!r}. Regenerate the lock."
        raise LockConsistencyError(msg)

    return algorithm, digest


def decode_native_solution(
    data: Mapping[str, object], evidence: object, exclude: Collection[str] = ()
) -> _DecodedSolution:
    """Decode saved native package selections and artifact evidence."""
    solution = toml_io.require_table(evidence, "native lock solution")
    reusable = solution.get("reusable")
    if type(reusable) is not bool:
        msg = "native lock solution reusable must be a boolean"
        raise TypeError(msg)

    paths = toml_io.require_table(
        solution.get("local-files"), "native lock local-files"
    )
    local_files = {name: _local_digest(name, digest) for name, digest in paths.items()}
    requires_python = SpecifierSet(
        _text(solution.get("requires-python"), "native lock requires-python")
    )
    packages: list[tuple[str, Version]] = [
        (canonicalize_name(name), version) for name, version in _package_versions(data)
    ]

    targets = []
    known: set[str] = set()
    excluded = {canonicalize_name(name) for name in exclude}
    for value in _array(solution.get("targets"), "native lock targets"):
        row = toml_io.require_table(value, "native lock target")
        indexed = _selected_packages(row, "index", packages)
        stable = indexed | _selected_packages(row, "archives", packages)
        known.update(stable)

        # Directory and VCS versions must be checked against current metadata.
        selected: dict[str, Version | None] = dict(stable)
        selected.update(dict.fromkeys(_selected_packages(row, "mutable", packages)))
        markers = _array(row.get("environments"), "native lock environments")
        targets.append(
            _SavedTarget(
                tuple(
                    Marker(_text(m, "native lock environment marker")) for m in markers
                ),
                _members(row),
                selected,
                {k: v for k, v in indexed.items() if k not in excluded},
            )
        )

    return _DecodedSolution(
        requires_python, reusable, local_files, tuple(targets), frozenset(known)
    )


class NativeSolution:
    """Look up resolved versions by environment and conflict selection."""

    def __init__(
        self,
        data: Mapping[str, object],
        format_name: str,
        exclude: Collection[str] = (),
    ) -> None:
        """Load selections and exclude packages supplied by the workspace."""
        producer = toml_io.require_table(
            toml_io.tool_nab_section(data), "native lock [tool.nab]"
        )
        record: Mapping[str, object] = read_validation_record(
            producer.get("validation")
        )
        evidence = producer.get("solution")
        if (
            record["format"] != format_name
            or record["contents-sha256"] != content_digest(data)
            or record["solution-sha256"] != validation_digest(evidence)
        ):
            msg = (
                "native lock contents or saved selections changed; regenerate the lock"
            )
            raise ValueError(msg)

        # Resolve row references only after verifying the saved document.
        solution = decode_native_solution(data, evidence, exclude)
        self.validation = record
        self.project_identity = _text(
            record.get("project"), "native lock project identity"
        )
        self.requires_python = solution.requires_python
        self.reusable = solution.reusable
        self._local_files = solution.local_files
        self.targets = solution.targets
        self.known_packages = solution.known_packages

    def verify_files(self, directory: Path) -> None:
        """Read each mutable artifact and check the digest recorded at lock time."""
        for name, (algorithm, expected) in self._local_files.items():
            if file_hexdigest(directory / name, algorithm) != expected:
                msg = f"local artifact changed: {name}"
                raise LockConsistencyError(msg)

    def _matching(
        self, target: ResolveTarget, members: Collection[tuple[str, str]]
    ) -> list[_SavedTarget]:
        environment = target.marker_env
        return [
            row
            for row in self.targets
            if row.members.issubset(members)
            and any(marker.evaluate(environment) for marker in row.markers)
        ]

    def versions_for(
        self,
        target: ResolveTarget,
        *,
        selection: Collection[tuple[str, str]] | None = None,
        default_groups: Collection[str] | None = None,
    ) -> dict[str, Version]:
        """Return unambiguous index choices for a fresh resolve."""
        members = set(target.selection if selection is None else selection)
        members.update(("group", group) for group in default_groups or ())

        rows = self._matching(target, members)
        return dict(rows[0].preferred) if len(rows) == 1 else {}

    def fixed_versions(
        self, target: ResolveTarget, members: Collection[tuple[str, str]]
    ) -> dict[str, Version | None]:
        """Copy the selected versions for validation of changed requirement bounds."""
        rows = self._matching(target, members)
        if len(rows) != 1:
            msg = f"cannot verify saved pins for {target.label}"
            raise ValueError(msg)

        return dict(rows[0].selected)

    def summary_versions(self) -> dict[str, Version] | None:
        """Summarize packages with stable versions across the whole lock."""
        versions: dict[str, Version] = {}
        for row in self.targets:
            for name, version in row.selected.items():
                if (
                    version is not None
                    and versions.setdefault(name, version) != version
                ):
                    return None
        return versions
