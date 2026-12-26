"""Build preparation uses the declared roots and keeps bytes in its private cache."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import pytest
from packaging.requirements import Requirement

from nab_index.cache import BuildWheelCache, OnDiskCache
from nab_index.http.urllib3 import Urllib3AsyncTransport
from nab_project._build import preparation as preparation_module
from nab_project._build.env.requirements import (
    BuildRequirements,
    _promote_prepared_wheels,
)
from nab_project._build.preparation import (
    BuildInputPreparation,
    _MetadataTransport,
    _prepare_wheel,
    plan_build_input_preparation,
)
from nab_project.inputs import ResolveInputs
from nab_project.lockfile.model import (
    IndexPin,
    LocalPin,
    LockInput,
    TargetLock,
    WheelArtifact,
)
from nab_provider.errors import HttpError
from nab_provider.index.config import IndexConfig
from nab_provider.overrides import PackageOverride
from nab_provider.policy import BuildPolicy
from nab_provider.sources.model import LocalSource
from nab_provider.targets.model import ResolveTarget
from nab_provider.testing import pkg_override

from ..data import DATA_DIR
from ..lock_artifacts import make_sdist_artifact, make_wheel_artifact


@pytest.mark.parametrize(
    ("requirements", "build_policy", "rules", "expected"),
    [
        (("a", "b"), BuildPolicy.BUILD_LOCAL, (), True),
        (("a",), BuildPolicy.BUILD_LOCAL, (), False),
        (("a", "b; sys_platform == 'win32'"), BuildPolicy.BUILD_LOCAL, (), False),
        (("a", "b"), BuildPolicy.NEVER, (), False),
        (
            ("a", "b"),
            BuildPolicy.NEVER,
            (
                pkg_override("a", build_policy=BuildPolicy.BUILD_LOCAL),
                pkg_override("b", build_policy=BuildPolicy.BUILD_LOCAL),
            ),
            True,
        ),
        (
            ("a", "b"),
            BuildPolicy.BUILD_LOCAL,
            (pkg_override("a>=1", build_policy=BuildPolicy.NEVER),),
            False,
        ),
    ],
)
def test_plan_uses_direct_sources_with_known_permissions(
    tmp_path: Path,
    requirements: tuple[str, ...],
    build_policy: BuildPolicy,
    rules: tuple[PackageOverride, ...],
    expected: bool,
) -> None:
    declarations = (
        LocalSource("a", str(tmp_path / "a")),
        LocalSource("b", str(tmp_path / "b")),
    )
    inputs = ResolveInputs(
        local_sources=declarations, build_policy=build_policy, package_overrides=rules
    )

    plan = plan_build_input_preparation(
        inputs, [Requirement(r) for r in requirements], tmp_path / "cache"
    )

    assert (plan is not None) is expected


@pytest.fixture
def builder_sidecar(tmp_path: Path) -> str:
    directory = tmp_path / "index" / "builder"
    directory.mkdir(parents=True)
    filename = "builder-1-py3-none-any.whl"
    text = "Metadata-Version: 2.2\nName: builder\nVersion: 1\n"
    body = text.encode("utf-8")
    digest = hashlib.sha256(body).hexdigest()
    (directory / (filename + ".metadata")).write_bytes(body)
    (directory / "index.html").write_text(
        "<!doctype html><html><body>"
        f'<a href="{filename}#sha256={"a" * 64}" data-core-metadata="sha256={digest}">'
        f"{filename}</a></body></html>",
        encoding="utf-8",
    )
    return text


@pytest.mark.usefixtures("builder_sidecar")
def test_preparation_skips_a_newer_source_release(
    tmp_path: Path, build_index_url: str
) -> None:
    directory = tmp_path / "index" / "builder"
    source = directory / "builder-2.zip"
    with ZipFile(source, "w") as archive:
        archive.writestr(
            "builder-2/PKG-INFO", "Metadata-Version: 2.2\nName: builder\nVersion: 2\n"
        )

    listing = directory / "index.html"
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    link = f'<a href="{source.name}#sha256={digest}">{source.name}</a>'
    listing.write_text(
        listing.read_text(encoding="utf-8").replace("</body>", f"{link}</body>"),
        encoding="utf-8",
    )
    inputs = ResolveInputs(
        allow_zip_sdists=True, indexes=(IndexConfig("fixture", build_index_url),)
    )

    project = tmp_path / "pyproject.toml"
    project.write_bytes(b'[project]\nname = "existing"\n')

    wheel = BuildRequirements.prepare_requirement_metadata(
        "builder>=1", inputs, tmp_path, Urllib3AsyncTransport
    )

    assert wheel is not None
    assert wheel.filename == "builder-1-py3-none-any.whl"
    assert project.read_bytes() == b'[project]\nname = "existing"\n'


@pytest.fixture
def later_project(tmp_path: Path) -> Path:
    """A local project whose backend needs one wheel from the index."""
    later = tmp_path / "later"
    later.mkdir()
    (later / "pyproject.toml").write_text(
        '[build-system]\nrequires=["builder>=1"]\nbuild-backend="builder"\n'
        '[project]\nname="later"\ndynamic=["version","dependencies"]\n',
        encoding="utf-8",
    )
    return later


def test_worker_prepares_a_sidecar_without_priming_the_parent_listing(
    tmp_path: Path,
    build_index_url: str,
    builder_sidecar: str,
    later_project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = tmp_path / "first"
    inputs = ResolveInputs(indexes=(IndexConfig("fixture", build_index_url),))
    destination = tmp_path / "actual"
    shadow = DATA_DIR / "shadowed_modules" / "nab_project.py"
    shutil.copyfile(shadow, tmp_path / shadow.name)
    monkeypatch.chdir(tmp_path)

    preparation = BuildInputPreparation((current, later_project), inputs, destination)
    try:
        assert preparation.cache_for(tmp_path / "unrelated", ("other",)) is None
        assert preparation.cache_for(current, ("one", "two")) is None
        assert preparation.cache_for(current, ("other",)) is None
        # Wait for the real worker before opening the sidecar it writes.
        process = preparation._process
        assert process is not None
        assert process.wait(timeout=30) == 0
        private = preparation.cache_for(later_project, ("builder>=1",))
        assert private is not None
        staged = OnDiskCache(private, build_index_url)
        url = f"{build_index_url}builder/builder-1-py3-none-any.whl.metadata"
        assert staged.get_metadata("builder", url) == builder_sidecar
        assert (
            OnDiskCache(destination, build_index_url).get_simple_policy("builder")
            is None
        )
    finally:
        preparation.close()

    assert not private.exists()


def test_unavailable_worker_releases_the_scratch_directory(
    tmp_path: Path, later_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[Path] = []
    missing = tmp_path / "missing-python"

    def start(
        args: list[str], *, cwd: Path, stdin: int, stdout: int, stderr: int
    ) -> subprocess.Popen[bytes]:
        attempts.append(cwd)
        return subprocess.Popen(  # noqa: S603 - start an intentionally missing executable
            args, executable=missing, cwd=cwd, stdin=stdin, stdout=stdout, stderr=stderr
        )

    monkeypatch.setattr(preparation_module, "Popen", start)
    current = tmp_path / "first"
    inputs = ResolveInputs(
        indexes=(IndexConfig("fixture", "https://example.test/simple/"),)
    )
    preparation = BuildInputPreparation(
        (current, later_project), inputs, tmp_path / "actual"
    )

    try:
        assert preparation.cache_for(current, ("first-builder",)) is None
        assert preparation.cache_for(later_project, ("builder>=1",)) is None
        (scratch,) = attempts
        assert not scratch.exists()
    finally:
        preparation.close()


@pytest.mark.parametrize("unprepared", ["missing", "builder; python_version < '1'"])
def test_worker_entrypoint(
    tmp_path: Path,
    build_index_url: str,
    builder_sidecar: str,
    unprepared: str,
) -> None:
    command = tmp_path / "command.json"
    command.write_text(
        json.dumps(
            {
                "index": build_index_url,
                "serialization": "html",
                "metadata_policy": "match-artifact",
                "decision_order": "stable",
                "cutoff": None,
                "requirements": ["builder>=1", unprepared],
            }
        ),
        encoding="utf-8",
    )
    subprocess.run(  # noqa: S603 - the same interpreter and module as the build worker
        [sys.executable, "-m", "nab_project._build.preparation", str(command)],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        # Allow for listing and sidecar retries as well as interpreter startup.
        timeout=90,
    )

    url = f"{build_index_url}builder/builder-1-py3-none-any.whl.metadata"
    assert (
        OnDiskCache(tmp_path / "0" / "cache", build_index_url).get_metadata(
            "builder", url
        )
        == builder_sidecar
    )
    assert (
        OnDiskCache(tmp_path / "1" / "cache", build_index_url).get_metadata(
            "builder", url
        )
        is None
    )


@pytest.mark.parametrize(
    "indexes",
    [
        (IndexConfig("local", "file:///fixture"),),
        (
            IndexConfig("first", "https://a.example/simple/"),
            IndexConfig("second", "https://b.example/simple/"),
        ),
    ],
)
def test_preparation_leaves_file_and_multi_index_requests_to_the_build(
    tmp_path: Path, indexes: tuple[IndexConfig, ...]
) -> None:
    inputs = ResolveInputs(
        indexes=indexes,
        local_sources=(
            LocalSource("a", str(tmp_path / "a")),
            LocalSource("b", str(tmp_path / "b")),
        ),
    )
    assert (
        plan_build_input_preparation(
            inputs, [Requirement("a"), Requirement("b")], tmp_path / "cache"
        )
        is None
    )


def test_only_later_dynamic_builds_can_use_the_preparation_budget(
    tmp_path: Path, build_index_url: str
) -> None:
    declarations = {
        "current": ("current",),
        "static": (),
        "missing": (),
        "many": ("many", "other"),
        "same": ("current",),
        "marker": ("marker; python_version < '4'",),
        "ignored": ("overridden",),
        "one": ("one",),
        "duplicate": ("one",),
        "two": ("two",),
        "three": ("three",),
    }
    for name, requirements in declarations.items():
        path = tmp_path / name
        path.mkdir()
        if name == "missing":
            continue

        fields = 'version="1"' if name == "static" else 'dynamic=["version"]'
        (path / "pyproject.toml").write_text(
            f"[build-system]\nrequires={json.dumps(requirements)}\n"
            'build-backend="builder"\n'
            f'[project]\nname="{name}"\n{fields}\n',
            encoding="utf-8",
        )
    preparation = BuildInputPreparation(
        tuple(tmp_path / name for name in declarations),
        ResolveInputs(
            indexes=(IndexConfig("fixture", build_index_url),),
            package_overrides=(
                pkg_override("overridden", build_policy=BuildPolicy.NEVER),
            ),
        ),
        tmp_path / "cache",
    )

    try:
        assert preparation.cache_for(tmp_path / "current", ("current",)) is None

        prepared = {
            name: preparation.cache_for(tmp_path / name, requirements)
            for name, requirements in declarations.items()
        }
        assert {name for name, path in prepared.items() if path is not None} == {
            "one",
            "duplicate",
            "two",
        }
        assert prepared["one"] == prepared["duplicate"]
        assert prepared["one"] != prepared["two"]
    finally:
        preparation.close()


@pytest.mark.parametrize("content", [b"expected", b"too large", b"badbytes"])
def test_only_bounded_and_verified_wheel_bytes_are_prepared(
    tmp_path: Path, build_index_url: str, content: bytes
) -> None:
    output = tmp_path / "index"
    output.mkdir(exist_ok=True)
    filename = "builder-1-py3-none-any.whl"
    (output / filename).write_bytes(content)
    digest = hashlib.sha256(b"expected").hexdigest()
    wheel = WheelArtifact(
        filename, f"{build_index_url}{filename}", (("sha256", digest),), size=8
    )
    cache = BuildWheelCache(tmp_path / "cache")

    if len(content) > 8:
        with pytest.raises(HttpError):
            asyncio.run(_prepare_wheel(wheel, cache))
    else:
        asyncio.run(_prepare_wheel(wheel, cache))

    assert cache.get(wheel.url, "sha256", digest) == (
        content if content == b"expected" else None
    )


def test_close_cancels_a_running_worker(tmp_path: Path) -> None:
    preparation = BuildInputPreparation(
        (tmp_path / "first", tmp_path / "later"), ResolveInputs(), tmp_path / "cache"
    )
    script = DATA_DIR / "wait_for_input.py"
    with subprocess.Popen(  # noqa: S603 - the current interpreter and checked test file
        [sys.executable, "-I", str(script)], stdin=subprocess.PIPE
    ) as process:
        preparation._process = process
        assert process.poll() is None

        preparation.close()

        assert process.returncode


def test_worker_only_fetches_its_listing_and_one_sidecar(build_index_url: str) -> None:
    listing = build_index_url + "builder/"
    worker = _MetadataTransport(listing)

    async def request() -> None:
        try:
            await worker.get(listing)
            await worker.get(build_index_url + "first.whl.metadata")
            with pytest.raises(HttpError, match="preparation budget"):
                await worker.get(build_index_url + "second.whl.metadata")
        finally:
            await worker.aclose()

    asyncio.run(request())


def test_prepared_wheels_follow_the_selected_lock(tmp_path: Path) -> None:
    good = b"the currently selected wheel"
    digest = hashlib.sha256(good).hexdigest()
    selected = make_wheel_artifact("selected", sha256=digest)
    stale = make_wheel_artifact("stale", sha256=digest)
    sdist = make_sdist_artifact("selected")
    target = ResolveTarget.for_host()
    lock = LockInput(
        targets={
            target.label: TargetLock(
                target=target,
                pins={
                    "selected": IndexPin(
                        name="selected",
                        version="1.0",
                        index="pypi",
                        wheels=(selected,),
                        sdist=sdist,
                    ),
                    "stale": IndexPin(
                        name="stale", version="1.0", index="pypi", wheels=(stale,)
                    ),
                },
            ),
        }
    )
    prepared = BuildWheelCache(tmp_path / "prepared")
    prepared.put(selected.url, good)
    prepared.put(stale.url, b"an earlier wheel with the same URL")
    destination = BuildWheelCache(tmp_path / "actual")

    _promote_prepared_wheels(lock, destination, prepared)

    assert destination.get(selected.url, "sha256", digest) == good
    assert destination.get(stale.url, "sha256", digest) is None


def test_worker_declines_non_index_pins(tmp_path: Path) -> None:
    target = ResolveTarget.for_host()
    lock = LockInput(
        targets={
            target.label: TargetLock(
                target=target,
                pins={"builder": LocalPin("builder", "1", str(tmp_path / "source"))},
            ),
        }
    )

    with patch.object(
        BuildRequirements, "_resolve_requirements", autospec=True, return_value=lock
    ) as resolve:
        wheel = BuildRequirements.prepare_requirement_metadata(
            "builder", ResolveInputs(), tmp_path, Urllib3AsyncTransport
        )

    resolve.assert_called_once()
    assert wheel is None
