"""Small archive and local Simple API builders for real CLI resolves."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import zipfile
from html import escape
from typing import TYPE_CHECKING

from nab_provider.testing import make_metadata

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path


def make_wheel_archive(name: str, version: str, metadata: str, tag: str) -> bytes:
    """Build an installable wheel with the metadata and tag under test."""
    directory = f"{name}-{version}.dist-info"
    record_path = f"{directory}/RECORD"
    purelib = "true" if tag.endswith("-none-any") else "false"
    members = {
        f"{name}/__init__.py": f'__version__ = "{version}"\n',
        f"{directory}/METADATA": metadata + "\n",
        f"{directory}/WHEEL": (
            f"Wheel-Version: 1.0\nRoot-Is-Purelib: {purelib}\nTag: {tag}\n"
        ),
    }

    content = io.BytesIO()
    record = io.StringIO(newline="")
    rows = csv.writer(record, lineterminator="\n")
    with zipfile.ZipFile(content, "w") as archive:
        for path, text in members.items():
            data = text.encode()
            with archive.open(path, "w") as member:
                member.write(data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode(
                "ascii"
            )
            rows.writerow((path, f"sha256={digest.rstrip('=')}", len(data)))

        rows.writerow((record_path, "", ""))
        with archive.open(record_path, "w") as member:
            member.write(record.getvalue().encode("utf-8"))
    return content.getvalue()


def make_zip_sdist(name: str, version: str) -> bytes:
    """Build a legacy ZIP sdist with static package metadata."""
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        archive.writestr(
            f"{name}-{version}/PKG-INFO",
            make_metadata(name, version, metadata_version="2.2"),
        )
    return content.getvalue()


def publish_artifacts(
    index: Path,
    name: str,
    artifacts: Mapping[str, bytes],
    *,
    upload_time: str | None = None,
) -> None:
    """Write a hashed Simple API page and the artifacts it names."""
    directory = index / name
    directory.mkdir(parents=True, exist_ok=True)
    timestamp = (
        f' data-upload-time="{escape(upload_time)}"'
        if upload_time is not None and upload_time
        else ""
    )
    links = []
    for filename, payload in artifacts.items():
        (directory / filename).write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        links.append(
            f'<a href="{filename}#sha256={digest}"{timestamp}>{filename}</a>\n'
        )
    (directory / "index.html").write_text("".join(links), encoding="utf-8")
