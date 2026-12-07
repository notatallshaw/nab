"""Install single-scheme build wheels from their verified, unpacked files."""

from __future__ import annotations

import hashlib
import stat
import tempfile
from base64 import urlsafe_b64encode
from contextlib import nullcontext, suppress
from io import DEFAULT_BUFFER_SIZE, BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

from installer.records import Hash, RecordEntry, parse_record_file
from installer.utils import (
    Scheme,
    make_file_executable,
    parse_entrypoints,
    parse_metadata_file,
)

from nab_index.cache import UNPACKED_WHEEL_BUCKET

if TYPE_CHECKING:
    import zipfile
    from collections.abc import Callable
    from typing import IO

    from installer.destinations import SchemeDictionaryDestination
    from installer.sources import WheelFile

    _CloneFiles = Callable[[int, int], None]


def _digest(stream: IO[bytes]) -> bytes:
    digest = hashlib.sha256()
    while block := stream.read(DEFAULT_BUFFER_SIZE):
        digest.update(block)
    return digest.digest()


def _install_file(stream: IO[bytes], target: Path, staged: Path | None) -> str:
    """Hash the build file and optionally stage the same bytes for reuse."""
    digest = hashlib.sha256()
    with (
        target.open("wb") as output,
        staged.open("wb") if staged is not None else nullcontext() as copy,
    ):
        while block := stream.read(DEFAULT_BUFFER_SIZE):
            output.write(block)
            digest.update(block)
            if copy is not None:
                copy.write(block)
    return urlsafe_b64encode(digest.digest()).rstrip(b"=").decode("ascii")


def file_clone() -> _CloneFiles | None:  # pragma: no cover - platform capability
    """Return the available copy-on-write operation for two file descriptors."""
    try:
        import fcntl
    except ImportError:
        return None

    request = getattr(fcntl, "FICLONE", None)
    if not isinstance(request, int):
        return None

    def reflink(output: int, source: int) -> None:
        fcntl.ioctl(output, request, source)

    return reflink


def _clone(operation: _CloneFiles, source: IO[bytes], target: Path) -> bool:
    """Try a private filesystem clone. The caller falls back once per wheel."""
    try:
        with target.open("wb") as output:
            operation(output.fileno(), source.fileno())
    except OSError:
        return False
    return True


def _library_files(
    archive: zipfile.ZipFile, source: WheelFile
) -> list[tuple[zipfile.ZipInfo, RecordEntry]] | None:
    """Accept ordinary library files with SHA-256 hashes in the wheel's own RECORD."""
    if "entry_points.txt" in source.dist_info_filenames and any(
        parse_entrypoints(source.read_dist_info("entry_points.txt"))
    ):
        return None

    recorded = {
        name: (digest, size)
        for name, digest, size in parse_record_file(
            source.read_dist_info("RECORD").splitlines()
        )
    }
    record_name = source.dist_info_dir + "/RECORD"
    if recorded.pop(record_name, None) != ("", ""):
        return None

    files = []
    for member in archive.infolist():
        name = member.filename
        if member.is_dir() or name == record_name:
            continue

        path = Path(name)
        if (
            not path.parts
            or path.anchor
            or ".." in path.parts
            or path.as_posix() != name
            or "__pycache__" in path.parts
            or path.parts[0] == source.data_dir
            or name == source.dist_info_dir + "/INSTALLER"
        ):
            return None

        digest, size = recorded.pop(name, ("", ""))
        if not digest.startswith("sha256=") or size != str(member.file_size):
            return None

        files.append((member, RecordEntry.from_elements(name, digest, size)))
    return files if not recorded else None


def install_library_wheel(
    wheel: Path,
    archive: zipfile.ZipFile,
    source: WheelFile,
    destination: SchemeDictionaryDestination,
    cache: Path | None,
) -> bool:
    """Install a wheel with one library scheme, deferring other layouts to installer."""
    metadata = parse_metadata_file(source.read_dist_info("WHEEL"))
    if metadata.get("Wheel-Version") != "1.0":
        return False

    members = _library_files(archive, source)
    if members is None:
        return False

    scheme = Scheme(
        "purelib" if metadata.get("Root-Is-Purelib") == "true" else "platlib"
    )
    root = Path(destination.scheme_dict[scheme])
    image = None
    if cache is not None:
        with wheel.open("rb") as raw:
            image = cache / UNPACKED_WHEEL_BUCKET / _digest(raw).hex()
    try:
        _materialize(archive, members, root, image)
    except OSError:
        # Cache failures leave the ordinary wheel installation available.
        return False

    records = [(scheme, record) for _, record in members]
    info = source.dist_info_dir
    with BytesIO(b"nab\n") as stream:
        installed_by = destination.write_file(
            scheme, info + "/INSTALLER", stream, is_executable=False
        )
    records.append((scheme, installed_by))
    record_path = info + "/RECORD"
    records.append((scheme, RecordEntry(record_path, None, None)))
    destination.finalize_installation(scheme, record_path, records)
    return True


def _materialize(
    archive: zipfile.ZipFile,
    members: list[tuple[zipfile.ZipInfo, RecordEntry]],
    root: Path,
    image: Path | None,
) -> None:
    if image is None or image.parent.is_symlink():
        _write_members(archive, members, root)
        return

    repair = image.is_dir() and not image.is_symlink()
    if repair:
        with suppress(OSError):
            if _write_members(archive, members, root, cached=image):
                return

    image.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        dir=image.parent, ignore_cleanup_errors=True
    ) as directory:
        scratch = Path(directory)
        staged = scratch / "files"
        staged.mkdir()
        if not _write_members(archive, members, root, staged=staged):
            return

        # Replace a damaged image as a unit. Readers can recover from a missing
        # image, and concurrent publishers have the same verified wheel.
        if repair:
            with suppress(OSError):
                image.rename(scratch / "old")
        with suppress(OSError):
            staged.rename(image)


def _write_members(
    archive: zipfile.ZipFile,
    members: list[tuple[zipfile.ZipInfo, RecordEntry]],
    root: Path,
    *,
    cached: Path | None = None,
    staged: Path | None = None,
) -> bool:
    directories = set()
    matches_record = True
    clone_file = file_clone() if cached is not None else None

    # The wheel supplies filenames and hashes each time. Numbered cache files
    # keep archive-controlled paths out of the shared directory.
    for number, (member, record) in enumerate(members):
        target = root / record.path
        if target.parent not in directories:
            target.parent.mkdir(parents=True, exist_ok=True)
            directories.add(target.parent)

        if cached is None:
            source = archive.open(member)
        else:
            payload = cached / str(number)
            if not stat.S_ISREG(payload.lstat().st_mode):
                return False

            source = payload.open("rb")
        with source:
            if clone_file is not None and _clone(clone_file, source, target):
                with target.open("rb") as clone:
                    digest = (
                        urlsafe_b64encode(_digest(clone)).rstrip(b"=").decode("ascii")
                    )
            else:
                clone_file = None
                digest = _install_file(
                    source, target, staged / str(number) if staged else None
                )
        if f"sha256={digest}" != str(record.hash_):
            if cached is not None:
                return False

            # Archive bytes are already installed. Record their actual hash and
            # finish the wheel without publishing a stale RECORD as a cache image.
            record.hash_ = Hash("sha256", digest)
            matches_record = False
            staged = None

        mode = member.external_attr >> 16
        if stat.S_ISREG(mode) and mode & 0o111:
            make_file_executable(target)
    return matches_record
