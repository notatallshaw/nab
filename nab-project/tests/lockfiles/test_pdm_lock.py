"""PDM consumes one file record per artifact and one marker per group set."""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import pytest
import tomli
from packaging.markers import Marker
from packaging.tags import Tag

from nab_project import toml_io
from nab_project.lockfile.errors import LockValidationError
from nab_project.lockfile.groups import BASE_MEMBER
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
from nab_project.lockfile.native.pdm import write_pdm_lock
from nab_provider.targets.model import ResolveTarget
from nab_provider.targets.tags import PlatformSpec
from nab_test_support.lockfiles import named_packages, only_table, string, table, tables

if TYPE_CHECKING:
    from pathlib import Path

_DIGEST = (("sha256", "ab" * 32),)


@pytest.mark.parametrize(
    ("document", "field"),
    [
        pytest.param({"tool": {"pdm": []}}, "tool.pdm", id="tool-table"),
        pytest.param(
            {"dependency-groups": {"dev": "ruff"}},
            "dependency-groups.dev",
            id="modern-group",
        ),
        pytest.param(
            {"tool": {"pdm": {"dev-dependencies": {"dev": "ruff"}}}},
            "tool.pdm.dev-dependencies.dev",
            id="legacy-group",
        ),
    ],
)
def test_pdm_refuses_invalid_configuration(
    document: dict[str, object], field: str, tmp_path: Path
) -> None:
    with pytest.raises(LockValidationError) as error:
        write_pdm_lock(
            LockInput(), document, project_dir=tmp_path, import_tool_settings=True
        )

    assert field in str(error.value)


def test_source_files_and_groups(tmp_path: Path) -> None:
    target = ResolveTarget.for_declared(
        python_version="3.12", spec=PlatformSpec("windows_amd64")
    )
    wheel = WheelArtifact(
        "demo-1-py3-none-any.whl",
        "unused",
        _DIGEST,
        local_path=tmp_path / "demo-1-py3-none-any.whl",
    )
    sdist = SdistArtifact("demo-1.tar.gz", "https://example.org/demo-1.tar.gz", _DIGEST)

    pins: dict[str, PinShape] = {
        "demo": IndexPin(
            "demo",
            "1",
            "https://example.org/simple",
            sdist=sdist,
            wheels=(wheel,),
            requires_python=">=3.10",
        ),
        "plain": IndexPin(
            "plain",
            "1",
            "https://example.org/simple",
            sdist=SdistArtifact(
                "plain-1.tar.gz", "https://example.org/plain-1.tar.gz", _DIGEST
            ),
        ),
        "app": LocalPin(
            "app", "1", str(tmp_path / "app"), editable=True, subdirectory="pkg"
        ),
        "source": VcsPin(
            "source",
            "2",
            "git+https://example.org/repo",
            "https://example.org/repo",
            "a" * 40,
            None,
            "v2",
        ),
        "archive": ArchivePin(
            "archive", "3", "https://example.org/archive.zip", _DIGEST
        ),
    }

    lock = TargetLock(
        target,
        pins,
        {"app": ("demo",)},
        package_gates={
            "app": (BASE_MEMBER,),
            "demo": (BASE_MEMBER, ("group", "test")),
            "source": (("extra", "docs"),),
            "archive": (("group", "test"),),
        },
    )
    inputs = LockInput(
        targets={target.label: lock}, dependency_groups=("test",), extras=("docs",)
    )
    destination = tmp_path / "pdm.lock"

    write_pdm_lock(
        inputs,
        {
            "tool": {"pdm": {"dev-dependencies": {"Test": ["archive"]}}},
            "dependency-groups": {"test": ["demo"]},
        },
        project_dir=tmp_path,
        output_path=destination,
        import_tool_settings=True,
    )

    text = destination.read_text()
    doc = toml_io.loads(text)
    rows = named_packages(doc, "package")

    assert f'files = [\n    {{ url = "{(tmp_path / wheel.filename).as_uri()}", ' in text
    assert "[[metadata.targets]]" in text
    assert "requires_python" not in rows["plain"]
    assert rows["app"]["path"] == "app"
    assert rows["app"]["editable"]
    assert rows["app"]["subdirectory"] == "pkg"
    assert rows["app"]["dependencies"] == ["demo"]
    assert rows["app"]["version"] == "1"

    assert rows["demo"]["groups"] == ["default", "test"]
    assert rows["demo"]["requires_python"] == ">=3.10"
    assert {string(f, "url") for f in tables(rows["demo"], "files")} == {
        (tmp_path / wheel.filename).as_uri(),
        sdist.url,
    }

    assert rows["source"]["groups"] == ["docs"]
    assert rows["source"]["git"] == "https://example.org/repo"
    assert rows["source"]["ref"] == "v2"
    assert rows["source"]["revision"] == "a" * 40
    assert rows["archive"]["files"] == [
        {"url": "https://example.org/archive.zip", "hash": "sha256:" + "ab" * 32}
    ]

    assert table(doc, "metadata")["targets"] == [
        {
            "requires_python": "==3.12.*",
            "platform": "windows_amd64",
            "implementation": "cpython",
            "gil_disabled": False,
        }
    ]


def test_groups_and_versions_follow_the_resolved_platform(tmp_path: Path) -> None:
    targets = {}
    envs = []
    for platform, version in (("linux_x86_64", "1"), ("macos_arm64", "2")):
        target = ResolveTarget.for_declared(
            python_version="3.13", spec=PlatformSpec(platform)
        )
        pin = ArchivePin(
            "choice", version, f"https://example.org/choice-{version}.zip", _DIGEST
        )
        targets[target.label] = TargetLock(
            target, {"choice": pin}, package_gates={"choice": (("group", "dev"),)}
        )
        envs.append(Marker(target.environment_marker_string))
    lock = LockInput(targets=targets, environments=envs, dependency_groups=("dev",))
    rows = tomli.loads(write_pdm_lock(lock, {}, project_dir=tmp_path))["package"]
    for value in targets.values():
        active = [
            row
            for row in rows
            if Marker(row["marker"]).evaluate(value.target.marker_env)
        ]
        assert [row["version"] for row in active] == [value.pins["choice"].version]
        assert active[0]["groups"] == ["dev"]


@pytest.mark.parametrize("mixed", [False, True])
def test_pdm_refuses_graalpy_targets(tmp_path: Path, *, mixed: bool) -> None:
    implementations = ("cpython", "graalpy") if mixed else ("graalpy",)
    targets = {}
    for implementation in implementations:
        target = ResolveTarget.for_declared(
            python_version="3.13",
            spec=PlatformSpec("linux_x86_64"),
            implementation=implementation,
            multi_implementation=mixed,
        )
        targets[target.label] = TargetLock(target, {})

    with pytest.raises(LockValidationError, match="GraalPy"):
        write_pdm_lock(LockInput(targets=targets), {}, project_dir=tmp_path)


@pytest.mark.parametrize(
    ("fallback", "supported"),
    [
        (None, False),
        ("cp312-cp312-linux_loongarch64", False),
        ("cp313-cp313-linux_loongarch64", True),
        ("py3-none-any", True),
        ("cp313-cp313-manylinux_2_36_loongarch64.linux_loongarch64", True),
        ("sdist", True),
    ],
)
def test_pdm_loongarch_needs_an_installable_artifact(
    tmp_path: Path, fallback: str | None, *, supported: bool
) -> None:
    target = ResolveTarget.for_declared(
        python_version="3.13",
        spec=PlatformSpec("linux_loongarch64", runs_on_libc=(2, 39)),
    )
    tags = ["cp313-cp313-manylinux_2_36_loongarch64"]
    sdist = None
    if fallback == "sdist":
        sdist = SdistArtifact(
            "demo-1.tar.gz", "https://example.org/demo-1.tar.gz", _DIGEST
        )
    elif fallback:
        tags.append(fallback)

    wheels = tuple(
        WheelArtifact(
            f"demo-1-{tag}.whl", f"https://example.org/demo-1-{tag}.whl", _DIGEST
        )
        for tag in tags
    )
    pin = IndexPin("demo", "1", "https://example.org/simple", sdist, wheels)
    lock = LockInput(targets={target.label: TargetLock(target, {"demo": pin})})

    if supported:
        result = tomli.loads(write_pdm_lock(lock, {}, project_dir=tmp_path))
        assert (
            result["metadata"]["targets"][0]["platform"] == "manylinux_2_39_loongarch64"
        )
    else:
        with pytest.raises(LockValidationError, match=r"demo.*pylock"):
            write_pdm_lock(lock, {}, project_dir=tmp_path)


def test_pdm_refuses_android_targets(tmp_path: Path) -> None:
    target = ResolveTarget.for_declared(
        python_version="3.13",
        spec=PlatformSpec("android_arm64_v8a", android_api_level=24),
    )
    lock = LockInput(targets={target.label: TargetLock(target, {})})

    with pytest.raises(LockValidationError, match="Android"):
        write_pdm_lock(lock, {}, project_dir=tmp_path)


def test_pdm_refuses_colliding_groups_and_unsupported_digests(tmp_path: Path) -> None:
    with pytest.raises(LockValidationError, match="distinct names"):
        write_pdm_lock(
            LockInput(extras=("dev",), dependency_groups=("dev",)),
            {},
            project_dir=tmp_path,
        )
    target = ResolveTarget.for_host()
    pin = ArchivePin(
        "source", "1", "https://example.org/source.zip", (("md5", "ab" * 16),)
    )
    with pytest.raises(LockValidationError, match="digest"):
        write_pdm_lock(
            LockInput(targets={target.label: TargetLock(target, {"source": pin})}),
            {},
            project_dir=tmp_path,
        )


@pytest.mark.parametrize(
    ("platforms", "expected"),
    [
        (["linux_x86_64", "manylinux_2_17_x86_64"], "manylinux_2_17_x86_64"),
        (["win32"], "windows_x86"),
        (["macosx_14_0_arm64"], "macos_14_0_arm64"),
    ],
)
def test_host_platform_uses_native_installer_names(
    platforms: list[str], expected: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = ResolveTarget.for_host()
    tags = (Tag("py3", "none", value) for value in platforms)
    monkeypatch.setattr("nab_project.lockfile.native.pdm.sys_tags", lambda: tags)
    pin = VcsPin(
        "demo",
        "1",
        "git+https://example.com/demo",
        "https://example.com/demo",
        "a" * 40,
    )
    lock = LockInput(targets={target.label: TargetLock(target, {"demo": pin})})
    result = tomli.loads(write_pdm_lock(lock, {}, project_dir=tmp_path))
    assert result["metadata"]["targets"][0]["platform"] == expected
    assert result["package"][0]["groups"] == ["default"]


@pytest.mark.parametrize("platform", ["windows_x86", "windows_x86_on_amd64"])
def test_declared_win32_uses_pdm_x86_platform(tmp_path: Path, platform: str) -> None:
    target = ResolveTarget.for_declared(
        python_version="3.13", spec=PlatformSpec(platform)
    )
    lock = LockInput(targets={target.label: TargetLock(target, {})})

    result = tomli.loads(write_pdm_lock(lock, {}, project_dir=tmp_path))

    assert result["metadata"]["targets"][0]["platform"] == "windows_x86"


def test_declared_macos_and_patch_target(tmp_path: Path) -> None:
    target = ResolveTarget.for_declared(
        python_version="3.13",
        python_full_version="3.13.1",
        spec=PlatformSpec("macos_arm64", runs_on_macos=(12, 0)),
        multi_implementation=True,
    )
    lock = LockInput(targets={target.label: TargetLock(target, {})})
    result = tomli.loads(write_pdm_lock(lock, {}, project_dir=tmp_path))
    assert result["metadata"]["targets"] == [
        {"requires_python": "==3.13.1", "platform": "macos_12_0_arm64"}
    ]


def test_refuse_group_specific_environment_disagreement(tmp_path: Path) -> None:
    targets = {}
    envs = []
    archive = ArchivePin("foo", "1", "https://example.org/foo.zip", _DIGEST)
    for platform, selector in (("linux_x86_64", "one"), ("windows_amd64", "two")):
        target = ResolveTarget.for_declared(
            python_version="3.12", spec=PlatformSpec(platform)
        )
        targets[target.label] = TargetLock(
            target, {"foo": archive}, package_gates={"foo": (("group", selector),)}
        )
        envs.append(Marker(target.environment_marker_string))
    lock = LockInput(
        targets=targets, environments=envs, dependency_groups=("one", "two")
    )
    with pytest.raises(
        LockValidationError, match="distinct group environments for foo"
    ):
        write_pdm_lock(lock, {}, project_dir=tmp_path)


def test_wheel_only_index_release_requires_a_download_location(tmp_path: Path) -> None:
    target = ResolveTarget.for_host()
    wheel = WheelArtifact("demo-1-py3-none-any.whl", "", _DIGEST)
    package = IndexPin("demo", "1", "https://example.org/simple", wheels=(wheel,))
    lock = LockInput(targets={target.label: TargetLock(target, {"demo": package})})
    with pytest.raises(LockValidationError, match="no download URL"):
        write_pdm_lock(lock, {}, project_dir=tmp_path)

    url = "https://example.org/demo-1-py3-none-any.whl"
    wheel = WheelArtifact("demo-1-py3-none-any.whl", url, _DIGEST)
    wheel_only = IndexPin("demo", "1", "https://example.org/simple", wheels=(wheel,))
    complete = LockInput(
        targets={target.label: TargetLock(target, {"demo": wheel_only})}
    )
    (row,) = tomli.loads(write_pdm_lock(complete, {}, project_dir=tmp_path))["package"]

    assert row["files"] == [{"url": url, "hash": "sha256:" + "ab" * 32}]


@pytest.mark.parametrize("kind", ["git", "hg"])
def test_local_vcs_url_records_localhost_and_the_changeset(
    tmp_path: Path, kind: str
) -> None:
    repository = (tmp_path / "release source").as_uri()
    revision = "a" * 40
    pin = VcsPin(
        "demo",
        "1",
        f"{kind}+{repository}@{revision}",
        repository,
        revision,
        None,
        vcs_type=kind,
    )
    target = ResolveTarget.for_host()
    inputs = LockInput(targets={target.label: TargetLock(target, {"demo": pin})})

    text = write_pdm_lock(inputs, {}, project_dir=tmp_path)
    row = only_table(toml_io.loads(text), "package")
    url = urlsplit(string(row, kind))

    assert url.hostname == "localhost"
    assert url.path == urlsplit(repository).path
    assert row["revision"] == revision
