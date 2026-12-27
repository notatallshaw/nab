"""Validate native locks and reuse only choices proven for the requested target."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import pytest
from packaging.markers import Marker
from packaging.version import Version

from nab_project import toml_io, toml_writer
from nab_project.inputs import ResolveInputs
from nab_project.lockfile.check import can_reuse_saved_lock, check_saved_lock
from nab_project.lockfile.errors import LockValidationError
from nab_project.lockfile.evidence import LockConsistencyError, snapshot_inputs
from nab_project.lockfile.model import (
    ArchivePin,
    IndexPin,
    LocalPin,
    LockInput,
    PinShape,
    Provenance,
    SdistArtifact,
    TargetLock,
    WheelArtifact,
)
from nab_project.lockfile.native.identity import native_project_identity
from nab_project.lockfile.native.pdm import write_pdm_lock
from nab_project.lockfile.native.poetry import write_poetry_lock
from nab_project.lockfile.native.saved import NativeSolution, decode_native_solution
from nab_project.lockfile.native.uv import write_uv_lock
from nab_project.lockfile.preferences import read_lock_preferences
from nab_provider.targets.model import ResolveTarget
from nab_provider.targets.tags import PlatformSpec
from nab_test_support.lockfiles import command_line, nab_settings

_HASH = (("sha256", "ab" * 32),)


@pytest.mark.parametrize("format_name", ["pdm", "poetry"])
def test_native_content_hash_rejects_dates_in_unselected_groups(
    format_name: str,
) -> None:
    document = toml_io.loads("[dependency-groups]\nunused = [2026-01-01]\n")

    with pytest.raises(LockValidationError, match="content hash"):
        native_project_identity(format_name, document)


@pytest.mark.parametrize(
    ("row", "message"),
    [
        pytest.param("demo", "package row must be a table", id="scalar"),
        pytest.param(
            {"name": "demo", "version": 1}, "string name and version", id="number"
        ),
    ],
)
def test_native_solution_requires_package_identities(row: object, message: str) -> None:
    solution = toml_io.loads(
        'reusable=true\nlocal-files={}\nrequires-python=""\ntargets=[]\n'
    )

    with pytest.raises(TypeError, match=message):
        decode_native_solution({"package": [row]}, solution)


@pytest.mark.parametrize(
    ("field", "value", "message", "error"),
    [
        pytest.param("reusable", 1, "reusable must be a boolean", TypeError, id="flag"),
        pytest.param(
            "local-files", {"demo": 1}, "must be a string", TypeError, id="hash-type"
        ),
        pytest.param(
            "requires-python",
            3,
            "requires-python must be a string",
            TypeError,
            id="python",
        ),
        pytest.param(
            "targets", {}, "targets must be an array", TypeError, id="targets"
        ),
        pytest.param(
            "targets",
            [{"index": [-1]}],
            "index needs non-negative package indices",
            ValueError,
            id="negative-index",
        ),
        pytest.param(
            "targets",
            [{"index": [True]}],
            "index needs non-negative package indices",
            ValueError,
            id="boolean-index",
        ),
    ],
)
def test_native_solution_refuses_invalid_fields(
    field: str, value: object, message: str, error: type[Exception]
) -> None:
    data = {"package": [{"name": "demo", "version": "1"}]}
    solution: dict[str, object] = {
        "reusable": True,
        "local-files": {},
        "requires-python": "",
        "targets": [],
    }
    solution[field] = value

    with pytest.raises(error, match=message):
        decode_native_solution(data, solution)


@pytest.mark.parametrize("format_name", ["pdm", "poetry", "uv"])
def test_remote_saved_lock_checks_bounds_and_consumer_freshness(
    tmp_path: Path, format_name: Literal["pdm", "poetry", "uv"]
) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text(
        '[project]\nname="app"\nversion="1"\nrequires-python=">=3.12"\ndependencies=["demo"]\n'
    )
    doc = toml_io.load_path(project)
    target = ResolveTarget.for_declared(
        python_version="3.12", spec=PlatformSpec("linux_x86_64")
    )
    inputs = ResolveInputs(requires_python=">=3.12", constraints=("demo<2",))
    current = snapshot_inputs(project, inputs, [target])
    wheel = WheelArtifact(
        "demo-1-py3-none-any.whl",
        "https://files.example.org/demo-1-py3-none-any.whl",
        _HASH,
    )
    pin = IndexPin("demo", "1", "https://pypi.org/simple", wheels=(wheel,))
    value = LockInput(
        targets={target.label: TargetLock(target, {"demo": pin})},
        requires_python=">=3.12",
        validation_inputs=current,
    )
    dest = tmp_path / (format_name + ".lock")
    if format_name == "uv":
        write_uv_lock(value, doc, project_dir=tmp_path, output_path=dest)
    elif format_name == "poetry":
        write_poetry_lock(value, doc, project_dir=tmp_path, output_path=dest)
    else:
        write_pdm_lock(value, doc, project_dir=tmp_path, output_path=dest)

    previous = dest.read_bytes()
    check_saved_lock(
        dest, project, current, inputs, [target], native_format=format_name
    )

    assert can_reuse_saved_lock(
        dest, project, current, inputs, [target], native_format=format_name
    )

    compatible = ResolveInputs(requires_python=">=3.12", constraints=("demo>=1",))
    check_saved_lock(
        dest,
        project,
        snapshot_inputs(project, compatible, [target]),
        compatible,
        [target],
        native_format=format_name,
    )

    incompatible = ResolveInputs(requires_python=">=3.12", constraints=("demo>=2",))
    with pytest.raises(LockConsistencyError, match="does not satisfy"):
        check_saved_lock(
            dest,
            project,
            snapshot_inputs(project, incompatible, [target]),
            incompatible,
            [target],
            native_format=format_name,
        )

    prior = read_lock_preferences(dest, native_format=format_name)
    assert prior is not None
    assert prior.summary_versions() == {"demo": Version("1")}
    assert prior.versions_for(target) == {"demo": Version("1")}
    assert (
        prior.versions_for(
            ResolveTarget.for_declared(
                python_version="3.13", spec=PlatformSpec("linux_x86_64")
            )
        )
        == {}
    )
    assert dest.read_bytes() == previous

    project.write_text(
        project.read_text().replace('dependencies=["demo"]', 'dependencies=["demo>=1"]')
    )
    with pytest.raises(LockConsistencyError, match="project inputs"):
        check_saved_lock(
            dest, project, current, inputs, [target], native_format=format_name
        )
    assert not can_reuse_saved_lock(
        dest, project, current, inputs, [target], native_format=format_name
    )


def test_local_file_hashes_and_nonindex_hints(tmp_path: Path) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text('[project]\nname="app"\nversion="1"\n')
    target = ResolveTarget.for_host()
    current = snapshot_inputs(project, ResolveInputs(), [target])

    local = tmp_path / "demo-1-py3-none-any.whl"
    local.write_bytes(b"wheel")
    hashes = (("sha256", hashlib.sha256(local.read_bytes()).hexdigest()),)

    archive = tmp_path / "remote.zip"
    archive.write_bytes(b"archive")
    archive_hashes = (("sha256", hashlib.sha256(archive.read_bytes()).hexdigest()),)

    pins: dict[str, PinShape] = {
        "demo": IndexPin(
            "demo",
            "1",
            tmp_path.as_uri(),
            wheels=(
                WheelArtifact(local.name, local.as_uri(), hashes, local_path=local),
            ),
        ),
        "unpack": ArchivePin("unpack", "3", archive.as_uri(), archive_hashes),
        "directory": LocalPin("directory", "2", str(tmp_path)),
    }
    value = LockInput(
        targets={target.label: TargetLock(target, pins)}, validation_inputs=current
    )

    dest = tmp_path / "pdm.lock"
    write_pdm_lock(
        value, toml_io.load_path(project), project_dir=tmp_path, output_path=dest
    )
    assert not can_reuse_saved_lock(
        dest, project, current, ResolveInputs(), [target], native_format="pdm"
    )
    check_saved_lock(
        dest, project, current, ResolveInputs(), [target], native_format="pdm"
    )

    prior = read_lock_preferences(dest, native_format="pdm", exclude={"Demo"})
    assert prior is not None
    assert prior.known_packages == {"demo", "unpack"}
    assert prior.versions_for(target) == {}
    assert prior.summary_versions() == {"demo": Version("1"), "unpack": Version("3")}

    local.write_bytes(b"changed")
    with pytest.raises(ValueError, match="local artifact changed"):
        check_saved_lock(
            dest, project, current, ResolveInputs(), [target], native_format="pdm"
        )


def test_native_lock_reuses_the_pins_for_the_selected_fork(tmp_path: Path) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text('[project]\nname="app"\nversion="1"\n', encoding="utf-8")
    base = ResolveTarget.for_host()
    targets = {}
    for extra, version in (("cpu", "1"), ("gpu", "2")):
        target = base.with_selection((("extra", extra),))
        pin = ArchivePin(
            "demo", version, f"https://example.org/demo-{version}.tar.gz", _HASH
        )
        targets[target.label] = TargetLock(target, {"demo": pin})

    value = LockInput(
        targets=targets,
        validation_inputs=snapshot_inputs(
            project, ResolveInputs(), [entry.target for entry in targets.values()]
        ),
    )
    output = tmp_path / "uv.lock"
    write_uv_lock(
        value, toml_io.load_path(project), project_dir=tmp_path, output_path=output
    )

    saved = NativeSolution(toml_io.load_path(output), "uv")

    for entry in targets.values():
        assert saved.fixed_versions(entry.target, entry.target.selection) == {
            "demo": Version(entry.pins["demo"].version)
        }


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("sha256", id="missing-separator"),
        pytest.param("sha256:", id="empty"),
        pytest.param("sha256:" + "zz" * 32, id="non-hex"),
        pytest.param("md5:" + "ab" * 16, id="unsupported"),
        pytest.param("sha256:" + "ab" * 31, id="short-sha256"),
        pytest.param("sha384:" + "ab" * 49, id="long-sha384"),
        pytest.param("sha512:" + "ab" * 32, id="wrong-algorithm"),
    ],
)
def test_native_solution_rejects_invalid_local_hashes(value: str) -> None:
    data = toml_io.loads("package = []")
    solution = toml_io.loads('reusable=false\nrequires-python=""\ntargets=[]')
    solution["local-files"] = {"demo": value}

    with pytest.raises(LockConsistencyError, match="invalid native lock digest"):
        decode_native_solution(data, solution)


@pytest.mark.parametrize(
    ("scheme", "reusable"), [("https", True), ("http", True), ("ftp", False)]
)
def test_native_reuse_requires_http_artifacts(
    tmp_path: Path, scheme: str, *, reusable: bool
) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text('[project]\nname="app"\nversion="1"\n')
    target = ResolveTarget.for_host()
    inputs = ResolveInputs()
    snapshot = snapshot_inputs(project, inputs, [target])
    filename = "demo-1-py3-none-any.whl"
    wheel = WheelArtifact(filename, f"{scheme}://example.org/{filename}", _HASH)
    pin = IndexPin("demo", "1", "https://pypi.org/simple", wheels=(wheel,))
    lock = LockInput(
        targets={target.label: TargetLock(target, {"demo": pin})},
        validation_inputs=snapshot,
    )
    output = tmp_path / "pdm.lock"

    write_pdm_lock(
        lock, toml_io.load_path(project), project_dir=tmp_path, output_path=output
    )
    check_saved_lock(output, project, snapshot, inputs, [target], native_format="pdm")

    assert (
        can_reuse_saved_lock(
            output, project, snapshot, inputs, [target], native_format="pdm"
        )
        is reusable
    )


@pytest.mark.parametrize("archive_first", [False, True])
@pytest.mark.parametrize("change", ["case", "digest", "algorithm", "truncated"])
def test_native_lock_requires_consistent_hashes_for_one_local_file(
    tmp_path: Path, change: str, *, archive_first: bool
) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text('[project]\nname="app"\nversion="1"\n')
    target = ResolveTarget.for_host()
    inputs = ResolveInputs()
    snapshot = snapshot_inputs(project, inputs, [target])

    source = tmp_path / "demo-1.tar.gz"
    data = b"shared archive"
    source.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    sdist = SdistArtifact(
        source.name, source.as_uri(), (("sha256", digest),), local_path=source
    )
    index = IndexPin("demo", "1", tmp_path.as_uri(), sdist=sdist)

    # These two URLs resolve to the same file in the local record.
    archive_url = source.as_uri().replace("file:///", "file://localhost/")
    algorithm = "sha384" if change == "algorithm" else "sha256"
    recorded = (
        "a" * 64
        if change == "digest"
        else hashlib.new(algorithm, data).hexdigest().upper()
    )
    if change == "truncated":
        recorded = recorded[:-2]

    archive = ArchivePin(
        "other", "1", archive_url, ((algorithm, recorded),), subdirectory="other"
    )
    pins: dict[str, PinShape] = {"demo": index, "other": archive}
    if archive_first:
        pins = dict(reversed(pins.items()))

    lock = LockInput(
        targets={target.label: TargetLock(target, pins)}, validation_inputs=snapshot
    )
    document = toml_io.load_path(project)
    output = tmp_path / "pdm.lock"
    output.write_bytes(b"keep previous lock")

    if change != "case":
        problem = "invalid" if change == "truncated" else "conflicting hashes"
        with pytest.raises(LockValidationError, match=problem):
            write_pdm_lock(lock, document, project_dir=tmp_path, output_path=output)

        assert output.read_bytes() == b"keep previous lock"
        return

    write_pdm_lock(lock, document, project_dir=tmp_path, output_path=output)
    check_saved_lock(output, project, snapshot, inputs, [target], native_format="pdm")

    source.write_bytes(b"changed")
    with pytest.raises(LockConsistencyError, match="local artifact changed"):
        check_saved_lock(
            output, project, snapshot, inputs, [target], native_format="pdm"
        )


def test_native_file_reproduction_reads_without_writing(tmp_path: Path) -> None:
    dest = tmp_path / "pdm.lock"
    target = ResolveTarget.for_host()
    inputs = LockInput(targets={target.label: TargetLock(target, {})})
    with pytest.raises(LockValidationError, match="requires a lockfile path"):
        write_pdm_lock(inputs, {}, project_dir=tmp_path, reproduce=True)
    with pytest.raises(LockValidationError, match="cannot read"):
        write_pdm_lock(
            inputs, {}, project_dir=tmp_path, output_path=dest, reproduce=True
        )

    write_pdm_lock(inputs, {}, project_dir=tmp_path, output_path=dest)
    saved = dest.read_bytes()
    write_pdm_lock(inputs, {}, project_dir=tmp_path, output_path=dest, reproduce=True)
    assert dest.read_bytes() == saved
    with pytest.raises(LockValidationError, match="out of date"):
        write_pdm_lock(
            inputs,
            {"project": {"dependencies": ["added"]}},
            project_dir=tmp_path,
            output_path=dest,
            reproduce=True,
        )
    assert dest.read_bytes() == saved
    assert read_lock_preferences(dest, native_format="pdm") is None


def test_target_specific_preference_and_altered_evidence(tmp_path: Path) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text('[project]\nname="app"\nversion="1"\ndependencies=["demo"]\n')
    linux = ResolveTarget.for_declared(
        python_version="3.12", spec=PlatformSpec("linux_x86_64")
    )
    windows = ResolveTarget.for_declared(
        python_version="3.12", spec=PlatformSpec("windows_amd64")
    )
    path = tmp_path / "shared-1-py3-none-any.whl"
    path.write_bytes(b"shared")
    remote = IndexPin(
        "shared",
        "1",
        tmp_path.as_uri(),
        wheels=(
            WheelArtifact(
                path.name,
                path.as_uri(),
                (("sha256", hashlib.sha256(path.read_bytes()).hexdigest()),),
            ),
        ),
    )
    targets = {}
    for target, version in ((linux, "1"), (windows, "2")):
        w = WheelArtifact(
            f"demo-{version}-py3-none-any.whl",
            f"https://example.org/demo-{version}.whl",
            _HASH,
        )
        demo = IndexPin("demo", version, "https://pypi.org/simple", wheels=(w,))
        targets[target.label] = TargetLock(target, {"demo": demo, "shared": remote})
    inputs = ResolveInputs()
    snapshot = snapshot_inputs(project, inputs, [linux, windows])
    value = LockInput(
        targets=targets,
        environments=[Marker(t.environment_marker_string) for t in (linux, windows)],
        validation_inputs=snapshot,
    )

    output = tmp_path / "pdm.lock"
    write_pdm_lock(
        value, toml_io.load_path(project), project_dir=tmp_path, output_path=output
    )

    preferences = read_lock_preferences(output, native_format="pdm")
    assert preferences is not None
    assert preferences.summary_versions() is None
    assert preferences.versions_for(windows)["demo"] == Version("2")
    assert preferences.versions_for(linux)["demo"] == Version("1")
    solution = NativeSolution(toml_io.load_path(output), "pdm")
    other = ResolveTarget.for_declared(
        python_version="3.13", spec=PlatformSpec("linux_x86_64")
    )
    with pytest.raises(ValueError, match="cannot verify saved pins"):
        solution.fixed_versions(other, ())

    document = toml_io.load_path(output)
    nab_settings(document, "solution", "local-files").clear()
    output.write_text(toml_writer.dumps(document))

    assert read_lock_preferences(output, native_format="pdm") is None
    with pytest.raises(ValueError, match="saved selections changed"):
        check_saved_lock(
            output, project, snapshot, inputs, [linux, windows], native_format="pdm"
        )


def test_native_provenance_only_output(tmp_path: Path) -> None:
    target = ResolveTarget.for_host()
    lock = LockInput(
        targets={target.label: TargetLock(target, {})},
        provenance=Provenance(
            "1",
            datetime.now(timezone.utc),
            ("nab", "lock"),
            "pyproject.toml",
            "specific",
        ),
    )

    output = tmp_path / "pdm.lock"
    write_pdm_lock(lock, {}, project_dir=tmp_path, output_path=output)

    assert command_line(toml_io.load_path(output)) == ["nab", "lock"]
    assert read_lock_preferences(output, native_format="pdm") is None
