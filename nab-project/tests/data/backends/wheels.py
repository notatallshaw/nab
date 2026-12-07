"""Wheels for isolated build environment tests."""

from __future__ import annotations

import base64
import hashlib
import zipfile
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


def wheel_record_hash(data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=")
    return "sha256=" + digest.decode()


def make_installable_wheel(
    path: Path,
    name: str,
    version: str,
    data_files: dict[str, bytes] | None = None,
    package_files: dict[str, bytes] | None = None,
    *,
    console_scripts: dict[str, str] | None = None,
    purelib: bool = True,
    requires_dist: tuple[str, ...] = (),
    requires_python: str | None = None,
    tags: tuple[str, ...] = ("py3-none-any",),
) -> None:
    """Write a minimal but installer-valid pure-Python wheel.

    ``data_files`` are placed under the PEP 427 ``<dist>.data``
    directory, keyed by their path within it (``headers/foo.h``).
    ``package_files`` are placed inside the ``<name>/`` package.
    """
    package = name.replace("-", "_")
    dist = f"{package}-{version}"
    metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
    if requires_python is not None:
        metadata += f"Requires-Python: {requires_python}\n"
    metadata += "".join(f"Requires-Dist: {req}\n" for req in requires_dist)

    files = {
        f"{package}/__init__.py": b"",
        f"{dist}.dist-info/METADATA": metadata.encode(),
        f"{dist}.dist-info/WHEEL": (
            f"Wheel-Version: 1.0\nGenerator: nab-test\nRoot-Is-Purelib: {str(purelib).lower()}\n"
            + "".join(f"Tag: {tag}\n" for tag in tags)
        ).encode(),
    }
    for module, data in (package_files or {}).items():
        files[f"{package}/{module}"] = data
    for data_path, data in (data_files or {}).items():
        files[f"{dist}.data/{data_path}"] = data
    if console_scripts:
        entries = "".join(
            f"{name} = {target}\n" for name, target in console_scripts.items()
        )
        files[f"{dist}.dist-info/entry_points.txt"] = (
            "[console_scripts]\n" + entries
        ).encode()

    record = "".join(f"{p},{wheel_record_hash(d)},{len(d)}\n" for p, d in files.items())
    record += f"{dist}.dist-info/RECORD,,\n"
    files[f"{dist}.dist-info/RECORD"] = record.encode()
    with zipfile.ZipFile(path, "w") as zf:
        for member, data in files.items():
            zf.writestr(member, data)
