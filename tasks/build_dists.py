"""Build, verify, and smoke-test the nab distributions for a release.

Builds all workspace packages into ``dist/<package>`` with a pinned timestamp, proves
the build is reproducible by building a second time and comparing hashes, runs
``twine check --strict``, and installs the built ``nab`` into a throwaway venv to
confirm the CLI runs. The publish workflow calls this; nothing here uploads.

Run through hatch::

    hatch run release:build
"""

from __future__ import annotations

import email
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import venv
import zipfile
from pathlib import Path
from typing import NamedTuple

REPO_ROOT = Path(__file__).resolve().parent.parent

# The umbrella package lives at the repo root; the rest are subdirectories.
PACKAGES = (
    "nab-resolver",
    "nab-markersets",
    "nab-candidates",
    "nab-index",
    "nab-provider",
    "nab-project",
    "nab",
)


def run(
    command: list[str],
    *,
    cwd: Path = REPO_ROOT,
    env: dict[str, str] | None = None,
    capture: bool = False,
) -> str:
    """Run a build or installation check and report a failing command."""
    print("+ " + " ".join(command), flush=True)
    try:
        result = subprocess.run(
            command,
            check=True,
            cwd=cwd,
            env=env,
            capture_output=capture,
            text=True,
        )
    except FileNotFoundError:
        msg = f"command not found: {command[0]}"
        raise SystemExit(msg) from None
    except subprocess.CalledProcessError as error:
        details = (error.stderr or "").strip()
        msg = f"command failed ({' '.join(command)}):\n{details}".rstrip()
        raise SystemExit(msg) from error

    return (result.stdout or "").strip() if capture else ""


def source_dir(package: str) -> Path:
    """Return the source directory for a workspace package."""
    return REPO_ROOT if package == "nab" else REPO_ROOT / package


def source_date_epoch() -> str:
    """Return the committer timestamp of HEAD for reproducible builds."""
    return run(["git", "log", "-1", "--pretty=%ct"], capture=True)


def build_all(outdir: Path, source_date_epoch: str) -> None:
    """Build every package into ``outdir/<package>`` with a fixed timestamp."""
    env = {**os.environ, "SOURCE_DATE_EPOCH": source_date_epoch}
    for package in PACKAGES:
        run(
            [
                sys.executable,
                "-m",
                "build",
                "--no-isolation",
                "--outdir",
                str(outdir / package),
                str(source_dir(package)),
            ],
            env=env,
        )

    _check_release_files(outdir)


def expected_files(version: str) -> list[tuple[str, str]]:
    """Return the package and filename of each archive the release publishes."""
    # PACKAGES already uses canonical distribution names.
    files: list[tuple[str, str]] = []
    for package in PACKAGES:
        stem = package.replace("-", "_")
        files.append((package, f"{stem}-{version}.tar.gz"))
        files.append((package, f"{stem}-{version}-py3-none-any.whl"))
    return files


def _check_release_files(dist: Path) -> None:
    """Require exactly the release files before uploading the build directory."""
    # Two identical builds can both omit the same archive. Use the same
    # filenames here as the post-publication check, including the wheel tags.
    version = _wheel_version(wheel_file(dist, "nab"))
    expected = {Path(package) / name for package, name in expected_files(version)}
    actual = {path.relative_to(dist) for path in dist.rglob("*") if path.is_file()}
    if actual != expected:
        changes = [
            *(f"missing {path}" for path in sorted(expected - actual)),
            *(f"unexpected {path}" for path in sorted(actual - expected)),
        ]
        msg = f"Incorrect files in {dist} for nab {version}\n" + "\n".join(changes)
        raise SystemExit(msg)


def _archives(root: Path) -> list[Path]:
    """List the wheels and source distributions in a build directory."""
    return sorted(
        path
        for path in root.rglob("*")
        if path.is_file() and path.name.endswith((".whl", ".tar.gz"))
    )


def archive_sha256(path: Path) -> str:
    """Hash an archive without loading it all into memory."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(io.DEFAULT_BUFFER_SIZE):
            digest.update(chunk)

    return digest.hexdigest()


def _artifact_hashes(root: Path) -> dict[Path, str]:
    """Map each archive's path relative to the build directory to its SHA-256."""
    return {path.relative_to(root): archive_sha256(path) for path in _archives(root)}


def _verify_reproducible(dist: Path, source_date_epoch: str) -> None:
    """Build into ``dist``, build again into a temp dir, and compare hashes."""
    build_all(dist, source_date_epoch)
    first = _artifact_hashes(dist)

    with tempfile.TemporaryDirectory() as tmp:
        build_all(Path(tmp), source_date_epoch)
        second = _artifact_hashes(Path(tmp))

    if first != second:
        msg = "build is not reproducible: artifact hashes differ between builds"
        raise SystemExit(msg)


def _twine_check(dist: Path) -> None:
    """Run ``twine check --strict`` over every built artifact."""
    run(
        [sys.executable, "-m", "twine", "check", "--strict", *map(str, _archives(dist))]
    )


def _one_archive(dist: Path, package: str, kind: str, pattern: str) -> Path:
    paths = sorted((dist / package).glob(pattern))
    if len(paths) != 1:
        found = [path.name for path in paths]
        msg = f"expected exactly one {kind} for {package}, found {found}"
        raise SystemExit(msg)

    return paths[0]


def wheel_file(dist: Path, package: str) -> Path:
    """Return the sole built wheel for one release package."""
    return _one_archive(dist, package, "wheel", "*.whl")


def sdist_file(dist: Path, package: str) -> Path:
    """Return the sole built source archive for one release package."""
    return _one_archive(dist, package, "sdist", "*.tar.gz")


def _wheel_version(wheel: Path) -> str:
    """Read the version of an artifact before checking its installed CLI."""
    with zipfile.ZipFile(wheel) as archive:
        metadata_files = [
            name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
        ]
        if len(metadata_files) != 1:
            msg = f"{wheel.name}: expected exactly one METADATA file"
            raise SystemExit(msg)
        metadata = email.message_from_bytes(archive.read(metadata_files[0]))

    version = metadata["Version"]
    if not isinstance(version, str) or not version:
        msg = f"{wheel.name} has no valid Version header in METADATA"
        raise SystemExit(msg)

    return version


def create_install_env(path: Path) -> Path:
    """Return the interpreter of a fresh environment with no bundled packages."""
    venv.EnvBuilder(symlinks=os.name != "nt").create(path)
    return path / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def install(python: Path, *requirements: str) -> None:
    """Use the build runner's pip to install into a clean interpreter."""
    run(
        [sys.executable, "-m", "pip", "--python", str(python), "install", *requirements]
    )


def check_installed(python: Path, *packages: str) -> None:
    """Check installed requirements and exercise imports in the target environment."""
    run([sys.executable, "-m", "pip", "--python", str(python), "check"])
    run([str(python), "-I", str(REPO_ROOT / "tasks/check_installed.py"), *packages])


def smoke_test(dist: Path) -> None:
    """Check wheel imports, typing markers, CLI help, and both entry versions."""
    wheels = {package: wheel_file(dist, package) for package in PACKAGES}
    version = _wheel_version(wheels["nab"])

    with tempfile.TemporaryDirectory() as tmp:
        python = create_install_env(Path(tmp) / "venv")
        install(python, *map(str, wheels.values()))
        check_installed(python, *PACKAGES)

        console = shutil.which("nab", path=str(python.parent))
        if console is None:
            msg = f"the built wheels installed no nab command in {python.parent}"
            raise SystemExit(msg)

        run([console, "--help"])
        for command in ([str(python), "-I", "-m", "nab"], [console]):
            output = run([*command, "--version"], capture=True)
            if output != f"nab {version}":
                shown = " ".join(command)
                msg = f"{shown} --version reported {output!r}, expected nab {version}"
                raise SystemExit(msg)


class ArchiveSize(NamedTuple):
    """A built archive's file size and total unpacked member bytes."""

    filename: str
    compressed_bytes: int
    unpacked_bytes: int


def archive_size(path: Path) -> ArchiveSize:
    """Read archive sizes without extracting their contents."""
    if path.name.endswith(".whl"):
        with zipfile.ZipFile(path) as wheel:
            unpacked = sum(member.file_size for member in wheel.infolist())
    elif path.name.endswith(".tar.gz"):
        with tarfile.open(path) as sdist:
            unpacked = sum(member.size for member in sdist)
    else:
        msg = f"unsupported distribution archive: {path.name}"
        raise SystemExit(msg)
    return ArchiveSize(path.name, path.stat().st_size, unpacked)


def report_sizes(dist: Path) -> None:
    """Report artifact bytes in the build log and optional Actions summary."""
    sizes = [archive_size(path) for path in _archives(dist)]
    compressed = sum(item.compressed_bytes for item in sizes)
    unpacked = sum(item.unpacked_bytes for item in sizes)
    lines = [
        "| Artifact | Archive bytes | Unpacked bytes |",
        "| --- | ---: | ---: |",
        *(
            f"| {item.filename} | {item.compressed_bytes} | {item.unpacked_bytes} |"
            for item in sizes
        ),
        f"| Total | {compressed} | {unpacked} |",
    ]
    table = "\n".join(lines) + "\n"
    print(table)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as stream:
            stream.write("\n" + table)


def main() -> None:
    """Build, verify reproducibility, check metadata, and smoke-test."""
    dist = REPO_ROOT / "dist"
    epoch = source_date_epoch()
    _verify_reproducible(dist, epoch)
    _twine_check(dist)
    smoke_test(dist)
    report_sizes(dist)
    print("dist/ built, reproducible, metadata-checked, and smoke-tested.")


if __name__ == "__main__":
    main()
