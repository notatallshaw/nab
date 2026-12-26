"""Validate the standard benchmark results used for resuming and comparing runs."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, TypedDict, TypeGuard

from packaging.utils import is_normalized_name
from packaging.version import Version

from .json import valid_wall_time
from .paths import is_portable_path_component

if TYPE_CHECKING:
    from .source import SourceState

MANIFEST_FILENAME = "_standard_manifest.json"
MANIFEST_SCHEMA = 4
_METADATA_FILENAMES = frozenset({MANIFEST_FILENAME, "_provenance.json"})
_MAX_STORAGE_COMPONENT_LENGTH = 255
_RESERVED_RESULT_DIRECTORIES = frozenset({"universal", "universal-selected"})


class StandardContract(TypedDict):
    """Inputs that must match when resuming a standard benchmark."""

    benchmark_schema: int
    commit: str
    mode: str
    strategies: list[str]
    settings: dict[str, object]
    corpus_hash: str
    corpus_files: list[str]
    selected_files: list[str]
    available_logical_keys: list[str]
    selected_logical_keys: list[str]
    unsupported_logical_keys: list[str]
    requires_matching_host_logical_keys: list[str]
    inapplicable_logical_keys: list[str]
    available_execution_keys: list[str]
    selected_execution_keys: list[str]
    unsupported_execution_keys: list[str]


class StandardProgress(TypedDict):
    """Checkout state and completed executions at each manifest write."""

    source_start: SourceState
    source_end: SourceState | None
    completed_logical_keys: list[str]
    completed_execution_keys: list[str]
    file_execution_keys: list[str]
    complete: bool


MANIFEST_FIELDS = (
    StandardContract.__required_keys__ | StandardProgress.__required_keys__
)


def execution_directory(stem: str, strategy: str) -> str:
    """Use the original file stem for the default strategy."""
    return stem if strategy == "highest" else f"{stem}-{strategy}"


def valid_result_stem(value: str) -> bool:
    """Return whether *value* can name a standard result directory."""
    return (
        is_portable_path_component(value)
        and not value.casefold().endswith(".json")
        and value.casefold() not in _RESERVED_RESULT_DIRECTORIES
    )


def valid_scenario_name(value: str) -> bool:
    """Return whether *value* can produce a standard JSON result filename."""
    filename = f"{value}.json"
    # The scenario's length limit leaves room for the .json suffix.
    return (
        is_portable_path_component(value)
        and filename.casefold() not in _METADATA_FILENAMES
    )


class StandardDirectory(NamedTuple):
    """Files and directories that belong to one standard run."""

    root: Path
    files: list[Path]
    directories: list[Path]

    @property
    def json_files(self) -> list[Path]:
        """Include the standard manifest and leave separate provenance alone."""
        provenance = self.root / "_provenance.json"
        return sorted(
            path
            for path in self.files
            if path.suffix.casefold() == ".json" and path != provenance
        )

    @property
    def execution_keys(self) -> list[str]:
        """List actual result files in the order used for the manifest."""
        manifest = self.root / MANIFEST_FILENAME
        return sorted(
            path.relative_to(self.root).as_posix()
            for path in self.json_files
            if path != manifest
        )


def _standard_member(entry: os.DirEntry[str], *, top_level: bool) -> bool:
    if entry.is_symlink():
        msg = f"result namespace contains a symlink: {entry.path}"
        raise ValueError(msg)

    if top_level:
        name = entry.name.rstrip(" .").casefold()
        if entry.name != name and (
            name in _RESERVED_RESULT_DIRECTORIES or name in _METADATA_FILENAMES
        ):
            msg = f"reserved result name has non-portable casing: {entry.path}"
            raise ValueError(msg)
        if name in _RESERVED_RESULT_DIRECTORIES:
            if not entry.is_dir(follow_symlinks=False):
                msg = f"reserved result namespace must be a directory: {entry.path}"
                raise ValueError(msg)

            return False

    if not is_portable_path_component(
        entry.name, max_length=_MAX_STORAGE_COMPONENT_LENGTH
    ):
        msg = f"result namespace contains a non-portable member: {entry.path}"
        raise ValueError(msg)

    return True


def standard_directory(root: Path) -> StandardDirectory:
    """Read the complete tree, skipping separate universal runs.

    Use scandir directly so unreadable directories stop a comparison or resume.
    """
    try:
        mode = root.lstat().st_mode
    except FileNotFoundError:
        return StandardDirectory(root, [], [])

    if not stat.S_ISDIR(mode):
        msg = f"result namespace must be a real directory: {root}"
        raise ValueError(msg)

    files: list[Path] = []
    directories: list[Path] = []
    pending = [root]
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                if not _standard_member(entry, top_level=directory == root):
                    continue

                path = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    if path.suffix.casefold() == ".json":
                        msg = f"JSON result path must be a regular file: {path}"
                        raise ValueError(msg)

                    directories.append(path)
                    pending.append(path)
                elif entry.is_file(follow_symlinks=False):
                    files.append(path)
                else:
                    msg = f"result namespace contains a non-regular member: {path}"
                    raise ValueError(msg)
    return StandardDirectory(root, files, directories)


def is_exact_partition(whole: list[str], *parts: list[str]) -> bool:
    """Return whether the parts are disjoint and account for every member."""
    combined = [key for part in parts for key in part]
    return len(combined) == len(set(combined)) and sorted(combined) == whole


STAT_LABELS = {
    "rounds": "Rounds",
    "yanked_proxy_rounds": "Yanked proxy rounds",
    "decisions": "Decisions",
    "conflicts": "Conflicts",
    "derivations": "Derivations",
    "backjumps": "Backjumps",
    "restarts": "Restarts",
    "incompatibilities_learned": "Incompatibilities learned",
    "listings_fetched": "Listings fetched",
    "metadata_fetched": "Metadata fetched",
    "sdist_pkg_info_fetched": "Sdist PKG-INFO fetched",
    "distributions_seen": "Distributions seen",
    "wheels_seen": "Wheels seen",
    "sdists_seen": "Sdists seen",
    "excluded_by_python": "Excluded by Python",
    "excluded_by_time": "Excluded by upload time",
    "excluded_by_dist_policy": "Excluded by dist policy",
    "excluded_by_build_policy": "Excluded by build policy",
    "sdist_pyproject_fallbacks": "Sdist pyproject.toml fallbacks",
    "get_dependencies_calls": "get_dependencies calls",
    "choose_version_calls": "choose_version calls",
    "prioritize_calls": "prioritize calls",
    "look_ahead_rejections": "Look-ahead rejections",
    "packages_resolved": "Packages resolved",
    "wall_time_seconds": "Wall time (s)",
}

# Schema 4 runs produced before yank admission recorded only the total rounds.
_REQUIRED_FIELDS = frozenset(STAT_LABELS) - {"yanked_proxy_rounds"}
_ALL_FIELDS = frozenset(STAT_LABELS)


class ResolutionOutcome(TypedDict):
    """The verdict, error message and package versions from one solve."""

    success: bool
    error: str | None
    pins: dict[str, str]


class StandardRun(TypedDict):
    """One solve before attaching the input for the result file."""

    result: ResolutionOutcome
    stats: dict[str, int | float]


class StandardResult(StandardRun):
    """One validated execution as stored in the results directory."""

    input: dict[str, object]


def _valid_pins(value: object) -> TypeGuard[dict[str, str]]:
    if not isinstance(value, dict):
        return False
    try:
        return all(
            type(name) is str
            and is_normalized_name(name)
            and type(version) is str
            and str(Version(version)) == version
            for name, version in value.items()
        )
    except ValueError:
        return False


def valid_outcome(value: object) -> TypeGuard[ResolutionOutcome]:
    """Check that the verdict, error message and selected versions agree."""
    if not isinstance(value, dict) or set(value) != {"success", "error", "pins"}:
        return False
    success, error, pins = value["success"], value["error"], value["pins"]
    if type(success) is not bool or not _valid_pins(pins):
        return False
    if success:
        return error is None
    return isinstance(error, str) and bool(error) and not pins


def valid_statistics(stats: object, packages: int) -> TypeGuard[dict[str, int | float]]:
    """Validate counters and timing against the number of returned pins."""
    if not isinstance(stats, dict) or stats.keys() not in (
        _REQUIRED_FIELDS,
        _ALL_FIELDS,
    ):
        return False

    for name, value in stats.items():
        if name != "wall_time_seconds" and (type(value) is not int or value < 0):
            return False

    if (
        stats["packages_resolved"] != packages
        or stats.get("yanked_proxy_rounds", 0) > stats["rounds"]
    ):
        return False

    return valid_wall_time(stats["wall_time_seconds"])
