"""Tests for the nab CLI entry point."""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import errno
import gc
import hashlib
import importlib.metadata
import io
import json
import logging
import os
import re
import runpy
import stat
import subprocess
import sys
import sysconfig
import tarfile
import zipfile
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import tomli
from packaging import markers as packaging_markers
from packaging.pylock import Pylock
from packaging.requirements import Requirement
from packaging.version import Version

from nab import _version as nab_version
from nab import output as nab_output
from nab._download import download
from nab._lock import (
    _BUILD_DEFAULT_OUTPUT,
    _DEFAULT_OUTPUT,
    _determine_lock_anchor,
    _emit,
    _emit_or_exit,
    _emit_pylock,
    _RenderedFile,
    _write_requirements_files,
    lock,
)
from nab._resolve import (
    _make_resolve_transport,
    _make_transport,
    _resolve,
    resolve_extra_selection,
    resolve_group_selection,
)
from nab._run import ConfigLadder, _default_cache_dir, read_config_ladder
from nab.cli import _system_exit_status, console_entry, main, run
from nab.config.ladder import SourceRoots
from nab.config.model import plan_targets, read_pyproject_config
from nab.output import Printer, ProgressReporter, Verbosity
from nab_index.atomic import atomic_write_text
from nab_index.client import AsyncSimpleClient
from nab_index.httpx2_async_transport import Httpx2AsyncTransport
from nab_index.httpx_async_transport import HttpxAsyncTransport
from nab_index.local_index import LocalIndexClient, UnreadableLocalIndexError
from nab_index.transport import HttpError, IdleClosableTransport
from nab_index.urllib3_async_transport import Urllib3AsyncTransport
from nab_project.download import DownloadError, DownloadResult
from nab_project.fetch import DEFAULT_MAX_CONCURRENCY, FetchCoordinator
from nab_project.lockfile import (
    ArchivePin,
    DisjointnessError,
    DivergentBaseDependencyError,
    IndexPin,
    LocalPin,
    LockInput,
    MissingHashError,
    MissingSdistError,
    PinShape,
    SdistArtifact,
    TargetLock,
    WheelArtifact,
)
from nab_project.resolve import (
    ResolveResult,
    TargetResult,
    env_signature,
    resolve_for_targets,
)
from nab_provider.errors import ConfigError
from nab_provider.provider import (
    InvalidUploadTimeError,
    MissingExtraError,
    ResolutionStrategy,
    SiblingMetadataDivergenceError,
    UnsupportedVcsError,
)
from nab_provider.records import WheelFile
from nab_provider.requirements_file import InvalidProjectRequirementError
from nab_provider.tags import PlatformSpec
from nab_provider.target import IntractableMarkerError, ResolveTarget, host_environment
from nab_provider.testing import FakeFetchPort, make_metadata, make_wheel
from nab_resolver.errors import ResolutionError
from nab_test_support import get_int_max_str_digits
from nab_test_support.coordinator import make_coordinator

requires_int_limit = pytest.mark.skipif(
    get_int_max_str_digits() == 0, reason="requires an enabled integer conversion limit"
)

V = Version

GREEN = "\033[32m"
YELLOW = "\033[33m"
RESET = "\033[0m"


def _target(
    py_minor: str = "3.11",
    platform_id: str = "linux_x86_64",
    selection: tuple[tuple[str, str], ...] = (),
) -> ResolveTarget:
    """A declared CPython target for the matrix-result fixtures."""
    target = ResolveTarget.for_declared(
        python_version=py_minor, spec=PlatformSpec(platform_id)
    )
    return target.with_selection(selection)


def _foo_index_pin(version: str = "1.0", name: str = "foo") -> IndexPin:
    """Build a fully-formed IndexPin with one wheel + sdist."""
    return IndexPin(
        name=name,
        version=version,
        index="pypi",
        sdist=SdistArtifact(
            filename=f"{name}-{version}.tar.gz",
            url=f"https://example.com/{name}-{version}.tar.gz",
            hashes=(("sha256", "b" * 64),),
        ),
        wheels=(
            WheelArtifact(
                filename=f"{name}-{version}-py3-none-any.whl",
                url=f"https://example.com/{name}-{version}-py3-none-any.whl",
                hashes=(("sha256", "a" * 64),),
            ),
        ),
    )


def _index_pins(pins: dict[str, Version]) -> dict[str, PinShape]:
    """One :class:`IndexPin` per resolved pin."""
    return {name: _foo_index_pin(str(ver), name) for name, ver in pins.items()}


def _target_lock(
    target: ResolveTarget,
    pins: dict[str, Version],
    dependencies: dict[str, tuple[str, ...]] | None = None,
) -> TargetLock:
    """What one target contributes to the lock: its pins and its edges."""
    return TargetLock(
        target=target,
        pins=_index_pins(pins),
        dependencies=dependencies if dependencies is not None else {},
    )


def _resolved(target: ResolveTarget, pins: dict[str, Version]) -> TargetResult:
    """A successful :class:`TargetResult` for ``target``."""
    return TargetResult(
        target=target, success=True, pins=pins, lock=_target_lock(target, pins)
    )


def _failed(target: ResolveTarget, error: ResolutionError | None) -> TargetResult:
    """A failed :class:`TargetResult` carrying only its error."""
    return TargetResult(target=target, success=False, pins={}, error=error, lock=None)


def _one_tuple_failed() -> ResolveResult:
    """A two-tuple resolve where linux pins ``foo==1.0`` and windows fails."""
    ok_tuple = _target()
    bad_tuple = _target(platform_id="windows_amd64")
    return ResolveResult(
        targets=(ok_tuple, bad_tuple),
        target_results=[
            _resolved(ok_tuple, {"foo": V("1.0")}),
            _failed(bad_tuple, ResolutionError("conflict")),
        ],
    )


def _begin_quiet(quiet: int) -> None:
    """Start the run's output at ``-q`` repeated ``quiet`` times, colour off.

    A direct call to ``lock`` never reaches ``begin``, so a test that wants
    the run's verbosity to matter has to install the printer itself.
    """
    nab_output.begin(
        nab_output.options_from_flags(
            verbose=0,
            quiet=quiet,
            color="never",
            no_color=False,
            no_progress=True,
            environ={},
        )
    )


def _lock_input(pins: dict[str, PinShape]) -> LockInput:
    """The lock input one host-target resolve of ``pins`` produces."""
    target = ResolveTarget.for_host()
    return LockInput(targets={target.label: TargetLock(target=target, pins=pins)})


def _stub_lock_input(pins: dict[str, Version] | None = None) -> LockInput:
    """``_lock_input`` over index pins, for the emit helpers."""
    return _lock_input(_index_pins(pins if pins is not None else {"foo": V("1.0")}))


def _stub_resolve_result(
    *, version: str = "1.0", pins: dict[str, Version] | None = None
) -> ResolveResult:
    """Build a real :class:`ResolveResult` for the host target."""
    real_pins = pins if pins is not None else {"foo": V(version)}
    target = ResolveTarget.for_host()
    return ResolveResult(
        targets=(target,), target_results=[_resolved(target, real_pins)]
    )


def _foo_index_bodies() -> dict[str, bytes]:
    """The URL-keyed bodies a ``foo`` resolve-and-download fetches.

    Both digests are taken over the bodies served, so the PEP 658 sidecar and
    the wheel pass their hash checks.
    """
    wheel = b"foo wheel"
    sidecar = b"Metadata-Version: 2.1\nName: foo\nVersion: 1.0\n\n"
    url = "https://files.example.com/foo-1.0-py3-none-any.whl"
    listing = {
        "files": [
            {
                "filename": "foo-1.0-py3-none-any.whl",
                "url": url,
                "hashes": {"sha256": hashlib.sha256(wheel).hexdigest()},
                "core-metadata": {"sha256": hashlib.sha256(sidecar).hexdigest()},
            }
        ]
    }
    return {
        "https://pypi.org/simple/foo/": json.dumps(listing).encode(),
        f"{url}.metadata": sidecar,
        url: wheel,
    }


def _cached_listings(root: Path) -> list[str]:
    """Names of the packages whose Simple API listing is cached under ``root``."""
    return sorted(path.stem for path in root.glob("simple-*/*/*.json"))


def _fetchable_resolve_result(count: int) -> tuple[ResolveResult, dict[str, bytes]]:
    """A host resolve of ``count`` wheel-only pins, with the bytes each URL serves.

    Each digest is of the payload its own URL serves, so a real download
    writes every file instead of failing the hash check.
    """
    payloads: dict[str, bytes] = {}
    pins: dict[str, PinShape] = {}
    for index in range(count):
        name = f"pkg{index}"
        filename = f"{name}-1.0-py3-none-any.whl"
        url = f"https://example.com/{filename}"
        payloads[url] = f"wheel {index}".encode()
        pins[name] = IndexPin(
            name=name,
            version="1.0",
            index="pypi",
            wheels=(
                WheelArtifact(
                    filename=filename,
                    url=url,
                    hashes=(("sha256", hashlib.sha256(payloads[url]).hexdigest()),),
                ),
            ),
        )

    target = ResolveTarget.for_host()
    result = ResolveResult(
        targets=(target,),
        target_results=[
            TargetResult(
                target=target,
                success=True,
                pins=dict.fromkeys(pins, V("1.0")),
                lock=TargetLock(target=target, pins=pins),
            )
        ],
    )
    return result, payloads


def _hashless_resolve_result() -> ResolveResult:
    """A host resolve whose one wheel carries no hash at all."""
    target = ResolveTarget.for_host()
    pin = IndexPin(
        name="foo",
        version="1.0",
        index="pypi",
        wheels=(
            WheelArtifact(
                filename="foo-1.0-py3-none-any.whl",
                url="https://example.com/foo-1.0-py3-none-any.whl",
                hashes=(),
            ),
        ),
    )
    return ResolveResult(
        targets=(target,),
        target_results=[
            TargetResult(
                target=target,
                success=True,
                pins={"foo": V("1.0")},
                lock=TargetLock(target=target, pins={"foo": pin}),
            )
        ],
    )


def _sdist_archive(name: str = "foo", version: str = "1.0") -> bytes:
    """Build sdist bytes whose PKG-INFO declares one dependency."""
    pkg_info = (
        f"Metadata-Version: 2.2\nName: {name}\nVersion: {version}\n"
        "Requires-Dist: tampered-dep\n"
    ).encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(f"{name}-{version}/PKG-INFO")
        info.size = len(pkg_info)
        tar.addfile(info, io.BytesIO(pkg_info))
    return buf.getvalue()


def _static_sdist_archive(name: str = "foo", version: str = "1.0") -> bytes:
    """Build sdist bytes with static project metadata and no dependencies."""
    pyproject = (
        f'[project]\nname = "{name}"\nversion = "{version}"\ndependencies = []\n'
    ).encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(f"{name}-{version}/pyproject.toml")
        info.size = len(pyproject)
        tar.addfile(info, io.BytesIO(pyproject))
    return buf.getvalue()


requires_data_filter = pytest.mark.skipif(
    not hasattr(tarfile, "data_filter"),
    reason="sdist extraction requires the tar data filter (PEP 706)",
)


def _sidecarless_wheel(name: str = "foo", version: str = "1.0") -> bytes:
    """Build wheel bytes whose METADATA sits inside the archive."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{name}/__init__.py", b"value = 1\n")
        zf.writestr(
            f"{name}-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n\nBody.\n",
        )
        zf.writestr(f"{name}-{version}.dist-info/WHEEL", b"Wheel-Version: 1.0\n")
    return buf.getvalue()


def _cli(*arguments: str, status: int = 0) -> None:
    """Drive the CLI the way ``main`` does, asserting how it ended."""
    assert run(arguments) == status


def _lock_cli(*arguments: str, status: int = 0) -> None:
    """Drive ``nab lock`` the way ``main`` does, asserting how it ended."""
    _cli("lock", *arguments, status=status)


def _make_pyproject(tmp_path: Path, body: str = "") -> Path:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(body or '[project]\ndependencies = ["foo"]\n')
    return pyproject


@pytest.mark.parametrize("command", [lock, download])
@pytest.mark.parametrize("key", ["sys_platform", "project"])
def test_resolver_lookup_error_keeps_its_key(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: Callable[..., object],
    key: str,
) -> None:
    pyproject = _make_pyproject(tmp_path)
    with (
        patch("nab._resolve.resolve_for_targets", side_effect=KeyError(key)),
        pytest.raises(SystemExit, match="1"),
    ):
        command(pyproject, offline=True, cache=False)
    err = capsys.readouterr().err
    assert key in err
    assert "has no [project] table" not in err
    assert "has no [project].dependencies" not in err


@pytest.mark.parametrize("full", ["3.13.2+", "3.15.0a8+", "3.15.0a8+dev"])
@pytest.mark.parametrize("declared_platform", [False, True])
def test_source_build_python_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    full: str,
    *,
    declared_platform: bool,
) -> None:
    """Lock root and transitive Python-marked dependencies on a source build."""
    marker_environment = packaging_markers.default_environment()
    marker_environment["python_full_version"] = full
    marker_environment["python_version"] = ".".join(full.split(".")[:2])
    monkeypatch.setattr(
        packaging_markers, "default_environment", marker_environment.copy
    )

    def source_host_environment(_source: object = None) -> dict[str, str]:
        return host_environment(lambda: marker_environment)

    monkeypatch.setattr("nab.config.model.host_environment", source_host_environment)
    monkeypatch.setattr("nab_provider.target.host_environment", source_host_environment)

    for name, dependencies in (
        ("first", ['second; python_full_version >= "3.9"']),
        ("second", []),
    ):
        member = tmp_path / name
        member.mkdir()
        (member / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "1.0"\n'
            f"dependencies = {json.dumps(dependencies)}\n",
            encoding="utf-8",
        )
    pyproject = _make_pyproject(
        tmp_path,
        '[project]\nname = "root"\nversion = "0"\n'
        "dependencies = ['first; python_version >= \"3.9\"']\n"
        + "".join(
            f'[[tool.nab.local-sources]]\nname = "{name}"\npath = "{name}"\n'
            for name in ("first", "second")
        )
        + (
            '[tool.nab.environment]\nplatform = "linux_x86_64"\n'
            if declared_platform
            else ""
        ),
    )
    out = tmp_path / "pylock.toml"
    with patch(
        "nab_project.resolve.FetchCoordinator",
        return_value=contextlib.nullcontext(make_coordinator([])),
    ):
        _lock_cli(str(pyproject), "--offline", "--no-cache", "--output", str(out))
    written = tomli.loads(out.read_text())
    assert [pkg["name"] for pkg in written["packages"]] == ["first", "second"]
    (target,) = plan_targets(read_pyproject_config(pyproject))
    assert all(
        packaging_markers.Marker(row).evaluate(
            {**target.marker_env, "python_full_version": full}
        )
        for row in written["environments"]
    )


def _make_archive_source_project(
    tmp_path: Path, *, percent_encoded: bool
) -> tuple[Path, str]:
    """Write a project backed by a local archive whose filename has a space."""
    archive = tmp_path / "foo 1.0.tar.gz"
    data = _static_sdist_archive()
    archive.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    encoded_url = archive.as_uri()
    url = encoded_url if percent_encoded else encoded_url.replace("%20", " ")
    source_url = f"{url}#sha256={digest}"
    pyproject = _make_pyproject(
        tmp_path,
        '[project]\nname = "probe"\nversion = "0.1"\ndependencies = ["foo"]\n'
        '[[tool.nab.archive-sources]]\nname = "foo"\n'
        f'url = "{source_url}"\n',
    )
    return pyproject, source_url


# A well-formed project for tests that stub the resolve; neither list is read.
_BUILD_SYSTEM_PROJECT = (
    '[project]\nname = "proj"\ndependencies = ["runtime-only"]\n'
    '[build-system]\nrequires = ["foo"]\n'
)


def _make_pylock_with_groups(tmp_path: Path) -> Path:
    """Write a minimal PEP 751 lock.

    Its ``dependency-groups`` is an array of names, a shape the PEP 735
    table never has.
    """
    pylock = tmp_path / "pylock.toml"
    pylock.write_text(
        'lock-version = "1.0"\nrequires-python = ">=3.10"\n'
        'dependency-groups = ["dev"]\ncreated-by = "nab"\npackages = []\n'
    )
    return pylock


def _mismatched_local_source_project(tmp_path: Path) -> str:
    """Write a sibling tree named ``bar`` and declare it as local source ``foo``."""
    member = tmp_path / "bar"
    member.mkdir()
    (member / "pyproject.toml").write_text('[project]\nname = "bar"\nversion = "1.0"\n')
    return (
        '[project]\nname = "root"\nversion = "0"\n'
        'dependencies = ["foo"]\n'
        "[[tool.nab.local-sources]]\n"
        'name = "foo"\n'
        'path = "bar"\n'
    )


def _source_name_mismatch_message(tmp_path: Path, prefix: str) -> str:
    target = (tmp_path / "bar").resolve()
    return (
        f"error: {prefix}: local source 'foo' declares package 'foo' but the"
        f" project at {target} is named 'bar'; a source declared for one name"
        " must not provide a different project"
    )


class _SidecarResponse:
    """Minimal HttpResponse for the fake index transport."""

    def __init__(self, body: bytes, url: str) -> None:
        self.content = body
        self.status_code = 200
        self.url = url

    @property
    def headers(self) -> dict[str, str]:
        return {}

    @property
    def text(self) -> str:
        return self.content.decode()

    def json(self) -> object:
        return json.loads(self.content)

    def raise_for_status(self) -> None:
        return None


class _SidecarTransport:
    """Serves Simple-API listing, sidecar, and wheel bytes keyed by URL.

    Every request gets the whole body, ignoring ``Range`` like a host with no
    range support.
    """

    def __init__(self, bodies: dict[str, bytes]) -> None:
        self._bodies = bodies

    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> _SidecarResponse:
        del headers
        if url not in self._bodies:
            msg = f"unexpected request to {url}"
            raise AssertionError(msg)
        return _SidecarResponse(self._bodies[url], url)

    async def aclose(self) -> None:
        return None


def _malformed_simple_error() -> HttpError:
    """Get the index client's error for an invalid JSON listing."""
    transport = _SidecarTransport({"https://pypi.org/simple/foo/": b"<!doctype html>"})
    with pytest.raises(HttpError, match="malformed Simple-API") as caught:
        asyncio.run(AsyncSimpleClient(transport).get_files("foo"))
    return caught.value


class _ConcurrencyProbeTransport:
    """Serves wheel bytes and records how many fetches ever overlap.

    Every fetch yields to the event loop once per payload before returning,
    so each fetch the download starts is still open when the next one runs
    and ``peak`` measures its concurrency limit, not the loop's interleaving.
    """

    def __init__(self, payloads: dict[str, bytes]) -> None:
        self._payloads = payloads
        self._in_flight = 0
        self.peak = 0

    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> _SidecarResponse:
        del headers
        self._in_flight += 1
        self.peak = max(self.peak, self._in_flight)

        for _ in range(len(self._payloads)):
            await asyncio.sleep(0)

        self._in_flight -= 1
        return _SidecarResponse(self._payloads[url], url)

    async def aclose(self) -> None:
        return None


def _universal_pyproject(tmp_path: Path) -> Path:
    return _make_pyproject(
        tmp_path,
        '[project]\ndependencies = ["foo"]\n'
        "[tool.nab]\n"
        'mode = "universal"\n'
        "[tool.nab.matrix]\n"
        'python = "==3.11"\n'
        'platforms = ["linux_x86_64"]\n',
    )


def _workspace_pyproject(tmp_path: Path, *, universal: bool = False) -> Path:
    """Build a workspace root with one member named ``alpha``."""
    member_dir = tmp_path / "alpha"
    member_dir.mkdir()
    (member_dir / "pyproject.toml").write_text(
        '[project]\nname = "alpha"\nversion = "0"\n'
    )
    body = '[project]\nname = "ws"\nversion = "0"\ndependencies = ["foo"]\n'
    if universal:
        body += (
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = "==3.11"\n'
            'platforms = ["linux_x86_64"]\n'
        )
    body += '[tool.nab.workspace]\nmembers = ["alpha"]\n'
    return _make_pyproject(tmp_path, body)


def _universal_result(
    *, success: bool, error: ResolutionError | None = None
) -> ResolveResult:
    """Build a real :class:`ResolveResult` with one matrix tuple."""
    tup = _target()
    tr = _resolved(tup, {"foo": V("1.0")}) if success else _failed(tup, error)
    return ResolveResult(targets=(tup,), target_results=[tr])


def _multi_tuple_universal_result() -> ResolveResult:
    """Build a successful ResolveResult with two tuples (3.11 and 3.12).

    Only 3.11 pins ``bar``, so the two tuples' pins and counts differ.
    """
    pins = {
        "3.11": {"bar": V("2.0"), "foo": V("1.0")},
        "3.12": {"foo": V("1.0")},
    }
    results = [
        _resolved(_target(py_minor), tuple_pins)
        for py_minor, tuple_pins in pins.items()
    ]
    return ResolveResult(
        targets=tuple(result.target for result in results), target_results=results
    )


def _multi_tuple_failed_result(error: ResolutionError | None) -> ResolveResult:
    """Two tuples where the second fails with ``error``; the first resolves."""
    ok, bad = (_target(py_minor) for py_minor in ("3.11", "3.12"))
    return ResolveResult(
        targets=(ok, bad),
        target_results=[_resolved(ok, {"foo": V("1.0")}), _failed(bad, error)],
    )


def _forked_universal_result() -> ResolveResult:
    """One matrix tuple that ``[tool.nab].conflicts`` forked into two.

    Only the ``cpu`` fork pins ``bar``, so the two forks differ.
    """
    pins = {
        "cpu": {"bar": V("2.0"), "foo": V("1.0")},
        "gpu": {"foo": V("1.0")},
    }
    results = [
        _resolved(_target(selection=(("extra", extra),)), fork_pins)
        for extra, fork_pins in pins.items()
    ]
    return ResolveResult(
        targets=tuple(result.target for result in results), target_results=results
    )


def _two_libc_universal_result() -> ResolveResult:
    """Two tuples on one platform_id, differing only in their libc."""
    tuples = tuple(
        ResolveTarget.for_declared(
            python_version="3.11",
            spec=PlatformSpec("linux_x86_64", libc=libc),
        )
        for libc in ("glibc", "musl")
    )
    return ResolveResult(
        targets=tuples,
        target_results=[_resolved(tup, {"foo": V("1.0")}) for tup in tuples],
    )


def _two_implementation_universal_result() -> ResolveResult:
    """Two Pythons on one platform, each in a CPython and a PyPy flavour.

    ``python_version`` varies, so a template can name it, but the
    implementation pairs still land on one path.
    """
    tuples = tuple(
        ResolveTarget.for_declared(
            python_version=py_minor,
            spec=PlatformSpec("linux_x86_64"),
            implementation=implementation,
            multi_implementation=True,
        )
        for py_minor in ("3.11", "3.12")
        for implementation in ("cpython", "pypy")
    )
    return ResolveResult(
        targets=tuples,
        target_results=[_resolved(tup, {"foo": V("1.0")}) for tup in tuples],
    )


def _mixed_implementation_universal_result() -> ResolveResult:
    """A CPython 3.11 tuple, plus a CPython and a PyPy 3.12 tuple.

    The first pair to collide under a ``{platform_id}`` template differs
    in ``python_version``, but naming it leaves the two 3.12 tuples on
    one path.
    """
    tuples = tuple(
        ResolveTarget.for_declared(
            python_version=py_minor,
            spec=PlatformSpec("linux_x86_64"),
            implementation=implementation,
            multi_implementation=True,
        )
        for py_minor, implementation in (
            ("3.11", "cpython"),
            ("3.12", "cpython"),
            ("3.12", "pypy"),
        )
    )
    return ResolveResult(
        targets=tuples,
        target_results=[_resolved(tup, {"foo": V("1.0")}) for tup in tuples],
    )


def _late_hashless_universal_result() -> ResolveResult:
    """Two tuples, where only the second one pins a hashless artefact.

    A marker-gated dependency produces this shape.
    """
    first, second = (_target(py_minor) for py_minor in ("3.11", "3.12"))
    hashless = IndexPin(
        name="priv",
        version="1.0",
        index="pypi",
        wheels=(
            WheelArtifact(
                filename="priv-1.0-py3-none-any.whl",
                url="https://example.com/priv-1.0-py3-none-any.whl",
                hashes=(),
            ),
        ),
    )
    return ResolveResult(
        targets=(first, second),
        target_results=[
            _resolved(first, {"foo": V("1.0")}),
            TargetResult(
                target=second,
                success=True,
                pins={"foo": V("1.0"), "priv": V("1.0")},
                lock=TargetLock(
                    target=second,
                    pins={"foo": _foo_index_pin(), "priv": hashless},
                    dependencies={},
                ),
            ),
        ],
    )


class TestLockCommandSpecific:
    """Tests for `nab lock` in single-environment mode."""

    def test_pylock_default(self, tmp_path: Path) -> None:
        """Default format writes a real pylock.toml at the requested path."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, output=out)
        text = out.read_text()
        assert 'lock-version = "1.0"' in text
        assert 'name = "foo"' in text

    def test_pylock_default_filename(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No --output: pylock format defaults to pylock.toml."""
        monkeypatch.chdir(tmp_path)
        pyproject = _make_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject)
        assert (tmp_path / "pylock.toml").exists()

    def test_requirements_default_filename(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No --output: requirements format defaults to requirements.txt."""
        monkeypatch.chdir(tmp_path)
        pyproject = _make_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, format="requirements")
        text = (tmp_path / "requirements.txt").read_text()
        assert "foo==1.0" in text
        assert "--hash=sha256:" in text

    def test_requirements_without_hashes_default_filename(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """requirements-without-hashes defaults to requirements.txt."""
        monkeypatch.chdir(tmp_path)
        pyproject = _make_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, format="requirements-without-hashes")
        text = (tmp_path / "requirements.txt").read_text()
        assert "foo==1.0" in text
        assert "--hash" not in text

    def test_build_requirements_pylock_default_filename(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A build lock defaults clear of the runtime lock's name."""
        monkeypatch.chdir(tmp_path)
        pyproject = _make_pyproject(tmp_path, _BUILD_SYSTEM_PROJECT)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, build_requirements=True)
        assert (tmp_path / "pylock.build.toml").exists()
        assert not (tmp_path / "pylock.toml").exists()

    @pytest.mark.parametrize(
        "lock_format", ["requirements", "requirements-without-hashes"]
    )
    def test_build_requirements_requirements_default_filename(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_format: str
    ) -> None:
        """Both requirements formats get their own default name."""
        monkeypatch.chdir(tmp_path)
        pyproject = _make_pyproject(tmp_path, _BUILD_SYSTEM_PROJECT)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, format=lock_format, build_requirements=True)
        assert (tmp_path / "build-requirements.txt").exists()
        assert not (tmp_path / "requirements.txt").exists()

    def test_every_format_has_a_build_default(self) -> None:
        """A format added to one map alone would be a KeyError, not an error."""
        assert _BUILD_DEFAULT_OUTPUT.keys() == _DEFAULT_OUTPUT.keys()

    def test_build_lock_reuses_its_own_prior_anchor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The build lock's cutoff comes from the build lock, not pylock.toml."""
        monkeypatch.chdir(tmp_path)
        recorded = datetime(2024, 1, 1, tzinfo=timezone.utc)
        (tmp_path / "pylock.build.toml").write_text(
            f"[tool.nab]\ncreated-at = {recorded.isoformat()}\n"
        )
        (tmp_path / "pylock.toml").write_text(
            "[tool.nab]\ncreated-at = 2020-01-01T00:00:00+00:00\n"
        )
        pyproject = _make_pyproject(tmp_path, _BUILD_SYSTEM_PROJECT)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, build_requirements=True)
        written = tomli.loads((tmp_path / "pylock.build.toml").read_text())
        assert written["tool"]["nab"]["created-at"] == recorded

    def test_build_lock_records_no_group_selection(self, tmp_path: Path) -> None:
        """The project's group settings describe a selection it does not have."""
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "proj"\ndependencies = ["runtime-only"]\n'
            '[build-system]\nrequires = ["foo"]\n'
            '[dependency-groups]\ndev = ["foo"]\n'
            '[tool.nab]\ndefault-groups = ["dev"]\nbase-group = "default"\n',
        )
        out = tmp_path / "pylock.build.toml"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, output=out, build_requirements=True)
        written = tomli.loads(out.read_text())
        assert "default-groups" not in written
        assert "dependency-groups" not in written

    def test_build_group_reaches_the_lock(self, tmp_path: Path) -> None:
        """The writer offers and selects on the configured name."""
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "proj"\ndependencies = ["foo"]\n'
            '[build-system]\nrequires = ["foo"]\n'
            '[tool.nab]\nbase-group = "main"\nbuild-group = "build"\n',
        )
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_stub_resolve_result(pins={"foo": V("1.0")}),
        ):
            lock(pyproject, output=out)
        written = tomli.loads(out.read_text())
        assert written["dependency-groups"] == ["build", "main"]
        assert written["default-groups"] == ["main"]

    def test_build_group_naming_a_declared_group_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The name for the build requirements is already a group's own."""
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "proj"\ndependencies = ["foo"]\n'
            '[build-system]\nrequires = ["foo"]\n'
            '[dependency-groups]\nbuild = ["foo"]\n'
            '[tool.nab]\nbase-group = "main"\nbuild-group = "build"\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=tmp_path / "pylock.toml")
        err = capsys.readouterr().err
        assert "build-group 'build' and [dependency-groups] 'build'" in err
        assert "Traceback" not in err

    def test_build_requirements_locks_the_build_requires(self, tmp_path: Path) -> None:
        """End to end: the emitted lock holds the build requirement alone."""
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "proj"\ndependencies = ["runtime-only"]\n'
            '[build-system]\nrequires = ["builder"]\n'
            + "".join(
                f'[[tool.nab.local-sources]]\nname = "{name}"\npath = "{name}"\n'
                for name in ("runtime-only", "builder")
            ),
        )
        for name in ("runtime-only", "builder"):
            member = tmp_path / name
            member.mkdir()
            (member / "pyproject.toml").write_text(
                f'[project]\nname = "{name}"\nversion = "1.0"\n'
            )
        out = tmp_path / "pylock.build.toml"
        with patch("nab_project.resolve.FetchCoordinator") as mock_coord_cls:
            mock_coord_cls.return_value.__enter__ = lambda _self: make_coordinator([])
            mock_coord_cls.return_value.__exit__ = MagicMock(return_value=False)
            lock(pyproject, output=out, build_requirements=True, cache=False)
        written = tomli.loads(out.read_text())
        assert [pkg["name"] for pkg in written["packages"]] == ["builder"]

    @pytest.mark.parametrize(
        "selection",
        [
            {"groups": ("dev",)},
            {"all_groups": True},
            {"extras": ("gpu",)},
            {"all_extras": True},
            {"project_default_group": ("dev",)},
            {"project_base_group": "default"},
            {"project_build_group": "build"},
        ],
    )
    def test_build_requirements_refuses_a_selection(
        self, tmp_path: Path, selection: dict[str, object]
    ) -> None:
        """[build-system].requires is one flat list with nothing to select."""
        pyproject = _make_pyproject(tmp_path, _BUILD_SYSTEM_PROJECT)
        err = io.StringIO()
        with (
            contextlib.redirect_stderr(err),
            pytest.raises(SystemExit) as exc,
        ):
            lock(pyproject, build_requirements=True, **selection)
        assert exc.value.code == 1
        assert "no groups or extras to select" in err.getvalue()

    def test_requirements_writes_to_file(self, tmp_path: Path) -> None:
        """`requirements` format renders --hash lines."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, output=out, format="requirements")
        text = out.read_text()
        assert "foo==1.0" in text
        assert "--hash=sha256:" in text

    def test_archive_source_unescaped_space_exits_cleanly(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A URL that requirements syntax would split is rejected at config load."""
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        pyproject, source_url = _make_archive_source_project(
            tmp_path, percent_encoded=False
        )
        url = source_url.partition("#")[0]
        out = tmp_path / "requirements.txt"

        with pytest.raises(SystemExit, match="1"):
            lock(
                pyproject,
                output=out,
                format="requirements",
                cache_dir=tmp_path / "cache",
            )

        err = capsys.readouterr().err
        assert f"archive URL {url!r} contains an unescaped space" in err
        assert "percent-encode spaces as %20" in err
        assert "Traceback" not in err
        assert not out.exists()

    @requires_data_filter
    def test_archive_source_percent_encoded_space_renders_requirement(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A percent-encoded local archive resolves to a parseable requirement."""
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        pyproject, source_url = _make_archive_source_project(
            tmp_path, percent_encoded=True
        )
        out = tmp_path / "requirements.txt"

        lock(
            pyproject,
            output=out,
            format="requirements",
            cache_dir=tmp_path / "cache",
        )

        rendered = out.read_text().strip()
        assert "%20" in rendered
        requirement = Requirement(rendered)
        assert requirement.url == source_url

    def test_requirements_without_hashes_writes_to_file(self, tmp_path: Path) -> None:
        """requirements-without-hashes renders one name==version per line."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, output=out, format="requirements-without-hashes")
        text = out.read_text()
        assert text.strip() == "foo==1.0"

    def test_hashless_pin_locks_without_hashes(self, tmp_path: Path) -> None:
        """A pin whose artefact lacks a usable hash still locks plain pins."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        result = _hashless_resolve_result()
        with patch("nab._resolve.resolve_for_targets", return_value=result):
            lock(pyproject, output=out, format="requirements-without-hashes")
        assert out.read_text().strip() == "foo==1.0"

    def test_hashless_pin_fails_pylock(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The same hashless pin is fatal for the hash-bearing pylock format."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        result = _hashless_resolve_result()
        with (
            patch("nab._resolve.resolve_for_targets", return_value=result),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out, format="pylock")
        assert "has no hash" in capsys.readouterr().err

    def test_failed_target_reports_resolution_failure(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """One environment has one error, so it is the run's error."""
        pyproject = _make_pyproject(tmp_path)
        target = ResolveTarget.for_host()
        result = ResolveResult(
            targets=(target,),
            target_results=[_failed(target, ResolutionError("conflict"))],
        )
        with (
            patch("nab._resolve.resolve_for_targets", return_value=result),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml")
        assert "resolution failed: conflict" in capsys.readouterr().err

    def test_forked_specific_failure_reports_per_fork_blocks(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A conflict fork in specific mode reports every fork, not one error.

        Directly co-selecting two members of a declared conflict set
        forks a single-environment resolve into one target per member,
        so a failed fork has a sibling that resolved.  The report labels
        each fork and keeps the succeeded fork's pins using matrix formatting.
        """
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "x"\nversion = "1"\ndependencies = ["torch"]\n'
            "[project.optional-dependencies]\n"
            'cpu = ["torch"]\n'
            'gpu = ["torch"]\n'
            "[tool.nab]\n"
            'conflicts = [[{ extra = "cpu" }, { extra = "gpu" }]]\n',
        )
        host = ResolveTarget.for_host()
        cpu = host.with_selection((("extra", "cpu"),))
        gpu = host.with_selection((("extra", "gpu"),))
        result = ResolveResult(
            targets=(cpu, gpu),
            target_results=[
                _resolved(cpu, {"torch": V("2.3.0")}),
                _failed(gpu, ResolutionError("no compatible torch-cuda wheel")),
            ],
        )
        with (
            patch("nab._resolve.resolve_for_targets", return_value=result),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(
                pyproject,
                format="requirements-without-hashes",
                extras=("cpu", "gpu"),
            )
        err = capsys.readouterr().err
        assert "# host-extra-cpu" in err
        assert "torch==2.3.0" in err
        assert "# host-extra-gpu: FAILED" in err
        assert "#   ResolutionError: no compatible torch-cuda wheel" in err

    def test_pylock_to_stdout(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """`--output -` routes pylock format to stdout."""
        pyproject = _make_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, output=Path("-"))
        out = capsys.readouterr().out
        assert 'lock-version = "1.0"' in out
        assert 'name = "foo"' in out

    def test_requirements_to_stdout(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """`--output -` routes requirements format to stdout."""
        pyproject = _make_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, output=Path("-"), format="requirements")
        out = capsys.readouterr().out
        assert "foo==1.0" in out
        assert "--hash=sha256:" in out

    @pytest.mark.parametrize(
        "output_path", ["-", "./-", "././-", "absolute", "sub/../-"]
    )
    @pytest.mark.parametrize("existing", [False, True])
    def test_cli_dash_output_destination(
        self,
        hermetic_roots: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        output_path: str,
        existing: bool,
    ) -> None:
        monkeypatch.chdir(hermetic_roots)
        dependency = hermetic_roots / "dep"
        dependency.mkdir()
        _make_pyproject(dependency, '[project]\nname="dep"\nversion="1.0"\n')
        _make_pyproject(
            hermetic_roots,
            '[project]\nname="app"\nversion="1.0"\ndependencies=["dep"]\n'
            '[[tool.nab.local-sources]]\nname="dep"\npath="dep"\n',
        )
        (hermetic_roots / "sub").mkdir()
        destination = hermetic_roots / "-"
        previous = "old-package==0.1\n"
        if existing:
            destination.write_text(previous)
        argument = str(destination) if output_path == "absolute" else output_path

        with patch(
            "nab_project.resolve.FetchCoordinator",
            return_value=contextlib.nullcontext(make_coordinator([])),
        ):
            _lock_cli(
                "--offline",
                "--no-cache",
                "--format",
                "requirements-without-hashes",
                "--output",
                argument,
            )

        expected = f"dep @ {dependency.as_uri()}\n"
        captured = capsys.readouterr()
        if output_path == "-":
            assert captured.out == expected
            if existing:
                assert destination.read_text() == previous
            else:
                assert not destination.exists()
        else:
            assert captured.out == ""
            assert destination.read_text() == expected

    def test_requirements_without_hashes_to_stdout(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """`--output -` routes requirements-without-hashes to stdout."""
        pyproject = _make_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, output=Path("-"), format="requirements-without-hashes")
        assert capsys.readouterr().out.strip() == "foo==1.0"

    def test_resolution_error_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=ResolutionError("conflict"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        assert "resolution failed" in capsys.readouterr().err

    def test_unknown_group_exits_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A typo'd --group with a present table exits 1, not a raw traceback."""
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "x"\nversion = "1"\ndependencies = ["foo"]\n'
            "[dependency-groups]\n"
            'dev = ["ruff"]\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, groups=("typo",), offline=True, cache=False)
        assert "Dependency group 'typo' not found" in capsys.readouterr().err

    def test_unsupported_vcs_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=UnsupportedVcsError("refusing direct-URL requirement"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        assert "refusing direct-URL requirement" in capsys.readouterr().err

    def test_invalid_upload_time_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A naive index upload-time exits 1 with a clean message, not a traceback."""
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=InvalidUploadTimeError("foo 1.0 has a naive upload time"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        assert "naive upload time" in capsys.readouterr().err

    def test_not_implemented_vcs_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A VCS URL admitted by policy but unimplemented exits 1, not a traceback."""
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=NotImplementedError("resolver path is not implemented"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        assert "resolver path is not implemented" in capsys.readouterr().err

    def test_config_error_during_resolve_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A ConfigError raised mid-resolve (e.g. constraint with extras) exits 1."""
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=ConfigError("Constraints cannot have extras: idna[foo]<3"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        assert "Constraints cannot have extras" in capsys.readouterr().err

    def test_missing_project_table_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path, "[build-system]\nrequires = []\n")
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, offline=True, cache=False)
        assert "has no [project] table" in capsys.readouterr().err

    def test_string_project_table_exits_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A non-table [project] exits 1 with a diagnostic, not a traceback."""
        pyproject = _make_pyproject(tmp_path, 'project = "hello"\n')
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject)
        err = capsys.readouterr().err
        assert "[project] must be a table" in err
        assert "Traceback" not in err

    def test_array_project_table_exits_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An array [project] exits 1 with a diagnostic, not a traceback."""
        pyproject = _make_pyproject(tmp_path, 'project = ["a", "b"]\n')
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject)
        err = capsys.readouterr().err
        assert "[project] must be a table" in err
        assert "Traceback" not in err

    def test_missing_hash_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=MissingHashError("no hash"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        assert "cannot lock" in capsys.readouterr().err

    def test_invalid_requirement_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A malformed dependency string exits 1 instead of tracebacking."""
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=InvalidProjectRequirementError("invalid requirement 'x y'"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        assert "invalid requirement" in capsys.readouterr().err

    def test_http_error_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An index HTTP failure during resolve exits 1, not a traceback."""
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=HttpError("GET https://pypi.org/simple/foo/ failed: 503"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        err = capsys.readouterr().err
        assert "cannot lock" in err
        assert "503" in err

    def test_malformed_simple_response_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A malformed Simple-API listing exits 1 without a traceback."""
        error = _malformed_simple_error()
        pyproject = _make_pyproject(tmp_path)
        with (
            patch("nab._resolve.resolve_for_targets", side_effect=error),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        err = capsys.readouterr().err
        assert "malformed Simple-API" in err
        assert "Traceback" not in err

    def test_unreadable_local_index_exits(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """An unreadable file:// index exits 1 without a traceback.

        A local index makes no request, so its failures are not HTTP errors.
        Raises the local client's real error so the test tracks whatever type
        a wheelhouse the process cannot list produces.
        """
        wheelhouse = tmp_path / "wheelhouse"
        wheelhouse.mkdir()
        (wheelhouse / "foo-1.0-py3-none-any.whl").write_bytes(b"")

        # A real chmod would not do: root ignores the mode bits and Windows
        # has none.
        real_iterdir = Path.iterdir

        def denied(self: Path) -> Iterator[Path]:
            if self == wheelhouse:
                raise PermissionError(errno.EACCES, "Permission denied", str(self))
            return real_iterdir(self)

        monkeypatch.setattr(Path, "iterdir", denied)

        client = LocalIndexClient(wheelhouse.as_uri())
        with pytest.raises(UnreadableLocalIndexError) as caught:
            asyncio.run(client.get_files("foo"))

        pyproject = _make_pyproject(tmp_path)
        with (
            patch("nab._resolve.resolve_for_targets", side_effect=caught.value),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)

        err = capsys.readouterr().err
        assert "Permission denied" in err
        assert "Traceback" not in err

    def test_missing_sdist_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """MissingSdistError exits 1 with the message instead of a traceback."""
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=MissingSdistError("foo==1.0 has no sdist"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        assert "cannot lock" in capsys.readouterr().err

    def test_lookup_error_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``LookupError`` exits 1 with the message instead of a traceback.

        Surface for unknown group / extra selections; the resolver
        raises ``LookupError`` so the user sees the typo immediately.
        """
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=LookupError("unknown group 'ghost'"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        assert "unknown group" in capsys.readouterr().err

    def test_missing_extra_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A root extra the package does not declare exits 1, not a traceback."""
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=MissingExtraError(
                    "foo==1.0 does not provide extra 'nonexistent'"
                ),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        err = capsys.readouterr().err
        assert "cannot lock" in err
        assert "does not provide extra 'nonexistent'" in err
        assert "Traceback" not in err

    def test_unevaluable_root_marker_exits_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``~= "3"`` is a valid marker no comparison decides.

        PEP 440 gives the compatible-release operator no meaning over a
        single-component release, so PEP 508 accepts the clause and nothing
        evaluates it. The default host target is enough to reach the error.
        """
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "probe"\nversion = "0.1.0"\n'
            "dependencies = [\"somepkg; python_full_version ~= '3'\"]\n",
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=Path("-"), offline=True)

        err = capsys.readouterr().err
        assert 'cannot lock: marker python_full_version ~= "3"' in err
        assert "cannot be evaluated" in err
        assert "Traceback" not in err

    def test_unnormalizable_extra_name_exits_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An extra PEP 751 will not accept exits 1, not a traceback.

        ``_cli`` canonicalizes to ``-cli``, which the top-level ``extras``
        array cannot hold. The refusal quotes the key as the pyproject
        writes it, and a lock already on disk survives it.
        """
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "proj"\nversion = "0.1"\ndependencies = []\n'
            "[project.optional-dependencies]\n_cli = []\n",
        )
        out = tmp_path / "pylock.toml"
        out.write_text("prior lock\n")

        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=out, all_extras=True, offline=True)

        err = capsys.readouterr().err
        assert "cannot lock: extra '_cli' normalizes to '-cli'" in err
        assert "Traceback" not in err

        assert out.read_text() == "prior lock\n"

    def test_sibling_metadata_divergence_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A version whose tie-ranked wheels disagree on deps exits 1, not a traceback.

        ``SiblingMetadataDivergenceError`` is not a ``MetadataError``, so the CLI
        must name it in the exit handlers rather than rely on the ``MetadataError``
        branch.
        """
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=SiblingMetadataDivergenceError(
                    "foo 1.0 has tie-ranked wheels foo-1.0-cp311.cp312-none-any.whl "
                    "and foo-1.0-cp312.cp313-none-any.whl that declare different "
                    "dependencies for this target"
                ),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject)
        err = capsys.readouterr().err
        assert "cannot lock" in err
        assert "tie-ranked wheels" in err
        assert "Traceback" not in err

    def test_metadata_hash_mismatch_exits(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A PEP 658 sidecar failing its published hash exits 1, not a traceback.

        Drives a real resolve against a fake index that serves a wheel
        advertising a ``core-metadata`` sha256 the sidecar bytes do not match.
        """
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        pyproject = _make_pyproject(tmp_path)

        wheel_url = "https://files.example.com/foo-1.0-py3-none-any.whl"
        listing = {
            "files": [
                {
                    "filename": "foo-1.0-py3-none-any.whl",
                    "url": wheel_url,
                    "core-metadata": {"sha256": "0" * 64},
                }
            ]
        }
        transport = _SidecarTransport(
            {
                "https://pypi.org/simple/foo/": json.dumps(listing).encode(),
                f"{wheel_url}.metadata": (
                    b"Metadata-Version: 2.1\nName: foo\nVersion: 1.0\n\n"
                ),
            }
        )

        with (
            patch("nab._resolve._make_urllib3_transport", return_value=transport),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml", cache=False)

        err = capsys.readouterr().err

        assert "cannot lock" in err
        assert "sha256 mismatch" in err
        assert "0" * 64 in err
        assert "Traceback" not in err

    def test_metadata_hash_mismatch_below_prefetch_window_exits(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A pin no prefetch covers still has its sidecar checked.

        The coordinator warms the newest ``PREFETCH_METADATA_COUNT`` versions
        as soon as a listing lands and forwards the published digest itself.
        Pinning an older version leaves the provider's own request as the only
        carrier of that digest.
        """
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )

        # Guards the premise: the pin has to sit outside the prefetch window.
        versions = ("1.0", "2.0", "3.0")
        pinned = versions[0]

        assert len(versions) > FetchCoordinator.PREFETCH_METADATA_COUNT

        pyproject = _make_pyproject(
            tmp_path, f'[project]\ndependencies = ["foo=={pinned}"]\n'
        )

        files: list[dict[str, object]] = []
        bodies: dict[str, bytes] = {}
        for version in versions:
            url = f"https://files.example.com/foo-{version}-py3-none-any.whl"
            sidecar = f"Metadata-Version: 2.1\nName: foo\nVersion: {version}\n\n"
            bodies[f"{url}.metadata"] = sidecar.encode()

            # Only the pin advertises a digest its sidecar bytes do not match.
            published = (
                "0" * 64
                if version == pinned
                else hashlib.sha256(sidecar.encode()).hexdigest()
            )
            files.append(
                {
                    "filename": f"foo-{version}-py3-none-any.whl",
                    "url": url,
                    "core-metadata": {"sha256": published},
                }
            )

        bodies["https://pypi.org/simple/foo/"] = json.dumps({"files": files}).encode()
        transport = _SidecarTransport(bodies)

        with (
            patch("nab._resolve._make_urllib3_transport", return_value=transport),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml", cache=False)

        err = capsys.readouterr().err

        assert "cannot lock" in err
        assert "sha256 mismatch" in err
        assert "0" * 64 in err
        assert not (tmp_path / "pylock.toml").exists()

    def test_wheel_hash_mismatch_exits(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A full-body wheel failing its published hash exits 1, not a traceback.

        Drives a real resolve against a fake index that publishes a sha256 for
        a sidecar-less wheel.  The transport ignores ``Range``, so the read
        steps down to the whole body and checks it against that digest.
        """
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        pyproject = _make_pyproject(tmp_path)

        wheel_url = "https://files.example.com/foo-1.0-py3-none-any.whl"
        listing = {
            "files": [
                {
                    "filename": "foo-1.0-py3-none-any.whl",
                    "url": wheel_url,
                    "hashes": {"sha256": "0" * 64},
                }
            ]
        }
        transport = _SidecarTransport(
            {
                "https://pypi.org/simple/foo/": json.dumps(listing).encode(),
                wheel_url: _sidecarless_wheel(),
            }
        )

        with (
            patch("nab._resolve._make_urllib3_transport", return_value=transport),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml", cache=False)

        err = capsys.readouterr().err

        assert "cannot lock" in err
        assert "wheel sha256 mismatch" in err
        assert "0" * 64 in err
        assert "Traceback" not in err

    def test_sdist_hash_mismatch_exits(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """An sdist failing its published hash exits 1, not a traceback.

        Drives a real resolve against a fake index whose only file for ``foo``
        is an sdist published with a sha256 the served archive does not match.
        """
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        pyproject = _make_pyproject(tmp_path)

        sdist_url = "https://files.example.com/foo-1.0.tar.gz"
        listing = {
            "files": [
                {
                    "filename": "foo-1.0.tar.gz",
                    "url": sdist_url,
                    "hashes": {"sha256": "0" * 64},
                }
            ]
        }
        transport = _SidecarTransport(
            {
                "https://pypi.org/simple/foo/": json.dumps(listing).encode(),
                sdist_url: _sdist_archive(),
            }
        )

        with (
            patch("nab._resolve._make_urllib3_transport", return_value=transport),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml", cache=False)

        err = capsys.readouterr().err

        assert "cannot lock" in err
        assert "sdist sha256 mismatch" in err
        assert "0" * 64 in err
        assert "Traceback" not in err

    def test_dynamic_local_source_forbidden_build_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A local source needing a forbidden build exits 1, not a traceback.

        Dynamic metadata under build-policy never raises
        ``UnsupportedSdistError``, a ``MetadataError`` subclass.
        """
        member = tmp_path / "mylocal"
        member.mkdir()
        (member / "pyproject.toml").write_text(
            '[project]\nname = "mylocal"\nversion = "1.0"\ndynamic = ["dependencies"]\n'
        )
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "root"\nversion = "0"\n'
            'dependencies = ["mylocal"]\n'
            "[tool.nab]\n"
            'build-policy = "never"\n'
            "[[tool.nab.local-sources]]\n"
            'name = "mylocal"\n'
            'path = "mylocal"\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, offline=True, output=Path("-"), cache=False)
        err = capsys.readouterr().err
        assert "cannot lock" in err
        assert "has dynamic metadata" in err
        assert "Traceback" not in err

    def test_local_source_with_unparseable_pyproject_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A local source whose pyproject is not TOML names the parse error.

        The policy bars the build, so nothing has read the file and it cannot
        be reported as dynamic metadata.
        """
        member = tmp_path / "mylocal"
        member.mkdir()
        (member / "pyproject.toml").write_text(
            '[project]\nname = "mylocal"\nversion =\n', encoding="utf-8"
        )
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "root"\nversion = "0"\n'
            'dependencies = ["mylocal"]\n'
            "[tool.nab]\n"
            'build-policy = "never"\n'
            "[[tool.nab.local-sources]]\n"
            'name = "mylocal"\n'
            'path = "mylocal"\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, offline=True, output=Path("-"), cache=False)

        lines = capsys.readouterr().err.splitlines()
        assert len(lines) == 1
        assert lines[0].startswith(
            "error: cannot lock: local source 'mylocal': could not read"
            f" pyproject.toml at {member.resolve()}: "
        )
        assert "line 3" in lines[0]

    def test_local_source_unevaluable_marker_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A declared tree's undecidable marker exits 1, not a traceback."""
        member = tmp_path / "mylocal"
        member.mkdir()
        (member / "pyproject.toml").write_text(
            '[project]\nname = "mylocal"\nversion = "1.0"\n'
            "dependencies = [\"somepkg; sys_platform ~= 'linux'\"]\n"
        )
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "root"\nversion = "0"\n'
            'dependencies = ["mylocal"]\n'
            "[[tool.nab.local-sources]]\n"
            'name = "mylocal"\n'
            'path = "mylocal"\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, offline=True, output=Path("-"), cache=False)
        err = capsys.readouterr().err
        assert 'cannot lock: marker sys_platform ~= "linux"' in err
        assert "cannot be evaluated" in err
        assert "Traceback" not in err

    def test_local_source_constants_only_marker_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A marker with two constant operands exits 1, naming the marker."""
        member = tmp_path / "mylocal"
        member.mkdir()
        (member / "pyproject.toml").write_text(
            '[project]\nname = "mylocal"\nversion = "1.0"\n'
            'dependencies = [\'pytz>=1; "extra" == "gpu"\']\n'
        )
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "root"\nversion = "0"\n'
            'dependencies = ["mylocal"]\n'
            "[[tool.nab.local-sources]]\n"
            'name = "mylocal"\n'
            'path = "mylocal"\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, offline=True, output=Path("-"), cache=False)

        err = capsys.readouterr().err
        assert 'cannot lock: marker "extra" == "gpu" cannot be evaluated' in err
        assert "[project].dependencies" not in err
        assert "Traceback" not in err

    def test_local_source_without_a_project_file_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A source tree with no project file reports that, not the policy.

        No policy level can read metadata out of such a tree, so naming the
        policy would point at a setting that cannot help.
        """
        member = tmp_path / "mylocal"
        member.mkdir()
        (member / "README").write_text("nothing to build here\n")
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "root"\nversion = "0"\n'
            'dependencies = ["mylocal"]\n'
            "[tool.nab]\n"
            'build-policy = "never"\n'
            "[[tool.nab.local-sources]]\n"
            'name = "mylocal"\n'
            'path = "mylocal"\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, offline=True, output=Path("-"), cache=False)
        err = capsys.readouterr().err
        expected = (
            "error: cannot lock: local source 'mylocal':"
            f" no pyproject.toml or setup.py at {member}"
        )
        assert err.splitlines() == [expected]

    @requires_int_limit
    def test_oversized_marker_version_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A marker literal the algebra refuses exits 1, not a traceback."""
        literal = "1" * ((get_int_max_str_digits() or 4300) + 1)
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "root"\nversion = "0"\n'
            f"dependencies = ['somepkg; python_full_version < \"{literal}\"']\n",
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, offline=True, output=Path("-"), cache=False)

        err = capsys.readouterr().err
        assert "cannot lock: version literal" in err
        assert "parse limit" in err
        assert "Traceback" not in err

    def test_local_source_naming_another_project_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A local source whose tree is a different project exits 1, not a traceback."""
        pyproject = _make_pyproject(
            tmp_path, _mismatched_local_source_project(tmp_path)
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, offline=True, output=Path("-"), cache=False)
        err = capsys.readouterr().err
        assert err.splitlines() == [
            _source_name_mismatch_message(tmp_path, "cannot lock")
        ]

    def test_missing_file_exits(self, tmp_path: Path) -> None:
        """Exit 1 when pyproject.toml doesn't exist."""
        with pytest.raises(SystemExit, match="1"):
            lock(tmp_path / "missing.toml")

    def test_directory_path_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A directory path exits 1 with a clean message, not a traceback."""
        with pytest.raises(SystemExit, match="1"):
            lock(tmp_path)
        assert "is a directory" in capsys.readouterr().err

    def test_pipe_path_exits(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        as_fifo: Callable[[Path], AbstractContextManager[None]],
    ) -> None:
        """A pipe is named for what it is, not reported as a missing file.

        ``nab lock <(...)`` hands the CLI a FIFO.  The file is there, so
        calling it absent sends the user looking for the wrong problem.
        """
        pyproject = _make_pyproject(tmp_path)
        with as_fifo(pyproject), pytest.raises(SystemExit, match="1"):
            lock(pyproject)
        err = capsys.readouterr().err
        assert f"{pyproject} exists but is not a regular file" in err
        assert "not found" not in err

    def test_malformed_toml_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A TOML syntax error reports a clean message, not a traceback."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\ndependencies = ["foo"\n')
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=Path("-"))
        assert "is not valid TOML" in capsys.readouterr().err

    def test_non_utf8_toml_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A byte that will not decode reports a clean message, not a traceback."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_bytes(b'[project]\ndescription = "\xe9"\ndependencies = []\n')
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=Path("-"))
        assert "is not valid TOML" in capsys.readouterr().err

    def test_oversized_integer_toml_exits(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        oversized_integer: str,
    ) -> None:
        """An integer too long to convert reports a clean message, not a traceback."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            f"[project]\ndependencies = []\n[tool.other]\ncount = {oversized_integer}\n"
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=Path("-"))
        assert "is not valid TOML" in capsys.readouterr().err

    def test_unreadable_toml_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An unreadable pyproject reports a clean message, not a traceback."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nname = "demo"\ndependencies = []\n')
        denied = PermissionError(errno.EACCES, "Permission denied", str(pyproject))
        with (
            patch.object(Path, "open", side_effect=denied),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=Path("-"))
        err = capsys.readouterr().err
        # OSError renders its filename with repr, which doubles the
        # backslashes of a Windows path.
        assert err.splitlines() == [
            (
                f"error: cannot read {pyproject}:"
                f" [Errno {errno.EACCES}] Permission denied: {str(pyproject)!r}"
            )
        ]

    def test_pylock_passed_as_the_project_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A PEP 751 lock handed in where a pyproject belongs says so."""
        pylock = tmp_path / "pylock.toml"
        pylock.write_text(
            'lock-version = "1.0"\ncreated-by = "nab"\n\n'
            '[[packages]]\nname = "idna"\nversion = "3.10"\n'
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pylock)
        assert "is a PEP 751 lockfile" in capsys.readouterr().err

    def test_output_is_directory_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """--output naming an existing directory exits 1 without a traceback."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        out.mkdir()
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        assert "cannot write output" in capsys.readouterr().err

    def test_output_missing_parent_dir_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """--output under a missing directory exits 1 without a traceback."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "nope" / "pylock.toml"
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        assert "cannot write output" in capsys.readouterr().err

    def test_full_disk_keeps_committed_lock(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        cap_writes: Callable[[int], AbstractContextManager[None]],
    ) -> None:
        """A write that runs out of space leaves the committed lock in place."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        committed = b'lock-version = "1.0"\n'
        out.write_bytes(committed)
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ),
            cap_writes(64),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        assert "cannot write output" in capsys.readouterr().err
        assert out.read_bytes() == committed

    @pytest.fixture
    def strategy_coordinator(self) -> FakeFetchPort:
        """Offer two versions of a root and its transitive dependency."""
        listings = {
            name: [
                make_wheel(version, package=name, hashes=(("sha256", "a" * 64),))
                for version in ("2.0", "1.0")
            ]
            for name in ("foo", "leaf")
        }
        metadata = {
            wheel.metadata_url: make_metadata(
                name, str(wheel.version), *(["leaf>=1"] if name == "foo" else [])
            )
            for name, wheels in listings.items()
            for wheel in wheels
        }
        return make_coordinator(listings=listings, metadata_by_url=metadata)

    def test_resolution_flag_threads_to_resolver(
        self, hermetic_roots: Path, strategy_coordinator: FakeFetchPort
    ) -> None:
        """Explicit lowest overrides configured highest for roots and dependencies."""
        pyproject = _make_pyproject(
            hermetic_roots,
            '[project]\ndependencies = ["foo>=1"]\n'
            '[tool.nab]\nresolution = "highest"\nbuild-policy = "never"\n',
        )
        out = hermetic_roots / "pylock.toml"
        with (
            patch(
                "nab_project.resolve.FetchCoordinator",
                return_value=contextlib.nullcontext(strategy_coordinator),
            ),
            patch(
                "nab._resolve.resolve_for_targets", wraps=resolve_for_targets
            ) as mock_resolve,
        ):
            lock(
                pyproject,
                output=out,
                project_resolution="lowest",
                offline=True,
                cache=False,
            )
        kwargs = mock_resolve.call_args.kwargs
        assert kwargs["resolution_strategy"] is ResolutionStrategy.LOWEST

        written = Pylock.from_dict(tomli.loads(out.read_text()))
        assert {pkg.name: str(pkg.version) for pkg in written.packages} == {
            "foo": "1.0",
            "leaf": "1.0",
        }

    def test_resolution_flag_default_none(
        self, hermetic_roots: Path, strategy_coordinator: FakeFetchPort
    ) -> None:
        """Omitting the strategy selects the highest root and dependency versions."""
        pyproject = _make_pyproject(
            hermetic_roots,
            '[project]\ndependencies = ["foo>=1"]\n'
            '[tool.nab]\nbuild-policy = "never"\n',
        )
        out = hermetic_roots / "pylock.toml"
        with (
            patch(
                "nab_project.resolve.FetchCoordinator",
                return_value=contextlib.nullcontext(strategy_coordinator),
            ),
            patch(
                "nab._resolve.resolve_for_targets", wraps=resolve_for_targets
            ) as mock_resolve,
        ):
            lock(pyproject, output=out, offline=True, cache=False)
        assert mock_resolve.call_args.kwargs["resolution_strategy"] is None

        written = Pylock.from_dict(tomli.loads(out.read_text()))
        assert {pkg.name: str(pkg.version) for pkg in written.packages} == {
            "foo": "2.0",
            "leaf": "2.0",
        }

    def test_cli_project_override_prints_notice(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A CLI PROJECT override on ``nab lock`` is surfaced on stderr."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, output=out, project_resolution="lowest")
        err = capsys.readouterr().err
        assert "does not derive from the committed" in err
        assert "--project-resolution -> lowest" in err

    def test_cli_project_override_notice_is_quietable(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The notice sits at the normal level, so ``-q`` drops it.

        It fires only when the user typed a ``--project-*`` flag on this
        line, so a ``-q`` they also typed is not hiding a surprise.
        """
        _begin_quiet(1)
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, output=out, project_resolution="lowest")

        assert "--project-resolution -> lowest" not in capsys.readouterr().err

    def test_no_cli_project_override_prints_no_notice(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No CLI PROJECT override: no reproducibility notice."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, output=out)
        assert "does not derive from the committed" not in capsys.readouterr().err

    def test_config_layer_error_exits(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A cross-file conflict exits 1 via the shared [tool.nab] map."""
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n[tool.nab]\nresolution = "highest"\n',
        )
        (tmp_path / "nab.toml").write_text('resolution = "lowest"\n')
        out = tmp_path / "pylock.toml"
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        # The merged config now sources every PROJECT key from the registry
        # ladder, so a cross-file conflict surfaces while loading the config
        # (the shared [tool.nab] error map) rather than later in the
        # run-settings fold.
        err = capsys.readouterr().err
        assert "is set to conflicting values in pyproject [tool.nab]" in err
        assert "conflicting values" in err

    def test_standalone_nab_toml_malformed_exits(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A malformed standalone user nab.toml exits 1, not a traceback."""
        pyproject = _make_pyproject(tmp_path)
        user = tmp_path / "usr" / "nab" / "nab.toml"
        user.parent.mkdir(parents=True)
        user.write_text("offline = \n")
        out = tmp_path / "pylock.toml"
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(user_toml=user, project_dir=p.parent, pyproject=p),
        )
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        assert "config error:" in capsys.readouterr().err

    def test_standalone_nab_toml_unknown_key_exits(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An unknown key in a standalone user nab.toml exits 1, not a traceback."""
        pyproject = _make_pyproject(tmp_path)
        user = tmp_path / "usr" / "nab" / "nab.toml"
        user.parent.mkdir(parents=True)
        user.write_text("typoo = 1\n")
        out = tmp_path / "pylock.toml"
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(user_toml=user, project_dir=p.parent, pyproject=p),
        )
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        err = capsys.readouterr().err
        assert "config error:" in err
        assert "typoo" in err


class TestScopedDiagnosticRemedies:
    """Scoped hints name edits that admit the file the project filter refused."""

    @pytest.mark.parametrize(
        ("field", "restrictive", "permissive", "diagnosis"),
        [
            (
                "uploaded-prior-to",
                "2015-01-01T00:00:00Z",
                "false",
                "uploaded-prior-to excluded every file",
            ),
            (
                "dist-policy",
                '"sdist-only"',
                '"wheel-or-sdist"',
                'dist-policy = "sdist-only" excluded every file',
            ),
        ],
        ids=["cutoff", "dist-policy"],
    )
    @pytest.mark.parametrize("verbose", [False, True], ids=["default", "verbose"])
    @pytest.mark.parametrize(
        "entry",
        [
            '[tool.nab.packages."foo<2"]\n',
            '[[tool.nab.package-rules]]\nmatch = ["foo<2"]\n',
        ],
        ids=["package-table", "rule"],
    )
    def test_scoped_remedies_admit_the_refused_file(
        self,
        hermetic_roots: Path,
        capsys: pytest.CaptureFixture[str],
        field: str,
        restrictive: str,
        permissive: str,
        diagnosis: str,
        verbose: bool,
        entry: str,
    ) -> None:
        """A scoped exception must relax the filter to admit the refused file."""
        wheel_url = "https://files.example.com/foo-2.0-py3-none-any.whl"
        listing = {
            "meta": {"api-version": "1.2"},
            "name": "foo",
            "files": [
                {
                    "filename": "foo-2.0-py3-none-any.whl",
                    "url": wheel_url,
                    "upload-time": "2030-01-01T00:00:00Z",
                    "core-metadata": True,
                }
            ],
        }

        transport = _SidecarTransport(
            {"https://pypi.org/simple/foo/": json.dumps(listing).encode()}
        )
        files = asyncio.run(AsyncSimpleClient(transport).get_files("foo"))
        coordinator = make_coordinator(files, package="foo", auto_metadata=True)

        project = (
            '[project]\nname = "proj"\nversion = "0"\ndependencies = ["foo==2.0"]\n'
            f'[tool.nab]\nbuild-policy = "never"\n{field} = {restrictive}\n'
        )
        body = project + entry + f"{field} = {restrictive}\n"
        pyproject = _make_pyproject(hermetic_roots, body)

        arguments = (
            *(("-v",) if verbose else ()),
            "lock",
            str(pyproject),
            "--no-cache",
            "--no-workspace-discovery",
            "--no-progress",
            "--python",
            "3.12",
            "--format",
            "requirements-without-hashes",
            "--output",
            "-",
        )
        with patch(
            "nab_project.resolve.FetchCoordinator",
            return_value=contextlib.nullcontext(coordinator),
        ):
            _cli(*arguments, status=1)
            refused = capsys.readouterr()
            assert diagnosis in refused.err

            remedy = re.search(
                r"add a package-rules entry with match = (\[.*?\]) and (.*?)(?:, or|$)",
                refused.err,
                re.MULTILINE,
            )
            assert remedy is not None, refused.err
            exception = (
                f"\n[[tool.nab.package-rules]]\nmatch = {remedy[1]}\n{remedy[2]}\n"
            )

            pyproject.write_text(
                body
                + exception.replace(
                    f"{field} = {permissive}", f"{field} = {restrictive}"
                )
            )
            _cli(*arguments, status=1)
            assert diagnosis in capsys.readouterr().err

            pyproject.write_text(body + exception)
            _cli(*arguments)
            assert capsys.readouterr().out == "foo==2.0\n"

            pyproject.write_text(
                project.replace(f"{field} = {restrictive}\n", "")
                + entry
                + f"{field} = {restrictive}\n"
            )
            _cli(*arguments)
            assert capsys.readouterr().out == "foo==2.0\n"


def _python_compatibility_coordinator() -> FakeFetchPort:
    """Offer Python-specific releases with matching transitive dependencies."""
    listings = {
        "foo": [
            make_wheel(
                version,
                package="foo",
                requires_python=requires_python,
                hashes=(("sha256", "a" * 64),),
            )
            for version, requires_python in (
                ("2.0", ">=3.12"),
                ("1.0", ">=3.10,<3.12"),
            )
        ],
        "leaf": [
            make_wheel(version, package="leaf", hashes=(("sha256", "b" * 64),))
            for version in ("2.0", "1.0")
        ],
    }

    metadata = {}
    for name, wheels in listings.items():
        for wheel in wheels:
            dependencies = (f"leaf=={wheel.version}",) if name == "foo" else ()
            metadata[wheel.metadata_url] = make_metadata(
                name,
                str(wheel.version),
                *dependencies,
                requires_python=wheel.requires_python,
            )

    return make_coordinator(listings=listings, metadata_by_url=metadata)


class TestPythonFlag:
    """``--python`` retargets the resolve for one run."""

    def test_threads_the_python_version_to_the_resolver(
        self, hermetic_roots: Path
    ) -> None:
        pyproject = _make_pyproject(
            hermetic_roots,
            '[project]\ndependencies = ["foo"]\n[tool.nab]\nbuild-policy = "never"\n',
        )
        out = hermetic_roots / "pylock.toml"
        with (
            patch(
                "nab_project.resolve.FetchCoordinator",
                return_value=contextlib.nullcontext(
                    _python_compatibility_coordinator()
                ),
            ),
            patch(
                "nab._resolve.resolve_for_targets", wraps=resolve_for_targets
            ) as mock_resolve,
        ):
            lock(pyproject, output=out, python="3.11", offline=True, cache=False)

        (target,) = mock_resolve.call_args.kwargs["targets"]
        assert target.python_version == "3.11"

        pylock = Pylock.from_dict(tomli.loads(out.read_text()))
        assert {package.name: str(package.version) for package in pylock.packages} == {
            "foo": "1.0",
            "leaf": "1.0",
        }
        assert {
            package.name: [wheel.url for wheel in package.wheels]
            for package in pylock.packages
        } == {
            name: [f"https://example.com/{name}-1.0-py3-none-any.whl"]
            for name in ("foo", "leaf")
        }

    def test_absent_flag_leaves_the_host_target(self, hermetic_roots: Path) -> None:
        pyproject = _make_pyproject(
            hermetic_roots,
            '[project]\ndependencies = ["foo"]\n[tool.nab]\nbuild-policy = "never"\n',
        )
        out = hermetic_roots / "pylock.toml"
        with (
            patch(
                "nab_project.resolve.FetchCoordinator",
                return_value=contextlib.nullcontext(
                    _python_compatibility_coordinator()
                ),
            ),
            patch(
                "nab._resolve.resolve_for_targets", wraps=resolve_for_targets
            ) as mock_resolve,
        ):
            lock(pyproject, output=out, offline=True, cache=False)

        assert mock_resolve.call_args.kwargs["targets"] == (ResolveTarget.for_host(),)

        version = "2.0" if sys.version_info >= (3, 12) else "1.0"
        pylock = Pylock.from_dict(tomli.loads(out.read_text()))
        assert {package.name: str(package.version) for package in pylock.packages} == {
            "foo": version,
            "leaf": version,
        }
        assert {
            package.name: [wheel.url for wheel in package.wheels]
            for package in pylock.packages
        } == {
            name: [f"https://example.com/{name}-{version}-py3-none-any.whl"]
            for name in ("foo", "leaf")
        }

    def test_narrows_the_deprecated_marker_overlay(self, tmp_path: Path) -> None:
        """The overlay translates, and the flag moves only its python axis."""
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n'
            "[tool.nab.marker-environment]\n"
            'sys_platform = "darwin"\n'
            'platform_machine = "arm64"\n',
        )
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ) as mock_resolve:
            lock(pyproject, output=out, python="3.11")

        (target,) = mock_resolve.call_args.kwargs["targets"]
        assert target.python_version == "3.11"
        assert target.platform_id == "macos_arm64"

    def test_invalid_value_is_a_flag_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A bad value names the flag; there is no [tool.nab] table to fix."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(pyproject, output=out, python="3.12.x")
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert (
            "error: --python must be a version like '3.12' or '3.12.4',"
            " got '3.12.x'" in err
        )
        assert "[tool.nab]" not in err
        assert not out.exists()

    @pytest.mark.parametrize("value", ["1!3.12", "3.12.post1", "3.12.0.1"])
    @pytest.mark.parametrize("locked", [False, True])
    def test_unsupported_python_is_a_flag_error(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        value: str,
        *,
        locked: bool,
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(pyproject, output=out, python=value, reproduce=locked)
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "--python" in err
        assert value in err
        assert "without an epoch" in err
        assert not out.exists()

    def test_download_invalid_value_is_a_flag_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        with pytest.raises(SystemExit) as exc:
            download(pyproject, output=tmp_path / "wheels", python="3.12.x")
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "error: --python must be a version like" in err
        assert "[tool.nab]" not in err

    def test_rejected_in_universal_mode(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The matrix declares the python axis, so the flag has nowhere to land."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(pyproject, output=out, python="3.11")
        assert exc.value.code == 1
        assert "--python is not supported in universal mode" in capsys.readouterr().err
        assert not out.exists()

    def test_download_threads_the_python_version(self, tmp_path: Path) -> None:
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "wheels"
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ) as mock_resolve,
            patch(
                "nab._download.download_lock",
                return_value=DownloadResult(written=(out / "x.whl",), skipped=()),
            ),
        ):
            download(pyproject, output=out, python="3.11")

        (target,) = mock_resolve.call_args.kwargs["targets"]
        assert target.python_version == "3.11"

    def test_retargets_a_free_threaded_platform_onto_a_new_python(
        self, hermetic_roots: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--python`` retargets the free-threaded platform before validation."""
        env = {**host_environment(), "python_full_version": "3.12.11"}
        monkeypatch.setattr("nab.config.model.host_environment", lambda: env)

        pyproject = _make_pyproject(
            hermetic_roots,
            '[project]\ndependencies = ["foo"]\n'
            '[tool.nab]\nbuild-policy = "never"\n'
            "[tool.nab.environment]\n"
            'platform = { id = "linux_x86_64", free-threaded = true }\n',
        )
        out = hermetic_roots / "pylock.toml"

        listings = {
            "foo": [
                make_wheel(
                    version,
                    package="foo",
                    tag=tag,
                    hashes=(("sha256", "a" * 64),),
                )
                for version, tag in (
                    ("2.0", "cp314-cp314-manylinux_2_28_x86_64"),
                    ("1.0", "cp314-cp314t-manylinux_2_28_x86_64"),
                )
            ],
            "leaf": [
                make_wheel(version, package="leaf", hashes=(("sha256", "b" * 64),))
                for version in ("2.0", "1.0")
            ],
        }

        metadata = {}
        for name, wheels in listings.items():
            for wheel in wheels:
                dependencies = (f"leaf=={wheel.version}",) if name == "foo" else ()
                metadata[wheel.metadata_url] = make_metadata(
                    name, str(wheel.version), *dependencies
                )

        with (
            patch(
                "nab_project.resolve.FetchCoordinator",
                return_value=contextlib.nullcontext(
                    make_coordinator(listings=listings, metadata_by_url=metadata)
                ),
            ),
            patch(
                "nab._resolve.resolve_for_targets", wraps=resolve_for_targets
            ) as mock_resolve,
        ):
            lock(pyproject, output=out, python="3.14", offline=True, cache=False)

        (target,) = mock_resolve.call_args.kwargs["targets"]
        assert target.python_version == "3.14"

        pylock = Pylock.from_dict(tomli.loads(out.read_text()))
        assert {package.name: str(package.version) for package in pylock.packages} == {
            "foo": "1.0",
            "leaf": "1.0",
        }

        assert {
            package.name: [wheel.url for wheel in package.wheels]
            for package in pylock.packages
        } == {
            "foo": [
                "https://example.com/foo-1.0-cp314-cp314t-manylinux_2_28_x86_64.whl"
            ],
            "leaf": ["https://example.com/leaf-1.0-py3-none-any.whl"],
        }

    def test_rejected_beside_a_cli_matrix(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A matrix set by the flags is universal mode too, file or no file."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(
                pyproject,
                output=out,
                python="3.12",
                project_mode="universal",
                project_matrix_python="==3.11",
                project_matrix_platforms=("linux_x86_64",),
            )
        assert exc.value.code == 1
        assert "--python is not supported in universal mode" in capsys.readouterr().err
        assert not out.exists()

    def test_the_short_form_and_the_long_form_agree(self, tmp_path: Path) -> None:
        """One path and one resulting configuration, whichever flag was typed."""
        pyproject = _make_pyproject(tmp_path)

        seen = []
        for keywords in (
            {"python": "3.11"},
            {"project_environment_python": "3.11"},
        ):
            with patch(
                "nab._resolve.resolve_for_targets",
                return_value=_stub_resolve_result(),
            ) as mock_resolve:
                lock(pyproject, output=tmp_path / "pylock.toml", **keywords)
            seen.append(mock_resolve.call_args.kwargs)

        short, long = seen
        assert short["targets"] == long["targets"]
        assert short["inputs"] == long["inputs"]

    def test_writing_both_is_refused(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """--python and --project-environment-python together: the run refuses."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ) as mock_resolve,
            pytest.raises(SystemExit) as exc,
        ):
            lock(
                pyproject,
                output=out,
                python="3.12",
                project_environment_python="3.12",
            )

        assert exc.value.code == 1
        assert (
            "error: --python and --project-environment-python both set the"
            " python axis\n    try: pass one of them" in capsys.readouterr().err
        )
        assert not out.exists()

        mock_resolve.assert_not_called()

    def test_the_python_flag_is_recorded_and_noticed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The flag changes the resolved set, so it is a recorded project override."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, output=out, python="3.12")

        assert "--python -> 3.12" in capsys.readouterr().err
        block = tomli.loads(out.read_text())["tool"]["nab"]
        assert block["cli-project-overrides"] == ["--python=3.12"]

    def test_download_rejects_it_in_universal_mode(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _universal_pyproject(tmp_path)
        with pytest.raises(SystemExit) as exc:
            download(pyproject, output=tmp_path / "wheels", python="3.11")
        assert exc.value.code == 1
        assert "--python is not supported in universal mode" in capsys.readouterr().err


class TestProjectFlagErrors:
    """A bad ``--project-*`` value reads as a flag error, not a table one.

    These overrides fold through the same ``[tool.nab]`` parse the file
    uses. The error names the flag because the project may lack the
    ``[tool.nab]`` table.
    """

    def test_requires_python_bad_value_names_the_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(pyproject, output=out, project_requires_python="@@@")
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert (
            "error: --project-requires-python must be a PEP 440 specifier,"
            " got '@@@'" in err
        )
        assert "[tool.nab]" not in err
        assert not out.exists()

    def test_uploaded_prior_to_bad_value_names_the_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(pyproject, output=out, project_uploaded_prior_to="not-a-date")
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "error: --project-uploaded-prior-to must be an" in err
        assert "[tool.nab]" not in err
        assert not out.exists()

    def test_constraint_bad_value_names_the_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(pyproject, output=out, project_constraint=("this is not pep508 !!!",))
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "error: --project-constraint[0] is not a valid requirement" in err
        assert "[tool.nab]" not in err
        assert not out.exists()

    def test_requires_python_digit_run_past_int_limit_names_the_flag(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        oversized_integer: str,
    ) -> None:
        # Version() raises a bare ValueError for a digit run past CPython's
        # int limit, so the flag parse must reject it like any bad value.
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(
                pyproject,
                output=out,
                project_requires_python=">=3." + oversized_integer,
            )
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "error: --project-requires-python must be a PEP 440 specifier" in err
        assert "[tool.nab]" not in err
        assert not out.exists()

    def test_download_requires_python_bad_value_names_the_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        with pytest.raises(SystemExit) as exc:
            download(
                pyproject, output=tmp_path / "wheels", project_requires_python="@@@"
            )
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "error: --project-requires-python must be a" in err
        assert "[tool.nab]" not in err

    def test_download_build_group_bad_value_names_the_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``--project-build-group`` reaches the registry from this command too."""
        pyproject = _make_pyproject(tmp_path)
        with pytest.raises(SystemExit) as exc:
            download(pyproject, output=tmp_path / "wheels", project_build_group="-no-")
        assert exc.value.code == 1
        assert "error: --project-build-group '-no-'" in capsys.readouterr().err

    def test_an_unknown_platform_knob_names_the_flag_family(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A table key has no flag of its own, so the family label is the ``where``."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(
                pyproject,
                output=out,
                project_mode="universal",
                project_matrix_python="==3.11",
                project_matrix_platforms=("linux_x86_64", "libcc=musl"),
            )
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert (
            "error: --project-matrix-*.platforms[0] has unknown keys: ['libcc']" in err
        )
        assert "[tool.nab]" not in err
        assert not out.exists()

    def test_a_partial_cli_matrix_exits_naming_the_missing_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The project declares no matrix table, so the fold refuses the lone flag."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(
                pyproject,
                output=out,
                project_mode="universal",
                project_matrix_platforms=("linux_x86_64",),
            )

        assert exc.value.code == 1
        assert (
            "error: --project-matrix-platforms is set but"
            " --project-matrix-python is not;" in capsys.readouterr().err
        )
        assert not out.exists()

    def test_an_unreadable_table_token_exits_naming_its_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The tokens are read before any file is, so the flag is what is named."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(
                pyproject,
                output=out,
                project_environment_platform=("runs-on-macos=14.0",),
            )

        assert exc.value.code == 1
        assert (
            "error: --project-environment-platform reads 'runs-on-macos=14.0'"
            " as a key on the item before it" in capsys.readouterr().err
        )
        assert not out.exists()

    def test_valid_override_threads_through(self, tmp_path: Path) -> None:
        """The value has to admit the host: the run plans its target first."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ) as mock_resolve:
            lock(pyproject, output=out, project_requires_python=">=3.10")

        assert mock_resolve.call_args.kwargs["inputs"].requires_python == ">=3.10"

    def test_a_bad_file_value_is_named_by_the_file_that_set_it(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """One wording, under the source: the file here, the flag above."""
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n[tool.nab]\nrequires-python = "@@@"\n',
        )
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(pyproject, output=out)
        assert exc.value.code == 1
        err = capsys.readouterr().err

        assert f"error: {pyproject}: requires-python must be a PEP 440" in err


class TestTableFlagsEndToEnd:
    """A ``--project-<table>-<key>`` flag narrows the table the project declares."""

    _NARROW = (
        '[project]\ndependencies = ["foo"]\n'
        "[tool.nab]\n"
        'mode = "universal"\n'
        "[tool.nab.matrix]\n"
        'python = "==3.11"\n'
        'platforms = ["linux_x86_64", "macos_arm64"]\n'
    )

    @staticmethod
    def _resolve_the_targets(*_args: object, **kwargs: object) -> ResolveResult:
        """Resolve whatever targets the run planned, so the lock matches them."""
        targets = kwargs["targets"]
        assert isinstance(targets, tuple)
        return ResolveResult(
            targets=targets,
            target_results=[_resolved(t, {"foo": V("1.0")}) for t in targets],
        )

    def test_a_file_matrix_narrowed_by_one_flag_locks_that_platform(
        self, tmp_path: Path
    ) -> None:
        """The file already sets the mode, so the command line is one flag."""
        pyproject = _make_pyproject(tmp_path, self._NARROW)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", side_effect=self._resolve_the_targets
        ) as mock_resolve:
            lock(pyproject, output=out, project_matrix_platforms=("macos_arm64",))

        assert [
            target.platform_id for target in mock_resolve.call_args.kwargs["targets"]
        ] == ["macos_arm64"]
        assert tomli.loads(out.read_text())["tool"]["nab"]["platforms"] == [
            "macos_arm64"
        ]

    def test_the_same_narrowing_works_for_download(self, tmp_path: Path) -> None:
        pyproject = _make_pyproject(tmp_path, self._NARROW)
        out = tmp_path / "wheels"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=self._resolve_the_targets,
            ) as mock_resolve,
            patch(
                "nab._download.download_lock",
                return_value=DownloadResult(written=(out / "x.whl",), skipped=()),
            ),
        ):
            download(pyproject, output=out, project_matrix_platforms=("macos_arm64",))

        assert [
            target.platform_id for target in mock_resolve.call_args.kwargs["targets"]
        ] == ["macos_arm64"]

    def test_an_environment_platform_flag_locks_a_declared_target(
        self, tmp_path: Path
    ) -> None:
        """One item, its knobs, and a declared machine the host is not."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", side_effect=self._resolve_the_targets
        ) as mock_resolve:
            lock(
                pyproject,
                output=out,
                project_environment_platform=("macos_arm64",),
                project_build_policy="never",
            )

        (target,) = mock_resolve.call_args.kwargs["targets"]
        assert target.marker_env["sys_platform"] == "darwin"
        block = tomli.loads(out.read_text())["tool"]["nab"]
        assert (
            "--project-environment-platform=macos_arm64"
            in block["cli-project-overrides"]
        )

    def test_the_locked_refresh_line_respells_a_table_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The tokens come back as typed, so the printed command re-runs."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(
                pyproject,
                output=out,
                reproduce=True,
                project_environment_platform=("macos_arm64", "runs-on-macos=14.0"),
                project_build_policy="never",
            )

        assert exc.value.code == 1
        assert (
            "--project-environment-platform macos_arm64 runs-on-macos=14.0"
            in capsys.readouterr().err
        )

    def test_the_refresh_line_carries_python_once(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``--python`` is a project override now, so nothing else emits it."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            lock(pyproject, output=out, reproduce=True, python="3.12")

        assert exc.value.code == 1
        assert capsys.readouterr().err.count("--python 3.12") == 1


class TestLockCommandUniversal:
    """Tests for `nab lock` in universal mode."""

    def test_a_cli_matrix_locks_without_a_file_matrix(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The flags declare the matrix a project carrying no ``[tool.nab]`` lacks."""
        pyproject = _make_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_universal_result(success=True),
        ) as mock_resolve:
            lock(
                pyproject,
                output=Path("-"),
                format="requirements-without-hashes",
                project_mode="universal",
                project_matrix_python="==3.11",
                project_matrix_platforms=("linux_x86_64", "macos_arm64"),
            )

        captured = capsys.readouterr()
        assert captured.out == "foo==1.0\n"
        assert [
            target.platform_id for target in mock_resolve.call_args.kwargs["targets"]
        ] == ["linux_x86_64", "macos_arm64"]
        assert "experimental" in captured.err
        assert "--project-matrix-python -> ==3.11" in captured.err
        assert "--project-matrix-platforms -> linux_x86_64 macos_arm64" in captured.err

    def test_the_lockfile_records_the_cli_matrix(self, tmp_path: Path) -> None:
        """Each flag is recorded by its own name with the value it set."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_universal_result(success=True),
        ):
            lock(
                pyproject,
                output=out,
                project_mode="universal",
                project_matrix_python="==3.11",
                project_matrix_platforms=("linux_x86_64",),
            )

        block = tomli.loads(out.read_text())["tool"]["nab"]
        assert block["cli-project-overrides"] == [
            "--project-mode=universal",
            "--project-matrix-python===3.11",
            "--project-matrix-platforms=linux_x86_64",
        ]
        assert block["python-specifier"] == "==3.11"
        assert block["platforms"] == ["linux_x86_64"]

    def test_invalid_requirement_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A malformed dependency string exits 1 instead of tracebacking."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=InvalidProjectRequirementError("invalid requirement 'x y'"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        assert "invalid requirement" in capsys.readouterr().err

    def test_invalid_upload_time_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A naive index upload-time exits 1 with a clean message, not a traceback."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=InvalidUploadTimeError("foo 1.0 has a naive upload time"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        assert "naive upload time" in capsys.readouterr().err

    def test_config_error_during_resolve_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A ConfigError raised by the universal resolve exits 1."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=ConfigError(
                    "[tool.nab].conflicts names extra 'gpuu', which the project"
                    " does not declare in [project.optional-dependencies]"
                ),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        err = capsys.readouterr().err
        assert "[tool.nab].conflicts names extra 'gpuu'" in err
        assert "gpuu" in err

    def test_not_implemented_vcs_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An admitted VCS dep hits the unimplemented universal path and exits 1, not a traceback."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=NotImplementedError("resolver path is not implemented"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out)
        assert "resolver path is not implemented" in capsys.readouterr().err

    def test_string_project_table_exits_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A non-table [project] in universal mode exits 1, not a traceback."""
        pyproject = _make_pyproject(
            tmp_path,
            'project = "hello"\n'
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = "==3.11"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=tmp_path / "pylock.toml")
        err = capsys.readouterr().err
        assert "[project] must be a table" in err
        assert "Traceback" not in err

    def test_conflicting_groups_exit_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Two directly conflicting groups exit 1 with a message, not a traceback."""
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "probe"\nversion = "0.1.0"\ndependencies = []\n'
            "[dependency-groups]\n"
            'alpha = ["idna<3"]\n'
            'beta = ["idna>=3"]\n'
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = "==3.11"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=Path("-"), groups=("alpha", "beta"), offline=True)

        err = capsys.readouterr().err
        assert "resolution failed:" in err
        assert "'alpha' and 'beta' conflict on 'idna'" in err
        assert "Traceback" not in err

    def test_untileable_micro_marker_exits_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A consulted marker that cannot tile a minor exits 1, not a traceback."""
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "probe"\nversion = "0.1.0"\n'
            "dependencies = [\"somepkg; python_full_version in '3.12.1 3.12.2'\"]\n"
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = ">=3.12,<3.13"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=Path("-"), offline=True)

        err = capsys.readouterr().err
        assert "cannot lock: consulted marker clause" in err
        assert "cannot tile the py312-linux_x86_64 minor interval" in err
        assert "Traceback" not in err

    def test_wildcard_micro_marker_exits_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``< "3.12.*"`` is a valid marker whose specifier form is not.

        PEP 508 accepts the literal and PEP 440 accepts a ``.*`` suffix only
        under ``==``/``!=``, so the clause parses and the specifier does not.
        """
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "probe"\nversion = "0.1.0"\n'
            "dependencies = [\"somepkg; python_full_version < '3.12.*'\"]\n"
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = ">=3.12,<3.13"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=Path("-"), offline=True)

        err = capsys.readouterr().err
        assert "cannot lock: consulted marker clause" in err
        assert 'python_full_version < "3.12.*"' in err
        assert "Traceback" not in err

    def test_pylock_writes_universal_lock(self, tmp_path: Path) -> None:
        """Universal + pylock format runs the real merge + write pipeline."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_universal_result(success=True),
        ):
            lock(pyproject, output=out)
        text = out.read_text()
        assert 'lock-version = "1.0"' in text
        assert 'name = "foo"' in text

    def test_full_disk_keeps_committed_requirements(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        cap_writes: Callable[[int], AbstractContextManager[None]],
    ) -> None:
        """A requirements write that runs out of space keeps the committed file."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        committed = b"foo==0.9\n"
        out.write_bytes(committed)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_universal_result(success=True),
            ),
            cap_writes(4),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=out, format="requirements")
        assert "cannot write output" in capsys.readouterr().err
        assert out.read_bytes() == committed

    def test_default_groups_from_config_not_cli_groups(
        self, hermetic_roots: Path
    ) -> None:
        """Universal pylock records ``default-groups`` from config, not ``--groups``."""
        pyproject = _make_pyproject(
            hermetic_roots,
            '[project]\ndependencies = ["foo"]\n'
            "[dependency-groups]\n"
            'dev = ["devonly"]\n'
            'test = ["testonly"]\n'
            'unused = ["unavailable"]\n'
            "[tool.nab]\n"
            'mode = "universal"\n'
            'default-groups = ["dev"]\n'
            "[tool.nab.matrix]\n"
            'python = "==3.11"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        listings = {
            name: [make_wheel("1.0", package=name, hashes=(("sha256", "a" * 64),))]
            for name in ("foo", "devonly", "testonly", "leaf")
        }
        metadata = {
            wheels[0].metadata_url: make_metadata(name, "1.0")
            for name, wheels in listings.items()
        }
        metadata[listings["testonly"][0].metadata_url] = make_metadata(
            "testonly", "1.0", "leaf==1.0"
        )
        coordinator = make_coordinator(listings=listings, metadata_by_url=metadata)
        out = hermetic_roots / "pylock.toml"
        with patch(
            "nab_project.resolve.FetchCoordinator",
            return_value=contextlib.nullcontext(coordinator),
        ):
            lock(pyproject, output=out, groups=("test",), offline=True, cache=False)
        pylock = Pylock.from_dict(tomli.loads(out.read_text()))
        assert pylock.dependency_groups == ["test"]
        assert pylock.default_groups == ["dev"]

        assert {package.name: str(package.version) for package in pylock.packages} == {
            "foo": "1.0",
            "devonly": "1.0",
            "testonly": "1.0",
            "leaf": "1.0",
        }

        for groups, expected in (
            (None, {"foo", "devonly"}),
            ((), {"foo"}),
            (("test",), {"foo", "testonly", "leaf"}),
            (("dev", "test"), {"foo", "devonly", "testonly", "leaf"}),
        ):
            selected = {
                package.name
                for package, _artifact in pylock.select(
                    environment=dict(_target().marker_env), dependency_groups=groups
                )
            }
            assert selected == expected, groups

    def test_offline_and_http_backend_passed_to_universal(self, tmp_path: Path) -> None:
        """--http-backend and --offline reach resolve_for_targets."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_universal_result(success=True),
        ) as mock_resolve:
            lock(pyproject, output=out, http_backend="urllib3", offline=True)
        assert mock_resolve.call_args.kwargs["offline"] is True
        # The transport is the second positional argument.
        assert mock_resolve.call_args.args[1] is not None

    def test_requirements_with_hashes_single_tuple_to_file(
        self, tmp_path: Path
    ) -> None:
        """Single-tuple matrix + fixed output path writes that tuple's pins."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_universal_result(success=True),
        ):
            lock(pyproject, format="requirements", output=out)
        text = out.read_text()
        # No multi-block header; just the pins for the one tuple.
        assert "foo==1.0" in text
        assert "--hash=sha256:" in text
        assert "# py311-linux_x86_64" not in text

    def test_pylock_to_stdout(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Universal + pylock + --output - writes lock text to stdout."""
        pyproject = _universal_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_universal_result(success=True),
        ):
            lock(pyproject, output=Path("-"))
        out = capsys.readouterr().out
        assert 'lock-version = "1.0"' in out

    def test_pylock_default_output_filename(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Universal + pylock with no --output writes pylock.toml in cwd."""
        monkeypatch.chdir(tmp_path)
        pyproject = _universal_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_universal_result(success=True),
        ):
            lock(pyproject)
        assert (tmp_path / "pylock.toml").exists()

    def test_pylock_missing_hash_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A MissingHashError during universal pylock surfaces as exit 1."""
        pyproject = _universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_universal_result(success=True),
            ),
            patch("nab._lock.write_lock", side_effect=MissingHashError("no hash")),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml")
        assert "cannot lock" in capsys.readouterr().err

    def test_pylock_disjointness_error_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A DisjointnessError during universal pylock surfaces as exit 1.

        The conflict hint carried by the error reaches the user as a
        clean ``Error: ...`` line instead of a traceback.
        """
        pyproject = _universal_pyproject(tmp_path)
        hint = (
            "foo: 2 entries fire under env='py311-linux_x86_64'. If these are"
            " intentionally mutually exclusive, declare them in"
            " [tool.nab].conflicts so the colliding context is pruned"
        )
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_universal_result(success=True),
            ),
            patch("nab._lock.write_lock", side_effect=DisjointnessError(hint)),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml")
        err = capsys.readouterr().err
        assert f"error: {hint}\n" in err

    def test_pylock_intractable_marker_error_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A render refusal reaches the user as one error line and exit 1."""
        pyproject = _universal_pyproject(tmp_path)
        message = "conflict-respecting selections exceed 100000"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_universal_result(success=True),
            ),
            patch("nab._lock.write_lock", side_effect=IntractableMarkerError(message)),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml")
        err = capsys.readouterr().err
        assert f"error: cannot lock: {message}\n" in err
        assert "Traceback" not in err

    def test_base_group_naming_a_declared_group_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The configured name is already a group of the project's own.

        Refused as the config is read, so nothing here has to stand in
        for a resolve.
        """
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n'
            '[dependency-groups]\ndev = ["foo"]\ndefault = ["foo"]\n'
            '[tool.nab]\nbase-group = "default"\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=tmp_path / "pylock.toml", groups=("dev",))
        err = capsys.readouterr().err
        assert "error: base-group 'default' and" in err
        assert "--project-base-group" not in err
        assert "Traceback" not in err

    def test_the_flag_naming_a_declared_group_names_the_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The project file may not hold the value the run is refusing."""
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n[dependency-groups]\ndev = ["foo"]\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(
                pyproject,
                output=tmp_path / "pylock.toml",
                groups=("dev",),
                project_base_group="dev",
            )

        assert "--project-base-group 'dev' and" in capsys.readouterr().err

    def test_the_build_group_flag_names_the_flag(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The project file may not hold the value the run is refusing."""
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n'
            '[build-system]\nrequires = ["foo"]\n'
            '[dependency-groups]\ndev = ["foo"]\n'
            '[tool.nab]\nbase-group = "main"\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(
                pyproject,
                output=tmp_path / "pylock.toml",
                project_build_group="dev",
            )

        assert "--project-build-group 'dev' and" in capsys.readouterr().err

    def test_pylock_divergent_base_dep_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A DivergentBaseDependencyError during universal pylock
        surfaces as exit 1 with a clean ``Error: ...`` line instead of
        a traceback."""
        pyproject = _universal_pyproject(tmp_path)
        message = (
            "shared: the conflict forks of one environment pin this base"
            " dependency differently (cpu -> 1.0, gpu -> 2.0)"
        )
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_universal_result(success=True),
            ),
            patch(
                "nab._lock.write_lock",
                side_effect=DivergentBaseDependencyError(message),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml")
        assert f"error: {message}\n" in capsys.readouterr().err

    def test_universal_lock_collision_without_conflict_shows_hint(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """End-to-end: two conflict-fork pins for the same package with no
        ``[tool.nab].conflicts`` declared.  The real validator fires
        :class:`DisjointnessError` and the hint reaches stderr, so a
        rename of the hint text breaks this test."""
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\ndependencies = []\n'
            "[project.optional-dependencies]\n"
            'cpu = ["foo==1.0"]\n'
            'gpu = ["foo==2.0"]\n'
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = "==3.11"\n'
            'platforms = ["linux_x86_64"]\n',
        )

        tuples = tuple(
            _target(selection=(("extra", member),)) for member in ("cpu", "gpu")
        )
        result = ResolveResult(
            targets=tuples,
            target_results=[
                _resolved(tup, {"foo": V(version)})
                for tup, version in zip(tuples, ("1.0", "2.0"), strict=True)
            ],
        )

        with (
            patch("nab._resolve.resolve_for_targets", return_value=result),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(
                pyproject,
                output=tmp_path / "pylock.toml",
                extras=("cpu", "gpu"),
            )
        err = capsys.readouterr().err
        assert "error:" in err
        assert "foo" in err
        assert "[tool.nab].conflicts" in err

    def test_unsupported_vcs_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A refused direct-URL requirement exits 1 in universal mode."""
        pyproject = _universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=UnsupportedVcsError("refusing direct-URL requirement"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml")
        err = capsys.readouterr().err
        assert "cannot lock" in err
        assert "refusing direct-URL requirement" in err

    def test_per_tuple_pins_to_stdout_by_default(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Universal + requirements-without-hashes prints per-tuple blocks.

        A matrix of several tuples has no one installable file, so the
        stdout dump separates them with ``# label`` headers.
        """
        pyproject = _universal_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_multi_tuple_universal_result(),
        ):
            lock(pyproject, format="requirements-without-hashes")
        captured = capsys.readouterr()
        assert "experimental" in captured.err
        assert "lockfile format" in captured.err
        assert "resolver loop" not in captured.err

        assert captured.out == (
            "# py311-linux_x86_64\nbar==2.0\nfoo==1.0\n\n"
            "# py312-linux_x86_64\nfoo==1.0\n"
        )

    def test_per_tuple_pins_to_explicit_file_single_tuple(self, tmp_path: Path) -> None:
        """Single-tuple matrix + fixed path: just the pins, no header.

        Same shape as a single-environment requirements file.
        """
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "pins.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_universal_result(success=True),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        text = out.read_text()
        assert "foo==1.0" in text
        assert "# py311-linux_x86_64" not in text

    def test_per_tuple_pins_to_dash_stdout(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An explicit ``--output -`` prints the same per-tuple blocks."""
        pyproject = _universal_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_multi_tuple_universal_result(),
        ):
            lock(pyproject, format="requirements-without-hashes", output=Path("-"))
        assert capsys.readouterr().out == (
            "# py311-linux_x86_64\nbar==2.0\nfoo==1.0\n\n"
            "# py312-linux_x86_64\nfoo==1.0\n"
        )

    def test_per_tuple_pins_to_dash_stdout_single_tuple(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Single-tuple matrix + ``--output -``: just the pins, no header."""
        pyproject = _universal_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_universal_result(success=True),
        ):
            lock(pyproject, format="requirements-without-hashes", output=Path("-"))
        assert capsys.readouterr().out == "foo==1.0\n"

    def test_failed_tuple_exits_1(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A failed tuple makes the run exit 1."""
        pyproject = _universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_multi_tuple_failed_result(ResolutionError("conflict")),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        err = capsys.readouterr().err
        assert "FAILED" in err
        assert "#   ResolutionError: conflict" in err

    def test_failed_tuple_writes_no_pins_to_stdout(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A failed target leaves stdout empty under ``--output -``."""
        pyproject = _universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_multi_tuple_failed_result(ResolutionError("conflict")),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=Path("-"))

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "# py312-linux_x86_64: FAILED" in captured.err

    def test_failed_tuple_writes_no_requirements_files(self, tmp_path: Path) -> None:
        """A failed target prevents all per-target requirements files."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "constraints-{python_version}.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_multi_tuple_failed_result(ResolutionError("conflict")),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)

        assert list(tmp_path.glob("constraints-*")) == []

    def test_failed_tuple_writes_no_pylock(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A failed target prevents pylock output and reports on stderr."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_multi_tuple_failed_result(ResolutionError("conflict")),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="pylock", output=out)

        assert not out.exists()
        assert "# py312-linux_x86_64: FAILED" in capsys.readouterr().err

    def test_failed_tuple_multi_line_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Multi-line errors render as one comment line per source line."""
        pyproject = _universal_pyproject(tmp_path)
        multi = "first line\nsecond line\nthird line"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_multi_tuple_failed_result(ResolutionError(multi)),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        err = capsys.readouterr().err
        assert "#   ResolutionError: first line" in err
        assert "#   second line" in err
        assert "#   third line" in err

    def test_failed_tuple_no_error_message(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A failed tuple with no error string still emits the FAILED line."""
        pyproject = _universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_multi_tuple_failed_result(None),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        assert "FAILED" in capsys.readouterr().err

    def test_single_tuple_matrix_failure_is_single_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A one-tuple matrix failure reads as one error, not a block.

        A single-tuple matrix pins under one target on every surface (see
        ``test_per_tuple_pins_to_explicit_file_single_tuple``), so its
        failure is the run's error, matching a single-environment resolve.
        """
        pyproject = _universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_universal_result(
                    success=False, error=ResolutionError("conflict")
                ),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        err = capsys.readouterr().err
        assert "resolution failed: conflict" in err
        assert "FAILED" not in err

    def test_missing_project_table_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _universal_pyproject(tmp_path)
        pyproject.write_text(
            '[tool.nab]\nmode = "universal"\n[tool.nab.matrix]\n'
            'python = ">=3.13,<3.14"\nplatforms = ["linux_x86_64"]\n'
        )
        with pytest.raises(SystemExit, match="1"):
            lock(
                pyproject,
                format="requirements-without-hashes",
                offline=True,
                cache=False,
            )
        assert "has no [project] table" in capsys.readouterr().err

    def test_lookup_error_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """LookupError (e.g. unknown group) exits 1 with the message."""
        pyproject = _universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=LookupError("unknown group 'ghost'"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        assert "unknown group" in capsys.readouterr().err

    def test_http_error_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An index HTTP failure during a tuple resolve exits 1, not a traceback."""
        pyproject = _universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=HttpError("GET https://pypi.org/simple/foo/ failed: 503"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        err = capsys.readouterr().err
        assert "cannot lock" in err
        assert "503" in err

    def test_missing_extra_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A root extra the package does not declare exits 1, not a traceback."""
        pyproject = _universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=MissingExtraError(
                    "foo==1.0 does not provide extra 'nonexistent'"
                ),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        err = capsys.readouterr().err
        assert "does not provide extra 'nonexistent'" in err
        assert "Traceback" not in err

    def test_malformed_simple_response_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A malformed Simple-API listing exits 1 without a traceback."""
        error = _malformed_simple_error()
        pyproject = _universal_pyproject(tmp_path)
        with (
            patch("nab._resolve.resolve_for_targets", side_effect=error),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        err = capsys.readouterr().err
        assert "cannot lock" in err
        assert "malformed Simple-API" in err

    def test_requirements_missing_hash_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``MissingHashError`` raised by the requirements writer exits 1."""
        pyproject = _universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_universal_result(success=True),
            ),
            patch(
                "nab._lock.write_requirements_with_hashes",
                side_effect=MissingHashError("no hash"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements")
        assert "cannot lock" in capsys.readouterr().err

    def test_print_blocks_includes_succeeded_tuples(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """When some tuples succeed and one fails, both render as blocks.

        ``_report_failures`` runs whenever any tuple failed; it must
        print the failing tuple's ``# label: FAILED`` block AND each
        successful tuple's ``# label`` + pins block.
        """
        pyproject = _universal_pyproject(tmp_path)
        mixed = _one_tuple_failed()
        with (
            patch("nab._resolve.resolve_for_targets", return_value=mixed),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        err = capsys.readouterr().err
        assert "# py311-linux_x86_64" in err
        assert "foo==1.0" in err
        assert "# py311-windows_amd64: FAILED" in err

    def test_print_blocks_open_with_the_error_token(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The many-target report reads as one error, like the one-target one.

        Both shapes open with ``error: resolution failed:``, so a reader
        does not have to count targets to recognize a failed run.
        """
        pyproject = _universal_pyproject(tmp_path)
        mixed = _one_tuple_failed()
        with (
            patch("nab._resolve.resolve_for_targets", return_value=mixed),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")

        err = capsys.readouterr().err
        assert "error: resolution failed:\n# py311-linux_x86_64\nfoo==1.0\n" in err

    def test_print_blocks_survive_the_quietest_level(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A failure report is an error, so ``-qq`` does not drop it.

        Going through the printer is what put the blocks on a level at all;
        the level they went onto has to be the one nothing suppresses.
        """
        _begin_quiet(2)
        pyproject = _universal_pyproject(tmp_path)
        mixed = _one_tuple_failed()
        with (
            patch("nab._resolve.resolve_for_targets", return_value=mixed),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")

        assert "# py311-windows_amd64: FAILED" in capsys.readouterr().err

    def test_print_blocks_surfaces_base_pass_failure(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # All per-tuple pins succeeded, the first env's base pass
        # succeeded, and the second env's base pass failed: only the
        # failed one renders a ``base/<label>: FAILED`` block.  One
        # tuple has to fail so ``_report_failures`` runs at all.
        pyproject = _universal_pyproject(tmp_path)
        env_a = _target()
        env_b = _target("3.12")
        mixed = ResolveResult(
            targets=(env_a, env_b),
            target_results=[
                _resolved(env_a, {"foo": V("1.0")}),
                _failed(env_b, ResolutionError("conflict")),
            ],
            base_results=[
                _resolved(env_a, {"foo": V("1.0")}),
                _failed(
                    env_b, ResolutionError("base unresolvable\nDiagnostics: missing")
                ),
            ],
        )
        with (
            patch("nab._resolve.resolve_for_targets", return_value=mixed),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes")
        err = capsys.readouterr().err
        assert "foo==1.0" in err
        # The succeeded base pass contributes no block: only the failed
        # one renders, and the per-tuple labels stay distinct.
        assert "# base/py311-linux_x86_64: FAILED" not in err
        assert "# base/py312-linux_x86_64: FAILED" in err
        assert "#   ResolutionError: base unresolvable" in err
        assert "#   Diagnostics: missing" in err

    def _cutoff_refused(self, tmp_path: Path, platforms: str) -> Path:
        """A universal project whose only candidate the upload cutoff refuses."""
        return _make_pyproject(
            tmp_path,
            '[project]\nname = "proj"\nversion = "0"\ndependencies = ["foo"]\n'
            "[tool.nab]\n"
            'mode = "universal"\n'
            'uploaded-prior-to = "2026-05-01T00:00:00Z"\n'
            "[tool.nab.matrix]\n"
            'python = "==3.11"\n'
            f"platforms = [{platforms}]\n",
        )

    def _lock_against_a_refused_listing(self, pyproject: Path) -> None:
        """Run a real resolve over one wheel uploaded after the cutoff."""
        coordinator = make_coordinator(
            [
                WheelFile(
                    filename="foo-1.0-py3-none-any.whl",
                    url="https://example.com/foo-1.0-py3-none-any.whl",
                    version="1.0",
                    requires_python=None,
                    has_metadata=True,
                    upload_time="2030-01-01T00:00:00Z",
                )
            ],
            package="foo",
        )
        with patch("nab_project.resolve.FetchCoordinator") as mock_coord_cls:
            mock_coord_cls.return_value.__enter__ = lambda _self: coordinator
            mock_coord_cls.return_value.__exit__ = MagicMock(return_value=False)
            with pytest.raises(SystemExit, match="1"):
                lock(pyproject, format="requirements-without-hashes", cache=False)

    def test_a_diagnostics_line_reaches_stderr(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A one-tuple failure prints one line and the setting that lifts it.

        The line and its ``try:`` come from a real resolve, so this is the
        text a user reads at the default level, not a fixture of it.
        """
        self._lock_against_a_refused_listing(
            self._cutoff_refused(tmp_path, '"linux_x86_64"')
        )

        assert capsys.readouterr().err.endswith(
            "\nDiagnostics: (-v for detail)\n"
            "  - foo: uploaded-prior-to excluded every file\n"
            '    try: set packages."foo".uploaded-prior-to = false\n'
        )

    def test_the_verbose_level_keeps_the_action_and_adds_evidence(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``-v`` keeps the line and prints the clauses and context under it."""
        with patch("nab.output._printer", Printer(verbosity=Verbosity.VERBOSE)):
            self._lock_against_a_refused_listing(
                self._cutoff_refused(tmp_path, '"linux_x86_64"')
            )

        assert capsys.readouterr().err.endswith(
            "\nDiagnostics:\n"
            "  - foo: uploaded-prior-to excluded every file\n"
            "    the uploaded-prior-to cutoff 2026-05-01T00:00:00+00:00 excluded"
            " 1 file uploaded at 2030-01-01T00:00:00Z (1.0)\n"
            "    the files nab read hold no sdist to build from\n"
            '    try: set packages."foo".uploaded-prior-to = false\n'
            "         The project-wide uploaded-prior-to setting rejected these files.\n"
        )

    def test_a_diagnostics_line_survives_the_per_tuple_block(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Every line of the body takes the block's comment prefix.

        ``_error_lines`` prefixes each line, so the ``try:`` arrives indented
        under the package it belongs to rather than at the block's own
        indent.
        """
        self._lock_against_a_refused_listing(
            self._cutoff_refused(tmp_path, '"linux_x86_64", "windows_amd64"')
        )

        err = capsys.readouterr().err
        assert "# py311-linux_x86_64: FAILED" in err
        assert "#   Diagnostics:" in err
        assert ("#     - foo: uploaded-prior-to excluded every file") in err
        assert '#       try: set packages."foo".uploaded-prior-to = false' in err

    def test_the_verbose_level_reaches_the_per_tuple_block(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A matrix block deepens at ``-v`` the way the single-target one does."""
        with patch("nab.output._printer", Printer(verbosity=Verbosity.VERBOSE)):
            self._lock_against_a_refused_listing(
                self._cutoff_refused(tmp_path, '"linux_x86_64", "windows_amd64"')
            )

        err = capsys.readouterr().err

        assert (
            "#       the uploaded-prior-to cutoff 2026-05-01T00:00:00+00:00"
            " excluded 1 file uploaded at 2030-01-01T00:00:00Z (1.0)"
        ) in err
        assert ('#       try: set packages."foo".uploaded-prior-to = false') in err
        assert (
            "#            The project-wide uploaded-prior-to setting rejected these files."
        ) in err

    def test_template_writes_one_file_per_tuple(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Each file holds its own tuple's pins, and its summary line names it."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "constraints-{python_version}.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_multi_tuple_universal_result(),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)

        py311 = tmp_path / "constraints-3.11.txt"
        py312 = tmp_path / "constraints-3.12.txt"
        assert py311.read_text() == "bar==2.0\nfoo==1.0\n"
        assert py312.read_text() == "foo==1.0\n"
        assert not (tmp_path / "constraints-{python_version}.txt").exists()

        err = capsys.readouterr().err
        assert f"Wrote {py311} (2 packages, tuple py311-linux_x86_64)" in err
        assert f"Wrote {py312} (1 package, tuple py312-linux_x86_64)" in err

    def test_template_with_platform_id(self, tmp_path: Path) -> None:
        """``{platform_id}`` is also a valid template variable."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "constraints-{python_version}-{platform_id}.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_multi_tuple_universal_result(),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        py311 = tmp_path / "constraints-3.11-linux_x86_64.txt"
        py312 = tmp_path / "constraints-3.12-linux_x86_64.txt"
        assert py311.read_text() == "bar==2.0\nfoo==1.0\n"
        assert py312.read_text() == "foo==1.0\n"

    def test_template_with_hashes(self, tmp_path: Path) -> None:
        """With hashes, each file still pins only its own tuple."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_multi_tuple_universal_result(),
        ):
            lock(pyproject, format="requirements", output=out)

        py311_text = (tmp_path / "req-3.11.txt").read_text()
        assert "foo==1.0" in py311_text
        assert "bar==2.0" in py311_text
        assert "--hash=sha256:" in py311_text

        py312_text = (tmp_path / "req-3.12.txt").read_text()
        assert "foo==1.0" in py312_text
        assert "bar==" not in py312_text

    def test_multi_tuple_without_template_errors(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Multiple tuples + plain --output fails with a clear message.

        The two tuples differ only in their Python, so the remedy names
        ``{python_version}`` and not the variables that would add nothing.
        """
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_multi_tuple_universal_result(),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err
        assert "produced 2 tuples" in err
        assert "{python_version}" in err
        assert "{platform_id}" not in err
        # No partial output written.
        assert not out.exists()

    @pytest.mark.parametrize("later_version", ["1.0", "2.0"])
    def test_micro_slices_share_only_identical_requirements(
        self, tmp_path: Path, later_version: str
    ) -> None:
        pyproject = _universal_pyproject(tmp_path)
        target = _target("3.12")
        early = target.with_micro_slice("3.12.0", ('python_full_version < "3.12.4"',))
        late = target.with_micro_slice("3.12.4", ('python_full_version >= "3.12.4"',))
        result = ResolveResult(
            targets=(early, late),
            target_results=[
                _resolved(early, {"foo": V("1.0")}),
                _resolved(late, {"foo": V(later_version)}),
            ],
        )
        template = tmp_path / "constraints-{python_version}.txt"
        output = tmp_path / "constraints-3.12.txt"

        with patch("nab._resolve.resolve_for_targets", return_value=result):
            if later_version == "1.0":
                lock(pyproject, format="requirements-without-hashes", output=template)
                assert output.read_text() == "foo==1.0\n"
            else:
                with pytest.raises(SystemExit, match="1"):
                    lock(
                        pyproject, format="requirements-without-hashes", output=template
                    )
                assert not output.exists()

    def test_partial_template_collision_errors(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A template missing ``{platform_id}`` on a multi-platform matrix exits 1."""
        tuples = tuple(
            _target(platform_id=platform_id)
            for platform_id in ("linux_x86_64", "windows_amd64")
        )
        result = ResolveResult(
            targets=tuples,
            target_results=[_resolved(tup, {"foo": V("1.0")}) for tup in tuples],
        )
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "constraints-{python_version}.txt"
        with (
            patch("nab._resolve.resolve_for_targets", return_value=result),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err
        assert "both map to" in err
        assert "{platform_id}" in err
        assert not (tmp_path / "constraints-3.11.txt").exists()

    def test_platform_directories_leading_to_one_file_are_refused(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        project = _make_pyproject(
            tmp_path,
            '[project]\ndependencies = []\n[tool.nab]\nmode = "universal"\n'
            '[tool.nab.matrix]\npython = "==3.12"\n'
            'platforms = ["linux_x86_64", "windows_amd64"]\n',
        )
        for directory in ("linux_x86_64", "windows_amd64"):
            (tmp_path / directory).mkdir()
        destination = tmp_path / "requirements.txt"
        destination.write_text("previous pins\n", encoding="utf-8")
        template = tmp_path / "{platform_id}" / ".." / destination.name

        with pytest.raises(SystemExit, match="1"):
            lock(
                project,
                offline=True,
                format="requirements-without-hashes",
                output=template,
            )

        assert destination.read_text(encoding="utf-8") == "previous pins\n"
        assert "put {platform_id} in the filename" in capsys.readouterr().err

    def test_template_unknown_placeholder_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A stray placeholder in --output exits 1 instead of a traceback."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}-{foo}.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_universal_result(success=True),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err
        assert "unknown template placeholder" in err
        assert "{foo}" in err

    def test_template_malformed_braces_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An unbalanced brace in --output exits 1 instead of a traceback."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}-{.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_universal_result(success=True),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        assert "not a valid template" in capsys.readouterr().err

    def test_template_invalid_format_spec_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A bad format spec on a tuple var exits 1 instead of a raw ValueError."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}-{platform_id:d}.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_universal_result(success=True),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        assert "not a valid template" in capsys.readouterr().err
        assert not (tmp_path / "req-3.11-linux_x86_64.txt").exists()

    def test_template_conversion_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A ``!r`` conversion exits 1 instead of writing a quoted filename."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "req-{platform_id}-{python_version!r}.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_universal_result(success=True),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        assert "not a valid template" in capsys.readouterr().err
        assert list(tmp_path.glob("req-*.txt")) == []

    def test_template_with_one_tuple_writes_one_file(self, tmp_path: Path) -> None:
        """A template with a single-tuple matrix still works."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "constraints-{python_version}.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_universal_result(success=True),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        assert (tmp_path / "constraints-3.11.txt").read_text().strip() == "foo==1.0"

    def test_template_with_selection_writes_one_file_per_fork(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``{selection}`` in --output gives each conflict fork its own pins."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "req-{selection}.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_forked_universal_result(),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)

        cpu = tmp_path / "req-extra-cpu.txt"
        gpu = tmp_path / "req-extra-gpu.txt"
        assert cpu.read_text() == "bar==2.0\nfoo==1.0\n"
        assert gpu.read_text() == "foo==1.0\n"

        err = capsys.readouterr().err
        assert f"Wrote {cpu} (2 packages, tuple py311-linux_x86_64-extra-cpu)" in err
        assert f"Wrote {gpu} (1 package, tuple py311-linux_x86_64-extra-gpu)" in err

    def test_forked_collision_points_at_selection(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Two forks of one tuple collide; the message names ``{selection}``."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}-{platform_id}.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_forked_universal_result(),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err
        assert "both map to" in err
        assert "{selection}" in err
        assert not (tmp_path / "req-3.11-linux_x86_64.txt").exists()

    def test_forked_plain_output_points_at_selection(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A plain --output over a forked resolve names ``{selection}`` only."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_forked_universal_result(),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err
        assert "2 tuples" in err
        assert "{selection}" in err
        assert "{python_version}" not in err
        assert not out.exists()

    def test_collision_with_no_variable_to_add_says_so(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Tuples differing only in a knob no variable names cannot be written.

        A musl and a glibc target share one ``platform_id`` and one
        ``python_version``, so no template can tell them apart.
        """
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}-{platform_id}-{selection}.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_two_libc_universal_result(),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err
        assert "both map to" in err
        assert "tells them apart" in err
        assert list(tmp_path.glob("req-*.txt")) == []

    def test_plain_output_with_no_variable_to_add_says_so(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A plain --output over indistinguishable tuples says no variable helps."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_two_libc_universal_result(),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err
        assert "tells them apart" in err
        assert not out.exists()

    def test_plain_output_offers_no_template_that_would_collide(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A variable that varies but leaves a collision is not offered as a fix."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_two_implementation_universal_result(),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err

        assert "4 tuples" in err
        assert "tells them apart" in err
        assert "try: emit pylock output instead" in err
        assert "{python_version}" not in err
        assert not out.exists()

    def test_collision_offers_no_template_that_would_collide(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A variable that separates the colliding pair only is not offered."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "req-{platform_id}.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_mixed_implementation_universal_result(),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err

        assert "both map to" in err
        assert "tells them apart" in err
        assert "try: emit pylock output instead" in err
        assert "{python_version}" not in err
        assert list(tmp_path.glob("req-*.txt")) == []

    def test_template_missing_hash_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A MissingHashError during a per-tuple write surfaces as exit 1."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_universal_result(success=True),
            ),
            patch(
                "nab._lock.write_requirements_with_hashes",
                side_effect=MissingHashError("no hash"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements", output=out)
        assert "cannot lock" in capsys.readouterr().err

    def test_template_missing_hash_writes_no_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A refusal on the second tuple leaves the first tuple's file alone.

        The hashless pin is reachable only from the 3.12 tuple, so the run
        must refuse before req-3.11.txt has been rewritten.
        """
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}.txt"
        first = tmp_path / "req-3.11.txt"
        first.write_text("stale==0.1\n")
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_late_hashless_universal_result(),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements", output=out)
        err = capsys.readouterr().err
        assert "no acceptable hash" in err
        assert "Wrote" not in err
        assert first.read_text() == "stale==0.1\n"
        assert not (tmp_path / "req-3.12.txt").exists()

    @pytest.mark.skipif(os.name == "nt", reason="POSIX filename limits")
    def test_template_accepts_filenames_at_the_filesystem_limit(
        self, tmp_path: Path
    ) -> None:
        pyproject = _universal_pyproject(tmp_path)
        maximum = os.pathconf(tmp_path, "PC_NAME_MAX")
        if maximum == -1:
            pytest.skip("filesystem has no fixed filename limit")
        prefix = "x" * (maximum - len("3.11.txt"))
        template = tmp_path / (prefix + "{python_version}.txt")
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_multi_tuple_universal_result(),
        ):
            lock(pyproject, format="requirements-without-hashes", output=template)

        for python in ("3.11", "3.12"):
            assert (tmp_path / f"{prefix}{python}.txt").is_file()

    def test_template_unwritable_path_writes_no_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An unwritable path on the second tuple leaves the first alone.

        A directory sits where req-3.12.txt would go, so the first tuple's
        file keeps its contents and no stage is left behind.
        """
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}.txt"
        first = tmp_path / "req-3.11.txt"
        first.write_text("stale==0.1\n")
        (tmp_path / "req-3.12.txt").mkdir()
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_multi_tuple_universal_result(),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        err = capsys.readouterr().err
        assert "cannot write output" in err
        assert "Wrote" not in err
        assert first.read_text() == "stale==0.1\n"
        assert not list(tmp_path.glob("*.tmp"))

    def test_template_stages_are_discarded_on_interrupt(
        self,
        hermetic_roots: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Interrupting the second staged write preserves both destinations."""
        pyproject = _make_pyproject(
            hermetic_roots,
            '[project]\nname = "demo"\nversion = "1.0"\ndependencies = []\n'
            '[tool.nab]\nmode = "universal"\n'
            '[tool.nab.matrix]\npython = ">=3.11,<3.13"\n'
            'platforms = ["linux_x86_64"]\n',
        )
        destinations = [
            hermetic_roots / f"requirements-{version}.txt"
            for version in ("3.11", "3.12")
        ]
        for path in destinations:
            path.write_text("previous generation\n")

        stages: list[Path] = []
        real_write_text = Path.write_text

        def interrupt_second_stage(
            path: Path,
            text: str,
            encoding: str | None = None,
            errors: str | None = None,
            newline: str | None = None,
        ) -> int:
            """Interrupt after two stage files have been written and closed."""
            written = real_write_text(
                path, text, encoding=encoding, errors=errors, newline=newline
            )
            if path.parent == hermetic_roots and path.suffix == ".tmp":
                stages.append(path)
                if len(stages) == 2:
                    raise KeyboardInterrupt
            return written

        monkeypatch.setattr(Path, "write_text", interrupt_second_stage)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_multi_tuple_universal_result(),
        ):
            _lock_cli(
                str(pyproject),
                "--offline",
                "--no-cache",
                "--http-backend",
                "urllib3",
                "--format",
                "requirements-without-hashes",
                "--output",
                str(hermetic_roots / "requirements-{python_version}.txt"),
                status=130,
            )

        assert len(stages) == 2
        assert [path.read_text() for path in destinations] == [
            "previous generation\n",
            "previous generation\n",
        ]
        assert not list(hermetic_roots.glob("*.tmp"))

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "error: interrupted" in captured.err
        assert "Wrote" not in captured.err

    @pytest.mark.parametrize("error", [KeyboardInterrupt, OSError])
    def test_template_stages_are_discarded_when_close_fails(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        error: type[BaseException],
    ) -> None:
        """A failure closing the second stage removes both temporary files."""
        destinations = [tmp_path / f"req-{version}.txt" for version in ("3.11", "3.12")]
        for path in destinations:
            path.write_text("previous generation\n")
        rendered = [
            _RenderedFile(path, version, "demo==1.0\n", 1)
            for path, version in zip(destinations, ("3.11", "3.12"), strict=True)
        ]

        closed_fds: list[int] = []
        real_close = os.close

        def fail_second_close(fd: int) -> None:
            real_close(fd)
            closed_fds.append(fd)
            if len(closed_fds) == 2:
                raise error

        monkeypatch.setattr("nab._lock.os.close", fail_second_close)
        with pytest.raises(error):
            _write_requirements_files(rendered)

        assert len(closed_fds) == 2
        assert [path.read_text() for path in destinations] == [
            "previous generation\n",
            "previous generation\n",
        ]
        assert not list(tmp_path.glob("*.tmp"))

    @pytest.mark.parametrize("error", [PermissionError, KeyboardInterrupt])
    def test_failed_replacement_discards_unpublished_stages(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        error: type[BaseException],
    ) -> None:
        paths = [tmp_path / f"req-{number}.txt" for number in range(3)]
        for path in paths:
            path.write_text("previous\n")
        files = [
            _RenderedFile(path, str(number), f"pkg=={number}\n", 1)
            for number, path in enumerate(paths)
        ]
        replace = Path.replace

        def refuse_middle(source: Path, target: Path) -> Path:
            if target == paths[1]:
                raise error
            return replace(source, target)

        with monkeypatch.context() as patcher:
            patcher.setattr(Path, "replace", refuse_middle)
            with pytest.raises(error):
                _write_requirements_files(files)

        assert [path.read_text() for path in paths] == [
            "pkg==0\n",
            "previous\n",
            "previous\n",
        ]
        assert not list(tmp_path.glob("*.tmp"))

        _write_requirements_files(files)
        assert [path.read_text() for path in paths] == [item.text for item in files]

    def test_template_files_keep_the_permissions_a_write_would_give(
        self, tmp_path: Path
    ) -> None:
        """Staged files carry the mode a direct write would have left."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}.txt"
        first = tmp_path / "req-3.11.txt"
        first.write_text("stale==0.1\n")
        before = stat.S_IMODE(first.stat().st_mode)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_multi_tuple_universal_result(),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        assert first.read_text() == "bar==2.0\nfoo==1.0\n"
        assert stat.S_IMODE(first.stat().st_mode) == before
        fresh = stat.S_IMODE((tmp_path / "req-3.12.txt").stat().st_mode)
        assert fresh == before

    def test_failed_tuples_are_skipped_in_template_emit(self, tmp_path: Path) -> None:
        """Only successful tuples produce a file."""
        pyproject = _universal_pyproject(tmp_path)
        # Build a mixed matrix: 3.11 succeeds, 3.12 fails.
        good_tup = _target()
        bad_tup = _target("3.12")
        mixed = ResolveResult(
            targets=(good_tup, bad_tup),
            target_results=[
                _resolved(good_tup, {"foo": V("1.0")}),
                _failed(bad_tup, ResolutionError("boom")),
            ],
        )
        out = tmp_path / "constraints-{python_version}.txt"
        with (
            patch("nab._resolve.resolve_for_targets", return_value=mixed),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)
        # A failed result triggers the stdout-block emit path, so neither
        # file is written.
        assert not (tmp_path / "constraints-3.11.txt").exists()
        assert not (tmp_path / "constraints-3.12.txt").exists()


class TestNoEmitWorkspace:
    """``--no-emit-workspace`` drops workspace pins from the lockfile."""

    @staticmethod
    def _alpha_and_foo_result() -> ResolveResult:
        """A single-environment result with a workspace pin (alpha) and foo."""
        return _stub_resolve_result(pins={"alpha": V("0"), "foo": V("1.0")})

    @staticmethod
    def _alpha_and_foo_universal() -> ResolveResult:
        """A universal result with alpha + foo on a single tuple."""
        tup = _target()
        return ResolveResult(
            targets=(tup,),
            target_results=[_resolved(tup, {"alpha": V("0"), "foo": V("1.0")})],
        )

    def test_specific_pylock_drops_workspace_pin(self, tmp_path: Path) -> None:
        """Specific mode + pylock with the flag set drops the workspace pin."""
        pyproject = _workspace_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=self._alpha_and_foo_result(),
        ):
            lock(pyproject, output=out, no_emit_workspace=True)
        text = out.read_text()
        assert 'name = "foo"' in text
        assert 'name = "alpha"' not in text

    def test_specific_pylock_flag_off_keeps_workspace_pin(self, tmp_path: Path) -> None:
        """Without the flag, workspace pins remain in the lockfile."""
        pyproject = _workspace_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=self._alpha_and_foo_result(),
        ):
            lock(pyproject, output=out)
        text = out.read_text()
        assert 'name = "alpha"' in text

    def test_specific_count_message_reflects_filter(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The ``Wrote ... (N packages)`` count drops by the filtered amount."""
        pyproject = _workspace_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=self._alpha_and_foo_result(),
        ):
            lock(pyproject, output=out, no_emit_workspace=True)
        assert "(1 package)" in capsys.readouterr().err

    def test_specific_requirements_drops_workspace_pin(self, tmp_path: Path) -> None:
        """Requirements format also honours --no-emit-workspace."""
        pyproject = _workspace_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=self._alpha_and_foo_result(),
        ):
            lock(pyproject, output=out, format="requirements", no_emit_workspace=True)
        text = out.read_text()
        assert "foo==1.0" in text
        assert "alpha==" not in text

    def test_universal_pylock_drops_workspace_pin(self, tmp_path: Path) -> None:
        """Universal pylock drops workspace pins from the merged output."""
        pyproject = _workspace_pyproject(tmp_path, universal=True)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=self._alpha_and_foo_universal(),
        ):
            lock(pyproject, output=out, no_emit_workspace=True)
        text = out.read_text()
        assert 'name = "foo"' in text
        assert 'name = "alpha"' not in text

    def test_universal_requirements_stdout_drops_workspace_pin(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Universal requirements + stdout drops workspace pin lines."""
        pyproject = _workspace_pyproject(tmp_path, universal=True)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=self._alpha_and_foo_universal(),
        ):
            lock(
                pyproject,
                output=Path("-"),
                format="requirements-without-hashes",
                no_emit_workspace=True,
            )
        out = capsys.readouterr().out
        assert "foo==1.0" in out
        assert "alpha==" not in out

    def test_universal_requirements_template_drops_workspace_pin(
        self, tmp_path: Path
    ) -> None:
        """Universal requirements + templated --output drops workspace pins."""
        pyproject = _workspace_pyproject(tmp_path, universal=True)
        out = tmp_path / "constraints-{python_version}.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=self._alpha_and_foo_universal(),
        ):
            lock(
                pyproject,
                output=out,
                format="requirements-without-hashes",
                no_emit_workspace=True,
            )
        text = (tmp_path / "constraints-3.11.txt").read_text()
        assert "foo==1.0" in text
        assert "alpha==" not in text

    def test_universal_requirements_single_tuple_file_drops_workspace_pin(
        self, tmp_path: Path
    ) -> None:
        """Single-tuple universal + plain --output path filters workspace pins."""
        pyproject = _workspace_pyproject(tmp_path, universal=True)
        out = tmp_path / "requirements.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=self._alpha_and_foo_universal(),
        ):
            lock(
                pyproject,
                output=out,
                format="requirements-without-hashes",
                no_emit_workspace=True,
            )
        text = out.read_text()
        assert "foo==1.0" in text
        assert "alpha==" not in text

    def test_flag_without_workspace_is_a_noop(self, tmp_path: Path) -> None:
        """No workspace declared: --no-emit-workspace leaves pins intact."""
        # _make_pyproject builds a plain project with no [tool.nab.workspace].
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=self._alpha_and_foo_result(),
        ):
            lock(pyproject, output=out, no_emit_workspace=True)
        text = out.read_text()
        assert 'name = "alpha"' in text
        assert 'name = "foo"' in text

    def test_specific_pylock_drops_dependency_edge_to_workspace(
        self, tmp_path: Path
    ) -> None:
        """A retained package keeps no forward edge to the dropped member."""
        target = ResolveTarget.for_host()
        pins = {"alpha": V("0"), "foo": V("1.0")}
        result = ResolveResult(
            targets=(target,),
            target_results=[
                TargetResult(
                    target=target,
                    success=True,
                    pins=pins,
                    lock=_target_lock(target, pins, {"foo": ("alpha",)}),
                )
            ],
        )
        pyproject = _workspace_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch("nab._resolve.resolve_for_targets", return_value=result):
            lock(pyproject, output=out, no_emit_workspace=True)
        text = out.read_text()
        assert 'name = "foo"' in text
        # alpha's [[packages]] row and the dangling forward edge are both gone.
        assert 'name = "alpha"' not in text


class TestRelockDiffSummary:
    """``_emit`` reports what changed against the prior pylock."""

    def test_first_lock_prints_plain_line(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = tmp_path / "pylock.toml"
        _emit(_stub_lock_input({"foo": V("1.0")}), output_format="pylock", output=out)
        err = capsys.readouterr().err
        assert err.strip().endswith("(1 package)")

    def test_relock_reports_added_upgraded_removed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Each kind gets a distinct count, so a swapped label changes the line."""
        out = tmp_path / "pylock.toml"
        prior = {
            "upgraded": V("1.0"),
            "removed1": V("1.0"),
            "removed2": V("1.0"),
            "removed3": V("1.0"),
        }
        _emit(_stub_lock_input(prior), output_format="pylock", output=out)
        capsys.readouterr()

        _emit(
            _stub_lock_input(
                {"upgraded": V("2.0"), "added1": V("1.0"), "added2": V("1.0")}
            ),
            output_format="pylock",
            output=out,
        )

        err = capsys.readouterr().err.strip()
        assert err.endswith("(3 packages: 2 added, 1 upgraded, 3 removed)")

    def test_relock_reports_downgrade(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = tmp_path / "pylock.toml"
        _emit(_stub_lock_input({"foo": V("2.0")}), output_format="pylock", output=out)
        capsys.readouterr()
        _emit(_stub_lock_input({"foo": V("1.0")}), output_format="pylock", output=out)
        assert capsys.readouterr().err.strip().endswith("(1 package: 1 downgraded)")

    def test_relock_unchanged_prints_plain_line(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A re-lock with identical pins prints no diff suffix."""
        out = tmp_path / "pylock.toml"
        for _ in range(2):
            _emit(
                _stub_lock_input({"foo": V("1.0")}), output_format="pylock", output=out
            )
        assert capsys.readouterr().err.strip().endswith("(1 package)")

    def test_relock_unchanged_with_local_pin_prints_plain_line(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A local pin has no recorded version, so an unchanged relock
        must not count it as added."""
        out = tmp_path / "pylock.toml"
        src = tmp_path / "alpha"
        src.mkdir()
        lock_input = _lock_input(
            {
                "foo": _foo_index_pin("1.0", "foo"),
                "alpha": LocalPin(name="alpha", version="0", path=str(src)),
            }
        )
        for _ in range(2):
            _emit(lock_input, output_format="pylock", output=out)
        assert capsys.readouterr().err.strip().endswith("(2 packages)")

    def test_relock_unchanged_with_archive_pin_prints_plain_line(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An archive pin records a version, so an unchanged relock must
        diff it (not count it as removed)."""
        out = tmp_path / "pylock.toml"
        lock_input = _lock_input(
            {
                "foo": ArchivePin(
                    name="foo",
                    version="1.0",
                    url="https://ex.com/foo-1.0.tar.gz",
                    hashes=(("sha256", "e" * 64),),
                ),
            }
        )
        for _ in range(2):
            _emit(lock_input, output_format="pylock", output=out)
        assert capsys.readouterr().err.strip().endswith("(1 package)")

    def test_unparseable_prior_falls_back_to_plain_line(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = tmp_path / "pylock.toml"
        out.write_text("this is not valid toml === {[\n")
        _emit(_stub_lock_input({"foo": V("1.0")}), output_format="pylock", output=out)
        assert capsys.readouterr().err.strip().endswith("(1 package)")

    def test_stdout_emits_no_diff(self, capsys: pytest.CaptureFixture[str]) -> None:
        _emit(
            _stub_lock_input({"foo": V("1.0")}),
            output_format="pylock",
            output=Path("-"),
        )
        captured = capsys.readouterr()
        assert "added" not in captured.err
        assert "packages" not in captured.err

    def test_requirements_format_emits_no_diff(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A requirements re-lock keeps the plain line; only pylock diffs."""
        out = tmp_path / "requirements.txt"
        for _ in range(2):
            _emit(
                _stub_lock_input({"foo": V("1.0")}),
                output_format="requirements",
                output=out,
            )
        assert capsys.readouterr().err.strip().endswith("(1 package)")


class TestPylockOutputNameValidation:
    """``--output`` is validated against the PEP 751 file-name rule."""

    def test_specific_rejects_hyphen_name(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=tmp_path / "pylock-dev.toml")
        err = capsys.readouterr().err
        assert "PEP 751" in err
        assert "pylock.dev.toml" in err

    def test_universal_rejects_hyphen_name(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_universal_result(success=True),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock-dev.toml")
        assert "PEP 751" in capsys.readouterr().err

    def test_specific_accepts_named_pylock(self, tmp_path: Path) -> None:
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.dev.toml"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, output=out)
        assert out.exists()

    def test_unparseable_name_suggests_pylock_toml(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A name with no recoverable label suggests the bare ``pylock.toml``."""
        pyproject = _make_pyproject(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=tmp_path / "lock.toml")
        assert "pylock.toml" in capsys.readouterr().err

    @pytest.mark.parametrize("raw", [".", "/", ""])
    def test_empty_name_rejected_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], raw: str
    ) -> None:
        """A directory-like ``--output`` has no file name, so it exits 1."""
        pyproject = _make_pyproject(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=Path(raw))
        err = capsys.readouterr().err
        assert "names a directory, not a file" in err
        assert "pylock.toml" in err

    @pytest.mark.parametrize("raw", ["sub/-", "a/b/-"])
    def test_hyphen_name_rejected_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], raw: str
    ) -> None:
        """A non-stdout ``-`` component whose dotted form is invalid still exits 1."""
        pyproject = _make_pyproject(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=tmp_path / raw)
        err = capsys.readouterr().err
        assert "PEP 751" in err
        assert "pylock.toml" in err

    def test_stdout_skips_validation(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, output=Path("-"))
        assert 'lock-version = "1.0"' in capsys.readouterr().out

    def test_requirements_format_skips_validation(self, tmp_path: Path) -> None:
        """A non-pylock format is free to use any output name."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "constraints.txt"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, output=out, format="requirements")
        assert out.exists()


class TestConfigErrors:
    """Errors in [tool.nab] surface as exit 1 with a clear message."""

    def test_source_subdirectory_sibling_project_rejected(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        base = tmp_path / "base"
        outside = tmp_path / "source-root" / "demo"
        base.mkdir()
        outside.mkdir(parents=True)
        _make_pyproject(
            base,
            '[project]\nname = "demo"\nversion = "1.0"\ndependencies = []\n',
        )
        _make_pyproject(
            outside,
            '[project]\nname = "demo"\nversion = "2.0"\ndependencies = []\n',
        )

        project = tmp_path / "application"
        project.mkdir()
        pyproject = _make_pyproject(
            project,
            '[project]\nname = "application"\nversion = "0"\n'
            'dependencies = ["demo==2.0"]\n'
            '[tool.nab]\nbuild-policy = "never"\n'
            '[[tool.nab.local-sources]]\nname = "demo"\npath = "../base"\n'
            'subdirectory = "../source-root/demo"\n',
        )
        output = project / "pylock.toml"

        _lock_cli(
            str(pyproject), "--offline", "--no-cache", "--output", str(output), status=1
        )

        err = capsys.readouterr().err
        assert "../source-root/demo" in err
        assert "escapes the source tree" in err

        assert not output.exists()

    def test_invalid_config_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Bad TOML in [tool.nab] prints the parse error and exits 1."""
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n'
            '[tool.nab]\ndist-policy = "wrong-value"\n',
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject)
        assert "dist-policy must be one of" in capsys.readouterr().err

    def test_workspace_discovery_error_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A malformed workspace surfaces as exit 1 with a clear prefix."""
        # Workspace root with a glob in members; nab refuses globs.
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "ws"\nversion = "0"\n'
            "[tool.nab.workspace]\n"
            'members = ["pkg/*"]\n',
        )
        member_dir = tmp_path / "pkg" / "alpha"
        member_dir.mkdir(parents=True)
        member = member_dir / "pyproject.toml"
        member.write_text('[project]\nname = "alpha"\nversion = "0"\n')
        with pytest.raises(SystemExit, match="1"):
            lock(member)
        assert "workspace discovery error" in capsys.readouterr().err

    def test_symlink_loop_in_the_path_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A loop in the project path exits 1 naming the path, rather than raising."""
        (tmp_path / "loop").symlink_to("loop")
        pyproject = tmp_path / "loop" / "pyproject.toml"
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject)
        assert str(pyproject) in capsys.readouterr().err


def _ladder(pyproject: Path) -> ConfigLadder:
    """Read the config ladder as ``nab lock`` does when no flag overrides a key."""
    return read_config_ladder(pyproject, {})


class TestDetermineLockAnchor:
    """``_determine_lock_anchor`` chooses between fresh and reused anchors."""

    _RECORDED = datetime(2024, 1, 1, tzinfo=timezone.utc)

    _ABSOLUTE = datetime(2026, 5, 1, tzinfo=timezone.utc)

    def _write_prior(self, target: Path) -> None:
        target.write_text(
            f"[tool.nab]\ncreated-at = {self._RECORDED.isoformat()}\n",
            encoding="utf-8",
        )

    def test_upgrade_returns_fresh(self, tmp_path: Path) -> None:
        # Even with a prior pylock present, --upgrade re-anchors.
        target = tmp_path / "pylock.toml"
        self._write_prior(target)
        pyproject = _make_pyproject(tmp_path)
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=target, output_format="pylock", upgrade=True
        )
        assert anchor != self._RECORDED
        assert (datetime.now(timezone.utc) - anchor).total_seconds() < 60

    def test_upgrade_notices_when_it_drops_a_cutoff(self, tmp_path: Path) -> None:
        # Re-anchoring over a reusable cutoff changes the resolve window, so
        # --upgrade names the cutoff it dropped instead of doing it silently.
        target = tmp_path / "pylock.toml"
        self._write_prior(target)
        pyproject = _make_pyproject(tmp_path)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            _determine_lock_anchor(
                _ladder(pyproject), output=target, output_format="pylock", upgrade=True
            )
        notice = err.getvalue()
        assert "--upgrade re-anchored" in notice
        assert self._RECORDED.isoformat() in notice

    def test_upgrade_silent_on_fresh_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # With nothing to reuse, --upgrade has no window to drop, so no notice.
        monkeypatch.chdir(tmp_path)
        pyproject = _make_pyproject(tmp_path)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            _determine_lock_anchor(
                _ladder(pyproject), output=None, output_format="pylock", upgrade=True
            )
        assert err.getvalue() == ""

    def test_upgrade_silent_for_absolute_cutoff(self, tmp_path: Path) -> None:
        # An absolute uploaded-prior-to governs the resolve regardless of
        # --upgrade, so --upgrade does not drop it and prints no notice.
        target = tmp_path / "pylock.toml"
        self._write_prior(target)
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n'
            f'[tool.nab]\nuploaded-prior-to = "{self._ABSOLUTE.isoformat()}"\n',
        )
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            anchor = _determine_lock_anchor(
                _ladder(pyproject), output=target, output_format="pylock", upgrade=True
            )
        assert err.getvalue() == ""
        assert (datetime.now(timezone.utc) - anchor).total_seconds() < 60

    def test_stdout_returns_fresh(self, tmp_path: Path) -> None:
        pyproject = _make_pyproject(tmp_path)
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=Path("-"), output_format="pylock", upgrade=False
        )
        assert (datetime.now(timezone.utc) - anchor).total_seconds() < 60

    def test_non_pylock_returns_fresh(self, tmp_path: Path) -> None:
        # requirements format has no [tool.nab] block to read from.
        pyproject = _make_pyproject(tmp_path)
        anchor = _determine_lock_anchor(
            _ladder(pyproject),
            output=tmp_path / "requirements.txt",
            output_format="requirements",
            upgrade=False,
        )
        assert (datetime.now(timezone.utc) - anchor).total_seconds() < 60

    def test_missing_lockfile_returns_fresh(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        pyproject = _make_pyproject(tmp_path)
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=None, output_format="pylock", upgrade=False
        )
        assert (datetime.now(timezone.utc) - anchor).total_seconds() < 60

    def test_existing_lockfile_anchor_is_reused(self, tmp_path: Path) -> None:
        target = tmp_path / "pylock.toml"
        self._write_prior(target)
        pyproject = _make_pyproject(tmp_path)
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=target, output_format="pylock", upgrade=False
        )
        assert anchor == self._RECORDED

    def test_default_output_path_used_when_output_is_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # No --output but a pylock.toml in cwd -> reuse.
        monkeypatch.chdir(tmp_path)
        self._write_prior(tmp_path / "pylock.toml")
        pyproject = _make_pyproject(tmp_path)
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=None, output_format="pylock", upgrade=False
        )
        assert anchor == self._RECORDED

    def test_absolute_uploaded_prior_to_is_the_anchor(self, tmp_path: Path) -> None:
        # An absolute cutoff pins the anchor regardless of any prior lock.
        target = tmp_path / "pylock.toml"
        self._write_prior(target)
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n'
            f'[tool.nab]\nuploaded-prior-to = "{self._ABSOLUTE.isoformat()}"\n',
        )
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=target, output_format="pylock", upgrade=False
        )
        assert anchor == self._ABSOLUTE

    def test_absolute_cutoff_from_project_nab_toml_is_the_anchor(
        self, tmp_path: Path
    ) -> None:
        # An absolute cutoff set in the project-dir nab.toml (not pyproject)
        # must pin the anchor too: the resolve honours it, so the lock must.
        target = tmp_path / "pylock.toml"
        self._write_prior(target)
        pyproject = _make_pyproject(tmp_path)
        (tmp_path / "nab.toml").write_text(
            f'uploaded-prior-to = "{self._ABSOLUTE.isoformat()}"\n'
        )
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=target, output_format="pylock", upgrade=False
        )
        assert anchor == self._ABSOLUTE

    def test_invalid_config_falls_through_to_prior(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A category-gated value (uploaded-prior-to in a USER source) makes
        # the ladder read fail, so the anchor falls through to the prior lock.
        target = tmp_path / "pylock.toml"
        self._write_prior(target)
        pyproject = _make_pyproject(tmp_path)
        user_toml = tmp_path / "user.toml"
        user_toml.write_text(f'uploaded-prior-to = "{self._ABSOLUTE.isoformat()}"\n')

        def fake_roots(p: Path) -> SourceRoots:
            return SourceRoots(
                system_toml=None,
                user_toml=user_toml,
                project_dir=p.parent.resolve(),
                pyproject=p.resolve(),
            )

        monkeypatch.setattr("nab._run.config_search_roots", fake_roots)
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=target, output_format="pylock", upgrade=False
        )
        assert anchor == self._RECORDED

    def test_absolute_cutoff_ignored_under_upgrade(self, tmp_path: Path) -> None:
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n'
            f'[tool.nab]\nuploaded-prior-to = "{self._ABSOLUTE.isoformat()}"\n',
        )
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=None, output_format="pylock", upgrade=True
        )
        assert anchor != self._ABSOLUTE
        assert (datetime.now(timezone.utc) - anchor).total_seconds() < 60

    def test_relative_cutoff_falls_through_to_prior(self, tmp_path: Path) -> None:
        target = tmp_path / "pylock.toml"
        self._write_prior(target)
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n[tool.nab]\nuploaded-prior-to = "P4D"\n',
        )
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=target, output_format="pylock", upgrade=False
        )
        assert anchor == self._RECORDED


class TestLockAnchorReuse:
    """End-to-end: re-locking with an existing pylock reuses its anchor."""

    _RECORDED = datetime(2024, 1, 1, tzinfo=timezone.utc)

    def _relative_cutoff_relock(self, tmp_path: Path) -> tuple[Path, Path]:
        """A pylock recording ``_RECORDED`` and a project with a ``P4D`` cutoff."""
        prior = tmp_path / "pylock.toml"
        prior.write_text(
            f"[tool.nab]\ncreated-at = {self._RECORDED.isoformat()}\n",
        )
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n[tool.nab]\nuploaded-prior-to = "P4D"\n',
        )
        return prior, pyproject

    def _relock_cutoff(self, tmp_path: Path, *, upgrade: bool = False) -> datetime:
        """The ``P4D`` window a re-lock over a recorded anchor resolves against."""
        prior, pyproject = self._relative_cutoff_relock(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ) as mock_resolve:
            lock(pyproject, output=prior, upgrade=upgrade)

        cutoff = mock_resolve.call_args.kwargs["inputs"].uploaded_prior_to
        assert isinstance(cutoff, datetime)
        return cutoff

    def test_relock_records_reused_anchor(self, tmp_path: Path) -> None:
        prior, pyproject = self._relative_cutoff_relock(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, output=prior)
        # New pylock's [tool.nab].created-at must equal the prior anchor.
        from nab_project.lockfile import read_lockfile_anchor

        assert read_lockfile_anchor(prior) == self._RECORDED

    def test_upgrade_writes_fresh_anchor(self, tmp_path: Path) -> None:
        prior, pyproject = self._relative_cutoff_relock(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, output=prior, upgrade=True)
        from nab_project.lockfile import read_lockfile_anchor

        new_anchor = read_lockfile_anchor(prior)
        assert new_anchor is not None
        assert new_anchor != self._RECORDED
        assert (datetime.now(timezone.utc) - new_anchor).total_seconds() < 60

    def test_absolute_cutoff_records_itself(self, tmp_path: Path) -> None:
        # An absolute uploaded-prior-to makes created-at deterministic.
        absolute = datetime(2026, 5, 1, tzinfo=timezone.utc)
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n'
            f'[tool.nab]\nuploaded-prior-to = "{absolute.isoformat()}"\n',
        )
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, output=out)
        from nab_project.lockfile import read_lockfile_anchor

        assert read_lockfile_anchor(out) == absolute

    def test_sub_minute_offset_cutoff_stays_readable(self, tmp_path: Path) -> None:
        # A cutoff offset carrying seconds is valid ISO 8601 but not valid TOML.
        absolute = datetime(
            2026, 5, 1, tzinfo=timezone(timedelta(minutes=19, seconds=32))
        )
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n'
            f'[tool.nab]\nuploaded-prior-to = "{absolute.isoformat()}"\n',
        )
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            lock(pyproject, output=out)
        from nab_project.lockfile import read_lockfile_anchor

        assert tomli.loads(out.read_text())["tool"]["nab"]["created-at"] == absolute
        assert read_lockfile_anchor(out) == absolute

    def test_relative_cutoff_window_uses_reused_anchor(self, tmp_path: Path) -> None:
        # The reused created-at sets the resolve window and recorded provenance.
        assert self._relock_cutoff(tmp_path) == self._RECORDED - timedelta(days=4)

    def test_upgrade_moves_relative_cutoff_window(self, tmp_path: Path) -> None:
        fresh = self._relock_cutoff(tmp_path, upgrade=True)

        window = datetime.now(timezone.utc) - timedelta(days=4)
        assert abs((window - fresh).total_seconds()) < 60


def _hashed_pin(version: str, name: str, *, sha: str) -> IndexPin:
    """Like ``_foo_index_pin`` but with caller-chosen artifact hashes."""
    return IndexPin(
        name=name,
        version=version,
        index="pypi",
        sdist=SdistArtifact(
            filename=f"{name}-{version}.tar.gz",
            url=f"https://example.com/{name}-{version}.tar.gz",
            hashes=(("sha256", sha),),
        ),
        wheels=(
            WheelArtifact(
                filename=f"{name}-{version}-py3-none-any.whl",
                url=f"https://example.com/{name}-{version}-py3-none-any.whl",
                hashes=(("sha256", sha),),
            ),
        ),
    )


def _hashed_resolve_result(*, sha: str) -> ResolveResult:
    """A host resolve pinning foo 1.0 with caller-chosen artifact hashes."""
    target = ResolveTarget.for_host()
    return ResolveResult(
        targets=(target,),
        target_results=[
            TargetResult(
                target=target,
                success=True,
                pins={"foo": V("1.0")},
                lock=TargetLock(
                    target=target, pins={"foo": _hashed_pin("1.0", "foo", sha=sha)}
                ),
            )
        ],
    )


_CONFLICT_PROJECT = (
    '[project]\nname = "demo"\nversion = "0.1.0"\ndependencies = ["shared"]\n'
    "[project.optional-dependencies]\n"
    "cpu = []\n"
    "gpu = []\n"
    "[tool.nab]\n"
    'conflicts = [[{ extra = "cpu" }, { extra = "gpu" }]]\n'
)


def _conflict_fork_result(*, shared: tuple[str, str]) -> ResolveResult:
    """Two conflict forks of the host environment, each pinning ``shared``.

    ``shared`` is a base dependency of both forks, so equal pins collapse to
    one entry and divergent pins are a refusal.
    """
    host = ResolveTarget.for_host()
    forks = tuple(
        host.with_selection((("extra", member),)) for member in ("cpu", "gpu")
    )

    return ResolveResult(
        targets=forks,
        target_results=[
            _resolved(fork, {"shared": V(version)})
            for fork, version in zip(forks, shared, strict=True)
        ],
        env_base_names={env_signature(forks[0]): frozenset({"shared"})},
    )


class TestLockedFlag:
    """``nab lock --reproduce`` re-resolves and verifies the committed pylock."""

    def _write_lock(
        self,
        pyproject: Path,
        out: Path,
        result: ResolveResult,
        *extra_args: str,
    ) -> None:
        with patch("nab._resolve.resolve_for_targets", return_value=result):
            _lock_cli(str(pyproject), "--output", str(out), *extra_args)

    def _run_locked(
        self,
        pyproject: Path,
        out: Path,
        result: ResolveResult,
        *extra_args: str,
        status: int = 0,
    ) -> None:
        with patch("nab._resolve.resolve_for_targets", return_value=result):
            _lock_cli(
                str(pyproject),
                "--output",
                str(out),
                "--reproduce",
                *extra_args,
                status=status,
            )

    def test_unevaluable_root_marker_leaves_the_error_to_the_resolve(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The pre-resolve validity check reads the root requirements too.

        A self-referencing extra gated on a marker no comparison decides is a
        project nab cannot read, not a stale lock, so the checks are skipped
        and the resolve reports it.
        """
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "probe"\nversion = "0.1.0"\ndependencies = []\n'
            "[project.optional-dependencies]\n"
            'fast = ["somepkg"]\n'
            "all = [\"probe[fast]; python_full_version ~= '3'\"]\n",
        )
        out = tmp_path / "pylock.toml"
        out.write_text(
            'lock-version = "1.0"\ncreated-by = "nab"\n'
            'extras = ["all"]\npackages = []\n'
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=out, reproduce=True, offline=True, extras=("all",))

        err = capsys.readouterr().err
        assert 'cannot lock: marker python_full_version ~= "3"' in err
        assert "--reproduce" not in err
        assert "Traceback" not in err

    def test_up_to_date_exits_zero_without_writing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        self._write_lock(pyproject, out, _stub_resolve_result(pins={"foo": V("1.0")}))
        capsys.readouterr()
        before = out.read_bytes()
        self._run_locked(pyproject, out, _stub_resolve_result(pins={"foo": V("1.0")}))
        assert "is up to date" in capsys.readouterr().err
        assert out.read_bytes() == before

    def test_lock_offering_groups_is_up_to_date(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The name lands in ``default-groups`` while no run selects it.

        A checker comparing that array as it stands would call every lock
        that names the project's own dependencies out of date.
        """
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n[dependency-groups]\ndev = ["foo"]\n'
            '[tool.nab]\nbase-group = "default"\n',
        )
        out = tmp_path / "pylock.toml"
        result = _stub_resolve_result(pins={"foo": V("1.0")})
        self._write_lock(pyproject, out, result, "--groups", "dev")
        capsys.readouterr()
        assert "default" in tomli.loads(out.read_text())["default-groups"]

        self._run_locked(pyproject, out, result, "--groups", "dev")
        assert "is up to date" in capsys.readouterr().err

    def test_a_renamed_base_group_is_out_of_date(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Renaming the group renames a marker on every package it selects.

        Nothing else about the lock changes, so only the name the writer
        would now use can tell the checker it is stale.
        """
        body = (
            '[project]\ndependencies = ["foo"]\n'
            '[dependency-groups]\ndev = ["foo"]\n'
            "[tool.nab]\n"
        )
        pyproject = _make_pyproject(tmp_path, body + 'base-group = "default"\n')
        out = tmp_path / "pylock.toml"
        result = _stub_resolve_result(pins={"foo": V("1.0")})
        self._write_lock(pyproject, out, result, "--groups", "dev")
        capsys.readouterr()
        assert tomli.loads(out.read_text())["default-groups"] == ["default"]

        pyproject.write_text(body + 'base-group = "base"\n', encoding="utf-8")
        self._run_locked(pyproject, out, result, "--groups", "dev", status=1)

        assert "out of date" in capsys.readouterr().err

    def test_out_of_date_version_exits_one_without_writing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        self._write_lock(pyproject, out, _stub_resolve_result(pins={"foo": V("1.0")}))
        capsys.readouterr()
        before = out.read_bytes()
        self._run_locked(
            pyproject,
            out,
            _stub_resolve_result(pins={"foo": V("2.0")}),
            status=1,
        )

        assert "out of date" in capsys.readouterr().err
        assert out.read_bytes() == before

    def test_out_of_date_hash_change_exits_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Same version, different artifact hash: the compare looks past the
        # version, so a re-upload is still caught.
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        first = _hashed_resolve_result(sha="a" * 64)
        self._write_lock(pyproject, out, first)
        capsys.readouterr()
        changed = _hashed_resolve_result(sha="c" * 64)
        self._run_locked(pyproject, out, changed, status=1)

        assert "out of date" in capsys.readouterr().err

    def test_missing_lockfile_exits_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        self._run_locked(pyproject, out, _stub_resolve_result(), status=1)

        assert "no lockfile" in capsys.readouterr().err

    def test_unhashable_pin_during_render_exits_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # A pin that cannot be hashed makes the render fail; --reproduce reports
        # it and exits without touching the committed lock, like a normal lock.
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        self._write_lock(pyproject, out, _stub_resolve_result(pins={"foo": V("1.0")}))
        capsys.readouterr()
        before = out.read_bytes()
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_stub_resolve_result(pins={"foo": V("1.0")}),
            ),
            patch("nab._lock.render_lock", side_effect=MissingHashError("no hash")),
        ):
            _lock_cli(str(pyproject), "--output", str(out), "--reproduce", status=1)

        assert "cannot lock" in capsys.readouterr().err
        assert out.read_bytes() == before

    def test_divergent_base_dep_during_render_exits_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # The forks agreed when the lock was committed and now pin the shared
        # base dependency differently.
        pyproject = _make_pyproject(tmp_path, _CONFLICT_PROJECT)
        out = tmp_path / "pylock.toml"
        agreed = _conflict_fork_result(shared=("1.0", "1.0"))
        self._write_lock(pyproject, out, agreed, "--extras", "cpu", "gpu")
        capsys.readouterr()
        before = out.read_bytes()

        diverged = _conflict_fork_result(shared=("1.0", "2.0"))
        self._run_locked(pyproject, out, diverged, "--extras", "cpu", "gpu", status=1)

        err = capsys.readouterr().err
        assert "error: shared: the conflict forks of one environment pin" in err
        assert out.read_bytes() == before

    def test_disjointness_during_render_exits_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        self._write_lock(pyproject, out, _stub_resolve_result(pins={"foo": V("1.0")}))
        capsys.readouterr()
        before = out.read_bytes()

        hint = "foo: 2 entries fire under env='py311-linux_x86_64'"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_stub_resolve_result(pins={"foo": V("1.0")}),
            ),
            patch("nab._lock.render_lock", side_effect=DisjointnessError(hint)),
        ):
            _lock_cli(str(pyproject), "--output", str(out), "--reproduce", status=1)

        assert f"error: {hint}\n" in capsys.readouterr().err
        assert out.read_bytes() == before

    def test_malformed_committed_lock_exits_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # A committed pylock that is not valid TOML exits with a message,
        # not a raw TOMLDecodeError.
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        self._write_lock(pyproject, out, _stub_resolve_result(pins={"foo": V("1.0")}))
        capsys.readouterr()
        out.write_text('lock-version = "1.0"\n<<<<<<< HEAD\n', encoding="utf-8")
        self._run_locked(
            pyproject,
            out,
            _stub_resolve_result(pins={"foo": V("1.0")}),
            status=1,
        )

        assert "is not valid TOML" in capsys.readouterr().err

    def test_non_utf8_committed_lock_exits_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # A committed pylock that is not valid UTF-8 exits the same way,
        # not a raw UnicodeDecodeError.
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        self._write_lock(pyproject, out, _stub_resolve_result(pins={"foo": V("1.0")}))
        capsys.readouterr()
        out.write_bytes(b"\xff\xfe not utf-8")
        self._run_locked(
            pyproject,
            out,
            _stub_resolve_result(pins={"foo": V("1.0")}),
            status=1,
        )

        assert "is not valid TOML" in capsys.readouterr().err

    def test_requirements_format_unsupported(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        _lock_cli(
            str(pyproject),
            "--output",
            str(out),
            "--format",
            "requirements",
            "--reproduce",
            status=1,
        )

        assert "only supported for pylock" in capsys.readouterr().err
        assert not out.exists()

    def test_stdout_unsupported(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        _lock_cli(str(pyproject), "--output", "-", "--reproduce", status=1)

        assert "only supported for pylock" in capsys.readouterr().err

    def test_universal_missing_lock(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        _lock_cli(str(pyproject), "--output", str(out), "--reproduce", status=1)

        assert "no lockfile" in capsys.readouterr().err
        assert not out.exists()

    def test_local_source_paths_do_not_false_mismatch(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A local-source path is relativized against the lock dir on both passes.

        The resolve is real, since a local source needs no index.  The lock
        goes in a subdirectory while the cwd stays at the project root, so a
        check pass relativizing against the cwd would render ``vendor`` where
        the committed lock holds ``../vendor`` and call a current lock stale.
        """
        vendor = tmp_path / "vendor"
        vendor.mkdir()
        (vendor / "pyproject.toml").write_text(
            '[project]\nname = "foo"\nversion = "1.0"\ndependencies = []\n'
        )

        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "root"\nversion = "0"\ndependencies = ["foo"]\n'
            "[[tool.nab.local-sources]]\n"
            'name = "foo"\npath = "vendor"\n',
        )

        out = tmp_path / "sub" / "pylock.toml"
        out.parent.mkdir()
        monkeypatch.chdir(tmp_path)

        lock(pyproject, output=out, offline=True, cache=False)
        packages = tomli.loads(out.read_text())["packages"]
        assert [package["directory"]["path"] for package in packages] == ["../vendor"]

        capsys.readouterr()
        lock(pyproject, output=out, offline=True, cache=False, reproduce=True)
        assert "is up to date" in capsys.readouterr().err


class TestLockProvenanceCliOverrides:
    """A --project-* CLI override is recorded in the lockfile provenance."""

    def test_cli_override_recorded_in_pylock(self, tmp_path: Path) -> None:
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            _lock_cli(
                str(pyproject), "--output", str(out), "--project-resolution", "lowest"
            )
        block = tomli.loads(out.read_text())["tool"]["nab"]
        assert block["cli-project-overrides"] == ["--project-resolution=lowest"]

    def test_no_cli_override_omits_key(self, tmp_path: Path) -> None:
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ):
            _lock_cli(str(pyproject), "--output", str(out))
        block = tomli.loads(out.read_text())["tool"]["nab"]
        assert "cli-project-overrides" not in block

    def test_command_line_records_the_program_name(self, tmp_path: Path) -> None:
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        argv = ["/somewhere/on/this/machine/src/nab/__main__.py", "lock", "--offline"]
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ),
            patch.object(sys, "argv", argv),
        ):
            _lock_cli(str(pyproject), "--output", str(out))
        recorded = tomli.loads(out.read_text())["tool"]["nab"]["command-line"]
        assert recorded == ["nab", "lock", "--offline"]


class TestLockNonUtf8Text:
    """Text that will not encode as UTF-8 exits 1 with a message, not a traceback.

    Python decodes ``sys.argv`` and path arguments with ``surrogateescape`` on
    POSIX, so a byte that is not valid UTF-8 reaches the lock as a lone surrogate.
    """

    def _bad_argv(self) -> list[str]:
        """An invocation whose ``--cache-dir`` carries a byte that is not UTF-8."""
        return ["nab", "lock", "--cache-dir", "/tmp/cache-\udce9"]

    def test_argv_byte_exits_when_writing_the_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The recorded command line lands in ``[tool.nab]``, so the write fails."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ),
            patch.object(sys, "argv", self._bad_argv()),
            pytest.raises(SystemExit) as exc,
        ):
            lock(pyproject, output=out, offline=True, cache=False)

        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "cannot write output" in err
        assert "\\udce9" in err

        assert not out.exists()

    def test_argv_byte_exits_when_printing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Printing refuses the byte even where stdout would escape it.

        ``sys.stdout`` carries ``errors="surrogateescape"`` under the C and
        C.UTF-8 locales, where the write emits the raw byte rather than failing.
        """
        pyproject = _make_pyproject(tmp_path)
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="utf-8", errors="surrogateescape")
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ),
            patch.object(sys, "argv", self._bad_argv()),
            patch.object(sys, "stdout", stream),
            pytest.raises(SystemExit) as exc,
        ):
            lock(pyproject, output=Path("-"), offline=True, cache=False)

        assert exc.value.code == 1
        assert "cannot write output" in capsys.readouterr().err

        stream.flush()
        assert raw.getvalue() == b""

    def test_any_unencodable_lock_text_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The guard is on the write, so any unencodable field exits the same way.

        A directory name that is not valid UTF-8 reaches the packages table just
        as the command line reaches ``[tool.nab]``.
        """
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            _emit_or_exit(lambda: atomic_write_text(out, 'directory = "src-\udce9"\n'))

        assert exc.value.code == 1
        assert "cannot write output" in capsys.readouterr().err

        assert not out.exists()

    def test_template_stages_are_discarded_on_unencodable_text(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A tuple whose text will not encode leaves no staged file behind."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_multi_tuple_universal_result(),
            ),
            patch(
                "nab._lock.write_requirements_without_hashes",
                return_value="pkg @ file:///src-\udce9\n",
            ),
            pytest.raises(SystemExit) as exc,
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)

        assert exc.value.code == 1
        assert "cannot write output" in capsys.readouterr().err

        assert not list(tmp_path.glob("*.tmp"))
        assert not list(tmp_path.glob("req-*.txt"))

    def test_requirements_format_still_locks(self, tmp_path: Path) -> None:
        """The requirements formats record no ``[tool.nab]``, so they still lock."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ),
            patch.object(sys, "argv", self._bad_argv()),
        ):
            lock(
                pyproject, output=out, format="requirements", offline=True, cache=False
            )

        assert "foo==1.0" in out.read_text()


class TestGroupAndExtraSelection:
    """Selection guards for ``--all-groups`` / ``--all-extras``.

    Tests cover the mutually-exclusive guards and the
    ``FileNotFoundError`` fallback when the pyproject is missing.
    Both surface through ``lock(...)`` so the exit-on-error path
    is exercised end-to-end.
    """

    def test_all_groups_with_explicit_groups_rejected(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, all_groups=True, groups=("dev",))
        assert "mutually exclusive" in capsys.readouterr().err

    def test_all_extras_with_explicit_extras_rejected(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, all_extras=True, extras=("test",))
        assert "mutually exclusive" in capsys.readouterr().err

    def test_all_groups_missing_file_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Exit 1 with a descriptive message if the pyproject vanished.

        ``--all-groups`` reads the file between the outer guard and
        the inner read; the helper guards against the race.
        """
        with pytest.raises(SystemExit, match="1"):
            resolve_group_selection(
                tmp_path / "missing.toml", groups=(), all_groups=True
            )
        assert "not found" in capsys.readouterr().err

    @pytest.mark.parametrize("command", ["lock", "download"])
    def test_all_extras_refuses_a_backend_defined_table(
        self,
        hermetic_roots: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        command: str,
    ) -> None:
        monkeypatch.chdir(hermetic_roots)
        project = hermetic_roots / "pyproject.toml"
        project.write_text(
            '[project]\nname="demo"\nversion="1"\ndynamic=["optional-dependencies"]\n',
            encoding="utf-8",
        )
        assert run((command, str(project), "--all-extras", "--offline")) == 1
        assert (
            "[project.optional-dependencies] is declared dynamic"
            in capsys.readouterr().err
        )

    def test_all_extras_missing_file_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Symmetric guard for ``--all-extras``."""
        with pytest.raises(SystemExit, match="1"):
            resolve_extra_selection(
                tmp_path / "missing.toml", extras=(), all_extras=True
            )
        assert "not found" in capsys.readouterr().err

    def test_all_groups_unreadable_file_surfaces_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A regular file that still raises OSError reports the real error."""
        pyproject = _make_pyproject(tmp_path)
        denied = PermissionError(errno.EACCES, "Permission denied", str(pyproject))
        with (
            patch("nab._resolve.read_pyproject_groups", side_effect=denied),
            pytest.raises(SystemExit, match="1"),
        ):
            resolve_group_selection(pyproject, groups=(), all_groups=True)
        err = capsys.readouterr().err
        assert "not found" not in err
        assert "Permission denied" in err

    def test_all_extras_unreadable_file_surfaces_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Symmetric guard for ``--all-extras`` on an unreadable pyproject."""
        pyproject = _make_pyproject(tmp_path)
        denied = PermissionError(errno.EACCES, "Permission denied", str(pyproject))
        with (
            patch(
                "nab._resolve.read_pyproject_optional_dependencies", side_effect=denied
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            resolve_extra_selection(pyproject, extras=(), all_extras=True)
        err = capsys.readouterr().err
        assert "not found" not in err
        assert "Permission denied" in err

    def test_all_extras_unsearchable_parent_surfaces_error(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        deny_access: Callable[[Path], AbstractContextManager[None]],
    ) -> None:
        """An unsearchable parent must not fail the is-a-directory guard.

        EACCES lands on the stat behind that guard as well as on the read,
        so classifying the path has to be raise-free.
        """
        pyproject = _make_pyproject(tmp_path)
        with deny_access(pyproject), pytest.raises(SystemExit, match="1"):
            resolve_extra_selection(pyproject, extras=(), all_extras=True)
        err = capsys.readouterr().err
        assert "cannot read" in err
        assert "Permission denied" in err

    def test_all_groups_on_a_pylock_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A lock passed as the project is named as one, not read for groups."""
        pylock = _make_pylock_with_groups(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            resolve_group_selection(pylock, groups=(), all_groups=True)
        assert "is a PEP 751 lockfile" in capsys.readouterr().err

    def test_all_extras_on_a_pylock_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Symmetric guard for ``--all-extras`` on a lock."""
        pylock = _make_pylock_with_groups(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            resolve_extra_selection(pylock, extras=(), all_extras=True)
        assert "is a PEP 751 lockfile" in capsys.readouterr().err

    def test_all_groups_reads_defined_groups(self, tmp_path: Path) -> None:
        """Selection equals the keys of ``[dependency-groups]``.

        When the file exists and defines groups, ``--all-groups``
        expands to every key in the table.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            "[project]\nname = 'x'\n[dependency-groups]\ndev = []\nlint = []\n",
        )
        result = resolve_group_selection(pyproject, groups=(), all_groups=True)
        assert sorted(result) == ["dev", "lint"]

    def test_all_extras_reads_defined_extras(self, tmp_path: Path) -> None:
        """Symmetric to ``--all-groups`` for optional-dependencies.

        ``--all-extras`` returns the union of keys in
        ``[project.optional-dependencies]``.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            "[project]\nname = 'x'\n"
            "[project.optional-dependencies]\ntest = []\nci = []\n",
        )
        result = resolve_extra_selection(pyproject, extras=(), all_extras=True)
        assert sorted(result) == ["ci", "test"]

    def test_no_group_selection_skips_read(self, tmp_path: Path) -> None:
        result = resolve_group_selection(
            tmp_path / "missing.toml", groups=(), all_groups=False
        )
        assert result == ()

    def test_no_extra_selection_skips_read(self, tmp_path: Path) -> None:
        result = resolve_extra_selection(
            tmp_path / "missing.toml", extras=(), all_extras=False
        )
        assert result == ()

    def test_explicit_groups_returns_deduplicated(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            "[project]\nname = 'x'\n[dependency-groups]\ndev = []\nlint = []\n",
        )
        result = resolve_group_selection(
            pyproject, groups=("dev", "lint", "dev"), all_groups=False
        )
        assert result == ("dev", "lint")

    def test_explicit_extras_returns_deduplicated(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            "[project]\nname = 'x'\n"
            "[project.optional-dependencies]\ntest = []\nci = []\n",
        )
        result = resolve_extra_selection(
            pyproject, extras=("test", "ci", "test"), all_extras=False
        )
        assert result == ("test", "ci")

    def test_all_groups_non_table_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("dependency-groups = 'oops'\n[project]\nname = 'x'\n")
        with pytest.raises(SystemExit, match="1"):
            resolve_group_selection(pyproject, groups=(), all_groups=True)
        assert "[dependency-groups] must be a table" in capsys.readouterr().err

    def test_all_groups_malformed_toml_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("[project]\nname = 'x'\n[dependency-groups]\ndev = ['a'\n")
        with pytest.raises(SystemExit, match="1"):
            resolve_group_selection(pyproject, groups=(), all_groups=True)
        assert "is not valid TOML" in capsys.readouterr().err

    def test_all_groups_non_utf8_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_bytes(b"[project]\nname = '\xe9'\n[dependency-groups]\n")
        with pytest.raises(SystemExit, match="1"):
            resolve_group_selection(pyproject, groups=(), all_groups=True)
        assert "is not valid TOML" in capsys.readouterr().err

    def test_all_groups_oversized_integer_exits(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        oversized_integer: str,
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            f"[project]\nname = 'x'\n[tool.other]\ncount = {oversized_integer}\n"
        )
        with pytest.raises(SystemExit, match="1"):
            resolve_group_selection(pyproject, groups=(), all_groups=True)
        assert "is not valid TOML" in capsys.readouterr().err

    def test_all_extras_malformed_toml_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            "[project]\nname = 'x'\n[project.optional-dependencies]\ntest = ['a'\n"
        )
        with pytest.raises(SystemExit, match="1"):
            resolve_extra_selection(pyproject, extras=(), all_extras=True)
        assert "is not valid TOML" in capsys.readouterr().err

    def test_all_extras_non_utf8_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_bytes(b"[project]\nname = '\xe9'\n")
        with pytest.raises(SystemExit, match="1"):
            resolve_extra_selection(pyproject, extras=(), all_extras=True)
        assert "is not valid TOML" in capsys.readouterr().err

    def test_explicit_groups_non_table_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("dependency-groups = 'oops'\n[project]\nname = 'x'\n")
        with pytest.raises(SystemExit, match="1"):
            resolve_group_selection(pyproject, groups=("dev",), all_groups=False)
        assert "[dependency-groups] must be a table" in capsys.readouterr().err

    def test_all_extras_non_table_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("[project]\nname = 'x'\noptional-dependencies = 'oops'\n")
        with pytest.raises(SystemExit, match="1"):
            resolve_extra_selection(pyproject, extras=(), all_extras=True)
        assert "[project.optional-dependencies] must be a table" in (
            capsys.readouterr().err
        )

    def test_explicit_extras_non_table_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("[project]\nname = 'x'\noptional-dependencies = 'oops'\n")
        with pytest.raises(SystemExit, match="1"):
            resolve_extra_selection(pyproject, extras=("foo",), all_extras=False)
        assert "[project.optional-dependencies] must be a table" in (
            capsys.readouterr().err
        )


class TestEmitHelpers:
    """The emit helpers accept a lock input with no provenance.

    ``LockInput.provenance`` defaults to ``None``. A caller omits it to avoid
    a ``[tool.nab]`` block.
    """

    def test_emit_without_provenance(self, tmp_path: Path) -> None:
        out = tmp_path / "pylock.toml"
        _emit(_stub_lock_input(), output_format="pylock", output=out)
        # The output is a valid pylock without [tool.nab] provenance.
        text = out.read_text()
        assert 'lock-version = "1.0"' in text
        assert "[tool.nab]" not in text

    def test_emit_pylock_without_provenance(self, tmp_path: Path) -> None:
        tup = _target()
        lock_input = LockInput(
            targets={tup.label: _target_lock(tup, {"foo": V("1.0")})}
        )
        out = tmp_path / "pylock.toml"
        _emit_pylock(lock_input, output=out, default_output=Path("pylock.toml"))
        text = out.read_text()
        assert 'lock-version = "1.0"' in text

    def test_a_matrix_lock_reports_its_tuples(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Two tuples may disagree on a version, so there is no diff to report."""
        first, second = _target("3.11"), _target("3.12")
        lock_input = LockInput(
            targets={
                first.label: _target_lock(first, {"foo": V("1.0")}),
                second.label: _target_lock(second, {"foo": V("2.0")}),
            }
        )
        _emit_pylock(
            lock_input,
            output=tmp_path / "pylock.toml",
            default_output=Path("pylock.toml"),
        )
        assert "(2 tuples)" in capsys.readouterr().err


class TestCacheFlags:
    """Tests for --cache-dir, --no-cache, --offline."""

    def test_default_cache_dir_passed_through(
        self, hermetic_roots: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No flags: cache_dir is the default root, offline is False."""
        default_root = tmp_path / "xdg"
        monkeypatch.setenv("XDG_CACHE_HOME", str(default_root))
        pyproject = _make_pyproject(hermetic_roots)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_stub_resolve_result(pins={}),
            ) as mock_resolve,
            patch("nab._lock.write_lock"),
        ):
            lock(pyproject, output=tmp_path / "pylock.toml")
        kwargs = mock_resolve.call_args.kwargs
        assert kwargs["cache_dir"] == default_root / "nab"
        assert kwargs["offline"] is False

    def test_explicit_cache_dir_passed_through(self, tmp_path: Path) -> None:
        """An explicit --cache-dir flows through to resolve_for_targets."""
        pyproject = _make_pyproject(tmp_path)
        cache = tmp_path / "mycache"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_stub_resolve_result(pins={}),
            ) as mock_resolve,
            patch("nab._lock.write_lock"),
        ):
            lock(pyproject, cache_dir=cache, output=tmp_path / "pylock.toml")
        assert mock_resolve.call_args.kwargs["cache_dir"] == cache

    def test_no_cache_disables_cache(self, tmp_path: Path) -> None:
        """``cache=False`` wins over --cache-dir and disables persistence."""
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_stub_resolve_result(pins={}),
            ) as mock_resolve,
            patch("nab._lock.write_lock"),
        ):
            lock(pyproject, cache=False, output=tmp_path / "pylock.toml")
        assert mock_resolve.call_args.kwargs["cache_dir"] is None

    def test_offline_passed_through(self, tmp_path: Path) -> None:
        """--offline flows through to resolve_for_targets."""
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_stub_resolve_result(pins={}),
            ) as mock_resolve,
            patch("nab._lock.write_lock"),
        ):
            lock(pyproject, offline=True, output=tmp_path / "pylock.toml")
        assert mock_resolve.call_args.kwargs["offline"] is True

    def test_default_cache_dir_uses_xdg_when_set(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Default uses XDG_CACHE_HOME when set."""
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
        assert _default_cache_dir() == tmp_path / "xdg" / "nab"

    def test_default_cache_dir_falls_back_to_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Default falls back to ~/.cache/nab when XDG is unset."""
        monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
        monkeypatch.setattr("nab._run.Path.home", lambda: tmp_path)
        assert _default_cache_dir() == tmp_path / ".cache" / "nab"


def _command_help(command: str) -> str:
    """What ``nab <command> --help`` prints."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        _cli(command, "--help")
    return buf.getvalue()


class TestHelpText:
    """A negatable boolean shows its pair, and no double negation."""

    def test_lock_cache_flag_has_no_double_negative(self) -> None:
        help_text = _command_help("lock")
        assert "--no-no-cache" not in help_text
        assert "--cache / --no-cache" in help_text

    def test_lock_workspace_discovery_has_no_double_negative(self) -> None:
        help_text = _command_help("lock")
        assert "--no-no-workspace-discovery" not in help_text
        assert "--workspace-discovery / --no-workspace-discovery" in help_text

    def test_emit_workspace_has_no_double_negative(self) -> None:
        """It is declared non-negatable, so ``--no-no-emit-workspace`` is gone."""
        help_text = _command_help("lock")
        assert "--no-no-emit-workspace" not in help_text
        assert "--no-emit-workspace " in help_text

    def test_lock_help_explains_output_defaults_and_universal_templates(self) -> None:
        help_text = " ".join(_command_help("lock").split())
        assert "defaults to pylock.toml or requirements.txt" in help_text
        for variable in ("{python_version}", "{platform_id}", "{selection}"):
            assert variable in help_text
        assert "must render uniquely for every target" in help_text

    def test_lock_help_distinguishes_requirements_hash_lines(self) -> None:
        help_text = " ".join(_command_help("lock").split())
        assert "requirements with index-pin hash lines" in help_text
        assert "requirements without them" in help_text

    def test_lock_help_explains_build_requirements_output(self) -> None:
        help_text = " ".join(_command_help("lock").split())
        assert "defaults to pylock.build.toml or build-requirements.txt" in help_text

    def test_lock_help_explains_omitted_workspace_pins(self) -> None:
        help_text = " ".join(_command_help("lock").split())
        assert "omit workspace pins but keep members in resolution" in help_text
        assert "outside a hashed-requirements run" in help_text

    def test_download_cache_flag_has_no_double_negative(self) -> None:
        help_text = _command_help("download")
        assert "--no-no-cache" not in help_text
        assert "--no-cache" in help_text


class _Tty(io.StringIO):
    """A stream stand-in that claims to be a terminal."""

    def isatty(self) -> bool:
        return True


class TestPaintedEagerOutput:
    """Which stream the page and the refusal each ask about colour.

    ``conftest`` sets ``NO_COLOR``, so a case that wants paint either says
    ``--color always`` or clears the variable.
    """

    @staticmethod
    def _eager(*arguments: str, status: int = 0) -> tuple[str, str]:
        """Run one eager line over terminal streams; return stdout and stderr."""
        out, err = _Tty(), _Tty()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            assert run(arguments) == status
        return out.getvalue(), err.getvalue()

    def test_color_always_reaches_the_page_through_the_short_circuit(self) -> None:
        """The flag is read before ``--help`` ends the line, and beats NO_COLOR."""
        page, _err = self._eager("--color", "always", "--help")

        assert page.startswith("\033[1mUsage:\033[0m nab ")
        assert "\033[36m-q\033[0m, \033[36m--quiet\033[0m" in page

    def test_color_always_reaches_a_refusal_the_walk_never_finished(self) -> None:
        """A refusal reads ``--color`` too, though the line was never understood."""
        _page, refusal = self._eager("lock", "--color", "always", "--nope", status=2)

        assert refusal.startswith("\033[31mnab lock:\033[0m ")

    def test_color_never_leaves_a_refusal_plain_on_a_terminal(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--color never`` beats the terminal, the same as it does for a page."""
        monkeypatch.delenv("NO_COLOR")

        _page, refusal = self._eager("lock", "--color", "never", "--nope", status=2)

        assert "\033[" not in refusal

    def test_a_flag_after_the_command_reaches_the_command_page(self) -> None:
        page, _err = self._eager("lock", "--color", "always", "--help")

        assert page.startswith("\033[1mUsage:\033[0m nab lock ")

    def test_no_color_leaves_the_page_plain_on_a_terminal(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("NO_COLOR")
        monkeypatch.setenv("FORCE_COLOR", "1")

        page, _err = self._eager("--no-color", "--help")

        assert "\033" not in page

    def test_no_color_wins_over_a_terminal_with_no_flag(self) -> None:
        """``conftest``'s ``NO_COLOR`` is the environment half of the rule."""
        page, _err = self._eager("--help")

        assert "\033" not in page

    def test_a_terminal_and_no_variable_paints_the_page(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("NO_COLOR")

        page, _err = self._eager("--help")

        assert page.startswith("\033[1mUsage:\033[0m")

    def test_a_refusal_paints_its_leading_token_red(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("NO_COLOR")

        _page, refusal = self._eager("lock", "--outupt", status=2)

        assert refusal.startswith("\033[31mnab lock:\033[0m ")
        assert "try: use '\033[36m--output\033[0m'" in refusal

    def test_each_stream_is_asked_on_its_own(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A page piped to a file is plain while the terminal beside it is not."""
        monkeypatch.delenv("NO_COLOR")
        piped, terminal = io.StringIO(), _Tty()

        with contextlib.redirect_stdout(piped), contextlib.redirect_stderr(terminal):
            assert run(("--help",)) == 0
            assert run(("--nope",)) == 2

        assert "\033" not in piped.getvalue()
        assert terminal.getvalue().startswith("\033[31mnab:\033[0m ")


class TestEagerLinesIgnoreVerbosityFromTheEnvironment:
    """``--version`` and ``--help`` answer over a ``NAB_VERBOSITY`` others refuse.

    ``--help`` still reads the environment for colour; it is verbosity alone
    that neither command consults.
    """

    @pytest.fixture(autouse=True)
    def _rejected_verbosity(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NAB_VERBOSITY", "bogus")

    def test_version_answers_over_it(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert run(("--version",)) == 0
        assert capsys.readouterr().out.startswith("nab ")

    def test_help_answers_over_it(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert run(("--help",)) == 0
        assert capsys.readouterr().out.startswith("Usage: nab ")

    def test_a_command_that_reads_it_refuses(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert run(("cache", "dir")) == 2
        assert "NAB_VERBOSITY" in capsys.readouterr().err


class TestOfflineFlagSurface:
    """All four ``--offline`` forms and the result of an absent flag.

    ``offline`` is layered, so the flag is tri-state: an explicit value
    overrides the config layers while an absent one defers to them. The
    bare forms are rows of the table rather than an argv rewrite, so they
    reach the resolve through the same walk as everything else.
    """

    @pytest.mark.parametrize("command", ["lock", "download", "config"])
    def test_the_page_shows_the_value_and_the_bare_forms(self, command: str) -> None:
        assert "--offline [{True,False}] / --no-offline" in _command_help(command)

    @staticmethod
    def _offline_seen_by_resolve(tmp_path: Path, *offline_args: str) -> object:
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_stub_resolve_result(pins={}),
            ) as mock_resolve,
            patch("nab._lock.write_lock"),
        ):
            _lock_cli(
                str(pyproject),
                *offline_args,
                "--output",
                str(tmp_path / "pylock.toml"),
            )
        return mock_resolve.call_args.kwargs["offline"]

    @pytest.mark.parametrize(
        ("argv", "expected"),
        [
            (("--offline",), True),
            (("--offline", "True"), True),
            (("--no-offline",), False),
            (("--offline", "False"), False),
            (("--offline", "None"), False),
            ((), False),
        ],
    )
    def test_every_spelling_reaches_the_resolve(
        self, tmp_path: Path, argv: tuple[str, ...], expected: object
    ) -> None:
        """``None`` and an absent flag both defer, and no layer sets it here."""
        assert self._offline_seen_by_resolve(tmp_path, *argv) is expected


class TestLayeredRunKnobSurface:
    """How the layered USER run knobs are written on their pages.

    ``http-backend`` and ``max-concurrency`` are layered, so an absent flag
    defers to the config layers rather than naming a value. The page shows
    the values the flag takes, not that absent one.
    """

    def test_http_backend_shows_its_backends(self) -> None:
        for command in ("lock", "download", "config"):
            assert "--http-backend {urllib3,httpx,httpx2}" in _command_help(command)

    def test_max_concurrency_takes_a_number(self) -> None:
        for command in ("download", "config"):
            assert "--max-concurrency INT" in _command_help(command)

    def test_project_scalar_override_shows_its_choices(self) -> None:
        for command in ("lock", "download", "config"):
            help_text = _command_help(command)
            assert "--project-mode {specific,universal}" in help_text
            assert "--project-build-policy {never,build-local,build-remote}" in (
                help_text
            )

    def test_project_array_override_is_repeatable_single_value(self) -> None:
        for command in ("lock", "download", "config"):
            assert "--project-constraint STR" in _command_help(command)

    def test_http_backend_value_reaches_transport(self, tmp_path: Path) -> None:
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_stub_resolve_result(pins={}),
            ),
            patch("nab._lock.write_lock"),
            patch("nab._resolve._make_transport") as mock_transport,
        ):
            _lock_cli(
                str(pyproject),
                "--http-backend",
                "httpx",
                "--output",
                str(tmp_path / "pylock.toml"),
            )
        assert mock_transport.call_args.args[0] == "httpx"

    @pytest.mark.parametrize("command", ["lock", "download"])
    @pytest.mark.parametrize(
        ("backend", "transport_type"),
        [
            ("urllib3", Urllib3AsyncTransport),
            ("httpx", HttpxAsyncTransport),
            ("httpx2", Httpx2AsyncTransport),
        ],
    )
    def test_build_dependencies_receive_the_selected_backend(
        self, tmp_path: Path, command: str, backend: str, transport_type: type
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_stub_resolve_result(pins={}),
            ) as resolve,
            patch("nab._lock.write_lock"),
            patch(
                "nab._download.download_lock",
                return_value=DownloadResult(written=(), skipped=()),
            ),
        ):
            assert (
                run(
                    (
                        command,
                        str(pyproject),
                        "--http-backend",
                        backend,
                        "--output",
                        str(tmp_path / "pylock.toml"),
                    )
                )
                == 0
            )

        factory = resolve.call_args.kwargs["build_transport_factory"]
        assert factory is not None
        first, second = factory(), factory()
        try:
            assert isinstance(first, transport_type)
            assert isinstance(second, transport_type)
            assert first is not second
        finally:
            asyncio.run(first.aclose())
            asyncio.run(second.aclose())


class TestPackageVersion:
    """Tests for nab._version.__version__ and the python -m nab entry point."""

    def test_version_literal_matches_the_installed_metadata(self) -> None:
        """The literal tracks the version the distribution declares."""
        assert nab_version.__version__ == importlib.metadata.version("nab")

    @pytest.mark.usefixtures("restored_gc_state", "stubbed_gc_freeze")
    def test_python_dash_m_runs_console_entry(self) -> None:
        """``python -m nab`` ends in ``os._exit``, not by returning from main().

        ``os._exit`` is patched because the real call would end the test
        session from inside runpy.
        """
        with (
            patch("nab.cli.main") as mock_main,
            patch("nab.cli.os._exit") as mock_exit,
        ):
            runpy.run_module("nab", run_name="__main__")

        mock_main.assert_called_once()
        mock_exit.assert_called_once_with(0)

    def test_python_dash_m_takes_the_collector_off_entry(self) -> None:
        """``python -m nab`` calls :mod:`nab._entry`'s entry, not the CLI's.

        Both end in the same CLI call, so the swap is invisible to any test
        that only checks what the command did. Only :mod:`nab._entry` builds
        the CLI's import graph with the collector off.
        """
        with (
            patch("nab._entry.console_entry") as mock_entry,
            patch("nab.cli.console_entry") as mock_cli_entry,
        ):
            runpy.run_module("nab", run_name="__main__")

        mock_entry.assert_called_once_with()
        assert mock_cli_entry.call_count == 0


class TestMain:
    """Tests for the main() entry point."""

    def test_a_line_naming_no_command_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """main() reads its line off ``sys.argv`` when it is given none."""
        monkeypatch.setattr(sys, "argv", ["nab"])

        with pytest.raises(SystemExit) as info:
            main()

        assert info.value.code == 2
        assert "a command is required" in capsys.readouterr().err

    def test_a_resume_reaches_the_command_module_import(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``main`` forwards the callback the whole way down to the dispatch."""
        resumed: list[int] = []

        main(
            ["cache", "dir", "--cache-dir", str(tmp_path)],
            resume=lambda: resumed.append(1),
        )

        assert resumed == [1]
        assert capsys.readouterr().out == f"{tmp_path}\n"

    def test_a_line_that_short_circuits_leaves_the_resume_to_its_caller(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``--version`` imports no command module, so nothing resumes here."""
        resumed: list[int] = []

        main(["--version"], resume=lambda: resumed.append(1))

        assert resumed == []
        assert capsys.readouterr().out.startswith("nab ")

    def test_version_flag_prints_and_returns(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``--version`` prints ``nab <version>`` and loads no command."""
        main(["--version"])

        captured = capsys.readouterr()
        assert captured.out == f"nab {nab_version.__version__}\n"

    def test_short_version_flag(self, capsys: pytest.CaptureFixture[str]) -> None:
        """``-V`` is the short alias for ``--version``."""
        main(["-V"])

        assert capsys.readouterr().out.startswith("nab ")

    def test_keyboard_interrupt_aborts_clean(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Ctrl-C inside the command reports an interrupt and exits 130."""
        with (
            patch("nab._cli.dispatch.dispatch", side_effect=KeyboardInterrupt),
            pytest.raises(SystemExit) as info,
        ):
            main(["cache", "dir"])

        assert info.value.code == 130
        assert "error: interrupted" in capsys.readouterr().err

    def test_bad_color_flag_exits_two(self, capsys: pytest.CaptureFixture[str]) -> None:
        """A malformed --color value is refused before the command runs."""
        with pytest.raises(SystemExit) as info:
            main(["--color", "rainbow", "lock"])

        assert info.value.code == 2
        assert "invalid value 'rainbow'" in capsys.readouterr().err

    def test_resolve_without_progress_reporter(self, tmp_path: Path) -> None:
        """_resolve tolerates progress=None (the clear step is skipped)."""
        pyproject = _make_pyproject(tmp_path)
        config = read_pyproject_config(pyproject)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=_stub_resolve_result(pins={}),
        ):
            result = _resolve(
                pyproject,
                config=config,
                cache_dir=None,
                offline=False,
                transport=MagicMock(),
                failure_prefix="cannot lock",
                max_concurrency=DEFAULT_MAX_CONCURRENCY,
            )
        assert result.success

    @pytest.fixture
    def standalone_collector(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Exercise the collector policy used by the process entry point."""
        monkeypatch.setattr("nab._entry.process_owns_collector", True)

    @pytest.mark.parametrize("enabled", [True, False])
    @pytest.mark.usefixtures("restored_gc_state")
    def test_embedded_lock_preserves_collector_policy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, enabled: bool
    ) -> None:
        path = _make_pyproject(tmp_path, '[project]\nname="example"\nversion="1"\n')
        if enabled:
            gc.enable()
        else:
            gc.disable()

        def unexpected_freeze() -> None:
            pytest.fail("an embedded lock froze the host's objects")

        monkeypatch.setattr(gc, "freeze", unexpected_freeze, raising=False)
        assert run(("lock", str(path), "--no-cache", "--offline", "--output", "-")) == 0
        assert gc.isenabled() is enabled

    @pytest.mark.usefixtures("restored_gc_state", "standalone_collector")
    def test_resolve_pauses_the_collector(self, tmp_path: Path) -> None:
        """The cyclic collector is off while the resolver runs, back on after."""
        pyproject = _make_pyproject(tmp_path)
        config = read_pyproject_config(pyproject)
        enabled_during: list[bool] = []

        def record_gc_state(*args: object, **kwargs: object) -> ResolveResult:
            enabled_during.append(gc.isenabled())
            return _stub_resolve_result(pins={})

        with patch("nab._resolve.resolve_for_targets", side_effect=record_gc_state):
            _resolve(
                pyproject,
                config=config,
                cache_dir=None,
                offline=False,
                transport=MagicMock(),
                failure_prefix="cannot lock",
                max_concurrency=DEFAULT_MAX_CONCURRENCY,
            )
        assert enabled_during == [False]
        assert gc.isenabled()

    @pytest.mark.skipif(
        sysconfig.get_config_var("Py_GIL_DISABLED") == 1,
        reason="requires generational garbage collection",
    )
    @pytest.mark.usefixtures("restored_gc_state", "standalone_collector")
    def test_resolve_promotes_what_it_allocated(self, tmp_path: Path) -> None:
        """Objects the resolve allocated end in generation 2, not generation 0."""
        pyproject = _make_pyproject(tmp_path)
        config = read_pyproject_config(pyproject)
        allocated: list[object] = []

        def allocate_tracked(*args: object, **kwargs: object) -> ResolveResult:
            """Stand in for the resolve, leaving one tracked object behind."""
            allocated.append(["resolve", "graph"])
            return _stub_resolve_result(pins={})

        # Zeroed generation counters keep the collection the re-enable triggers
        # at generation 1, so without the promotion the object cannot reach
        # generation 2 on the session's own schedule.
        gc.collect()

        with patch("nab._resolve.resolve_for_targets", side_effect=allocate_tracked):
            _resolve(
                pyproject,
                config=config,
                cache_dir=None,
                offline=False,
                transport=MagicMock(),
                failure_prefix="cannot lock",
                max_concurrency=DEFAULT_MAX_CONCURRENCY,
            )

        # gc.get_objects allocates, and a collection it triggers would move the
        # object out of the generation the resolve left it in.
        gc.disable()

        graph = allocated[0]

        assert not any(obj is graph for obj in gc.get_objects(generation=0))
        assert any(obj is graph for obj in gc.get_objects(generation=2))

    @pytest.mark.usefixtures("restored_gc_state", "standalone_collector")
    def test_resolve_without_gc_freeze_still_reenables_the_collector(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The collector comes back on an interpreter without ``gc.freeze``.

        The resolve fails here because the promotion sits in a ``finally``: an
        ``AttributeError`` raised there would replace the ``ResolutionError``,
        and the command would print a traceback instead of exiting 1.
        """
        monkeypatch.delattr(gc, "freeze")
        pyproject = _make_pyproject(tmp_path)
        config = read_pyproject_config(pyproject)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=ResolutionError("no solution"),
            ),
            pytest.raises(SystemExit),
        ):
            _resolve(
                pyproject,
                config=config,
                cache_dir=None,
                offline=False,
                transport=MagicMock(),
                failure_prefix="cannot lock",
                max_concurrency=DEFAULT_MAX_CONCURRENCY,
            )
        assert gc.isenabled()

    @pytest.mark.usefixtures("restored_gc_state", "standalone_collector")
    def test_resolve_reenables_the_collector_on_failure(self, tmp_path: Path) -> None:
        """A resolve that exits on an error still leaves the collector enabled."""
        pyproject = _make_pyproject(tmp_path)
        config = read_pyproject_config(pyproject)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=ResolutionError("no solution"),
            ),
            pytest.raises(SystemExit),
        ):
            _resolve(
                pyproject,
                config=config,
                cache_dir=None,
                offline=False,
                transport=MagicMock(),
                failure_prefix="cannot lock",
                max_concurrency=DEFAULT_MAX_CONCURRENCY,
            )
        assert gc.isenabled()


class TestConsoleEntry:
    """Tests for ``console_entry``, which both entry paths reach.

    ``os._exit`` ends the process outright, so every test here patches it.
    """

    def test_exits_zero_when_main_returns(self) -> None:
        """A command that returns normally exits 0 through ``os._exit``."""
        with (
            patch("nab.cli.main") as mock_main,
            patch("nab.cli.os._exit") as mock_exit,
        ):
            console_entry()
        mock_main.assert_called_once()
        mock_exit.assert_called_once_with(0)

    def test_carries_the_exit_code_through(self) -> None:
        """``sys.exit(2)`` inside the command becomes exit status 2."""
        with (
            patch("nab.cli.main", side_effect=SystemExit(2)),
            patch("nab.cli.os._exit") as mock_exit,
        ):
            console_entry()
        mock_exit.assert_called_once_with(2)

    def test_flushes_the_streams_before_exiting(self) -> None:
        """Output written by the command is flushed, since ``os._exit`` will not."""
        flushed: list[str] = []
        with (
            patch("nab.cli.main"),
            patch.object(sys.stdout, "flush", lambda: flushed.append("out")),
            patch.object(sys.stderr, "flush", lambda: flushed.append("err")),
            patch("nab.cli.os._exit"),
        ):
            console_entry()
        assert flushed == ["out", "err"]

    def test_unflushed_output_exits_120(self) -> None:
        """A stdout flush that fails still flushes stderr and exits 120."""
        with (
            patch("nab.cli.main"),
            patch.object(sys.stdout, "flush", side_effect=OSError(28, "No space")),
            patch.object(sys.stderr, "flush") as mock_stderr_flush,
            patch("nab.cli.os._exit") as mock_exit,
        ):
            console_entry()
        mock_stderr_flush.assert_called_once()
        mock_exit.assert_called_once_with(120)

    def test_an_unflushable_stderr_also_exits_120(self) -> None:
        """A stderr flush that fails is the same loss as a stdout one."""
        with (
            patch("nab.cli.main"),
            patch.object(sys.stderr, "flush", side_effect=OSError(28, "No space")),
            patch("nab.cli.os._exit") as mock_exit,
        ):
            console_entry()
        mock_exit.assert_called_once_with(120)

    def test_a_dispatching_line_resumes_at_the_import_and_again_on_the_way_out(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A line that reaches a command runs ``resume`` at both call sites."""
        resumed: list[int] = []
        monkeypatch.setattr(
            sys, "argv", ["nab", "cache", "dir", "--cache-dir", str(tmp_path)]
        )

        with patch("nab.cli.os._exit") as mock_exit:
            console_entry(lambda: resumed.append(1))

        assert resumed == [1, 1]
        assert capsys.readouterr().out == f"{tmp_path}\n"
        mock_exit.assert_called_once_with(0)

    def test_a_line_that_never_dispatched_still_resumes_the_caller(self) -> None:
        """A page or a refusal ends before dispatch, so the resume runs here.

        ``os._exit`` follows, so this is the last chance to put back what
        the process entry paused.
        """
        resumed: list[int] = []
        with (
            patch("nab.cli.main"),
            patch("nab.cli.os._exit"),
        ):
            console_entry(lambda: resumed.append(1))

        assert resumed == [1]

    def test_a_crash_resumes_the_caller_before_it_propagates(self) -> None:
        """An exception on its way to the interpreter leaves nothing paused."""
        resumed: list[int] = []
        with (
            patch("nab.cli.main", side_effect=ValueError("boom")),
            patch("nab.cli.os._exit"),
            pytest.raises(ValueError, match="boom"),
        ):
            console_entry(lambda: resumed.append(1))

        assert resumed == [1]

    def test_a_crash_is_left_to_the_interpreter(self) -> None:
        """Only ``SystemExit`` takes the fast exit; anything else propagates."""
        with (
            patch("nab.cli.main", side_effect=ValueError("boom")),
            patch("nab.cli.os._exit") as mock_exit,
            pytest.raises(ValueError, match="boom"),
        ):
            console_entry()
        mock_exit.assert_not_called()


class TestClosedStandardStreams:
    """Tests for a run started with stdout or stderr closed.

    CPython leaves the matching ``sys`` attribute as ``None`` when the
    descriptor is closed before the process starts. ``os._exit`` ends the
    process outright, so every test here patches it.
    """

    def test_lost_diagnostics_only_affect_the_current_call(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(sys, "stderr", None)
        with pytest.raises(SystemExit) as error:
            main(["unknown-command"])
        assert error.value.code == 120
        assert sys.stderr is None

        main(["--version"])
        assert capsys.readouterr().out == f"nab {nab_version.__version__}\n"
        assert sys.stderr is None

    @pytest.mark.parametrize("detached", [False, True], ids=["closed", "detached"])
    def test_run_with_an_unavailable_stdout_returns_write_failure(
        self, monkeypatch: pytest.MonkeyPatch, *, detached: bool
    ) -> None:
        stream = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        if detached:
            stream.detach().close()
        else:
            stream.close()
        monkeypatch.setattr(sys, "stdout", stream)
        assert run(("--help",)) == 120
        assert sys.stdout is stream

    def test_empty_write_to_missing_stderr_keeps_success(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "stderr", None)

        def empty_write() -> None:
            sys.stderr.write("")

        assert run(("cache", "dir", "--cache-dir", str(tmp_path)), empty_write) == 0
        assert sys.stderr is None

    def test_redirected_stderr_is_restored_after_an_exception(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "stderr", None)

        def interrupted() -> None:
            raise RuntimeError("callback failed")

        with pytest.raises(RuntimeError, match="callback failed"):
            run(("cache", "dir", "--cache-dir", str(tmp_path)), interrupted)
        assert sys.stderr is None

    def test_closed_stdout_exits_120(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``--version`` with no stdout exits 120 instead of crashing."""
        monkeypatch.setattr(sys, "argv", ["nab", "--version"])
        monkeypatch.setattr(sys, "stdout", None)
        with patch("nab.cli.os._exit") as mock_exit:
            console_entry()
        mock_exit.assert_called_once_with(120)

    def test_an_unwritten_closed_stream_exits_zero(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--version`` writes no diagnostics, so a closed stderr loses nothing."""
        monkeypatch.setattr(sys, "argv", ["nab", "--version"])
        monkeypatch.setattr(sys, "stderr", None)
        with patch("nab.cli.os._exit") as mock_exit:
            console_entry()
        mock_exit.assert_called_once_with(0)

    def test_closed_stderr_keeps_the_lockfile(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The lock still lands; only the run summary has nowhere to go."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        monkeypatch.setattr(
            sys, "argv", ["nab", "lock", str(pyproject), "--output", str(out)]
        )
        monkeypatch.setattr(sys, "stderr", None)
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ),
            patch("nab.cli.os._exit") as mock_exit,
        ):
            console_entry()
        assert 'name = "foo"' in out.read_text()
        mock_exit.assert_called_once_with(120)

    def test_closed_stderr_before_the_printer_exists(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A bad ``--color`` value is reported before the printer is built."""
        monkeypatch.setattr(sys, "argv", ["nab", "--color", "rainbow", "lock"])
        monkeypatch.setattr(sys, "stderr", None)
        with patch("nab.cli.os._exit") as mock_exit:
            console_entry()
        mock_exit.assert_called_once_with(120)

    def test_both_streams_closed_exits_120(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Losing both streams still exits 120."""
        monkeypatch.setattr(sys, "argv", ["nab", "--color", "rainbow", "lock"])
        monkeypatch.setattr(sys, "stdout", None)
        monkeypatch.setattr(sys, "stderr", None)
        with patch("nab.cli.os._exit") as mock_exit:
            console_entry()
        mock_exit.assert_called_once_with(120)

    @pytest.mark.usefixtures("restored_gc_state", "stubbed_gc_freeze")
    def test_python_dash_m_exits_120(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``python -m nab`` exits 120 rather than returning normally."""
        monkeypatch.setattr(sys, "argv", ["nab", "--version"])
        monkeypatch.setattr(sys, "stdout", None)
        with patch("nab.cli.os._exit") as mock_exit:
            runpy.run_module("nab", run_name="__main__")
        mock_exit.assert_called_once_with(120)

    @pytest.mark.usefixtures("restored_gc_state", "stubbed_gc_freeze")
    def test_python_dash_m_reports_a_loss_over_the_command_status(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A failing command whose error had nowhere to go exits 120, not 2."""
        monkeypatch.setattr(sys, "argv", ["nab", "--color", "rainbow", "lock"])
        monkeypatch.setattr(sys, "stderr", None)
        with patch("nab.cli.os._exit") as mock_exit:
            runpy.run_module("nab", run_name="__main__")
        mock_exit.assert_called_once_with(120)

    @pytest.mark.usefixtures("restored_gc_state", "stubbed_gc_freeze")
    def test_python_dash_m_with_open_streams_keeps_its_status(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A run that loses no output keeps its own exit status."""
        monkeypatch.setattr(sys, "argv", ["nab", "--color", "rainbow", "lock"])
        with patch("nab.cli.os._exit") as mock_exit:
            runpy.run_module("nab", run_name="__main__")
        mock_exit.assert_called_once_with(2)


class TestSystemExitStatus:
    """Tests for mapping a ``SystemExit`` code to a process status."""

    def test_text_exit_without_stderr_reports_lost_output(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "stderr", None)
        assert _system_exit_status("boom") == 120

    def test_text_exit_with_unencodable_stderr_reports_lost_output(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stream = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
        monkeypatch.setattr(sys, "stderr", stream)
        assert _system_exit_status("café") == 120

    def test_bare_exit_is_zero(self) -> None:
        """``sys.exit()`` raises ``SystemExit(None)``, which means success."""
        assert _system_exit_status(None) == 0

    def test_integer_passes_through(self) -> None:
        """``sys.exit(3)`` becomes exit status 3."""
        assert _system_exit_status(3) == 3

    def test_message_prints_and_exits_one(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``os._exit`` skips the handling CPython gives a string code."""
        assert _system_exit_status("boom") == 1
        assert capsys.readouterr().err == "boom\n"


class _TtyStderr(io.StringIO):
    """A stderr stand-in that claims to be a terminal, so progress is allowed."""

    def isatty(self) -> bool:
        return True


class TestMainWiresOutputOptions:
    """main() turns the parsed global output flags into the run's output state.

    test_output.py covers the flags and the ``NAB_*`` variables on their own.
    These run the real entry point, so which parsed option reaches the printer
    and the log handler is pinned too.
    """

    def _run_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *flags: str
    ) -> tuple[Printer, _TtyStderr]:
        """Run ``main()`` over a stubbed lock; return its printer and stderr."""
        pyproject = _make_pyproject(tmp_path)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "nab",
                *flags,
                "lock",
                str(pyproject),
                "--output",
                str(tmp_path / "pylock.toml"),
            ],
        )

        stderr = _TtyStderr()
        monkeypatch.setattr(sys, "stderr", stderr)

        printers: list[Printer] = []

        def resolve(*_args: object, **_kwargs: object) -> ResolveResult:
            printers.append(nab_output.printer())
            logger = logging.getLogger("nab_project")
            logger.debug("engine debug")
            logger.info("engine detail")
            logger.warning("engine note")
            return _stub_resolve_result(pins={})

        with (
            patch("nab._resolve.resolve_for_targets", side_effect=resolve),
            patch("nab._lock.write_lock"),
        ):
            main()

        (printer,) = printers
        return printer, stderr

    def test_default_run_reports_the_written_lockfile(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With no flags the run summary reaches stderr at the normal level."""
        printer, stderr = self._run_lock(tmp_path, monkeypatch)
        assert printer.verbosity is Verbosity.NORMAL
        assert "Wrote" in stderr.getvalue()

    def test_quiet_drops_the_run_summary(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``-q`` puts the printer below the level ``done()`` writes at."""
        printer, stderr = self._run_lock(tmp_path, monkeypatch, "-q")
        assert printer.verbosity is Verbosity.QUIET
        assert "Wrote" not in stderr.getvalue()

    def test_default_run_keeps_the_engine_at_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without ``-v`` an engine INFO record is dropped and a WARNING shows."""
        _printer, stderr = self._run_lock(tmp_path, monkeypatch)
        assert "engine detail" not in stderr.getvalue()
        assert "warning: engine note" in stderr.getvalue()

    def test_debug_verbosity_lowers_the_engine_log_level(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``-vv`` reaches both the log handler and printer."""
        printer, stderr = self._run_lock(tmp_path, monkeypatch, "-vv")
        assert printer.verbosity is Verbosity.DEBUG
        assert "engine debug" in stderr.getvalue()

    def test_color_always_paints_the_run_summary(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--color always`` reaches the printer and overrides ``NO_COLOR``."""
        printer, stderr = self._run_lock(tmp_path, monkeypatch, "--color", "always")
        assert printer.color_enabled is True
        assert f"{GREEN}Wrote{RESET}" in stderr.getvalue()

    def test_color_always_reaches_the_log_handler(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The handler is installed with the printer's colour decision."""
        _printer, stderr = self._run_lock(tmp_path, monkeypatch, "--color", "always")
        assert f"{YELLOW}warning:{RESET} engine note" in stderr.getvalue()

    def test_log_records_stay_plain_with_color_off(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With colour off the handler emits a plain ``warning:`` token."""
        _printer, stderr = self._run_lock(tmp_path, monkeypatch)
        assert "warning: engine note" in stderr.getvalue()
        assert "\033[" not in stderr.getvalue()

    def test_no_color_leaves_the_run_summary_plain(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--no-color`` is the only token that reaches the ``no_color`` dest.

        ``FORCE_COLOR`` alone would paint the summary, so the flag is what
        the assertion turns on rather than the conftest's ``NO_COLOR``.
        """
        monkeypatch.delenv("NO_COLOR")
        monkeypatch.setenv("FORCE_COLOR", "1")
        printer, stderr = self._run_lock(tmp_path, monkeypatch, "--no-color")
        assert printer.color_enabled is False
        assert "\033[" not in stderr.getvalue()

    def test_progress_allowed_on_a_terminal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A normal-level run against a tty stderr allows the progress line."""
        printer, _stderr = self._run_lock(tmp_path, monkeypatch)
        assert printer.progress_allowed is True

    def test_no_progress_flag_blocks_progress(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--no-progress`` reaches the printer's progress condition."""
        printer, _stderr = self._run_lock(tmp_path, monkeypatch, "--no-progress")
        assert printer.progress_allowed is False

    def test_env_verbosity_reaches_the_printer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``NAB_VERBOSITY`` applies, so ``main`` reads the real environment."""
        monkeypatch.setenv("NAB_VERBOSITY", "debug")
        printer, stderr = self._run_lock(tmp_path, monkeypatch)
        assert printer.verbosity is Verbosity.DEBUG
        assert "engine debug" in stderr.getvalue()

    def test_env_no_progress_blocks_progress(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``NAB_NO_PROGRESS`` blocks the progress line without a flag."""
        monkeypatch.setenv("NAB_NO_PROGRESS", "1")
        printer, _stderr = self._run_lock(tmp_path, monkeypatch)
        assert printer.progress_allowed is False


class TestProgressReachesTheResolve:
    """``nab lock`` and ``nab download`` hand the resolve a progress reporter.

    test_output.py covers the reporter and the flags that decide whether it
    draws; nab-project's TestProgressReporting covers the sink
    ``resolve_for_targets`` threads to the coordinator. These run the real
    entry point against a terminal stderr, so the hand-off between the two is
    pinned as well.
    """

    def _run_main(
        self,
        monkeypatch: pytest.MonkeyPatch,
        argv: list[str],
        command_patch: AbstractContextManager[object],
    ) -> tuple[list[ProgressReporter | None], str]:
        """Run ``main()`` over ``argv`` with stderr a terminal.

        Returns the reporters the resolve was handed, ``None`` for a command
        that passed none, and everything the run wrote to stderr.
        """
        received: list[ProgressReporter | None] = []

        def resolve(
            *_args: object,
            progress: ProgressReporter | None = None,
            **_kwargs: object,
        ) -> ResolveResult:
            """Stand in for ``resolve_for_targets``, driving the reporter.

            One fetch is enough: repaints are throttled, so a second would
            not reach stderr.
            """
            received.append(progress)
            if progress is not None:
                progress.on_fetch()
            return _stub_resolve_result(pins={})

        monkeypatch.setattr(sys, "argv", argv)
        stderr = _TtyStderr()
        monkeypatch.setattr(sys, "stderr", stderr)

        with (
            patch("nab._resolve.resolve_for_targets", side_effect=resolve),
            command_patch,
        ):
            main()

        return received, stderr.getvalue()

    def test_lock_reporter_draws_the_resolve_line(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``nab lock`` paints the live resolve line on a terminal stderr."""
        pyproject = _make_pyproject(tmp_path)
        received, stderr = self._run_main(
            monkeypatch,
            ["nab", "lock", str(pyproject), "--output", str(tmp_path / "pylock.toml")],
            patch("nab._lock.write_lock"),
        )

        assert len(received) == 1
        assert isinstance(received[0], ProgressReporter)

        assert "Resolving... 1 fetched, 0 pinned" in stderr

    def test_download_reporter_draws_the_resolve_line(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``nab download`` paints the same live line while it resolves."""
        pyproject = _make_pyproject(tmp_path)
        received, stderr = self._run_main(
            monkeypatch,
            ["nab", "download", str(pyproject), "--output", str(tmp_path / "vendor")],
            patch(
                "nab._download.download_lock",
                return_value=DownloadResult(written=(), skipped=()),
            ),
        )

        assert len(received) == 1
        assert isinstance(received[0], ProgressReporter)

        assert "Resolving... 1 fetched, 0 pinned" in stderr

    def test_no_progress_keeps_lock_from_drawing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--no-progress`` reaches the reporter ``nab lock`` hands over."""
        pyproject = _make_pyproject(tmp_path)
        received, stderr = self._run_main(
            monkeypatch,
            [
                "nab",
                "--no-progress",
                "lock",
                str(pyproject),
                "--output",
                str(tmp_path / "pylock.toml"),
            ],
            patch("nab._lock.write_lock"),
        )

        assert isinstance(received[0], ProgressReporter)
        assert "Resolving..." not in stderr

    def test_no_progress_keeps_download_from_drawing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--no-progress`` reaches the reporter ``nab download`` hands over."""
        pyproject = _make_pyproject(tmp_path)
        received, stderr = self._run_main(
            monkeypatch,
            [
                "nab",
                "--no-progress",
                "download",
                str(pyproject),
                "--output",
                str(tmp_path / "vendor"),
            ],
            patch(
                "nab._download.download_lock",
                return_value=DownloadResult(written=(), skipped=()),
            ),
        )

        assert isinstance(received[0], ProgressReporter)
        assert "Resolving..." not in stderr

    def test_line_is_wiped_when_the_resolve_ends(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The live line is cleared, not left on the terminal.

        ``--output -`` sends the lock to stdout, so the wipe is the last
        thing written to stderr.
        """
        pyproject = _make_pyproject(tmp_path)
        _received, stderr = self._run_main(
            monkeypatch,
            ["nab", "lock", str(pyproject), "--output", "-"],
            patch("nab._lock.write_lock", return_value=""),
        )

        assert "Resolving... 1 fetched, 0 pinned" in stderr
        assert stderr.endswith("\r\033[K")


class TestMakeTransport:
    """Each HttpBackend value resolves to its corresponding transport class."""

    @pytest.mark.parametrize("command", ["lock", "download"])
    def test_cli_reports_transport_initialization_failure(
        self,
        command: str,
        hermetic_roots: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A malformed proxy fails cleanly; absent and valid proxies build clients."""
        pyproject = _make_pyproject(
            hermetic_roots,
            '[project]\nname = "root"\nversion = "0"\ndependencies = []\n',
        )
        for name in tuple(os.environ):
            if name.lower().endswith("_proxy"):
                monkeypatch.delenv(name)

        output = hermetic_roots / ("pylock.toml" if command == "lock" else "wheels")
        arguments = (
            command,
            str(pyproject),
            "--offline",
            "--no-cache",
            "--no-workspace-discovery",
            "--http-backend",
            "httpx",
            "--output",
            str(output),
        )
        for proxy in (None, "http://proxy.example:8080"):
            if proxy is not None:
                monkeypatch.setenv("HTTPS_PROXY", proxy)
            transport = _make_transport("httpx")
            asyncio.run(transport.aclose())
        assert capsys.readouterr().err == ""

        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:wrong")
        assert run(arguments) == 1

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "cannot initialize httpx transport" in captured.err
        assert "Invalid port: 'wrong'" in captured.err
        assert "Traceback" not in captured.err

    @pytest.mark.parametrize(
        ("backend", "transport_type"),
        [("httpx", HttpxAsyncTransport), ("httpx2", Httpx2AsyncTransport)],
    )
    def test_optional_backend(
        self,
        backend: str,
        transport_type: type[HttpxAsyncTransport | Httpx2AsyncTransport],
    ) -> None:
        transport = _make_transport(backend)
        try:
            assert isinstance(transport, transport_type)
        finally:
            asyncio.run(transport.aclose())

    def test_urllib3(self) -> None:
        """``"urllib3"`` resolves to :class:`Urllib3AsyncTransport`."""
        transport = _make_transport("urllib3")
        try:
            assert isinstance(transport, Urllib3AsyncTransport)
        finally:
            asyncio.run(transport.aclose())

    @pytest.mark.parametrize("backend", ["httpx", "httpx2"])
    def test_optional_backend_absent_exits_before_initialization(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        backend: str,
    ) -> None:
        monkeypatch.setitem(sys.modules, backend, None)
        with pytest.raises(SystemExit) as info:
            _make_transport(backend)

        assert info.value.code == 1
        assert f"{backend} is not installed" in capsys.readouterr().err

    @pytest.mark.parametrize("backend", ["httpx", "httpx2"])
    def test_optional_transport_import_failure_names_the_cause(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        backend: str,
    ) -> None:
        """A broken adapter reports the original import error."""
        original_import = builtins.__import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name == f"nab_index.{backend}_async_transport":
                raise ImportError("incompatible dependency")
            return original_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)
        with pytest.raises(SystemExit) as info:
            _make_transport(backend)
        assert info.value.code == 1
        assert f"cannot initialize {backend} transport: incompatible dependency" in (
            capsys.readouterr().err
        )

    @pytest.mark.parametrize("backend", ["httpx", "httpx2"])
    def test_optional_backend_without_h2_exits_with_hint(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        backend: str,
    ) -> None:
        """An optional backend installed without ``h2`` exits with a hint."""
        monkeypatch.setitem(sys.modules, "h2", None)
        with pytest.raises(SystemExit) as info:
            _make_transport(backend)

        assert info.value.code == 1

        err = capsys.readouterr().err

        assert f"nab[{backend}]" in err
        assert "HTTP/2" in err
        assert f"{backend} is not installed" not in err


class _RecordingTransport:
    """Transport that records every request it is asked for and every close."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, str] | None]] = []
        self.closes = 0

    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> tuple[str, dict[str, str] | None]:
        self.requests.append((url, headers))
        return self.requests[-1]

    async def aclose(self) -> None:
        self.closes += 1


_OFFLINE_LOCK_PROBE = """
import sys
import sysconfig

from nab.cli import main

sys.argv = ["nab", "lock", sys.argv[1], "--offline", "--no-cache", "--output", "-"]
try:
    main()
except SystemExit as exc:
    assert not exc.code, f"the lock exited {exc.code}"

roots = {name.partition(".")[0] for name in sys.modules}
leaked = sorted(roots & {"truststore", "urllib3"})
assert not leaked, f"an offline lock loaded {leaked}"
"""


class TestResolveTransportCleanup:
    """Command-owned clients close even when preparation refuses the project."""

    @pytest.mark.parametrize("command", ["lock", "download"])
    @pytest.mark.parametrize(
        ("requirements", "selection", "diagnostic"),
        [
            ('["demo =>1"]', (), "invalid requirement in [project].dependencies"),
            ("[]", ("--groups", "typo"), "Dependency group 'typo' not found"),
        ],
        ids=["invalid-requirement", "unknown-group"],
    )
    def test_preparation_failure_closes_client(
        self,
        hermetic_roots: Path,
        capsys: pytest.CaptureFixture[str],
        command: str,
        requirements: str,
        selection: tuple[str, ...],
        diagnostic: str,
    ) -> None:
        pyproject = _make_pyproject(
            hermetic_roots,
            '[project]\nname = "demo"\nversion = "1.0"\n'
            f"dependencies = {requirements}\n[dependency-groups]\ndev = []\n",
        )
        transport = HttpxAsyncTransport(http2=False)
        factory = (
            "nab._resolve._make_transport"
            if command == "lock"
            else "nab._download._make_transport"
        )
        try:
            with (
                patch(factory, return_value=transport) as make,
                patch.object(transport, "get") as get,
                patch.object(transport, "aclose", wraps=transport.aclose) as close,
                patch(
                    "nab_project.resolve.FetchCoordinator", wraps=FetchCoordinator
                ) as coordinator,
            ):
                status = run(
                    (
                        command,
                        str(pyproject),
                        "--offline",
                        "--no-cache",
                        "--http-backend",
                        "httpx",
                        *selection,
                    )
                )

                assert status == 1
                captured = capsys.readouterr()
                assert captured.out == ""
                assert diagnostic in captured.err
                assert "Traceback" not in captured.err

                make.assert_called_once_with("httpx")
                coordinator.assert_not_called()
                get.assert_not_awaited()
                close.assert_awaited_once_with()
                assert transport._client.is_closed
        finally:
            asyncio.run(transport.aclose())

    @pytest.mark.parametrize(
        "fetch_fails", [False, True], ids=["success", "fetch-failure"]
    )
    def test_coordinator_keeps_cleanup_on_its_loop(
        self,
        hermetic_roots: Path,
        capsys: pytest.CaptureFixture[str],
        fetch_fails: bool,
    ) -> None:
        requirements = '["demo"]' if fetch_fails else "[]"
        pyproject = _make_pyproject(
            hermetic_roots,
            '[project]\nname = "root"\nversion = "1.0"\n'
            f"dependencies = {requirements}\n",
        )
        transport = HttpxAsyncTransport(http2=False)
        original_close = transport.aclose
        close_loops: list[asyncio.AbstractEventLoop] = []
        request_loops: list[asyncio.AbstractEventLoop] = []

        async def fail_get(url: str, *, headers: dict[str, str] | None = None) -> None:
            request_loops.append(asyncio.get_running_loop())
            raise HttpError("request failed")

        async def close_client() -> None:
            close_loops.append(asyncio.get_running_loop())
            await original_close()

        try:
            with (
                patch("nab._resolve._make_transport", return_value=transport),
                patch.object(transport, "get", side_effect=fail_get) as get,
                patch.object(transport, "aclose", side_effect=close_client),
                patch(
                    "nab_project.resolve.FetchCoordinator", wraps=FetchCoordinator
                ) as coordinator,
            ):
                status = run(
                    (
                        "lock",
                        str(pyproject),
                        "--no-cache",
                        "--http-backend",
                        "httpx",
                        "--output",
                        str(hermetic_roots / "pylock.toml"),
                    )
                )

                assert status == int(fetch_fails)
                if fetch_fails:
                    assert "request failed" in capsys.readouterr().err
                    get.assert_awaited_once()
                    assert request_loops == [close_loops[0]]
                else:
                    get.assert_not_awaited()
                    assert (hermetic_roots / "pylock.toml").is_file()

                coordinator.assert_called_once()
                assert close_loops
                assert len(set(close_loops)) == 1
                assert close_loops[0].is_closed()
                assert transport._client.is_closed
        finally:
            asyncio.run(original_close())


class TestResolveTransport:
    """Which transport a resolve is handed, and when it is built."""

    def test_default_resolve_defers_transport_creation(self) -> None:
        with patch("nab._resolve._make_urllib3_transport") as make:
            transport = _make_resolve_transport("urllib3")
            asyncio.run(transport.aclose())

        make.assert_not_called()

    def test_unused_default_transport_closes_without_a_loop(self) -> None:
        with patch("nab._resolve._make_urllib3_transport") as make:
            transport = _make_resolve_transport("urllib3")
            assert isinstance(transport, IdleClosableTransport)
            assert transport.close_without_loop()
        make.assert_not_called()

    def test_active_default_transport_needs_async_close(self) -> None:
        inner = _RecordingTransport()
        with patch("nab._resolve._make_urllib3_transport", return_value=inner):
            transport = _make_resolve_transport("urllib3")
            assert isinstance(transport, IdleClosableTransport)
            asyncio.run(transport.get("https://example.invalid/"))
            assert not transport.close_without_loop()
            assert inner.closes == 0
            asyncio.run(transport.aclose())

        assert inner.closes == 1

    def test_offline_httpx_resolve_gets_it_up_front_too(self) -> None:
        """Only urllib3 defers; httpx is built while the CLI can still exit."""
        with patch("nab._resolve._make_transport") as make:
            transport = _make_resolve_transport("httpx")

        assert transport is make.return_value

        make.assert_called_once_with("httpx")

    def test_offline_lock_without_httpx_exits_with_the_hint(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """An offline lock on a urllib3-only install still names the extra."""
        pyproject = _make_pyproject(
            tmp_path, '[project]\nname = "root"\nversion = "0"\ndependencies = []\n'
        )
        monkeypatch.setitem(sys.modules, "httpx", None)

        with pytest.raises(SystemExit) as info:
            lock(
                pyproject,
                output=tmp_path / "pylock.toml",
                offline=True,
                http_backend="httpx",
                cache=False,
            )

        assert info.value.code == 1
        assert "httpx is not installed" in capsys.readouterr().err

    def test_offline_lock_builds_no_transport(self, tmp_path: Path) -> None:
        """An offline lock resolves without building a urllib3 transport."""
        pyproject = _make_pyproject(
            tmp_path, '[project]\nname = "root"\nversion = "0"\ndependencies = []\n'
        )
        with patch("nab._resolve._make_urllib3_transport") as make:
            lock(pyproject, output=tmp_path / "pylock.toml", offline=True, cache=False)

        make.assert_not_called()

    def test_first_request_builds_one_transport_and_forwards(self) -> None:
        """A deferred transport builds its inner one once, on the first get."""
        inner = _RecordingTransport()
        with patch("nab._resolve._make_urllib3_transport", return_value=inner) as make:
            transport = _make_resolve_transport("urllib3")
            make.assert_not_called()

            async def fetch_twice() -> None:
                await transport.get("https://example.invalid/a")
                await transport.get(
                    "https://example.invalid/b", headers={"Accept": "x"}
                )

            asyncio.run(fetch_twice())

        make.assert_called_once_with()

        assert inner.requests == [
            ("https://example.invalid/a", None),
            ("https://example.invalid/b", {"Accept": "x"}),
        ]

    def test_close_closes_the_transport_it_built(self) -> None:
        """Closing a deferred transport that fetched closes the inner one."""
        inner = _RecordingTransport()
        with patch("nab._resolve._make_urllib3_transport", return_value=inner):
            transport = _make_resolve_transport("urllib3")

            async def fetch_then_close() -> None:
                await transport.get("https://example.invalid/a")
                await transport.aclose()

            asyncio.run(fetch_then_close())

        assert inner.closes == 1

    def test_close_without_a_request_builds_nothing(self) -> None:
        """Closing a deferred transport that never fetched builds nothing."""
        with patch("nab._resolve._make_urllib3_transport") as make:
            transport = _make_resolve_transport("urllib3")
            asyncio.run(transport.aclose())

        make.assert_not_called()

    def test_an_offline_lock_leaves_urllib3_unimported(self, tmp_path: Path) -> None:
        """urllib3 and truststore stay unimported across a whole offline lock."""
        pyproject = _make_pyproject(
            tmp_path, '[project]\nname = "root"\nversion = "0"\ndependencies = []\n'
        )
        subprocess.run(  # noqa: S603 - the probe is this file's own source
            [sys.executable, "-c", _OFFLINE_LOCK_PROBE, str(pyproject)],
            check=True,
            env={**os.environ, "XDG_CONFIG_HOME": str(tmp_path / "config")},
        )


_PACKAGE_ENTRY_STATEMENTS = (
    "import nab.cli",
    "import nab._run",
    "import nab._resolve",
    "import nab._config_cmd",
    "from nab._lock import lock",
    "from nab._download import download",
)


class TestPackageEntryStatements:
    """Each of these imports works in an interpreter holding no nab module."""

    @pytest.mark.parametrize("statement", _PACKAGE_ENTRY_STATEMENTS)
    def test_entry_statement_runs_in_a_fresh_interpreter(self, statement: str) -> None:
        """Each statement is the first thing its interpreter does.

        The suite itself always enters through ``nab.cli``, since
        ``conftest`` imports it before any test runs, so no test reaches
        these modules in the order a caller of one of them would.
        """
        probe = subprocess.run(  # noqa: S603 - the probe is this file's own source
            [sys.executable, "-c", statement],
            capture_output=True,
            text=True,
            check=False,
        )

        assert probe.returncode == 0, probe.stderr


class TestDownloadCommand:
    """Tests for the download subcommand."""

    @pytest.mark.parametrize("output_path", ["-", "./-"])
    def test_cli_dash_output_is_a_directory(
        self,
        hermetic_roots: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        output_path: str,
    ) -> None:
        monkeypatch.chdir(hermetic_roots)
        _make_pyproject(hermetic_roots, '[project]\nname="app"\nversion="1.0"\n')

        with patch(
            "nab_project.resolve.FetchCoordinator",
            return_value=contextlib.nullcontext(make_coordinator([])),
        ):
            _cli("download", "--offline", "--no-cache", "--output", output_path)

        assert (hermetic_roots / "-").is_dir()
        assert capsys.readouterr().out == ""

    def test_invokes_download_lock(self, tmp_path: Path) -> None:
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "vendor"
        download_result = DownloadResult(written=(out / "x.whl",), skipped=())
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ),
            patch(
                "nab._download.download_lock", return_value=download_result
            ) as mock_dl,
        ):
            download(pyproject, output=out)
        mock_dl.assert_called_once()

    @pytest.mark.parametrize("offline", [True, False])
    def test_threads_offline_into_the_artefact_fetch(
        self, tmp_path: Path, offline: bool
    ) -> None:
        """``--offline`` reaches both resolution and download."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "vendor"
        download_result = DownloadResult(written=(), skipped=())
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ),
            patch(
                "nab._download.download_lock", return_value=download_result
            ) as mock_dl,
        ):
            download(pyproject, output=out, offline=offline)
        assert mock_dl.call_args.kwargs["offline"] is offline

    def test_http_backend_reaches_both_transports(self, tmp_path: Path) -> None:
        """``--http-backend`` reaches both resolution and download."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "vendor"
        download_result = DownloadResult(written=(), skipped=())

        resolve_transport = MagicMock(name="resolve_transport")
        fetch_transport = MagicMock(name="fetch_transport")

        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ) as mock_resolve,
            patch(
                "nab._download.download_lock", return_value=download_result
            ) as mock_dl,
            patch(
                "nab._download._make_transport",
                side_effect=[resolve_transport, fetch_transport],
            ) as mock_transport,
        ):
            download(pyproject, output=out, http_backend="httpx")

        backends = [call.args[0] for call in mock_transport.call_args_list]
        assert backends == ["httpx", "httpx"]

        assert mock_resolve.call_args.args[1] is resolve_transport
        assert mock_dl.call_args.args[1] is fetch_transport

    @pytest.mark.parametrize("cap", [1, 2])
    def test_max_concurrency_flag_caps_parallel_fetches(
        self, tmp_path: Path, cap: int
    ) -> None:
        """``--max-concurrency N`` holds the download to N fetches at a time."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "vendor"
        result, payloads = _fetchable_resolve_result(4)
        transport = _ConcurrencyProbeTransport(payloads)

        with (
            patch("nab._resolve.resolve_for_targets", return_value=result),
            patch("nab._download._make_transport", return_value=transport),
        ):
            download(pyproject, output=out, max_concurrency=cap)

        assert transport.peak == cap
        assert len(list(out.iterdir())) == len(payloads)

    def test_env_max_concurrency_caps_parallel_fetches(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``NAB_MAX_CONCURRENCY`` caps the download the way the flag does."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "vendor"
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        monkeypatch.setenv("NAB_MAX_CONCURRENCY", "2")

        result, payloads = _fetchable_resolve_result(4)
        transport = _ConcurrencyProbeTransport(payloads)
        with (
            patch("nab._resolve.resolve_for_targets", return_value=result),
            patch("nab._download._make_transport", return_value=transport),
        ):
            download(pyproject, output=out)

        assert transport.peak == 2

    def test_summary_counts_swap_on_a_second_download(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A second download into the same directory swaps the two counts."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "vendor"
        result, payloads = _fetchable_resolve_result(3)

        def run() -> str:
            """Download into ``out`` and return what the run wrote to stderr."""
            with (
                patch("nab._resolve.resolve_for_targets", return_value=result),
                patch(
                    "nab._download._make_transport",
                    return_value=_ConcurrencyProbeTransport(payloads),
                ),
            ):
                download(pyproject, output=out)
            return capsys.readouterr().err

        first = run()
        second = run()

        assert first.splitlines() == [
            f"Downloaded 3 files, 0 already present, into {out}"
        ]
        assert second.splitlines() == [
            f"Downloaded 0 files, 3 already present, into {out}"
        ]

    def test_default_cache_dir_roots_the_index_cache(
        self, hermetic_roots: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With no cache directory configured, the download uses the default root."""
        default_root = tmp_path / "xdg"
        monkeypatch.setenv("XDG_CACHE_HOME", str(default_root))
        pyproject = _make_pyproject(hermetic_roots)

        transport = _SidecarTransport(_foo_index_bodies())
        with patch("nab._download._make_transport", return_value=transport):
            download(pyproject, output=tmp_path / "vendor")

        assert _cached_listings(default_root / "nab") == ["foo"]

    def test_cache_dir_flag_roots_the_index_cache(
        self, hermetic_roots: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--cache-dir`` roots the download's index cache."""
        default_root = tmp_path / "xdg"
        cache = tmp_path / "flagged"
        monkeypatch.setenv("XDG_CACHE_HOME", str(default_root))
        pyproject = _make_pyproject(hermetic_roots)

        transport = _SidecarTransport(_foo_index_bodies())
        with patch("nab._download._make_transport", return_value=transport):
            download(pyproject, output=tmp_path / "vendor", cache_dir=cache)

        assert _cached_listings(cache) == ["foo"]
        assert not default_root.exists()

    def test_env_cache_dir_roots_the_index_cache(
        self, hermetic_roots: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``NAB_CACHE_DIR`` roots the download's cache the way the flag does."""
        default_root = tmp_path / "xdg"
        cache = tmp_path / "env-declared"
        monkeypatch.setenv("XDG_CACHE_HOME", str(default_root))
        monkeypatch.setenv("NAB_CACHE_DIR", str(cache))
        pyproject = _make_pyproject(hermetic_roots)

        transport = _SidecarTransport(_foo_index_bodies())
        with patch("nab._download._make_transport", return_value=transport):
            download(pyproject, output=tmp_path / "vendor")

        assert _cached_listings(cache) == ["foo"]
        assert not default_root.exists()

    def test_no_cache_flag_leaves_the_index_uncached(
        self, hermetic_roots: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--no-cache`` beats ``--cache-dir``, so the download caches nothing."""
        default_root = tmp_path / "xdg"
        cache = tmp_path / "flagged"
        monkeypatch.setenv("XDG_CACHE_HOME", str(default_root))
        pyproject = _make_pyproject(hermetic_roots)

        transport = _SidecarTransport(_foo_index_bodies())
        with patch("nab._download._make_transport", return_value=transport):
            download(
                pyproject, output=tmp_path / "vendor", cache_dir=cache, cache=False
            )

        assert _cached_listings(cache) == []
        assert not default_root.exists()

    def test_project_override_uses_download_wording(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A CLI PROJECT override on ``nab download`` uses the no-lock wording."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "vendor"
        download_result = DownloadResult(written=(out / "x.whl",), skipped=())
        monkeypatch.setattr(
            "nab._run.config_search_roots",
            lambda p: SourceRoots(project_dir=p.parent, pyproject=p),
        )
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ),
            patch("nab._download.download_lock", return_value=download_result),
        ):
            download(pyproject, output=out, project_resolution="lowest")
        err = capsys.readouterr().err
        assert "the values below reflect that override" in err
        assert "the lock they produce" not in err
        assert "--project-resolution -> lowest" in err

    def test_local_source_naming_another_project_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A local source whose tree is a different project exits 1, not a traceback."""
        pyproject = _make_pyproject(
            tmp_path, _mismatched_local_source_project(tmp_path)
        )
        with pytest.raises(SystemExit, match="1"):
            download(pyproject, offline=True, output=tmp_path / "vendor", cache=False)
        err = capsys.readouterr().err
        assert err.splitlines() == [
            _source_name_mismatch_message(tmp_path, "cannot download")
        ]

    def test_universal_mode_downloads_all_tuples(self, tmp_path: Path) -> None:
        """Universal mode re-resolves the matrix and downloads the union."""
        pyproject = _universal_pyproject(tmp_path)
        out = tmp_path / "vendor"
        download_result = DownloadResult(written=(out / "foo.whl",), skipped=())
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_multi_tuple_universal_result(),
            ),
            patch(
                "nab._download.download_lock", return_value=download_result
            ) as mock_dl,
        ):
            download(pyproject, output=out)
        lock_input = mock_dl.call_args.args[0]
        assert set(lock_input.targets) == {
            "py311-linux_x86_64",
            "py312-linux_x86_64",
        }

    def test_universal_config_error_during_resolve_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A ConfigError from the universal download path exits 1."""
        pyproject = _universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=ConfigError(
                    "exactly one of [extra 'cpu', extra 'gpu'] must be selected"
                ),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            download(pyproject)
        err = capsys.readouterr().err
        assert "exactly one of [extra 'cpu', extra 'gpu'] must be selected" in err
        assert "exactly one" in err

    @pytest.mark.parametrize("bad", [0, -1])
    def test_non_positive_max_concurrency_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], bad: int
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            download(pyproject, max_concurrency=bad)
        assert "--max-concurrency must be at least 1" in capsys.readouterr().err

    def test_resolution_error_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=ResolutionError("conflict"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            download(pyproject)
        assert "resolution failed" in capsys.readouterr().err

    def test_missing_extra_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A root extra the package does not declare exits 1, not a traceback."""
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=MissingExtraError(
                    "foo==1.0 does not provide extra 'nonexistent'"
                ),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            download(pyproject)
        err = capsys.readouterr().err
        assert "does not provide extra 'nonexistent'" in err
        assert "Traceback" not in err

    def test_missing_project_table_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path, "[build-system]\nrequires = []\n")
        with pytest.raises(SystemExit, match="1"):
            download(pyproject, offline=True, cache=False)
        assert "has no [project] table" in capsys.readouterr().err

    def test_missing_hash_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=MissingHashError("no hash"),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            download(pyproject)
        assert "cannot download" in capsys.readouterr().err

    def test_download_error_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = _make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ),
            patch(
                "nab._download.download_lock", side_effect=DownloadError("sha mismatch")
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            download(pyproject)
        assert "download failed" in capsys.readouterr().err

    def test_output_is_existing_file_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """--output colliding with a file exits 1 without a traceback."""
        pyproject = _make_pyproject(tmp_path)
        out = tmp_path / "wheels"
        out.write_text("not a directory")
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            download(pyproject, output=out)
        assert "cannot write to output directory" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "kwargs",
        [
            {},
            {"all_groups": True},
            {"all_extras": True},
            {"groups": ("g",)},
            {"extras": ("e",)},
        ],
    )
    def test_directory_path_exits(
        self,
        kwargs: dict[str, object],
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A directory path exits 1 without a traceback.

        The group/extra selection flags read the path before the config
        load, so they must reject a directory with the same message.
        """
        with pytest.raises(SystemExit, match="1"):
            download(tmp_path, **kwargs)
        assert "is a directory" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "kwargs",
        [
            {},
            {"all_groups": True},
            {"all_extras": True},
            {"groups": ("dev",)},
            {"extras": ("e",)},
        ],
    )
    def test_pylock_path_exits(
        self,
        kwargs: dict[str, object],
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """``nab download`` names a lock as one under every selection flag.

        Only the bare path reaches the guard through the config load; the
        selection flags read the path first and have to say the same thing.
        """
        pylock = _make_pylock_with_groups(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            download(pylock, **kwargs)
        assert "is a PEP 751 lockfile" in capsys.readouterr().err

    def test_extras_flag_forwarded_to_resolver(self, tmp_path: Path) -> None:
        # ``--extras`` is required for ``exactly_one`` / ``at_least_one``
        # conflict projects; the resolver must see the selected names.
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\ndependencies = ["foo"]\n'
            "[project.optional-dependencies]\ncpu = []\ngpu = []\n",
        )
        download_result = DownloadResult(written=(), skipped=())
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ) as mock_resolve,
            patch("nab._download.download_lock", return_value=download_result),
        ):
            download(pyproject, extras=("cpu",))
        assert mock_resolve.call_args.kwargs["extras"] == ("cpu",)

    def test_groups_flag_forwarded_to_resolver(self, tmp_path: Path) -> None:
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\ndependencies = ["foo"]\n'
            "[dependency-groups]\ndev = []\n",
        )
        download_result = DownloadResult(written=(), skipped=())
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ) as mock_resolve,
            patch("nab._download.download_lock", return_value=download_result),
        ):
            download(pyproject, groups=("dev",))
        assert mock_resolve.call_args.kwargs["groups"] == ("dev",)

    def test_all_extras_expands_to_every_extra(self, tmp_path: Path) -> None:
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\ndependencies = ["foo"]\n'
            "[project.optional-dependencies]\ncpu = []\ngpu = []\n",
        )
        download_result = DownloadResult(written=(), skipped=())
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ) as mock_resolve,
            patch("nab._download.download_lock", return_value=download_result),
        ):
            download(pyproject, all_extras=True)
        assert set(mock_resolve.call_args.kwargs["extras"]) == {"cpu", "gpu"}

    def test_all_groups_expands_to_every_group(self, tmp_path: Path) -> None:
        pyproject = _make_pyproject(
            tmp_path,
            '[project]\nname = "x"\nversion = "0"\ndependencies = ["foo"]\n'
            "[dependency-groups]\ndev = []\ntest = []\n",
        )
        download_result = DownloadResult(written=(), skipped=())
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ) as mock_resolve,
            patch("nab._download.download_lock", return_value=download_result),
        ):
            download(pyproject, all_groups=True)
        assert set(mock_resolve.call_args.kwargs["groups"]) == {"dev", "test"}

    def test_universal_forwards_selection(self, tmp_path: Path) -> None:
        pyproject = _universal_pyproject(tmp_path)
        download_result = DownloadResult(written=(), skipped=())
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=_multi_tuple_universal_result(),
            ) as mock_resolve,
            patch("nab._download.download_lock", return_value=download_result),
        ):
            download(pyproject, extras=("docs",))
        assert mock_resolve.call_args.kwargs["extras"] == ("docs",)
