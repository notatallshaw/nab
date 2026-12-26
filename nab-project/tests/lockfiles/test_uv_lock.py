"""uv lock graph, source identity and target-dependent edge selection."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import pytest
import tomli
from packaging.markers import Marker
from packaging.version import Version

from nab_project import toml_io
from nab_project.conflicts import (
    ConflictKind,
    ConflictMember,
    ConflictPolicy,
    ConflictSet,
)
from nab_project.lockfile.errors import LockValidationError
from nab_project.lockfile.model import (
    ArchivePin,
    IndexPin,
    LocalPin,
    LockInput,
    PinShape,
    SdistArtifact,
    TargetLock,
    VcsPin,
    WheelArtifact,
)
from nab_project.lockfile.native.uv import read_uv_packages, write_uv_lock
from nab_provider.requirements.declarations import DependencyDeclaration
from nab_provider.sources.model import LocalSource
from nab_provider.targets.boundaries import (
    slices_from_points,
)
from nab_provider.targets.model import (
    ResolveTarget,
)
from nab_provider.targets.selectors import (
    environment_declaration,
)
from nab_provider.targets.tags import PlatformSpec
from nab_test_support.lockfiles import named_packages, only_table, table, tables

if TYPE_CHECKING:
    from pathlib import Path

_HASH = (("sha256", "ab" * 32),)


def test_uv_sources_and_root_inputs(tmp_path: Path) -> None:
    target = ResolveTarget.for_host()
    wheel_dir = tmp_path / "files"
    git = VcsPin(
        "vcs",
        "2",
        "git+https://example.org/vcs",
        "https://example.org/vcs",
        "a" * 40,
        "pkg",
        "release/2",
    )
    editable = LocalPin(
        "local", "1", str(tmp_path / "member"), editable=True, subdirectory="sub"
    )
    archive = ArchivePin(
        "archive", "1", "https://example.org/archive.zip", _HASH, "pkg"
    )
    path = wheel_dir / "localwheel-1-py3-none-any.whl"
    wheel = ArchivePin("localwheel", "1", path.as_uri(), _HASH, subdirectory="./")

    sdist = SdistArtifact(
        "lib-1.tar.gz",
        "https://example.org/lib-1.tar.gz",
        _HASH,
        size=123,
        upload_time=datetime(2026, 1, 2, 3, tzinfo=timezone(timedelta(hours=2))),
    )
    lib = IndexPin(
        "lib",
        "1",
        "https://example.org/simple",
        sdist=sdist,
        wheels=(
            WheelArtifact(
                "lib-1-py3-none-any.whl",
                "https://example.org/lib.whl",
                _HASH,
                upload_time=datetime(2026, 1, 2, 2, 0, 0, 123456, tzinfo=timezone.utc),
            ),
        ),
    )
    pins = {p.name: p for p in (git, editable, archive, wheel, lib)}

    locks = LockInput(
        targets={target.label: TargetLock(target, pins, {"local": ("lib",)})},
        extras=("fast",),
        dependency_groups=("test",),
    )

    project = {
        "project": {
            "name": "example",
            "version": "2",
            "dependencies": ["local", f"localwheel @ {path.as_uri()}"],
            "optional-dependencies": {
                "fast": ['lib[speed]>=1; python_version >= "3.11"']
            },
        },
        "dependency-groups": {
            "test": ["vcs", "archive @ https://example.org/archive.zip"]
        },
        "build-system": {"requires": ["lib"]},
    }

    destination = tmp_path / "uv.lock"
    write_uv_lock(locks, project, project_dir=tmp_path, output_path=destination)

    text = destination.read_text()
    rows = {p["name"]: p for p in tomli.loads(text)["package"]}

    assert 'source = { registry = "https://example.org/simple" }\n' in text
    assert 'sdist = { url = "https://example.org/lib-1.tar.gz", ' in text
    assert 'wheels = [\n    { url = "https://example.org/lib.whl", ' in text
    assert 'requires-dist = [\n    { name = "local" },\n' in text
    assert '[package.dev-dependencies]\ntest = [\n    { name = "vcs" },\n' in text
    assert '[package.optional-dependencies]\nfast = [\n    { name = "lib", ' in text
    assert '[package.metadata.requires-dev]\ntest = [\n    { name = "vcs" },\n' in text

    assert rows["local"]["source"] == {"editable": "member/sub"}
    assert rows["local"]["dependencies"] == [{"name": "lib"}]

    assert rows["localwheel"]["source"] == {"path": "files/" + path.name}
    assert rows["localwheel"]["wheels"][0]["filename"] == path.name
    assert rows["archive"]["source"]["subdirectory"] == "pkg"
    assert (
        rows["vcs"]["source"]["git"]
        == "https://example.org/vcs?rev=release%2F2&subdirectory=pkg#" + "a" * 40
    )
    assert rows["lib"]["sdist"]["size"] == 123
    assert rows["lib"]["sdist"]["upload-time"] == "2026-01-02T01:00:00Z"
    assert rows["lib"]["wheels"][0]["upload-time"] == "2026-01-02T02:00:00.123456Z"

    root = rows["example"]
    assert root["source"] == {"editable": "."}
    assert root["optional-dependencies"]["fast"][0]["extra"] == ["speed"]
    assert [edge["name"] for edge in root["dev-dependencies"]["test"]] == [
        "vcs",
        "archive",
    ]
    assert root["metadata"]["provides-extras"] == ["fast"]


@pytest.mark.parametrize(
    ("setting", "settings", "expected"),
    [
        (
            False,
            {"tool": {"uv": {"package": True}}, "build-system": {"requires": []}},
            "virtual",
        ),
        (True, {"tool": {"uv": {"package": False}}}, "editable"),
    ],
)
def test_uv_package_setting_overrides_build_system(
    tmp_path: Path, setting: bool, settings: dict[str, object], expected: str
) -> None:
    project = {"project": {"name": "app"}, **settings}
    text = write_uv_lock(
        LockInput(uv_packages={"app": setting}), project, project_dir=tmp_path
    )
    (root,) = tomli.loads(text)["package"]

    assert root["source"] == {expected: "."}


@pytest.mark.parametrize(
    "tool", [{"uv": "invalid"}, {"uv": {"package": True}}, {"uv": {"package": "false"}}]
)
def test_uv_lock_ignores_other_tools_package_settings(
    tmp_path: Path, tool: object
) -> None:
    project = {"project": {"name": "app"}, "tool": tool}

    (root,) = tomli.loads(write_uv_lock(LockInput(), project, project_dir=tmp_path))[
        "package"
    ]

    assert root["source"] == {"virtual": "."}


def test_import_uv_packages_reads_only_explicit_choices(tmp_path: Path) -> None:
    root = tmp_path / "pyproject.toml"
    root.write_text(
        '[project]\nname = "root"\n[tool.uv]\npackage = false\n',
        encoding="utf-8",
    )
    member = tmp_path / "source" / "member"
    member.mkdir(parents=True)
    (member / "pyproject.toml").write_text(
        '[project]\nname = "member"\n[tool.uv]\npackage = true\n',
        encoding="utf-8",
    )
    default = tmp_path / "default"
    default.mkdir()
    (default / "pyproject.toml").write_text(
        '[project]\nname="default"\n', encoding="utf-8"
    )
    sources = (
        LocalSource("root", str(tmp_path)),
        LocalSource("member", str(member.parent), subdirectory="member"),
        LocalSource("default", str(default)),
        LocalSource("legacy", str(tmp_path / "legacy")),
    )

    assert read_uv_packages(root, sources) == {"root": False, "member": True}

    root.write_text('[project]\nname="root"\n', encoding="utf-8")

    assert read_uv_packages(root, sources) == {"member": True}


def test_import_uv_packages_reads_members_without_a_root_project(
    tmp_path: Path,
) -> None:
    root = tmp_path / "pyproject.toml"
    root.write_text("[tool.uv]\npackage = true\n", encoding="utf-8")
    member = tmp_path / "member"
    member.mkdir()
    (member / "pyproject.toml").write_text(
        '[project]\nname = "member"\n[tool.uv]\npackage = false\n', encoding="utf-8"
    )

    assert read_uv_packages(root, (LocalSource("member", str(member)),)) == {
        "member": False
    }


@pytest.mark.parametrize(
    "settings", ['[tool]\nuv="invalid"\n', '[tool.uv]\npackage="false"\n']
)
def test_import_uv_packages_validates_a_requested_choice(
    tmp_path: Path, settings: str
) -> None:
    root = tmp_path / "pyproject.toml"
    root.write_text('[project]\nname="app"\n' + settings, encoding="utf-8")

    with pytest.raises(LockValidationError, match=r"tool\.uv"):
        read_uv_packages(root, ())


def test_uv_refuses_a_subdirectory_in_a_local_archive(tmp_path: Path) -> None:
    url = (tmp_path / "source.tar.gz").as_uri()
    pin = ArchivePin("demo", "1", url, _HASH, subdirectory="lib")
    target = ResolveTarget.for_host()
    lock = LockInput(targets={target.label: TargetLock(target, {"demo": pin})})

    with pytest.raises(LockValidationError, match="local archive subdirectory"):
        write_uv_lock(lock, {}, project_dir=tmp_path)


def test_uv_forked_edges_keep_exact_child_identity(tmp_path: Path) -> None:
    targets = {}
    envs = []
    for platform, version in (("linux_x86_64", "1"), ("windows_amd64", "2")):
        target = ResolveTarget.for_declared(
            python_version="3.12", spec=PlatformSpec(platform)
        )
        envs.append(Marker(target.environment_marker_string))
        root = LocalPin("driver", "1", str(tmp_path / "driver"))
        leaf = ArchivePin(
            "leaf", version, f"https://example.org/leaf-{version}.zip", _HASH
        )

        declaration = DependencyDeclaration(
            "leaf[fast]",
            "",
            parent_name="driver",
            dependency_name="leaf",
            dependency_extras=("fast",),
            required_for_parent_extras=("speed",),
        )
        targets[target.label] = TargetLock(
            target,
            {"driver": root, "leaf": leaf},
            {"driver": ("leaf",)},
            dependency_requirements={"driver": {"leaf": (declaration,)}},
        )

    declarations = {
        label: result.target.environment_marker_string
        for label, result in targets.items()
    }
    inputs = LockInput(
        targets=targets, environments=envs, target_environments=declarations
    )
    document = {
        "project": {
            "name": "app",
            "dependencies": [
                "driver[speed]",
                'leaf==2; sys_platform == "win32"',
                'leaf==1; sys_platform == "win32"',
            ],
        }
    }
    rows = tomli.loads(write_uv_lock(inputs, document, project_dir=tmp_path))["package"]
    edges = next(row for row in rows if row["name"] == "driver")[
        "optional-dependencies"
    ]["speed"]

    for lock in targets.values():
        chosen = [
            edge
            for edge in edges
            if Marker(edge["marker"]).evaluate(lock.target.marker_env)
        ]
        assert [(e["name"], e["version"], e["extra"]) for e in chosen] == [
            ("leaf", lock.pins["leaf"].version, ["fast"])
        ]


def test_uv_named_root_and_build_groups(tmp_path: Path) -> None:
    target = ResolveTarget.for_host()
    runtime = LocalPin("runtime", "1", str(tmp_path / "runtime"))
    backend = LocalPin("backend", "1", str(tmp_path / "backend"))
    inputs = LockInput(
        targets={
            target.label: TargetLock(target, {"runtime": runtime, "backend": backend})
        },
        base_group="runtime",
        build_group="build",
        conflicts=(
            ConflictSet(
                (
                    ConflictMember(ConflictKind.GROUP, "runtime"),
                    ConflictMember(ConflictKind.GROUP, "build"),
                )
            ),
        ),
    )

    project = {
        "project": {"name": "app", "dependencies": ["runtime"]},
        "build-system": {"requires": ["backend"]},
    }
    doc = tomli.loads(write_uv_lock(inputs, project, project_dir=tmp_path))
    root = next(row for row in doc["package"] if row["name"] == "app")
    assert root["dev-dependencies"] == {
        "runtime": [{"name": "runtime"}],
        "build": [{"name": "backend"}],
    }
    assert doc["conflicts"] == [
        [{"package": "app", "group": "runtime"}, {"package": "app", "group": "build"}]
    ]
    text = write_uv_lock(
        inputs, project, project_dir=tmp_path, build_requirements=True, script=True
    )

    assert '[manifest]\nrequirements = [\n    { name = "backend" },\n]\n' in text
    assert tomli.loads(text)["manifest"]["requirements"] == [{"name": "backend"}]


def test_uv_rejects_unsupported_vcs(tmp_path: Path) -> None:
    target = ResolveTarget.for_host()
    svn = VcsPin(
        "source",
        "1",
        "svn+https://example.org/repo",
        "https://example.org/repo",
        "1",
        None,
        vcs_type="svn",
    )
    inputs = LockInput(targets={target.label: TargetLock(target, {"source": svn})})
    with pytest.raises(LockValidationError, match="from svn"):
        write_uv_lock(inputs, {"project": {}}, project_dir=tmp_path)


@pytest.mark.parametrize("version", [2, "invalid"], ids=["number", "invalid-text"])
def test_uv_rejects_an_invalid_root_version(tmp_path: Path, version: str | int) -> None:
    document = {"project": {"name": "demo", "version": version}}

    with pytest.raises(LockValidationError, match=r"project\.version"):
        write_uv_lock(LockInput(), document, project_dir=tmp_path)


def test_uv_empty_project_and_minimal_registry_rows(tmp_path: Path) -> None:
    target = ResolveTarget.for_host()
    lock = LockInput(targets={target.label: TargetLock(target, {})}, extras=("empty",))
    project = toml_io.loads('[project]\nname="app"\noptional-dependencies.empty=[]')

    text = write_uv_lock(lock, project, project_dir=tmp_path)
    root = only_table(toml_io.loads(text), "package")

    assert root["optional-dependencies"] == {"empty": []}
    assert "requires-dist" not in table(root, "metadata")

    lock = LockInput(targets={target.label: TargetLock(target, {})})
    text = write_uv_lock(lock, {"project": {"name": "app"}}, project_dir=tmp_path)
    root = only_table(toml_io.loads(text), "package")

    assert root == {"name": "app", "version": "0", "source": {"virtual": "."}}


def test_uv_can_omit_unselected_dynamic_extras(tmp_path: Path) -> None:
    target = ResolveTarget.for_host()
    lock = LockInput(targets={target.label: TargetLock(target, {})})
    project = {"project": {"name": "app", "dynamic": ["optional-dependencies"]}}

    text = write_uv_lock(lock, project, project_dir=tmp_path)
    root = only_table(toml_io.loads(text), "package")

    assert root["name"] == "app"
    assert "optional-dependencies" not in root


def test_uv_reuses_a_resolved_local_root_project(tmp_path: Path) -> None:
    target = ResolveTarget.for_host()
    index = "https://pypi.org/simple"
    pins: dict[str, PinShape] = {
        "app": LocalPin("app", "1", str(tmp_path), editable=True),
        "tool": IndexPin("tool", "2", index),
    }
    lock = LockInput(
        targets={target.label: TargetLock(target, pins, {"tool": ("app",)})},
        dependency_groups=("dev",),
    )
    project = toml_io.loads(
        'project = {name = "app", dynamic = ["version"]}\n'
        "build-system.requires = []\n"
        'dependency-groups.dev = ["tool"]\n'
    )

    text = write_uv_lock(lock, project, project_dir=tmp_path)
    root, tool = tables(toml_io.loads(text), "package")

    assert root["name"] == "app"
    assert root["version"] == "1"
    assert root["source"] == {"editable": "."}
    assert root["dev-dependencies"] == {"dev": [{"name": "tool"}]}
    assert tool["dependencies"] == [{"name": "app"}]


@pytest.mark.parametrize("local", [False, True])
def test_uv_refuses_a_separate_package_with_the_root_name(
    tmp_path: Path, local: bool
) -> None:
    target = ResolveTarget.for_host()
    pin = (
        LocalPin("app", "1", str(tmp_path / "other"))
        if local
        else IndexPin("app", "1", "https://pypi.org/simple")
    )
    lock = LockInput(targets={target.label: TargetLock(target, {"app": pin})})
    project = {"project": {"name": "app", "version": "2"}}

    with pytest.raises(LockValidationError, match="both named 'app'"):
        write_uv_lock(lock, project, project_dir=tmp_path)


def test_uv_refuses_two_pins_with_the_root_name(tmp_path: Path) -> None:
    targets = [
        ResolveTarget.for_declared(
            python_version=version, spec=PlatformSpec("linux_x86_64")
        )
        for version in ("3.12", "3.13")
    ]
    lock = LockInput(
        targets={
            target.label: TargetLock(
                target, {"app": IndexPin("app", str(i), "https://pypi.org/simple")}
            )
            for i, target in enumerate(targets, start=1)
        },
    )
    project = {"project": {"name": "app", "version": "3"}}

    with pytest.raises(LockValidationError, match="both named 'app'"):
        write_uv_lock(lock, project, project_dir=tmp_path)


def test_projectless_uv_export_requires_a_local_row_for_each_member(
    tmp_path: Path,
) -> None:
    target = ResolveTarget.for_host()
    pins = {"member": IndexPin("member", "1", "https://pypi.org/simple")}
    lock = LockInput(
        targets={target.label: TargetLock(target, pins)},
        workspace_members=("member",),
    )

    with pytest.raises(LockValidationError, match="local workspace source"):
        write_uv_lock(lock, {}, project_dir=tmp_path)
    with pytest.raises(LockValidationError, match="exactly one row"):
        write_uv_lock(
            lock,
            {},
            project_dir=tmp_path,
            excluded_workspace=frozenset({"member"}),
        )


@pytest.mark.parametrize("default_groups", [(), ("dev",)])
def test_projectless_uv_export_records_members_and_default_groups(
    tmp_path: Path, default_groups: tuple[str, ...]
) -> None:
    member = tmp_path / "member"
    member.mkdir()
    (member / "pyproject.toml").write_text(
        '[project]\nname = "member"\nversion = "1"\n', encoding="utf-8"
    )
    target = ResolveTarget.for_host()
    pin = LocalPin("member", "1", str(member), editable=True)
    lock = LockInput(
        targets={target.label: TargetLock(target, {"member": pin})},
        workspace_members=("member",),
        default_groups=default_groups,
        workspace_version_overrides=frozenset({"member"}) if default_groups else None,
    )

    project = {"dependency-groups": {"dev": ["member"]}}
    emitted = tomli.loads(write_uv_lock(lock, project, project_dir=tmp_path))

    manifest = emitted["manifest"]
    assert manifest["members"] == ["member"]
    if default_groups:
        assert manifest["dependency-groups"] == {
            "dev": [{"name": "member", "virtual": "member"}]
        }
        assert manifest["default-groups"] == ["dev"]
    else:
        assert "dependency-groups" not in manifest
        assert "default-groups" not in manifest
    assert emitted["package"][0]["source"] == {"virtual": "member"}


def test_uv_registry_paths_use_the_serving_index(tmp_path: Path) -> None:
    target = ResolveTarget.for_host()
    index_dir = tmp_path / "index"
    path = index_dir / "foo" / "foo-1-py3-none-any.whl"
    wheel = WheelArtifact(path.name, path.as_uri(), _HASH, local_path=path)
    # The provider also accepts local find-links files alongside an HTTP index.
    archive = tmp_path / "bar-1.tar.gz"
    sdist = SdistArtifact(archive.name, archive.as_uri(), _HASH, local_path=archive)
    pins: dict[str, PinShape] = {
        "foo": IndexPin("foo", "1", index_dir.as_uri(), wheels=(wheel,)),
        "bar": IndexPin("bar", "1", "https://example.org/simple", sdist=sdist),
        "repo": VcsPin(
            "repo",
            "1",
            "git+https://example.org/repo",
            "https://example.org/repo",
            "b" * 40,
            None,
        ),
    }
    lock = LockInput(targets={target.label: TargetLock(target, pins)})

    project = {
        "project": {"name": "app", "dependencies": ["foo", "foo>=1", "bar", "repo"]}
    }
    text = write_uv_lock(lock, project, project_dir=tmp_path)
    rows = named_packages(toml_io.loads(text), "package")

    assert rows["foo"]["source"] == {"registry": "index"}
    assert only_table(rows["foo"], "wheels")["path"] == "foo/" + path.name
    assert table(rows["bar"], "sdist")["url"] == archive.as_uri()
    assert (
        table(rows["repo"], "source")["git"] == "https://example.org/repo#" + "b" * 40
    )
    assert tables(rows["app"], "dependencies").count({"name": "foo"}) == 1


def test_uv_encodes_conflict_members_in_forked_edges(tmp_path: Path) -> None:
    targets = {}
    base = ResolveTarget.for_host()
    for extra, version in (("cpu", "1"), ("gpu", "2")):
        target = base.with_selection((("extra", extra),))
        pin = ArchivePin(
            "choice", version, f"https://example.org/choice-{version}.zip", _HASH
        )
        targets[target.label] = TargetLock(
            target, {"choice": pin}, package_gates={"choice": (("extra", extra),)}
        )
    conflict = ConflictSet(
        (
            ConflictMember(ConflictKind.EXTRA, "cpu"),
            ConflictMember(ConflictKind.EXTRA, "gpu"),
        )
    )
    environment = Marker(base.environment_marker_string)
    lock = LockInput(
        targets=targets,
        extras=("cpu", "gpu"),
        conflicts=(conflict,),
        environments=[environment],
    )

    project = {
        "project": {
            "name": "app",
            "optional-dependencies": {"cpu": ["choice==1"], "gpu": ["choice==2"]},
        }
    }
    document = tomli.loads(write_uv_lock(lock, project, project_dir=tmp_path))

    assert document["supported-markers"] == [str(environment)]
    assert "resolution-markers" not in document
    root = next(row for row in document["package"] if row["name"] == "app")
    for name, version in (("cpu", "1"), ("gpu", "2")):
        (edge,) = root["optional-dependencies"][name]
        assert edge["version"] == version
        assert "extra-3-app-" + name in edge["marker"]


def test_at_least_one_does_not_exclude_a_joint_uv_selection(tmp_path: Path) -> None:
    target = ResolveTarget.for_host()
    members = (
        ConflictMember(ConflictKind.EXTRA, "cpu"),
        ConflictMember(ConflictKind.EXTRA, "gpu"),
    )
    lock = LockInput(
        targets={target.label: TargetLock(target, {})},
        extras=("cpu", "gpu"),
        conflicts=(ConflictSet(members, ConflictPolicy.AT_LEAST_ONE),),
    )
    project = toml_io.loads(
        '[project]\nname="app"\n[project.optional-dependencies]\ncpu=[]\ngpu=[]'
    )

    document = toml_io.loads(write_uv_lock(lock, project, project_dir=tmp_path))
    root = only_table(document, "package")

    assert "conflicts" not in document
    assert table(root, "metadata")["provides-extras"] == ["cpu", "gpu"]


def test_omitted_members_forward_only_activated_dependency_edges(
    tmp_path: Path,
) -> None:
    target = ResolveTarget.for_host()
    names = ("parent", "first", "second", "leaf", "fast")
    pins = {name: LocalPin(name, "1", str(tmp_path / name)) for name in names}
    extra = DependencyDeclaration(
        "fast[feature]",
        "",
        parent_name="second",
        dependency_name="fast",
        dependency_extras=("feature",),
        required_for_parent_extras=("speed",),
    )
    activate = DependencyDeclaration(
        "second[bundle]",
        "",
        parent_name="first",
        dependency_name="second",
        dependency_extras=("bundle",),
        required_for_parent_extras=("speed",),
    )
    nested = DependencyDeclaration(
        "second[speed]",
        "",
        parent_name="second",
        dependency_name="second",
        dependency_extras=("speed",),
        required_for_parent_extras=("bundle",),
    )
    target_lock = TargetLock(
        target,
        pins,
        {
            "parent": ("first",),
            "first": ("second",),
            "second": ("first", "leaf", "fast"),
        },
        self_extra_requirements={"second": (nested,)},
        dependency_requirements={
            "first": {
                "second": (
                    activate,
                    DependencyDeclaration(
                        "second", "", parent_name="first", dependency_name="second"
                    ),
                )
            },
            "second": {"fast": (extra,)},
        },
    )
    lock = LockInput(targets={target.label: target_lock})
    doc = {"project": {"name": "app", "dependencies": ["parent", "first[speed]"]}}
    output = tomli.loads(
        write_uv_lock(
            lock,
            doc,
            project_dir=tmp_path,
            excluded_workspace=frozenset({"first", "second"}),
        )
    )
    rows = {row["name"]: row for row in output["package"]}
    assert set(rows) == {"app", "parent", "leaf", "fast"}
    assert rows["parent"]["dependencies"] == [{"name": "leaf"}]
    assert {edge["name"] for edge in rows["app"]["dependencies"]} == {
        "parent",
        "leaf",
        "fast",
    }
    assert {"name": "fast", "extra": ["feature"]} in rows["app"]["dependencies"]


def test_target_specific_artifact_policy_cannot_overwrite_an_index_row(
    tmp_path: Path,
) -> None:
    targets = {}
    environments = []
    for platform in ("linux_x86_64", "windows_amd64"):
        target = ResolveTarget.for_declared(
            python_version="3.12", spec=PlatformSpec(platform)
        )
        wheel = WheelArtifact(
            "demo-1-py3-none-any.whl", "https://example.org/demo-1.whl", _HASH
        )
        sdist = SdistArtifact(
            "demo-1.tar.gz", "https://example.org/demo-1.tar.gz", _HASH
        )
        pin = IndexPin(
            "demo",
            "1",
            "https://pypi.org/simple",
            wheels=(wheel,) if platform.startswith("linux") else (),
            sdist=None if platform.startswith("linux") else sdist,
        )
        targets[target.label] = TargetLock(target, {"demo": pin})
        environments.append(Marker(target.environment_marker_string))

    output = tmp_path / "uv.lock"
    output.write_text("existing")
    with pytest.raises(LockValidationError, match="different artifacts"):
        write_uv_lock(
            LockInput(targets=targets, environments=environments),
            {"project": {"name": "app"}},
            project_dir=tmp_path,
            output_path=output,
        )
    assert output.read_text() == "existing"


def test_uv_edges_cover_each_selected_patch_and_platform(tmp_path: Path) -> None:
    driver = IndexPin("driver", "1", "https://pypi.org/simple")
    leaf = IndexPin("leaf", "1", "https://pypi.org/simple")
    consulted = [
        Marker(f'{key} == "{value}"')
        for key, value in (
            ("implementation_name", "cpython"),
            ("os_name", "posix"),
            ("platform_python_implementation", "CPython"),
            ("platform_system", "Linux"),
        )
    ]
    targets = {}
    declarations = {}
    for minor in ("3.11", "3.12", "3.13", "3.14"):
        for platform in ("linux_x86_64", "linux_aarch64"):
            base = ResolveTarget.for_declared(
                python_version=minor, spec=PlatformSpec(platform)
            )
            for target in slices_from_points(base, [Version(minor + ".0")]):
                pins = {"driver": driver}
                children: tuple[str, ...] = ()
                if platform == "linux_x86_64" or minor == "3.11":
                    pins["leaf"] = leaf
                    children = ("leaf",)
                targets[target.label] = TargetLock(
                    target, pins, dependencies={"driver": children}
                )
                declarations[target.label] = environment_declaration(target, consulted)

    lock = LockInput(
        targets=targets,
        environments=[Marker(m) for m in declarations.values()],
        target_environments=declarations,
    )
    project = {
        "project": {
            "name": "app",
            "dependencies": [
                "driver",
                'leaf; platform_machine == "x86_64"',
                'leaf; python_version == "3.11"',
            ],
        }
    }
    document = tomli.loads(write_uv_lock(lock, project, project_dir=tmp_path))
    (resolution,) = document["resolution-markers"]
    scope = Marker(resolution)

    assert not scope.evaluate({"sys_platform": "win32"})
    rows = document["package"]
    for name in ("app", "driver"):
        parent = next(row for row in rows if row["name"] == name)
        (edge,) = [edge for edge in parent["dependencies"] if edge["name"] == "leaf"]
        marker = Marker(edge["marker"])
        assert "python_full_version" not in edge["marker"]
        for result in targets.values():
            environment = dict(result.target.marker_env)
            assert scope.evaluate(environment)
            assert marker.evaluate(environment) == ("leaf" in result.pins)


@pytest.mark.parametrize("package", [None, True, False])
def test_uv_exports_an_unversioned_workspace_edge_to_the_local_checkout(
    tmp_path: Path, package: bool | None
) -> None:
    target = ResolveTarget.for_host()
    local = LocalPin("google", "23.0", str(tmp_path / "google"), editable=True)
    registry = IndexPin("ordinary", "1", "https://pypi.org/simple/")
    locks = LockInput(
        targets={
            target.label: TargetLock(
                target, {"google": local, "ordinary": registry}, {}
            )
        },
        workspace_version_overrides=frozenset({"google", "unselected", "ordinary"}),
        uv_packages={} if package is None else {"google": package},
    )
    project = {
        "project": {
            "name": "sql",
            "version": "1",
            "dependencies": [
                "google>=23.1",
                "ordinary>=1",
                "unselected>=1; python_version < '2'",
            ],
        }
    }
    lock = tomli.loads(write_uv_lock(locks, project, project_dir=tmp_path))
    rows = {item["name"]: item for item in lock["package"]}

    assert rows["google"]["version"] == "23.0"
    kind = "virtual" if package is False else "editable"
    assert rows["google"]["source"] == {kind: "google"}
    assert rows["sql"]["dependencies"] == [{"name": "google"}, {"name": "ordinary"}]
    assert rows["sql"]["metadata"]["requires-dist"][0] == {
        "name": "google",
        kind: "google",
    }
    assert rows["sql"]["metadata"]["requires-dist"][1] == {
        "name": "ordinary",
        "specifier": ">=1",
    }
