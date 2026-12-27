"""Generated metadata for a repeatable declared source follows its verified identity."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tarfile
from functools import partial
from pathlib import Path

import pytest
from packaging.version import Version

from nab_index.cache import OnDiskCache
from nab_index.http.httpx import HttpxAsyncTransport
from nab_project._resolve.cache import resolve_cache_scope
from nab_project._sources.materialize import extract_source_metadata
from nab_project.inputs import ResolveInputs
from nab_project.resolve import resolve_for_targets
from nab_provider.errors import SourceBuildPolicyError, UnsupportedSdistError
from nab_provider.policy import BuildPolicy
from nab_provider.sources.model import ArchiveSource, LocalSource, VcsSource
from nab_provider.sources.vcs_admission import VcsConfig
from nab_provider.targets.matrix import (
    Matrix,
)
from nab_provider.targets.model import (
    ResolveTarget,
)
from nab_provider.targets.tags import PlatformSpec

from ..data import DATA_DIR
from ..data.backends.cache_backend import CacheBackendSettings

_BACKEND = DATA_DIR / "backends" / "cache_backend.py"
_GIT = shutil.which("git")


def _configure_backend(source: Path, settings: CacheBackendSettings) -> None:
    (source / "cache-backend.json").write_text(
        json.dumps(settings._asdict()), encoding="utf-8"
    )


@pytest.fixture
def source(tmp_path: Path) -> Path:
    tree = tmp_path / "checkout"
    tree.mkdir()
    (tree / "pyproject.toml").write_text(
        '[build-system]\nrequires=[]\nbuild-backend="backend"\nbackend-path=["."]\n',
        encoding="utf-8",
    )
    shutil.copyfile(_BACKEND, tree / "backend.py")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="app"\ndependencies=["pkg"]\n', encoding="utf-8"
    )
    return tree


def _version(
    project: Path, inputs: ResolveInputs, cache: Path | None, *, offline: bool = False
) -> Version:
    result = resolve_for_targets(
        project / "pyproject.toml",
        HttpxAsyncTransport(),
        targets=(ResolveTarget.for_host(),),
        inputs=inputs,
        cache_dir=cache,
        offline=offline,
    )
    result.raise_for_failure()
    return result.target_results[0].pins["pkg"]


def test_targets_share_the_first_local_manifest(tmp_path: Path) -> None:
    manifest = tmp_path / "pyproject.toml"
    original = '[project]\nname="pkg"\nversion="1"\ndependencies=["first"]\n'
    manifest.write_text(original, encoding="utf-8")
    read = partial(
        extract_source_metadata,
        tmp_path,
        descriptor="local pkg",
        kind="local",
        policy=BuildPolicy.NEVER,
        offline=True,
        build_config=None,
        tree=LocalSource("pkg", str(tmp_path)),
    )

    with resolve_cache_scope(None):
        initial = read()
        manifest.write_text(original.replace("first", "other"), encoding="utf-8")
        assert read() is initial
        assert [req.name for req in initial.requires_dist] == ["first"]

    with resolve_cache_scope(None):
        assert [req.name for req in read().requires_dist] == ["other"]


def test_local_backend_runs_once_per_matrix(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs = ResolveInputs(
        local_sources=(LocalSource("pkg", str(source)),),
        build_policy=BuildPolicy.BUILD_LOCAL,
        assume_universal_deps=True,
    )
    targets = Matrix(
        python=">=3.11,<3.13", platforms=(PlatformSpec("linux_x86_64"),)
    ).expand()

    for version in ("1", "2"):
        monkeypatch.setenv("SOURCE_TEST_VERSION", version)
        result = resolve_for_targets(
            tmp_path / "pyproject.toml",
            HttpxAsyncTransport(),
            targets=targets,
            inputs=inputs,
            offline=True,
        )

        result.raise_for_failure()
        pins = [str(target.pins["pkg"]) for target in result.target_results]
        assert pins == [version, version]

    assert (source / "builds").read_text(encoding="utf-8").splitlines() == ["1", "2"]


def test_local_host_build_still_requires_permission_on_a_declared_target(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs = ResolveInputs(
        local_sources=(LocalSource("pkg", str(source)),),
        build_policy=BuildPolicy.BUILD_LOCAL,
    )
    (declared,) = Matrix(
        python="==3.11", platforms=(PlatformSpec("linux_x86_64"),)
    ).expand()
    monkeypatch.setenv("SOURCE_TEST_VERSION", "1")

    with pytest.raises(SourceBuildPolicyError):
        resolve_for_targets(
            tmp_path / "pyproject.toml",
            HttpxAsyncTransport(),
            targets=(ResolveTarget.for_host(), declared),
            inputs=inputs,
            offline=True,
        )

    assert (source / "builds").read_text(encoding="utf-8").splitlines() == ["1"]


def test_replacing_a_local_directory_rebuilds_its_metadata(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = partial(
        extract_source_metadata,
        source,
        descriptor="local source 'pkg'",
        policy=BuildPolicy.BUILD_LOCAL,
        kind="local",
        offline=True,
        build_config=ResolveInputs(),
    )

    with resolve_cache_scope(None):
        monkeypatch.setenv("SOURCE_TEST_VERSION", "1")
        assert read().version == Version("1")

        previous = source.rename(tmp_path / "previous")
        shutil.copytree(previous, source)
        monkeypatch.setenv("SOURCE_TEST_VERSION", "2")
        assert read().version == Version("2")


def test_local_directory_removed_before_the_backend_runs(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def remove_checkout(path: Path) -> Path:
        path.rename(tmp_path / "removed")
        return path

    monkeypatch.setattr("nab_project._sources.materialize.realpath", remove_checkout)
    inputs = ResolveInputs(local_sources=(LocalSource("pkg", str(source)),))

    with pytest.raises(UnsupportedSdistError, match=r"no pyproject\.toml or setup\.py"):
        _version(tmp_path, inputs, None)


def test_local_cache_follows_source_contents_and_selective_clear(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    version_file = source / "data" / "version.txt"
    version_file.parent.mkdir()
    version_file.write_text("1", encoding="utf-8")
    git_dir = source / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (source / ".gitignore").write_text("data/\n", encoding="utf-8")
    _configure_backend(
        source,
        CacheBackendSettings(version_file="data/version.txt", build_log="../builds"),
    )
    inputs = ResolveInputs(
        local_sources=(LocalSource("pkg", str(source), cache_built_metadata=True),),
        build_policy=BuildPolicy.BUILD_LOCAL,
    )
    cache = tmp_path / "cache"
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.setenv("SOURCE_TEST_VERSION", "0")

    assert _version(tmp_path, inputs, cache) == Version("1.0")
    assert _version(tmp_path, inputs, cache) == Version("1.0")
    assert (tmp_path / "builds").read_text(encoding="utf-8").splitlines() == ["1.0"]

    version_file.write_text("2", encoding="utf-8")
    assert _version(tmp_path, inputs, cache) == Version("2.0")

    monkeypatch.setenv("SOURCE_TEST_VERSION", "1")
    assert _version(tmp_path, inputs, cache) == Version("2.0")
    with pytest.raises(SourceBuildPolicyError):
        _version(tmp_path, inputs.replace(build_policy=BuildPolicy.NEVER), cache)
    OnDiskCache(cache, "").clear_cache(kind="build-metadata")
    assert _version(tmp_path, inputs, cache) == Version("2.1")


@pytest.mark.parametrize("layout", ["linked", "nested", "cache-inside"])
def test_local_cache_declines_when_it_cannot_cover_the_declared_tree(
    layout: str, source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_backend(source, CacheBackendSettings(build_log="../builds"))
    cache = tmp_path / "cache"
    if layout == "linked":
        (source / ".git").write_text("gitdir: ../external-git\n", encoding="utf-8")
    elif layout == "nested":
        git = tmp_path / ".git"
        git.mkdir()
        (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    else:
        cache = source / "cache"

    inputs = ResolveInputs(
        local_sources=(LocalSource("pkg", str(source), cache_built_metadata=True),),
        build_policy=BuildPolicy.BUILD_LOCAL,
    )
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.setenv("SOURCE_TEST_VERSION", "1")

    assert _version(tmp_path, inputs, cache) == Version("1")
    monkeypatch.setenv("SOURCE_TEST_VERSION", "2")
    assert _version(tmp_path, inputs, cache) == Version("2")


def test_local_cache_declines_when_the_backend_changes_its_source(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    edited = source / "version.txt"
    edited.write_text("1", encoding="utf-8")
    _configure_backend(
        source,
        CacheBackendSettings(
            version_file="version.txt",
            next_version="2",
            include_environment_version=False,
            build_log="../builds",
        ),
    )
    inputs = ResolveInputs(
        local_sources=(LocalSource("pkg", str(source), cache_built_metadata=True),),
        build_policy=BuildPolicy.BUILD_LOCAL,
    )
    cache = tmp_path / "cache"
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")

    assert _version(tmp_path, inputs, cache) == Version("1")
    assert _version(tmp_path, inputs, cache) == Version("2")

    # Restoring the original inputs must not recover a result from the build
    # that changed the tree behind the fingerprint.
    edited.write_text("1", encoding="utf-8")
    assert _version(tmp_path, inputs, cache) == Version("1")
    assert (tmp_path / "builds").read_text(encoding="utf-8").splitlines() == [
        "1",
        "2",
        "1",
    ]


def _git(source: Path, *args: str) -> str:
    assert _GIT is not None
    result = subprocess.run(  # noqa: S603 - the local Git fixture receives fixed arguments
        [_GIT, *args],
        cwd=source,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return result.stdout.strip()


def _commit_source_revision(source: Path, message: str) -> str:
    _git(
        source,
        "-c",
        "user.name=Nab test",
        "-c",
        "user.email=nab@example.test",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "--allow-empty",
        "-m",
        message,
    )
    return _git(source, "rev-parse", "HEAD")


@pytest.mark.skipif(_GIT is None, reason="requires Git for local checkout")
def test_git_cache_follows_the_resolved_commit(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in tuple(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    git_config = tmp_path / "gitconfig"
    git_config.touch()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(git_config))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(git_config))
    _git(source, "init", "--quiet")
    _git(source, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(source, "add", "backend.py", "pyproject.toml")
    first = _commit_source_revision(source, "Initial backend")

    git = VcsSource("pkg", f"git+{source.as_uri()}@main", cache_built_metadata=True)
    inputs = ResolveInputs(
        vcs=VcsConfig(require_pin=False),
        vcs_sources=(git,),
        build_policy=BuildPolicy.BUILD_REMOTE,
    )
    cache = tmp_path / "cache"
    read = partial(_version, tmp_path, offline=True)

    monkeypatch.setenv("SOURCE_TEST_VERSION", "1")
    assert read(inputs, cache) == Version("1")
    monkeypatch.setenv("SOURCE_TEST_VERSION", "2")
    assert read(inputs, cache) == Version("1")
    assert read(inputs, None) == Version("2")

    default = inputs.replace(vcs_sources=(VcsSource("pkg", git.url),))
    assert read(default, cache) == Version("2")
    with pytest.raises(SourceBuildPolicyError):
        read(inputs.replace(build_policy=BuildPolicy.NEVER), cache)

    second = _commit_source_revision(source, "Move main")

    assert second != first
    assert read(inputs, cache) == Version("2")


@pytest.mark.skipif(
    not hasattr(tarfile, "data_filter"), reason="requires the tar data filter"
)
def test_archive_cache_follows_the_hash_and_selective_clear(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "cache"

    def pack() -> ResolveInputs:
        archive = Path(
            shutil.make_archive(str(tmp_path / "pkg"), "gztar", tmp_path, source.name)
        )
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        entry = ArchiveSource(
            "pkg", f"{archive.as_uri()}#sha256={digest}", cache_built_metadata=True
        )
        return ResolveInputs(
            archive_sources=(entry,), build_policy=BuildPolicy.BUILD_REMOTE
        )

    inputs = pack()
    monkeypatch.setenv("SOURCE_TEST_VERSION", "1")
    assert _version(tmp_path, inputs, cache) == Version("1")
    monkeypatch.setenv("SOURCE_TEST_VERSION", "2")
    assert _version(tmp_path, inputs, cache) == Version("1")

    (source / "revision").write_text("updated", encoding="utf-8")
    changed = pack()
    assert _version(tmp_path, changed, cache) == Version("2")
    monkeypatch.setenv("SOURCE_TEST_VERSION", "3")
    OnDiskCache(cache, "").clear_cache(kind="build-metadata")
    assert _version(tmp_path, changed, cache) == Version("3")
