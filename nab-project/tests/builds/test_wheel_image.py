"""Reusable installations for isolated build environments."""

from __future__ import annotations

import errno
import os
import stat
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from installer import install
from installer.destinations import SchemeDictionaryDestination
from installer.sources import WheelFile
from installer.utils import get_launcher_kind

from nab_index.cache import UNPACKED_WHEEL_BUCKET, OnDiskCache
from nab_project._build.env import wheel_image
from nab_project._build.env.wheel_image import install_library_wheel

from ..data.backends.wheels import make_installable_wheel

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import IO, Literal


@pytest.fixture
def wheel(tmp_path: Path) -> Path:
    path = tmp_path / "backend-1.0-py3-none-any.whl"
    make_installable_wheel(
        path, "backend", "1.0", package_files={"data.txt": b"original"}
    )
    return path


def _install(
    wheel: Path, target: Path, cache: Path | None, *, reference: bool = False
) -> bool:
    destination = SchemeDictionaryDestination(
        {
            "purelib": str(target),
            "platlib": str(target),
            "scripts": str(target / "bin"),
        },
        sys.executable,
        get_launcher_kind(),
        bytecode_optimization_levels=(),
        overwrite_existing=True,
    )
    with zipfile.ZipFile(wheel) as archive:
        source = WheelFile(archive)
        if not reference and install_library_wheel(
            wheel, archive, source, destination, cache
        ):
            return True

        install(source, destination, {"INSTALLER": b"nab\n"})
    return False


def _contents(root: Path) -> dict[Path, bytes]:
    return {
        path.relative_to(root): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def test_builds_get_private_installations(
    wheel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "cache"
    reference = tmp_path / "reference"
    assert not _install(wheel, reference, None, reference=True)
    expected = _contents(reference)
    first, second = tmp_path / "first", tmp_path / "second"
    assert _install(wheel, first, cache)
    assert _contents(first) == expected
    (first / "backend/data.txt").write_bytes(b"first build")

    read = zipfile.ZipFile.open

    def metadata_only(
        self: zipfile.ZipFile,
        name: str | zipfile.ZipInfo,
        mode: Literal["r", "w"] = "r",
        pwd: bytes | None = None,
        *,
        force_zip64: bool = False,
    ) -> IO[bytes]:
        member = name.filename if isinstance(name, zipfile.ZipInfo) else name
        assert not member.startswith("backend/")
        return read(self, name, mode, pwd, force_zip64=force_zip64)

    monkeypatch.setattr(zipfile.ZipFile, "open", metadata_only)
    assert _install(wheel, second, cache)
    OnDiskCache(cache, "https://example.org").clear_cache(kind="build-wheels")

    assert _contents(second) == expected
    assert (first / "backend/data.txt").read_bytes() == b"first build"


@pytest.mark.parametrize("damage", ["missing", "changed", "directory"])
def test_damaged_image_is_rebuilt(wheel: Path, tmp_path: Path, damage: str) -> None:
    cache = tmp_path / "cache"
    assert _install(wheel, tmp_path / "first", cache)
    [image] = (cache / UNPACKED_WHEEL_BUCKET).iterdir()
    payload = next(path for path in image.iterdir() if path.read_bytes() == b"original")
    payload.unlink()
    if damage == "changed":
        payload.write_bytes(b"modified")
    elif damage == "directory":
        payload.mkdir()

    assert _install(wheel, tmp_path / "second", cache)

    assert payload.read_bytes() == b"original"
    assert _contents(tmp_path / "first") == _contents(tmp_path / "second")


def test_cache_identity_follows_wheel_bytes(wheel: Path, tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    assert _install(wheel, tmp_path / "first", cache)
    make_installable_wheel(
        wheel, "backend", "1.0", package_files={"data.txt": b"changed"}
    )
    assert _install(wheel, tmp_path / "second", cache)

    assert (tmp_path / "second/backend/data.txt").read_bytes() == b"changed"
    assert len(list((cache / UNPACKED_WHEEL_BUCKET).iterdir())) == 2


def test_concurrent_builds_publish_a_complete_image(
    wheel: Path, tmp_path: Path
) -> None:
    cache = tmp_path / "cache"
    targets = [tmp_path / "one", tmp_path / "two"]
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = [workers.submit(_install, wheel, target, cache) for target in targets]
        assert all(result.result() for result in results)

    assert _install(wheel, tmp_path / "warm", cache)
    assert (
        _contents(targets[0]) == _contents(targets[1]) == _contents(tmp_path / "warm")
    )
    assert len(list((cache / UNPACKED_WHEEL_BUCKET).iterdir())) == 1


def test_unwritable_cache_falls_back(wheel: Path, tmp_path: Path) -> None:
    cache = tmp_path / "file"
    cache.touch()

    assert not _install(wheel, tmp_path / "env", cache)
    assert (tmp_path / "env/backend/data.txt").read_bytes() == b"original"


def _rewrite(
    wheel: Path, update: Callable[[str, bytes], bytes], *, executable: str = ""
) -> None:
    with zipfile.ZipFile(wheel) as source:
        members = [
            (info, update(info.filename, source.read(info)))
            for info in source.infolist()
        ]
    with zipfile.ZipFile(wheel, "w") as target:
        for info, data in members:
            if info.filename == executable:
                info.external_attr = (stat.S_IFREG | 0o755) << 16
            target.writestr(info, data)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b"backend/data.txt,sha256=", b"backend/data.txt,sha512="),
        (b"backend/data.txt,", b"unused.txt,"),
        (b"RECORD,,", b"RECORD,,0"),
        (b"RECORD,,", b"extra.txt,,\nbackend-1.0.dist-info/RECORD,,"),
        (b"Wheel-Version: 1.0", b"Wheel-Version: 1.1"),
    ],
)
def test_unsupported_records_use_installer(
    wheel: Path, tmp_path: Path, old: bytes, new: bytes
) -> None:
    _rewrite(wheel, lambda _name, data: data.replace(old, new))
    cache = tmp_path / "cache"
    target, reference = tmp_path / "env", tmp_path / "reference"

    assert not _install(wheel, target, cache)
    _install(wheel, reference, None, reference=True)

    assert _contents(target) == _contents(reference)


@pytest.mark.parametrize("use_cache", [False, True])
def test_stale_record_finishes_direct_install(
    wheel: Path, tmp_path: Path, use_cache: bool
) -> None:
    make_installable_wheel(
        wheel,
        "backend",
        "1.0",
        package_files={"first": b"original", "second": b"original", "last": b"intact"},
    )
    _rewrite(wheel, lambda _name, data: data.replace(b"original", b"modified"))
    reference = tmp_path / "reference"
    _install(wheel, reference, None, reference=True)
    cache = tmp_path / "cache" if use_cache else None

    for name in ("first", "second"):
        target = tmp_path / name
        assert _install(wheel, target, cache)
        assert _contents(target) == _contents(reference)

    if cache is not None:
        assert not any((cache / UNPACKED_WHEEL_BUCKET).iterdir())


def test_console_entry_point_uses_installer(wheel: Path, tmp_path: Path) -> None:
    with zipfile.ZipFile(wheel, "a") as archive:
        archive.writestr(
            "backend-1.0.dist-info/entry_points.txt",
            "[console_scripts]\ndemo = backend:main\n",
        )
    target = tmp_path / "env"

    assert not _install(wheel, target, tmp_path / "cache")
    assert list((target / "bin").glob("demo*"))


def test_platform_wheel_uses_the_platform_scheme(wheel: Path, tmp_path: Path) -> None:
    make_installable_wheel(wheel, "backend", "1.0", purelib=False)
    cache = tmp_path / "cache"
    for name in ("cold", "warm"):
        base = tmp_path / name
        destination = SchemeDictionaryDestination(
            {"purelib": str(base / "pure"), "platlib": str(base / "plat")},
            sys.executable,
            get_launcher_kind(),
        )
        with zipfile.ZipFile(wheel) as archive:
            assert install_library_wheel(
                wheel, archive, WheelFile(archive), destination, cache
            )

        assert (base / "plat/backend/__init__.py").is_file()
        assert not (base / "pure").exists()


def test_executable_file_keeps_its_mode(wheel: Path, tmp_path: Path) -> None:
    _rewrite(wheel, lambda _name, data: data, executable="backend/data.txt")
    reference = tmp_path / "reference"
    _install(wheel, reference, None, reference=True)
    cache = tmp_path / "cache"
    for name in ("cold", "warm"):
        target = tmp_path / name
        assert _install(wheel, target, cache)
        assert (target / "backend/data.txt").stat().st_mode == (
            reference / "backend/data.txt"
        ).stat().st_mode


@pytest.mark.parametrize(
    "supported",
    [
        pytest.param(False, id="filesystem-refuses-clone"),
        pytest.param(True, id="filesystem-clones-files"),
    ],
)
def test_warm_install_falls_back_when_the_filesystem_refuses_cloning(
    wheel: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    supported: bool,
) -> None:
    cache = tmp_path / "cache"
    assert _install(wheel, tmp_path / "first", cache)
    (image,) = (cache / UNPACKED_WHEEL_BUCKET).iterdir()

    attempts = 0

    def clone(output: int, source: int) -> None:
        nonlocal attempts
        attempts += 1
        if not supported:
            raise OSError(errno.ENOTSUP, "no filesystem clone")

        # Work with the descriptors opened by the installation itself.
        while block := os.read(source, 8192):
            os.write(output, block)

    monkeypatch.setattr(wheel_image, "file_clone", lambda: clone)
    assert _install(wheel, tmp_path / "second", cache)

    assert _contents(tmp_path / "first") == _contents(tmp_path / "second")
    expected_attempts = len(list(image.iterdir())) if supported else 1
    assert attempts == expected_attempts
