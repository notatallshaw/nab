"""Generated metadata for a repeatable declared source follows its verified identity."""

from __future__ import annotations

import hashlib
import shutil
import tarfile
from pathlib import Path

import pytest
from packaging.version import Version

from nab_index.cache import OnDiskCache
from nab_index.httpx_async_transport import HttpxAsyncTransport
from nab_index.vcs import VcsClone
from nab_project.inputs import ResolveInputs
from nab_project.resolve import resolve_for_targets
from nab_provider.errors import SourceBuildPolicyError
from nab_provider.policy import ArchiveSource, BuildPolicy, VcsSource
from nab_provider.target import ResolveTarget
from nab_provider.vcs_admission import VcsConfig

_BACKEND = """\
import os
from pathlib import Path

def prepare_metadata_for_build_wheel(metadata_directory, config_settings=None):
    version = os.environ["SOURCE_TEST_VERSION"]
    dest = Path(metadata_directory) / f"pkg-{version}.dist-info"
    dest.mkdir()
    text = f"Metadata-Version: 2.4\\nName: pkg\\nVersion: {version}\\n"
    (dest / "METADATA").write_text(text, encoding="utf-8")
    return dest.name
"""


@pytest.fixture
def source(tmp_path: Path) -> Path:
    tree = tmp_path / "checkout"
    tree.mkdir()
    (tree / "pyproject.toml").write_text(
        '[build-system]\nrequires=[]\nbuild-backend="backend"\nbackend-path=["."]\n',
        encoding="utf-8",
    )
    (tree / "backend.py").write_text(_BACKEND, encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="app"\ndependencies=["pkg"]\n', encoding="utf-8"
    )
    return tree


def _version(project: Path, inputs: ResolveInputs, cache: Path | None) -> Version:
    result = resolve_for_targets(
        project / "pyproject.toml",
        HttpxAsyncTransport(),
        targets=(ResolveTarget.for_host(),),
        inputs=inputs,
        cache_dir=cache,
    )
    result.raise_for_failure()
    return result.target_results[0].pins["pkg"]


def test_git_cache_follows_the_resolved_commit(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    revision = "a" * 40
    monkeypatch.setattr(
        "nab_index.vcs.prepare_clone",
        lambda *_args, **_kwargs: VcsClone(source, revision),
    )
    git = VcsSource(
        "pkg", "git+https://example.com/pkg.git@main", cache_built_metadata=True
    )
    inputs = ResolveInputs(
        vcs=VcsConfig(require_pin=False),
        vcs_sources=(git,),
        build_policy=BuildPolicy.BUILD_REMOTE,
    )
    cache = tmp_path / "cache"

    monkeypatch.setenv("SOURCE_TEST_VERSION", "1")
    assert _version(tmp_path, inputs, cache) == Version("1")
    monkeypatch.setenv("SOURCE_TEST_VERSION", "2")
    assert _version(tmp_path, inputs, cache) == Version("1")
    assert _version(tmp_path, inputs, None) == Version("2")

    default = inputs.replace(vcs_sources=(VcsSource("pkg", git.url),))
    assert _version(tmp_path, default, cache) == Version("2")
    with pytest.raises(SourceBuildPolicyError):
        _version(tmp_path, inputs.replace(build_policy=BuildPolicy.NEVER), cache)

    revision = "b" * 40
    assert _version(tmp_path, inputs, cache) == Version("2")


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
