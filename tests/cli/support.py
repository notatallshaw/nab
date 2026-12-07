from __future__ import annotations

import asyncio
import io
import zipfile
from pathlib import Path

import pytest
from packaging.version import Version

from nab import output as nab_output
from nab.cli import run
from nab_index.simple.client import AsyncSimpleClient
from nab_project.lockfile.model import (
    IndexPin,
    PinShape,
    SdistArtifact,
    TargetLock,
    WheelArtifact,
)
from nab_project.resolve import (
    ResolveResult,
    TargetResult,
)
from nab_provider.errors import HttpError
from nab_provider.targets.model import (
    ResolveTarget,
)
from nab_provider.targets.tags import PlatformSpec
from nab_resolver.errors import ResolutionError

V = Version


def make_target(
    py_minor: str = "3.11",
    platform_id: str = "linux_x86_64",
    selection: tuple[tuple[str, str], ...] = (),
) -> ResolveTarget:
    """A declared CPython target for the matrix-result fixtures."""
    target = ResolveTarget.for_declared(
        python_version=py_minor, spec=PlatformSpec(platform_id)
    )
    return target.with_selection(selection)


def foo_index_pin(version: str = "1.0", name: str = "foo") -> IndexPin:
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


def make_index_pins(pins: dict[str, Version]) -> dict[str, PinShape]:
    """One :class:`IndexPin` per resolved pin."""
    return {name: foo_index_pin(str(ver), name) for name, ver in pins.items()}


def make_target_lock(
    target: ResolveTarget,
    pins: dict[str, Version],
    dependencies: dict[str, tuple[str, ...]] | None = None,
) -> TargetLock:
    """What one target contributes to the lock: its pins and its edges."""
    return TargetLock(
        target=target,
        pins=make_index_pins(pins),
        dependencies=dependencies if dependencies is not None else {},
    )


def resolved_target_result(
    target: ResolveTarget, pins: dict[str, Version]
) -> TargetResult:
    """A successful :class:`TargetResult` for ``target``."""
    return TargetResult(
        target=target, success=True, pins=pins, lock=make_target_lock(target, pins)
    )


def failed_target_result(
    target: ResolveTarget, error: ResolutionError | None
) -> TargetResult:
    """A failed :class:`TargetResult` carrying only its error."""
    return TargetResult(target=target, success=False, pins={}, error=error, lock=None)


def begin_quiet(quiet: int) -> None:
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


def stub_resolve_result(
    *, version: str = "1.0", pins: dict[str, Version] | None = None
) -> ResolveResult:
    """Build a real :class:`ResolveResult` for the host target."""
    real_pins = pins if pins is not None else {"foo": V(version)}
    target = ResolveTarget.for_host()
    return ResolveResult(
        targets=(target,), target_results=[resolved_target_result(target, real_pins)]
    )


def sidecarless_wheel(name: str = "foo", version: str = "1.0") -> bytes:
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


def run_cli(*arguments: str, status: int = 0) -> None:
    """Drive the CLI the way ``main`` does, asserting how it ended."""
    assert run(arguments) == status


def lock_cli(*arguments: str, status: int = 0) -> None:
    """Drive ``nab lock`` the way ``main`` does, asserting how it ended."""
    run_cli("lock", *arguments, status=status)


def make_pyproject(tmp_path: Path, body: str = "") -> Path:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(body or '[project]\ndependencies = ["foo"]\n')
    return pyproject


def make_pylock_with_groups(tmp_path: Path) -> Path:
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


def mismatched_local_source_project(tmp_path: Path) -> str:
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


def source_name_mismatch_message(tmp_path: Path, prefix: str) -> str:
    target = (tmp_path / "bar").resolve()
    return (
        f"error: {prefix}: local source 'foo' declares package 'foo' but the"
        f" project at {target} is named 'bar'; a source declared for one name"
        " must not provide a different project"
    )


class SidecarResponse:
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

    def raise_for_status(self) -> None:
        return None


class SidecarTransport:
    """Serves Simple-API listing, sidecar, and wheel bytes keyed by URL.

    Every request gets the whole body, ignoring ``Range`` like a host with no
    range support.
    """

    def __init__(self, bodies: dict[str, bytes]) -> None:
        self._bodies = bodies

    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> SidecarResponse:
        del headers
        if url not in self._bodies:
            msg = f"unexpected request to {url}"
            raise AssertionError(msg)

        return SidecarResponse(self._bodies[url], url)

    async def aclose(self) -> None:
        return None


def malformed_simple_error() -> HttpError:
    """Get the index client's error for an invalid JSON listing."""
    transport = SidecarTransport({"https://pypi.org/simple/foo/": b"<!doctype html>"})
    with pytest.raises(HttpError, match="malformed Simple-API") as caught:
        asyncio.run(AsyncSimpleClient(transport).get_listing("foo"))
    return caught.value


def make_universal_pyproject(tmp_path: Path) -> Path:
    return make_pyproject(
        tmp_path,
        '[project]\ndependencies = ["foo"]\n'
        "[tool.nab]\n"
        'mode = "universal"\n'
        "[tool.nab.matrix]\n"
        'python = "==3.11"\n'
        'platforms = ["linux_x86_64"]\n',
    )


def universal_result(
    *, success: bool, error: ResolutionError | None = None
) -> ResolveResult:
    """Build a real :class:`ResolveResult` with one matrix tuple."""
    tup = make_target()
    tr = (
        resolved_target_result(tup, {"foo": V("1.0")})
        if success
        else failed_target_result(tup, error)
    )
    return ResolveResult(targets=(tup,), target_results=[tr])


def multi_tuple_universal_result() -> ResolveResult:
    """Build a successful ResolveResult with two tuples (3.11 and 3.12).

    Only 3.11 pins ``bar``, so the two tuples' pins and counts differ.
    """
    pins = {
        "3.11": {"bar": V("2.0"), "foo": V("1.0")},
        "3.12": {"foo": V("1.0")},
    }
    results = [
        resolved_target_result(make_target(py_minor), tuple_pins)
        for py_minor, tuple_pins in pins.items()
    ]
    return ResolveResult(
        targets=tuple(result.target for result in results), target_results=results
    )
