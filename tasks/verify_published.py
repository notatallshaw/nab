"""Verify the files a release just published to PyPI.

Runs after the publish job in the release workflow. For every file the release
built (an sdist and a wheel for all workspace packages), it confirms two
things about what PyPI now serves:

* the PEP 740 attestation verifies against this repository, and
* the published bytes match the bytes the workflow built, when the built
  ``dist/`` tree is passed with ``--dist-dir``.

A freshly published file can lag on PyPI's CDN, so a not-yet-available file is
retried within a time budget for the run. A bad signature,
wrong repository, or digest mismatch fails at once and is never retried.

Run it against a release tag::

    python -m tasks.verify_published v0.0.11 --dist-dir dist
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from . import build_dists, release

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

# The publishing repository the attestations must be signed by.
REPOSITORY = "https://github.com/notatallshaw/nab"

# PyPI returns 404 for a version whose files have not propagated yet.
_HTTP_NOT_FOUND = 404

# Total wall-clock a run spends waiting for CDN propagation, shared across every
# file. A real failure never consumes it; it fails immediately.
RETRY_BUDGET_SECONDS = 600.0
_Result = TypeVar("_Result")


class VerificationError(Exception):
    """A file failed verification permanently."""


class NotYetAvailableError(Exception):
    """The release can retry a missing file or interrupted response."""


def _published_files(pypi_name: str, version: str) -> dict[str, str]:
    """Fetch one package's current file digests without retaining failures."""
    url = f"https://pypi.org/pypi/{pypi_name}/{version}/json"
    try:
        # Only the package name and release version vary between requests.
        with urllib.request.urlopen(url, timeout=30) as response:
            raw = response.read()
    except urllib.error.HTTPError as error:
        error.close()
        if error.code == _HTTP_NOT_FOUND:
            msg = f"{pypi_name} {version} is not on PyPI yet (HTTP 404)"
            raise NotYetAvailableError(msg) from error
        msg = f"PyPI JSON API failed for {pypi_name} {version}: {error}"
        raise VerificationError(msg) from error
    except (OSError, http.client.HTTPException) as error:
        msg = f"Could not read {url} ({error})"
        raise NotYetAvailableError(msg) from error

    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as error:
        msg = f"Invalid JSON from {url} ({error})"
        raise VerificationError(msg) from error

    # An empty file list can fill in later. An invalid response is never cached.
    if not isinstance(data, dict) or not isinstance(entries := data.get("urls"), list):
        msg = f"Missing or invalid file list from {url}"
        raise VerificationError(msg)

    files: dict[str, str] = {}
    for entry in entries:
        match entry:
            case {"filename": str(name), "digests": {"sha256": str(digest)}} if name:
                if name in files:
                    msg = f"Duplicate file {name} in {url}"
                    raise VerificationError(msg)
                if not re.fullmatch(r"[0-9a-f]{64}", digest):
                    msg = f"Invalid SHA-256 digest for {name} in {url}"
                    raise VerificationError(msg)

                files[name] = digest
            case _:
                msg = f"Missing or invalid filename or SHA-256 digest in {url}"
                raise VerificationError(msg)

    return files


def _verify_attestation(filename: str, repository: str) -> None:
    """Verify a file's PEP 740 attestation, or signal it is not up yet."""
    command = [
        sys.executable,
        "-m",
        "pypi_attestations",
        "verify",
        "pypi",
        "--repository",
        repository,
        f"pypi:{filename}",
    ]
    result = subprocess.run(command, check=False, capture_output=True, text=True)
    if result.returncode == 0:
        return

    output = (result.stdout + result.stderr).strip()
    # Only a missing artifact or its provenance may still be propagating.
    if (
        f"Could not find the artifact '{filename}' on PyPI" in output
        or f'Provenance for file "{filename}" was not found' in output
    ):
        raise NotYetAvailableError(output)

    msg = f"{filename}: attestation did not verify:\n{output}"
    raise VerificationError(msg)


def _local_sha256(path: Path) -> str:
    """Return the sha256 of a local file, read in chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _find_local(dist_dir: Path, filename: str) -> Path:
    """Require one local artifact when comparing built and published files."""
    matches = [path for path in dist_dir.rglob(filename) if path.is_file()]
    if len(matches) != 1:
        msg = (
            f"expected exactly one local artifact for {filename}, found {len(matches)}"
        )
        raise VerificationError(msg)

    return matches[0]


@dataclass
class _Verification:
    """Share a retry deadline and one file listing per package within a release."""

    version: str
    repository: str
    deadline: float
    digests: dict[str, dict[str, str]] = field(init=False, default_factory=dict)

    def published_sha256(self, package: str, filename: str) -> str:
        """Refresh the listing whenever the requested file is still absent."""
        files = self.digests.get(package)
        if files is None or filename not in files:
            files = _published_files(package, self.version)
            self.digests[package] = files

        if filename not in files:
            msg = f"{filename} is not listed for {package} {self.version} yet"
            raise NotYetAvailableError(msg)

        return files[filename]

    def _retry(self, filename: str, check: Callable[[], _Result]) -> _Result:
        delay = 15.0
        attempt = 0
        while True:
            attempt += 1
            try:
                return check()
            except NotYetAvailableError as pending:
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    msg = f"{filename}: retry budget exhausted ({pending})"
                    raise VerificationError(msg) from pending

                wait = min(delay, remaining)
                print(
                    f"  {filename}: {pending}. Retry {attempt} in {wait:.0f}s",
                    flush=True,
                )
                time.sleep(wait)
                delay = min(delay * 2, 60.0)

    def check_file(self, package: str, filename: str, local: Path | None) -> str:
        """Retry the attestation and the file listing independently."""
        self._retry(filename, partial(_verify_attestation, filename, self.repository))
        if local is None:
            return "attestation OK"

        published = self._retry(
            filename, partial(self.published_sha256, package, filename)
        )
        built = _local_sha256(local)
        if built != published:
            msg = (
                f"{filename}: published bytes differ from built bytes "
                f"(PyPI sha256 {published}, built {built})"
            )
            raise VerificationError(msg)

        return "attestation OK; published bytes match built bytes"

    def report(self, package: str, filename: str, local: Path | None) -> str | None:
        """Print one result and return any failure for the release summary."""
        try:
            detail = self.check_file(package, filename, local)
        except VerificationError as error:
            print(f"  FAIL {filename}", flush=True)
            return str(error)

        print(f"  ok   {filename}: {detail}", flush=True)
        return None


def verify_release(
    version: str,
    dist_dir: Path | None = None,
    repository: str = REPOSITORY,
    deadline: float | None = None,
) -> None:
    """Verify every published file for a release, raising on any failure."""
    version = release.normalized_release_version(version)
    if deadline is None:
        deadline = time.monotonic() + RETRY_BUDGET_SECONDS

    files = build_dists.expected_files(version)
    local: dict[str, Path] = {}
    if dist_dir is not None:
        # Check the whole download before making the first remote request.
        try:
            local = {name: _find_local(dist_dir, name) for _, name in files}
        except VerificationError as error:
            raise SystemExit(str(error)) from error

    print(
        f"Verifying {len(files)} published files for nab {version} "
        f"against {repository}.",
        flush=True,
    )
    if dist_dir is None:
        print(
            "No --dist-dir given; checking attestations only "
            "(skipping the built-vs-published digest comparison).",
            flush=True,
        )

    verification = _Verification(version, repository, deadline)
    failures: list[str] = []
    for package, filename in files:
        reason = verification.report(package, filename, local.get(filename))
        if reason is not None:
            failures.append(reason)

    if failures:
        print(f"\n{len(failures)} of {len(files)} files failed verification:")
        for reason in failures:
            print(f"  - {reason}")
        msg = f"{len(failures)} published file(s) failed verification"
        raise SystemExit(msg)

    print(f"\nAll {len(files)} published files verified.")


def main(argv: Sequence[str] | None = None) -> None:
    """Parse arguments and verify the tag's published files."""
    parser = argparse.ArgumentParser(description="Verify a release's PyPI files.")
    parser.add_argument("tag", help="release tag, for example v0.0.11")
    parser.add_argument(
        "--dist-dir",
        type=Path,
        default=None,
        help="tree of built artifacts to compare against the published files",
    )
    args = parser.parse_args(argv)
    if not args.tag.startswith("v"):
        msg = f"release tag {args.tag!r} must start with 'v'"
        raise SystemExit(msg)
    verify_release(args.tag[1:], args.dist_dir)


if __name__ == "__main__":
    main()
