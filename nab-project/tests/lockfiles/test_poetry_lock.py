"""Poetry lock inputs, conditional dependencies and installer source fields."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from packaging.markers import Marker

from nab_project import toml_io
from nab_project.lockfile.errors import LockValidationError
from nab_project.lockfile.groups import BASE_MEMBER
from nab_project.lockfile.model import (
    ArchivePin,
    IndexPin,
    LocalPin,
    LockInput,
    SdistArtifact,
    TargetLock,
    VcsPin,
    WheelArtifact,
)
from nab_project.lockfile.native.poetry import write_poetry_lock
from nab_provider.targets.model import (
    ResolveTarget,
)
from nab_provider.targets.selectors import (
    environment_declaration,
)
from nab_provider.targets.tags import PlatformSpec
from nab_test_support.lockfiles import named_packages, only_table, string, table

if TYPE_CHECKING:
    from pathlib import Path

    from nab_test_support.lockfiles import Table

_DIGEST = (("sha256", "ab" * 32),)


@pytest.mark.parametrize(
    ("settings", "field"),
    [
        pytest.param([], "[tool.poetry]", id="tool-table"),
        pytest.param({"source": "primary"}, "tool.poetry.source", id="source-array"),
        pytest.param({"source": [42]}, "tool.poetry.source[1]", id="source-table"),
        pytest.param(
            {"source": [{"name": "primary", "url": 42}]},
            "tool.poetry.source[1]",
            id="source-url",
        ),
        pytest.param(
            {"source": [{"url": "https://example.com/simple/"}]},
            "tool.poetry.source[1]",
            id="source-name",
        ),
    ],
)
def test_poetry_refuses_invalid_configuration(
    settings: object, field: str, tmp_path: Path
) -> None:
    document = {"tool": {"poetry": settings}}

    with pytest.raises(LockValidationError) as error:
        write_poetry_lock(
            LockInput(), document, project_dir=tmp_path, import_tool_settings=True
        )

    assert field in str(error.value)


def test_poetry_qualified_sources_and_optional_selections(tmp_path: Path) -> None:
    archive = ArchivePin("archive", "1", "https://example.org/archive.tar.gz", _DIGEST)
    git = VcsPin(
        "gitdep",
        "1",
        "git+https://example.org/repo",
        "https://example.org/repo",
        "b" * 40,
        "pkg",
        "stable",
    )
    directory = LocalPin(
        "app", "1", str(tmp_path / "src"), editable=True, subdirectory="app"
    )
    wheel = WheelArtifact(
        "dep-1-py3-none-any.whl", "https://example.org/dep-1-py3-none-any.whl", _DIGEST
    )
    dep = IndexPin(
        "dep",
        "1",
        "https://example.org/simple",
        wheels=(wheel,),
        requires_python=">=3.11",
    )

    target = ResolveTarget.for_host()
    pins = {p.name: p for p in (archive, git, directory, dep)}

    selectors = {
        "dep": (BASE_MEMBER, ("extra", "fast")),
        "archive": (("extra", "fast"),),
        "gitdep": (("group", "dev"),),
        "app": (BASE_MEMBER,),
    }
    lock = TargetLock(target, pins, {"app": ("dep",)}, package_gates=selectors)
    inputs = LockInput(
        targets={target.label: lock}, extras=("fast",), dependency_groups=("dev",)
    )

    project = {
        "project": {"name": "app", "optional-dependencies": {"fast": ["archive"]}},
        "dependency-groups": {"dev": ["gitdep"]},
        "tool": {
            "poetry": {
                "source": [
                    {"name": "PyPI", "priority": "primary"},
                    {"name": "private", "url": "https://example.org/simple/"},
                ]
            }
        },
    }

    output = tmp_path / "poetry.lock"
    write_poetry_lock(
        inputs,
        project,
        project_dir=tmp_path,
        output_path=output,
        import_tool_settings=True,
    )
    text = output.read_text()
    document = toml_io.loads(text)
    packages = named_packages(document, "package")

    assert 'files = [\n    { file = "dep-1-py3-none-any.whl", ' in text
    assert "[package.source]" in text
    assert packages["dep"]["source"] == {
        "type": "legacy",
        "reference": "private",
        "url": "https://example.org/simple",
    }
    assert packages["dep"]["python-versions"] == ">=3.11"
    assert not packages["dep"]["optional"]

    assert packages["archive"]["optional"]
    assert table(packages["archive"], "markers")["main"] == 'extra == "fast"'
    assert packages["archive"]["source"] == {
        "type": "url",
        "url": "https://example.org/archive.tar.gz",
    }
    assert document["extras"] == {"fast": ["archive"]}

    source = table(packages["gitdep"], "source")
    assert source["resolved_reference"] == "b" * 40
    assert source["subdirectory"] == "pkg"
    assert packages["gitdep"]["groups"] == ["dev"]

    assert packages["app"]["source"] == {
        "type": "directory",
        "url": "src",
        "subdirectory": "app",
    }
    assert packages["app"]["develop"]
    assert packages["app"]["dependencies"] == {"dep": "*"}


@pytest.mark.parametrize("subdirectory", [None, "./"])
def test_local_archive_uses_a_lock_relative_file_source(
    tmp_path: Path, subdirectory: str | None
) -> None:
    archive = tmp_path / "source files" / "demo-1.tar.gz"
    pin = ArchivePin("demo", "1", archive.as_uri(), _DIGEST, subdirectory=subdirectory)
    target = ResolveTarget.for_host()
    lock = LockInput(targets={target.label: TargetLock(target, {"demo": pin})})
    output = tmp_path / "locks" / "poetry.lock"
    output.parent.mkdir()

    write_poetry_lock(lock, {}, project_dir=tmp_path, output_path=output)
    package = only_table(toml_io.load_path(output), "package")

    assert package["source"] == {"type": "file", "url": "../source files/demo-1.tar.gz"}
    assert package["files"] == [{"file": archive.name, "hash": "sha256:" + "ab" * 32}]


def test_poetry_refuses_an_archive_subdirectory(tmp_path: Path) -> None:
    pin = ArchivePin(
        "demo", "1", "https://example.org/demo.tar.gz", _DIGEST, subdirectory="lib"
    )
    target = ResolveTarget.for_host()
    lock = LockInput(targets={target.label: TargetLock(target, {"demo": pin})})

    with pytest.raises(LockValidationError, match="archive subdirectory"):
        write_poetry_lock(lock, {}, project_dir=tmp_path)


def test_poetry_registry_and_direct_files(tmp_path: Path) -> None:
    wheel = WheelArtifact(
        "demo-1-py3-none-any.whl",
        "https://files.example.org/demo-1-py3-none-any.whl",
        _DIGEST,
    )
    target = ResolveTarget.for_host()

    def lock(pin: IndexPin) -> Table:
        """Render one release against the project's configured package sources."""
        inputs = LockInput(targets={target.label: TargetLock(target, {pin.name: pin})})
        text = write_poetry_lock(inputs, {}, project_dir=tmp_path)
        return only_table(toml_io.loads(text), "package")

    assert "source" not in lock(
        IndexPin("demo", "1", "https://pypi.org/simple/", wheels=(wheel,))
    )
    assert lock(IndexPin("demo", "1", "https://example.org/simple", wheels=(wheel,)))[
        "source"
    ] == {"type": "url", "url": wheel.url}
    local = WheelArtifact(
        wheel.filename, wheel.url, _DIGEST, local_path=tmp_path / wheel.filename
    )
    assert lock(IndexPin("demo", "1", "local", wheels=(local,)))["source"] == {
        "type": "file",
        "url": wheel.filename,
    }
    sdist = SdistArtifact("demo-1.tar.gz", "https://example.org/demo-1.tar.gz", _DIGEST)
    with pytest.raises(LockValidationError, match=r"tool\.poetry\.source"):
        lock(
            IndexPin(
                "demo", "1", "https://example.org/simple", sdist=sdist, wheels=(wheel,)
            )
        )


@pytest.mark.parametrize(
    ("kind", "url", "problem"),
    [
        ("hg", "https://example.org/repo", "from hg"),
        ("git", "", "Git repository URL"),
    ],
)
def test_invalid_poetry_vcs_sources(
    kind: str, url: str, problem: str, tmp_path: Path
) -> None:
    target = ResolveTarget.for_host()
    vcs = VcsPin("dep", "1", f"{kind}+{url}", url, "b" * 40, None, vcs_type=kind)
    inputs = LockInput(targets={target.label: TargetLock(target, {"dep": vcs})})
    with pytest.raises(LockValidationError, match=problem):
        write_poetry_lock(inputs, {}, project_dir=tmp_path)


@pytest.mark.parametrize(
    ("project", "expected"),
    [
        (
            {"project": {"dependencies": []}},
            "1c4b7d03605c20e6f96a02bca2daeba973554885fab37a188c1e5effbd8e352c",
        ),
        (
            {"dependency-groups": {"docs": ["sphinx"]}},
            "cb9a70d40b5d5ab249584b17e5e6d5294e62ed991aa78ceb437050ad8e684476",
        ),
        (
            {"tool": {"poetry": {"dependencies": {"python": "^3.13"}}}},
            "f01b553f3895e558c34b4f10542e05acdef39bf0527c8090bd136d914dc73f94",
        ),
    ],
)
def test_freshness_matches_poetry(
    project: Table, expected: str, tmp_path: Path
) -> None:
    # Poetry 2.5.2 uses a different hash input when only legacy declarations exist.
    target = ResolveTarget.for_host()
    pin = LocalPin("demo", "1", str(tmp_path / "demo"))
    value = LockInput(targets={target.label: TargetLock(target, {"demo": pin})})
    doc = toml_io.loads(
        write_poetry_lock(
            value, project, project_dir=tmp_path, import_tool_settings=True
        )
    )

    assert table(doc, "metadata")["content-hash"] == expected
    assert only_table(doc, "package")["source"] == {"type": "directory", "url": "demo"}


def test_poetry_package_markers_respect_the_resolved_targets(tmp_path: Path) -> None:
    pin = LocalPin("demo", "1", str(tmp_path / "demo"))
    targets = [
        ResolveTarget.for_declared(python_version=python, spec=PlatformSpec(platform))
        for python in ("3.12", "3.13", "3.14", "3.15")
        for platform in ("linux_x86_64", "windows_amd64", "macos_arm64")
    ]
    consulted = [
        Marker('implementation_name == "cpython"'),
        Marker('os_name == "posix"'),
        Marker('platform_python_implementation == "CPython"'),
    ]
    lock = LockInput(
        targets={target.label: TargetLock(target, {"demo": pin}) for target in targets},
        environments=[
            Marker(environment_declaration(target, consulted)) for target in targets
        ],
    )

    text = write_poetry_lock(lock, {}, project_dir=tmp_path)
    row = only_table(toml_io.loads(text), "package")
    marker = Marker(string(table(row, "markers"), "main"))

    for target in targets:
        assert marker.evaluate(target.marker_env)
    for python, platform in (("3.11", "linux_x86_64"), ("3.13", "linux_aarch64")):
        excluded = ResolveTarget.for_declared(
            python_version=python, spec=PlatformSpec(platform)
        )
        assert not marker.evaluate(excluded.marker_env)
