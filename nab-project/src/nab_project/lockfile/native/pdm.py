"""Write PDM project locks with resolved artifacts and install groups."""

from __future__ import annotations

import sysconfig
from typing import TYPE_CHECKING

from packaging.tags import sys_tags
from packaging.utils import canonicalize_name

from nab_candidates.records import replace_record
from nab_provider.targets.markers import intractable_as_error
from nab_provider.targets.tags import wheel_tag_set

from ..errors import LockValidationError
from ..model import IndexPin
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
    from collections.abc import Iterator, Mapping, Sequence
    from pathlib import Path

    from packaging.pylock import Package

    from ..model import LockInput, TargetLock
    from .projection import ProjectedPackage

    _PdmSource = dict[str, str | bool | list[dict[str, str]] | None]


def _group_values(value: object, where: str) -> Iterator[tuple[str, Sequence[object]]]:
    """Yield raw group lists with the names PDM uses for hashing."""
    for name, values in configuration_table(value, where).items():
        if not isinstance(values, list):
            msg = f"{where}.{name} must be an array"
            raise LockValidationError(msg)

        yield canonicalize_name(name), values


def pdm_content_hash(
    document: Mapping[str, object], *, import_tool_settings: bool = False
) -> str:
    """Match the project inputs that PDM hashes for its native lock format."""
    project = configuration_table(document.get("project", {}), "[project]")
    settings = tool_configuration(document, "pdm") if import_tool_settings else {}

    # PDM combines PEP 735 groups and its legacy dev-dependencies before hashing.
    groups = {
        name: list(values)
        for name, values in _group_values(
            document.get("dependency-groups", {}), "dependency-groups"
        )
    }
    for name, values in _group_values(
        settings.get("dev-dependencies", {}), "tool.pdm.dev-dependencies"
    ):
        groups.setdefault(name, []).extend(values)

    inputs = {
        "sources": settings.get("source", []),
        "dependencies": project.get("dependencies", []),
        "dev-dependencies": groups,
        "optional-dependencies": project.get("optional-dependencies", {}),
        "requires-python": project.get("requires-python", ""),
        "resolution": settings.get("resolution", {}),
    }

    digest = project_content_hash(inputs, "PDM")
    return f"sha256:{digest}"


def _source(package: Package, project_dir: Path) -> _PdmSource:
    """Record the download files or the direct source chosen by nab."""
    result: _PdmSource
    if package.directory is not None:
        source = package.directory
        result = {
            "path": source.path,
            "editable": bool(source.editable),
        }
        subdirectory = source.subdirectory
    elif package.vcs is not None:
        vcs = package.vcs
        repository = vcs.url
        if repository is not None and repository.startswith("file:///"):
            # PDM otherwise rewrites hg+file:///path as hg+file:/path.
            repository = repository.replace("file:///", "file://localhost/", 1)

        result = {vcs.type: repository, "revision": vcs.commit_id}
        if vcs.requested_revision is not None:
            result["ref"] = vcs.requested_revision
        subdirectory = vcs.subdirectory
    elif package.archive is not None and package.archive.url is not None:
        archive = package.archive
        result = {
            "url": package.archive.url,
            "files": [
                {
                    "url": package.archive.url,
                    "hash": file_digest(package.archive.url, archive.hashes),
                }
            ],
        }
        subdirectory = archive.subdirectory
    else:
        files = []
        # Static URLs let PDM fetch the exact files chosen by nab.
        for artifact in distribution_files(package):
            url = (
                (project_dir / artifact.path).resolve().as_uri()
                if artifact.path is not None
                else artifact.url
            )
            if url is None or url == "":
                msg = f"{artifact.filename} has no download URL or path"
                raise LockValidationError(msg)

            files.append(
                {"url": url, "hash": file_digest(artifact.filename, artifact.hashes)}
            )

        result = {"files": files}
        if package.requires_python is not None:
            result["requires_python"] = str(package.requires_python)
        return result

    if subdirectory is not None:
        result["subdirectory"] = subdirectory
    return result


def _membership(
    package: ProjectedPackage, groups: tuple[str, ...], extras: tuple[str, ...]
) -> dict[str, str | list[str]]:
    """Bind nab's group and extra markers to PDM's single group dimension."""
    contexts = list(
        install_contexts(package.marker, base=groups[0], groups=groups, extras=extras)
    )
    membership = {name for _, name, _ in contexts}
    markers = {marker for _, _, marker in contexts}

    # PDM applies a package's environment marker to every group listed on that row.
    if len(markers) != 1:
        msg = f"PDM cannot express distinct group environments for {package.name}"
        raise LockValidationError(msg)

    marker = markers.pop()
    result: dict[str, str | list[str]] = {"groups": sorted(membership)}
    if marker is not None:
        result["marker"] = marker
    return result


def _check_platform_files(platform: str, lock: TargetLock) -> None:
    """Check the files selected for this target independently of other targets."""
    # dep-logic 0.8.1 parses LoongArch but omits its manylinux tags.
    if not (platform.startswith("manylinux_") and platform.endswith("_loongarch64")):
        return

    for pin in lock.pins.values():
        if not isinstance(pin, IndexPin) or pin.sdist is not None:
            continue

        fallback = frozenset(
            tag
            for wheel in pin.wheels
            for tag in wheel_tag_set(wheel.filename) or ()
            if tag.platform in {"any", "linux_loongarch64"}
        )
        if not lock.target.tags.accepts_tags(fallback):
            msg = (
                f"PDM cannot install {pin.name}=={pin.version} from manylinux"
                " wheels on LoongArch. Use the pylock format."
            )
            raise LockValidationError(msg)


def _pdm_target(lock: TargetLock) -> dict[str, str | bool]:
    """Translate the resolved Python, platform and ABI into PDM's target table."""
    target = lock.target

    # PDM rejects GraalPy in a single target. Omitting the implementation
    # in a mixed matrix would also lose the restriction on this target.
    if target.implementation == "graalpy":
        msg = "PDM cannot represent GraalPy targets. Use the pylock format."
        raise LockValidationError(msg)

    if target.marker_env["sys_platform"] == "android":
        msg = "PDM cannot represent Android API levels. Use the pylock format."
        raise LockValidationError(msg)

    spec = target.platform_spec
    if spec is None:
        # A native tag supplies the host libc or macOS deployment version.
        tags = sys_tags()
        platform = next(tags).platform
        if platform.startswith("linux_"):
            platform = next(
                (
                    tag.platform
                    for tag in tags
                    if tag.platform.startswith(("manylinux_", "musllinux_"))
                ),
                platform,
            )

        platform = platform.replace("macosx_", "macos_").replace("win_", "windows_")
        if platform == "win32":
            platform = "windows_x86"
        free_threaded = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
    else:
        platform = spec.platform_id
        if platform == "windows_x86_on_amd64":
            platform = "windows_x86"
        elif platform.startswith("linux_"):
            arch = platform.removeprefix("linux_")
            family = "musllinux" if spec.libc == "musl" else "manylinux"
            # A missing deployment version admits the whole libc major series.
            major, minor = spec.runs_on_libc or (
                (1, 0) if spec.libc == "musl" else (2, 0)
            )
            platform = f"{family}_{major}_{minor}_{arch}"
        elif platform.startswith("macos_") and spec.runs_on_macos:
            major, minor = spec.runs_on_macos
            platform = f"macos_{major}_{minor}_{platform.removeprefix('macos_')}"
        free_threaded = spec.free_threaded

    _check_platform_files(platform, lock)

    version = (
        target.python_full_version
        if target.concrete_micro
        else f"{target.python_version}.*"
    )
    result: dict[str, str | bool] = {
        "requires_python": f"=={version}",
        "platform": platform,
    }
    if not target.multi_implementation:
        result.update(implementation=target.implementation, gil_disabled=free_threaded)
    return result


def write_pdm_lock(
    lock_input: LockInput,
    document: Mapping[str, object],
    *,
    project_dir: Path,
    output_path: Path | None = None,
    reproduce: bool = False,
    import_tool_settings: bool = False,
) -> str:
    """Render a PDM lock from resolved pins and the consuming pyproject."""
    # Keep runtime dependencies addressable by PDM's default group.
    base_group = lock_input.base_group or "default"
    groups = tuple(dict.fromkeys((base_group, *lock_input.active_groups)))
    if set(groups).intersection(lock_input.extras):
        msg = "PDM requires distinct names for extras and dependency groups"
        raise LockValidationError(msg)

    packages = project_packages(
        replace_record(lock_input, base_group=base_group), project_dir
    )
    rows = []
    with intractable_as_error():
        for package in packages:
            row = {
                "name": package.name,
                "version": str(package.version),
                **_source(package.source, project_dir),
                **_membership(package, groups, lock_input.extras),
            }
            if package.source.dependencies is not None:
                row["dependencies"] = sorted(
                    {dep["name"] for dep in package.source.dependencies}
                )
            rows.append(row)

    # Conflict forks can share a single PDM target declaration.
    targets = {}
    for lock in lock_input.targets.values():
        target = _pdm_target(lock)
        targets[tuple(target.items())] = target

    content_hash = pdm_content_hash(document, import_tool_settings=import_tool_settings)
    metadata = {
        "groups": sorted({"default", *groups, *lock_input.extras}),
        "strategy": ["inherit_metadata", "static_urls"],
        "lock_version": "4.5.1",
        "content_hash": content_hash,
        "targets": list(targets.values()),
    }
    return write_native_document(
        {"metadata": metadata, "package": rows},
        lock_input,
        format_name="pdm",
        project_identity=content_hash,
        output_path=output_path,
        reproduce=reproduce,
    )
