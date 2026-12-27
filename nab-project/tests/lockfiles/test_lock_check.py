"""Check saved solutions through real resolution and lock emission."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from unittest.mock import patch

import pytest
from packaging.pylock import Pylock
from packaging.version import Version

from nab_project import toml_io, toml_writer
from nab_project.inputs import ResolveInputs
from nab_project.lockfile.check import (
    _check_fixed_solution,
    _check_local_artifacts,
    _check_target_slices,
    _current_local_metadata,
    _fork_selections,
    can_reuse_pylock_document,
    can_reuse_saved_lock,
    check_saved_lock,
)
from nab_project.lockfile.evidence import (
    VALIDATION_VERSION,
    LockConsistencyError,
    content_digest,
    read_validation_record,
    snapshot_inputs,
)
from nab_project.lockfile.model import ArchivePin, LockInput, TargetLock
from nab_project.lockfile.policy import LockPolicy
from nab_project.lockfile.pylock import render_lock
from nab_project.project_input.plan import (
    InstallContexts,
    ResolveFork,
    inputs_for_build_requirements,
    plan_project_inputs,
)
from nab_project.resolve import build_lock_input, resolve_with_coordinator
from nab_provider.index.config import IndexConfig
from nab_provider.metadata import parse_metadata
from nab_provider.policy import DecisionOrder
from nab_provider.requirements.pep508 import parse_requirement
from nab_provider.sources.model import ArchiveSource, LocalSource, VcsSource
from nab_provider.targets.matrix import Matrix, MatrixInclude
from nab_provider.targets.model import ResolveTarget
from nab_provider.targets.tags import PlatformSpec
from nab_provider.testing import make_metadata, make_wheel, pkg_override
from nab_test_support.coordinator import make_coordinator
from nab_test_support.lockfiles import nab_settings, only_table, table

if TYPE_CHECKING:
    from nab_project.lockfile.evidence import InputSnapshot
    from nab_test_support.lockfiles import Table


@dataclass
class _SavedLock:
    """Keep the saved files while the caller changes the inputs to check."""

    lock: Path
    project: Path
    inputs: ResolveInputs
    targets: list[ResolveTarget]
    build_requirements: bool = False
    exclude: frozenset[str] = frozenset()

    def effective_inputs(self) -> ResolveInputs:
        if self.build_requirements:
            return inputs_for_build_requirements(self.inputs)

        return self.inputs

    def snapshot(self) -> InputSnapshot:
        return snapshot_inputs(
            self.project,
            self.effective_inputs(),
            self.targets,
            build_requirements=self.build_requirements,
            exclude=self.exclude,
        )

    def check(self) -> None:
        check_saved_lock(
            self.lock,
            self.project,
            self.snapshot(),
            self.inputs,
            self.targets,
            build_requirements=self.build_requirements,
        )

    def can_reuse(self) -> bool:
        return can_reuse_saved_lock(
            self.lock,
            self.project,
            self.snapshot(),
            self.inputs,
            self.targets,
            build_requirements=self.build_requirements,
        )

    def read(self) -> Table:
        return toml_io.load_path(self.lock)

    def write(self, document: Table, *, update_digest: bool = False) -> None:
        if update_digest:
            record = nab_settings(document, "validation")
            record["contents-sha256"] = content_digest(document)

        self.lock.write_text(toml_writer.dumps(document), encoding="utf-8")


def _saved(
    tmp_path: Path,
    *,
    text: str = "",
    inputs: ResolveInputs | None = None,
    build_requirements: bool = False,
    matrix: Matrix | None = None,
    tag: str = "py3-none-any",
) -> _SavedLock:
    """Create an artifact-bound record with the production planner and resolver."""
    path = tmp_path / "pyproject.toml"
    path.write_text(
        '[project]\nname="app"\nversion="1"\ndependencies=["demo>=1"]\n' + text
    )
    if matrix is None:
        matrix = Matrix(
            python="==3.14",
            platforms=(PlatformSpec("linux_x86_64"),),
            include=(MatrixInclude(free_threaded=True),),
        )

    targets = matrix.expand()
    case = _SavedLock(
        tmp_path / "pylock.toml",
        path,
        ResolveInputs() if inputs is None else inputs,
        targets,
        build_requirements,
    )
    inputs = case.effective_inputs()
    plan = plan_project_inputs(
        path, inputs, targets, build_requirements=build_requirements
    )
    wheel = make_wheel("1", package="demo", tag=tag, hashes=(("sha256", "a" * 64),))
    port = make_coordinator(
        listings={"demo": [wheel]}, metadata_text=make_metadata("demo", "1")
    )
    result = resolve_with_coordinator(
        port,
        targets,
        inputs=inputs,
        forks=plan.forks,
        base_requirements=plan.base_requirements,
        include_dependency_requirements=True,
    )
    assert result.success

    lock_input = build_lock_input(result, inputs=inputs)
    lock_input.validation_inputs = case.snapshot()
    case.lock.write_text(render_lock(lock_input, lock_dir=tmp_path))
    return case


def test_build_lock_check_ignores_the_projects_named_base_group(tmp_path: Path) -> None:
    case = _saved(
        tmp_path,
        text='[build-system]\nrequires=["demo>=1"]\nbuild-backend="unused"\n',
        inputs=ResolveInputs(base_group="runtime"),
        build_requirements=True,
    )
    text = case.project.read_text()
    case.project.write_text(
        text.replace('requires=["demo>=1"]', 'requires=["demo>=1,<2"]')
    )
    before = case.lock.read_bytes()

    case.check()

    assert case.lock.read_bytes() == before


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX filesystem byte paths")
def test_local_index_changes_keep_distinct_filesystem_bytes(tmp_path: Path) -> None:
    """A different file-URL byte path changes the saved selection policy."""
    first = tmp_path / os.fsdecode(b"index-\xff")
    second = tmp_path / os.fsdecode(b"index-\xfe")
    inputs = ResolveInputs(indexes=(IndexConfig("local", first.as_uri()),))
    case = _saved(tmp_path, inputs=inputs)
    case.check()

    case.inputs = ResolveInputs(indexes=(IndexConfig("local", second.as_uri()),))
    with pytest.raises(LockConsistencyError, match="selections or policy changed"):
        case.check()


def test_default_order_keeps_a_saved_arrival_solution(tmp_path: Path) -> None:
    """Checking a saved solution does not repeat its search preference."""
    case = _saved(tmp_path, inputs=ResolveInputs(decision_order=DecisionOrder.ARRIVAL))
    before = case.lock.read_bytes()

    case.inputs = ResolveInputs()
    case.check()

    assert case.lock.read_bytes() == before


def test_unchanged_inputs_skip_graph_planning(tmp_path: Path) -> None:
    case = _saved(tmp_path)
    before = case.lock.read_bytes()

    with patch(
        "nab_project.lockfile.check.plan_project_inputs", wraps=plan_project_inputs
    ) as plan:
        case.check()

    plan.assert_not_called()
    assert case.lock.read_bytes() == before


@pytest.mark.parametrize(
    ("first_suffix", "second_suffix"),
    [
        ("%FF", "%FE"),
        ("%FF", "%EF%BF%BD"),
        ("%C3%A9", "%C3%A8"),
        ("%3Fselector", "?selector"),
        ("%23selector", "#selector"),
        ("%253Fselector", "%3Fselector"),
    ],
    ids=[
        "undecodable-bytes",
        "replacement-character",
        "utf8",
        "query",
        "fragment",
        "percent",
    ],
)
def test_file_index_changes_need_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_suffix: str,
    second_suffix: str,
) -> None:
    # Exercise POSIX filename decoding on every test platform.
    monkeypatch.setattr(sys, "platform", "linux")
    index_url = tmp_path.as_uri() + "/index-"
    case = _saved(
        tmp_path,
        inputs=ResolveInputs(indexes=(IndexConfig("local", index_url + first_suffix),)),
    )
    before = case.lock.read_bytes()
    case.check()

    assert case.lock.read_bytes() == before

    case.inputs = ResolveInputs(
        indexes=(IndexConfig("local", index_url + second_suffix),)
    )
    with pytest.raises(LockConsistencyError, match="policy changed"):
        case.check()

    assert case.lock.read_bytes() == before


@pytest.mark.parametrize("url_kind", ["file", "localhost", "https"])
def test_archive_subdirectory_changes_need_update(
    tmp_path: Path, url_kind: str
) -> None:
    path = tmp_path / "pyproject.toml"
    path.write_text('[project]\nname="app"\nversion="1"\ndependencies=["demo"]\n')

    archive = tmp_path / "source archive.tar.gz"
    archive.write_bytes(b"reviewed archive bytes")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    url = archive.as_uri()
    if url_kind == "localhost":
        url = url.replace("file:///", "file://localhost/")
    elif url_kind == "https":
        url = "https://example.com/archive.tar.gz"

    source = ArchiveSource("demo", f"{url}#sha256={digest}&subdirectory=first")
    inputs = ResolveInputs(archive_sources=(source,))
    targets = [ResolveTarget.for_host()]
    pin = ArchivePin("demo", "1.0", url, (("sha256", digest),), "first")
    lock_input = LockInput(
        targets={"host": TargetLock(targets[0], {"demo": pin})},
        validation_inputs=snapshot_inputs(path, inputs, targets),
    )
    lock = tmp_path / "pylock.toml"
    lock.write_text(render_lock(lock_input, lock_dir=tmp_path))

    before = lock.read_bytes()
    case = _SavedLock(lock, path, inputs, targets)
    case.check()

    case.inputs = inputs.replace(
        archive_sources=(ArchiveSource("demo", source.url.replace("first", "second")),)
    )
    with pytest.raises(LockConsistencyError, match="selections or policy changed"):
        case.check()

    assert lock.read_bytes() == before


@pytest.mark.parametrize("bound", [">=0", "==1", "<2", ">=2"])
def test_bounds_are_checked_against_saved_versions(tmp_path: Path, bound: str) -> None:
    case = _saved(tmp_path)
    text = case.project.read_text()
    case.project.write_text(text.replace("demo>=1", "demo" + bound))

    if bound == ">=2":
        with pytest.raises(LockConsistencyError, match="does not satisfy"):
            case.check()
    else:
        case.check()


@pytest.mark.parametrize(
    ("implementation", "python", "tag"),
    [
        ("graalpy", "3.13", "graalpy313-graalpy253_313_native-linux_x86_64"),
        ("pypy", "3.11", "pp311-pypy311_pp80-linux_x86_64"),
    ],
)
def test_open_abi_checks_bounds_against_native_wheel(
    tmp_path: Path, implementation: str, python: str, tag: str
) -> None:
    matrix = Matrix(
        f"=={python}",
        (PlatformSpec("linux_x86_64"),),
        implementations=(implementation,),
    )
    case = _saved(tmp_path, matrix=matrix, tag=tag)
    project = case.project
    original = project.read_text()

    project.write_text(original.replace("demo>=1", "demo<2"))
    case.check()

    project.write_text(original.replace("demo>=1", "demo>=2"))
    with pytest.raises(LockConsistencyError, match="does not satisfy"):
        case.check()


@pytest.mark.parametrize(
    "constraint",
    [
        "demo<2",
        "demo>=2",
        "absent>=2",
        'demo>=2; sys_platform == "win32"',
        'demo>=2; python_full_version >= "3.14.5"',
    ],
)
def test_constraints_cover_active_packages_and_micro_slices(
    tmp_path: Path, constraint: str
) -> None:
    case = _saved(tmp_path)
    case.inputs = ResolveInputs(constraints=(constraint,))

    if constraint.startswith("demo>=2") and "win32" not in constraint:
        with pytest.raises(LockConsistencyError, match="constraint"):
            case.check()
    else:
        case.check()


def _wheel_row(document: Table) -> Table:
    return only_table(only_table(document, "packages"), "wheels")


def _local_wheel(
    document: Table, path: Path, location: Literal["path", "url"] = "path"
) -> Table:
    """Replace the remote wheel with a real local file and record its digest."""
    data = b"locked artifact bytes"
    path.write_bytes(data)

    wheel = _wheel_row(document)
    del wheel["url"]
    wheel[location] = path.name if location == "path" else path.as_uri()
    wheel["hashes"] = {"sha256": hashlib.sha256(data).hexdigest()}
    return wheel


@pytest.mark.parametrize(
    "change",
    ["roots", "policy", "targets", "excluded", "build-requirements", "local"],
)
def test_selection_and_admission_changes_need_update(
    tmp_path: Path, change: str
) -> None:
    case = _saved(tmp_path, text='[build-system]\nrequires=["demo>=1"]\n')

    if change == "roots":
        text = case.project.read_text(encoding="utf-8")
        case.project.write_text(text.replace("demo>=1", "other"), encoding="utf-8")
    elif change == "policy":
        case.inputs = case.inputs.replace(allow_zip_sdists=True)
    elif change == "targets":
        case.targets = case.targets[:1]
    elif change == "excluded":
        case.exclude = frozenset({"demo"})
    elif change == "build-requirements":
        case.build_requirements = True
    elif change == "local":
        local = tmp_path / "local"
        local.mkdir()
        (local / "pyproject.toml").write_text(
            '[project]\nname="local"\nversion="1"\n', encoding="utf-8"
        )
        case.inputs = case.inputs.replace(
            local_sources=(LocalSource("local", str(local)),)
        )

    with pytest.raises(LockConsistencyError, match="changed"):
        case.check()


def test_missing_and_malformed_locks(tmp_path: Path) -> None:
    case = _saved(tmp_path)
    case.lock.unlink()
    with pytest.raises(LockConsistencyError, match="no lockfile"):
        case.check()

    case.lock.write_text('lock-version = "1.0"\n')
    with pytest.raises(LockConsistencyError, match="cannot verify"):
        case.check()


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        pytest.param("name", "renamed", id="name"),
        pytest.param("dynamic", ["version"], id="dynamic"),
        pytest.param("requires-python", ">=3.15", id="python-bound"),
        pytest.param("dependencies", ["other"], id="runtime-requirements"),
        pytest.param(
            "optional-dependencies", {"feature": ["other"]}, id="extra-requirements"
        ),
    ],
)
def test_local_topology_changes_need_update(
    tmp_path: Path, field: str, replacement: object
) -> None:
    local = tmp_path / "local"
    local.mkdir()
    source = local / "pyproject.toml"
    project: dict[str, object] = {
        "name": "local",
        "version": "1",
        "requires-python": ">=3.10",
        "dependencies": [],
    }
    source.write_text(toml_writer.dumps({"project": project}), encoding="utf-8")
    case = _saved(
        tmp_path,
        inputs=ResolveInputs(local_sources=(LocalSource("local", str(local)),)),
    )
    case.check()

    source.write_text(
        toml_writer.dumps({"project": {**project, field: replacement}}),
        encoding="utf-8",
    )

    with pytest.raises(LockConsistencyError, match=r"changed|dynamic"):
        case.check()


@pytest.mark.parametrize("location", ["path", "url"])
@pytest.mark.parametrize("damage", [False, True])
def test_local_artifact_bytes_are_checked(
    tmp_path: Path, location: Literal["path", "url"], damage: bool
) -> None:
    case = _saved(tmp_path)
    document = case.read()
    artifact = tmp_path / "demo-1-py3-none-any.whl"
    _local_wheel(document, artifact, location)
    case.write(document, update_digest=True)

    if damage:
        artifact.write_bytes(b"changed artifact bytes")
        with pytest.raises(LockConsistencyError, match="local artifact changed"):
            case.check()
    else:
        case.check()


def test_local_extra_bounds_can_change_without_changing_selection(
    tmp_path: Path,
) -> None:
    local = tmp_path / "local"
    local.mkdir()
    source = local / "pyproject.toml"
    source.write_text(
        '[project]\nname="local"\nversion="1"\n[project.optional-dependencies]\nfeature=["demo>=1"]\n'
    )
    case = _saved(
        tmp_path,
        inputs=ResolveInputs(local_sources=(LocalSource("local", str(local)),)),
    )

    source.write_text(source.read_text().replace("demo>=1", "demo<2"))
    case.check()

    source.write_text(source.read_text().replace("demo<2", "other"))
    with pytest.raises(LockConsistencyError, match="changed"):
        case.check()


def test_local_artifact_requires_a_supported_hash(tmp_path: Path) -> None:
    case = _saved(tmp_path)
    document = case.read()
    wheel = _wheel_row(document)
    del wheel["url"]
    wheel["path"] = "demo-1-py3-none-any.whl"
    wheel["hashes"] = {"md5": "a" * 32}

    with pytest.raises(LockConsistencyError, match="no supported hash"):
        _check_local_artifacts(Pylock.from_dict(document), tmp_path)


@pytest.mark.parametrize("same_hash", [True, False])
def test_repeated_paths_check_every_declared_hash(
    tmp_path: Path, same_hash: bool
) -> None:
    case = _saved(tmp_path)
    document = case.read()
    wheel = _local_wheel(document, tmp_path / "demo-1-py3-none-any.whl")
    duplicate = dict(wheel)
    if not same_hash:
        duplicate["hashes"] = {"sha256": "b" * 64}
    only_table(document, "packages")["wheels"] = [wheel, duplicate]

    parsed = Pylock.from_dict(document)
    if same_hash:
        _check_local_artifacts(parsed, tmp_path)
    else:
        with pytest.raises(LockConsistencyError, match="local artifact changed"):
            _check_local_artifacts(parsed, tmp_path)


@pytest.mark.parametrize(
    "change",
    [
        "contents",
        "missing",
        "version",
        "previous-version",
        "legacy-schema",
        "tool",
        "missing-field",
    ],
)
def test_invalid_evidence_is_refused(tmp_path: Path, change: str) -> None:
    case = _saved(tmp_path)
    document = case.read()
    settings = nab_settings(document)
    record = table(settings, "validation")

    if change == "contents":
        table(_wheel_row(document), "hashes")["sha256"] = "b" * 64
    elif change == "missing":
        del settings["validation"]
    elif change == "version":
        record["version"] = 999
    elif change == "previous-version":
        record["version"] = 3
    elif change == "legacy-schema":
        record["version"] = 2
        record["inputs-sha256"] = record.pop("all-inputs-sha256")
        record["shape-sha256"] = record.pop("selection-inputs-sha256")
    elif change == "tool":
        settings["validation"] = list[str]()
    else:
        del record["all-inputs-sha256"]

    case.write(document)

    with pytest.raises(LockConsistencyError):
        case.check()


def test_validation_record_requires_string_keys() -> None:
    with pytest.raises(LockConsistencyError):
        read_validation_record({"version": VALIDATION_VERSION, 1: "invalid"})


@pytest.mark.parametrize("version", [True, 1.0, "1"])
def test_validation_version_requires_an_integer(
    tmp_path: Path, version: object
) -> None:
    case = _saved(tmp_path)
    document = case.read()
    nab_settings(document, "validation")["version"] = version
    case.write(document)

    with pytest.raises(LockConsistencyError, match="no supported validation record"):
        case.check()


def test_previous_datetime_fingerprint_requires_regeneration(tmp_path: Path) -> None:
    case = _saved(tmp_path)
    document = case.read()
    _wheel_row(document)["upload-time"] = datetime(2026, 1, 1, tzinfo=timezone.utc)
    standard = {key: value for key, value in document.items() if key != "tool"}
    legacy = json.dumps(
        standard,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    ).encode()
    nab_settings(document, "validation")["contents-sha256"] = hashlib.sha256(
        legacy
    ).hexdigest()
    Pylock.from_dict(document).validate()
    case.write(document)

    with pytest.raises(LockConsistencyError, match="does not match the lock contents"):
        case.check()


def test_current_local_metadata_is_static_and_not_overridden(tmp_path: Path) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text('[project]\nname="root"\nversion="1"\n')
    source = tmp_path / "local"
    source.mkdir()
    metadata = source / "pyproject.toml"
    metadata.write_text(
        '[project]\nname="local"\nversion="2"\ndependencies=["demo<2"]\n'
    )
    inputs = ResolveInputs(local_sources=(LocalSource("local", str(source)),))
    current = snapshot_inputs(project, inputs, [])

    parsed = _current_local_metadata(current, inputs)

    assert parsed["local"].version == Version("2")
    assert [str(req) for req in parsed["local"].requires_dist] == ["demo<2"]

    rule = pkg_override("local", dependencies=(parse_requirement("demo>=1"),))
    with pytest.raises(LockConsistencyError, match="overrides"):
        _current_local_metadata(current, inputs.replace(package_overrides=(rule,)))

    metadata.write_text('[project]\nname="local"\n')
    with pytest.raises(LockConsistencyError, match="cannot read static"):
        _current_local_metadata(snapshot_inputs(project, inputs, []), inputs)


def test_fixed_solution_checks_local_cycles_extras_and_omitted_members() -> None:
    local = {
        "local": parse_metadata(
            make_metadata(
                "local",
                "2",
                "demo>=1",
                'other>=2; extra == "feature"',
                provides_extra=["feature"],
            )
        ),
        "other": parse_metadata(make_metadata("other", "2", "local[feature]>=2")),
    }
    environment = ResolveTarget.for_host().marker_env
    _check_fixed_solution(
        {"demo": Version("1"), "other": None},
        local,
        [parse_requirement("local[feature]>=2")],
        [parse_requirement("other<3")],
        ["local"],
        environment,
    )
    with pytest.raises(LockConsistencyError, match="missing"):
        _check_fixed_solution(
            {"demo": Version("1")},
            local,
            [parse_requirement("local")],
            [],
            [],
            environment,
        )
    with pytest.raises(LockConsistencyError, match="does not satisfy"):
        _check_fixed_solution(
            {"demo": Version("1")},
            local,
            [parse_requirement("local[feature]>=3")],
            [],
            ["local"],
            environment,
        )
    _check_fixed_solution(
        {},
        {},
        [parse_requirement('missing; python_version < "0"')],
        [],
        [],
        environment,
    )


def test_local_dependency_marker_belongs_to_the_parent() -> None:
    local = {
        "project": parse_metadata(
            make_metadata(
                "project",
                "1",
                'child[http]>=2; extra == "docs"',
                provides_extra=["docs"],
            )
        )
    }
    versions: dict[str, Version | None] = {
        "project": Version("1"),
        "child": Version("1"),
    }
    environment = ResolveTarget.for_host().marker_env

    with pytest.raises(LockConsistencyError) as caught:
        _check_fixed_solution(
            versions, local, [parse_requirement("project[docs]")], [], [], environment
        )

    assert str(caught.value) == "child==1 does not satisfy child[http]>=2"

    # Another selection shares the same metadata without requesting docs.
    _check_fixed_solution(
        versions, local, [parse_requirement("project")], [], [], environment
    )


def test_opaque_versions_are_not_guessed() -> None:
    environment = ResolveTarget.for_host().marker_env
    with pytest.raises(LockConsistencyError, match="cannot verify the version"):
        _check_fixed_solution(
            {"demo": None}, {}, [parse_requirement("demo>=1")], [], [], environment
        )
    with pytest.raises(LockConsistencyError, match="URL constraints"):
        _check_fixed_solution(
            {"demo": Version("1")},
            {},
            [],
            [parse_requirement("demo @ https://example.com/demo.whl")],
            [],
            environment,
        )


def test_local_extra_conditions_match_provider_semantics() -> None:
    environment = ResolveTarget.for_host().marker_env
    local = {
        "local": parse_metadata(
            make_metadata(
                "local",
                "1",
                'missing; extra == "a" and extra == "b"',
                provides_extra=["a", "b"],
            )
        )
    }
    roots = [parse_requirement("local[a,b]"), parse_requirement("local[a,b]")]
    _check_fixed_solution({"local": None}, local, roots, [], [], environment)
    local["local"] = parse_metadata(
        make_metadata("local", "1", 'demo>=2; extra != "a"', provides_extra=["a", "b"])
    )
    with pytest.raises(LockConsistencyError, match="does not satisfy"):
        _check_fixed_solution(
            {"local": None, "demo": Version("1")}, local, roots, [], [], environment
        )


def test_fork_selections_preserve_named_base_and_joint_contexts() -> None:
    contexts = InstallContexts(
        project=(parse_requirement("demo"),),
        selectors={("extra", "feature"): (), ("group", "dev"): ()},
        name_project=True,
    )
    fork = ResolveFork((), (parse_requirement("demo"),), contexts)
    assert _fork_selections(fork, "runtime") == (
        {"feature"},
        {"runtime", "dev"},
    )
    assert _fork_selections(ResolveFork((("group", "dev"),), ()), None) == (
        set(),
        {"dev"},
    )


def test_standard_markers_supply_micro_boundaries(tmp_path: Path) -> None:
    case = _saved(tmp_path)
    lock = Pylock.from_dict(case.read())
    slices = list(
        _check_target_slices(
            lock,
            case.targets[0],
            [parse_requirement('demo; python_full_version >= "3.14.5"')],
        )
    )

    assert [target.marker_env["python_full_version"] for target in slices] == [
        "3.14.0",
        "3.14.5",
    ]
    concrete = ResolveTarget.for_host()
    assert list(_check_target_slices(lock, concrete, [])) == [concrete]


def test_saved_lock_check_refines_only_the_requested_slice(tmp_path: Path) -> None:
    case = _saved(tmp_path)
    lock = Pylock.from_dict(case.read())
    target = case.targets[0].with_micro_slice(
        "3.14.3", ('python_full_version >= "3.14.3"',)
    )
    requirements = [
        parse_requirement('demo==2; python_full_version < "3.14.3"'),
        parse_requirement('demo; python_full_version >= "3.14.5"'),
    ]

    slices = list(_check_target_slices(lock, target, requirements))

    assert [part.python_full_version for part in slices] == ["3.14.3", "3.14.5"]


def test_standard_artifact_size_is_checked(tmp_path: Path) -> None:
    case = _saved(tmp_path)
    document = case.read()
    artifact = tmp_path / "demo-1-py3-none-any.whl"
    wheel = _local_wheel(document, artifact)
    size = artifact.stat().st_size
    wheel["size"] = size

    _check_local_artifacts(Pylock.from_dict(document), tmp_path)

    wheel["size"] = size + 1
    with pytest.raises(LockConsistencyError, match="unexpected size"):
        _check_local_artifacts(Pylock.from_dict(document), tmp_path)


def test_standard_requires_python_keeps_every_admitted_micro_slice(
    tmp_path: Path,
) -> None:
    case = _saved(tmp_path)
    document = case.read()
    document["requires-python"] = ">=3.14.3"
    lock = Pylock.from_dict(document)
    requirements = [parse_requirement('demo; python_full_version >= "3.14.5"')]

    assert [
        target.marker_env["python_full_version"]
        for target in _check_target_slices(lock, case.targets[0], requirements)
    ] == ["3.14.3", "3.14.5"]


@pytest.mark.parametrize(("bound", "reusable"), [("==1", True), (">=2", False)])
def test_reuse_policy_preserves_the_standard_saved_check(
    tmp_path: Path, bound: str, *, reusable: bool
) -> None:
    case = _saved(tmp_path)
    document = case.read()

    assert case.can_reuse()
    assert can_reuse_pylock_document(document, case.snapshot(), case.inputs)

    text = case.project.read_text()
    case.project.write_text(text.replace("demo>=1", f"demo{bound}"))

    assert case.can_reuse() is reusable
    assert not can_reuse_pylock_document(document, case.snapshot(), case.inputs)


@pytest.mark.parametrize(
    "context",
    [
        "local",
        "vcs",
        "archive",
        "local-snapshot",
        "file-index",
        "root-url",
        "constraint-url",
        "override-url",
    ],
)
def test_reuse_policy_refuses_unqualified_source_contexts(
    tmp_path: Path, context: str
) -> None:
    case = _saved(tmp_path)
    current = case.snapshot()
    inputs = case.inputs

    if context == "local":
        inputs = inputs.replace(local_sources=(LocalSource("source", str(tmp_path)),))
    elif context == "vcs":
        inputs = inputs.replace(
            vcs_sources=(VcsSource("source", "git+https://example.test/repo"),)
        )
    elif context == "archive":
        inputs = inputs.replace(
            archive_sources=(
                ArchiveSource("source", "https://example.test/source.tar.gz"),
            )
        )
    elif context == "local-snapshot":
        current["local"]["source"] = {"name": "source", "version": "1"}
    elif context == "file-index":
        inputs = inputs.replace(indexes=(IndexConfig("local", tmp_path.as_uri()),))
    elif context == "root-url":
        current["roots"]["base"] = ["demo @ https://example.test/demo.whl"]
    elif context == "constraint-url":
        current["constraints"] = ["demo @ https://example.test/demo.whl"]
    else:
        inputs = inputs.replace(
            package_overrides=(
                pkg_override(
                    "demo",
                    dependencies=(
                        parse_requirement("dep @ https://example.test/dep.whl"),
                    ),
                ),
            )
        )

    assert not can_reuse_saved_lock(
        case.lock, case.project, current, inputs, case.targets
    )
    assert not can_reuse_pylock_document(case.read(), current, inputs)


def test_registry_reuse_declines_a_result_with_changed_contents(tmp_path: Path) -> None:
    case = _saved(tmp_path)
    document = case.read()
    only_table(document, "packages")["version"] = "2"

    assert not can_reuse_pylock_document(document, case.snapshot(), case.inputs)


@pytest.mark.parametrize("location", ["path", "url"])
def test_reuse_policy_declines_valid_local_artifact_records(
    tmp_path: Path, location: Literal["path", "url"]
) -> None:
    case = _saved(tmp_path)
    document = case.read()
    _local_wheel(document, tmp_path / "demo-1-py3-none-any.whl", location)
    case.write(document, update_digest=True)

    case.check()

    assert not case.can_reuse()


@pytest.mark.parametrize(
    "source", ["directory", "vcs", "archive", "sdist-http", "sdist-file"]
)
def test_reuse_policy_limits_saved_source_kinds(tmp_path: Path, source: str) -> None:
    case = _saved(tmp_path)
    document = case.read()
    package = only_table(document, "packages")
    artifact = only_table(package, "wheels")
    del package["wheels"]

    if source == "directory":
        package["directory"] = {"path": "source", "editable": False}
    elif source == "vcs":
        package["vcs"] = {
            "type": "git",
            "url": "https://example.test/repo",
            "commit-id": "a" * 40,
        }
    elif source == "archive":
        package["archive"] = {
            "url": "https://example.test/source.tar.gz",
            "hashes": artifact["hashes"],
        }
    else:
        artifact["url"] = (
            "https://example.test/demo-1.tar.gz"
            if source == "sdist-http"
            else (tmp_path / "demo-1.tar.gz").as_uri()
        )
        artifact["name"] = "demo-1.tar.gz"
        package["sdist"] = artifact

    Pylock.from_dict(document)
    case.write(document, update_digest=True)

    assert case.can_reuse() is (source == "sdist-http")


def test_unknown_lock_policy_is_refused() -> None:
    with pytest.raises(ValueError, match="unsupported-policy"):
        LockPolicy("unsupported-policy")
