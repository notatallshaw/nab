"""Tests for the distribution build helpers in tasks/build_dists.py."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import subprocess
import sys
import tarfile
import urllib.error
import zipfile
from email.message import Message
from pathlib import Path
from unittest.mock import Mock

import pytest
from tasks import build_dists
from tasks import verify_published as published

from nab_provider.testing import make_metadata

from .._local_artifacts import make_wheel_archive
from .._subprocess import run_python
from . import REPO_ROOT

_CHECK_INSTALLED = REPO_ROOT / "tasks/check_installed.py"


@pytest.fixture
def wheel_tree(tmp_path: Path) -> tuple[Path, list[Path]]:
    """Write one metadata-bearing wheel for every release package."""
    wheels: list[Path] = []
    for package in build_dists.PACKAGES:
        stem = package.replace("-", "_")
        directory = tmp_path / package
        directory.mkdir()
        wheel = directory / f"{stem}-0.0.3-py3-none-any.whl"
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr(
                f"{stem}-0.0.3.dist-info/METADATA",
                "Name: " + package + "\nVersion: 0.0.3\n",
            )
        wheels.append(wheel)
    return tmp_path, wheels


def test_source_dir_maps_umbrella_to_root() -> None:
    assert build_dists.source_dir("nab") == build_dists.REPO_ROOT
    assert (
        build_dists.source_dir("nab-resolver") == build_dists.REPO_ROOT / "nab-resolver"
    )


def test_artifact_hashes_keep_package_directories_and_skip_other_files(
    tmp_path: Path,
) -> None:
    pkg = tmp_path / "nab"
    pkg.mkdir()
    (pkg / "nab-0.0.3-py3-none-any.whl").write_bytes(b"wheel")
    (pkg / "nab-0.0.3.tar.gz").write_bytes(b"sdist")
    (pkg / "notes.txt").write_bytes(b"ignore me")

    other = tmp_path / "nab-index"
    other.mkdir()
    (other / "nab-0.0.3.tar.gz").write_bytes(b"sdist")

    wheel = hashlib.sha256(b"wheel").hexdigest()
    sdist = hashlib.sha256(b"sdist").hexdigest()
    assert build_dists._artifact_hashes(tmp_path) == {
        Path("nab/nab-0.0.3-py3-none-any.whl"): wheel,
        Path("nab/nab-0.0.3.tar.gz"): sdist,
        Path("nab-index/nab-0.0.3.tar.gz"): sdist,
    }


@pytest.mark.parametrize(
    ("remove", "add"),
    [
        pytest.param("nab-index/nab_index-0.0.3.tar.gz", None, id="missing-sdist"),
        pytest.param(
            "nab-index/nab_index-0.0.3.tar.gz",
            "nab-index/nab_project-0.0.3.tar.gz",
            id="misplaced",
        ),
        pytest.param(
            None, "nab-index/nab_index-0.0.2-py3-none-any.whl", id="stale-wheel"
        ),
        pytest.param(None, "nab-index/nab_index-0.0.3.zip", id="unexpected-archive"),
        pytest.param(None, "nab_index-0.0.3.tar.gz", id="duplicate-at-root"),
        pytest.param(
            "nab-index/nab_index-0.0.3-py3-none-any.whl",
            "nab-index/nab_index-0.0.3-py3-none-win_amd64.whl",
            id="wrong-tag",
        ),
    ],
)
def test_build_rejects_missing_or_unexpected_release_files(
    wheel_tree: tuple[Path, list[Path]],
    monkeypatch: pytest.MonkeyPatch,
    remove: str | None,
    add: str | None,
) -> None:
    dist, wheels = wheel_tree
    for wheel in wheels:
        stem = wheel.name.removesuffix("-py3-none-any.whl")
        wheel.with_name(f"{stem}.tar.gz").write_bytes(b"sdist")

    if remove:
        (dist / remove).unlink()
    if add:
        (dist / add).write_bytes(b"extra")

    # The fixture already holds the files the build commands would leave.
    monkeypatch.setattr(build_dists, "run", Mock(return_value=""))

    with pytest.raises(SystemExit) as error:
        build_dists.build_all(dist, "1234567890")

    for filename in (remove, add):
        if filename:
            assert str(Path(filename)) in str(error.value)


def test_install_checks_use_only_packages_in_the_target(tmp_path: Path) -> None:
    python = build_dists.create_install_env(tmp_path / "target")
    wheel = tmp_path / "example-1-py3-none-any.whl"
    metadata = make_metadata("example", "1", "packaging")
    wheel.write_bytes(make_wheel_archive("example", "1", metadata, "py3-none-any"))

    build_dists.install(python, "--no-index", "--no-deps", str(wheel))

    check = REPO_ROOT / "tests/native_install_checks.py"
    build_dists.run([str(python), "-I", str(check), "exact", "example"])
    # The runner has packaging, but this deliberately incomplete install does not.
    with pytest.raises(SystemExit, match=r"pip .*check"):
        build_dists.check_installed(python)


def _console(name: str, *, path: str) -> str:
    return str(Path(path) / name)


def test_smoke_installs_every_built_wheel_and_checks_both_entries(
    wheel_tree: tuple[Path, list[Path]], monkeypatch: pytest.MonkeyPatch
) -> None:
    dist, wheels = wheel_tree
    calls: list[list[str]] = []

    def run(command: list[str], *, capture: bool = False) -> str:
        calls.append(command)
        return "nab 0.0.3" if capture else ""

    monkeypatch.setattr(build_dists, "run", run)
    monkeypatch.setattr(build_dists.shutil, "which", _console)

    build_dists.smoke_test(dist)

    pip = [command for command in calls if command[1:3] == ["-m", "pip"]]
    install, check = pip
    python = install[4]
    assert python != sys.executable
    runner = [sys.executable, "-m", "pip", "--python", python]
    assert install == [*runner, "install", *map(str, wheels)]
    assert check == [*runner, "check"]
    assert [python, "-I", str(_CHECK_INSTALLED), *build_dists.PACKAGES] in calls

    versions = [command for command in calls if command[-1] == "--version"]
    assert len(versions) == 2
    assert versions[0] == [python, "-I", "-m", "nab", "--version"]
    assert Path(versions[1][0]).name == "nab"
    assert any(command[-1] == "--help" for command in calls)


def test_installed_check_requires_the_package_typing_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "typed_fixture"
    package.mkdir()
    (package / "__init__.py").touch()
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))

    missing = run_python(_CHECK_INSTALLED, "typed-fixture")

    assert missing.returncode == 1
    assert "typed_fixture/py.typed" in missing.stderr

    (package / "py.typed").touch()
    run_python(_CHECK_INSTALLED, "typed-fixture").check_returncode()


@pytest.mark.parametrize("entry", ["module", "console"])
@pytest.mark.parametrize("reported", ["0.0.4", "0.0.30"])
def test_smoke_rejects_a_wrong_installed_version(
    wheel_tree: tuple[Path, list[Path]],
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
    reported: str,
) -> None:
    dist, _ = wheel_tree

    def run(command: list[str], *, capture: bool = False) -> str:
        if not capture:
            return ""

        selected = "module" if "-m" in command else "console"
        return f"nab {reported if selected == entry else '0.0.3'}"

    monkeypatch.setattr(build_dists, "run", run)
    monkeypatch.setattr(build_dists.shutil, "which", _console)

    with pytest.raises(SystemExit, match=r"expected.*0\.0\.3"):
        build_dists.smoke_test(dist)


@pytest.mark.parametrize("copies", [0, 2])
def test_smoke_requires_one_wheel_for_every_package(
    wheel_tree: tuple[Path, list[Path]], monkeypatch: pytest.MonkeyPatch, copies: int
) -> None:
    dist, wheels = wheel_tree
    wheel = wheels[0]
    if copies == 0:
        wheel.unlink()
    else:
        wheel.with_name("other.whl").write_bytes(wheel.read_bytes())

    run = Mock()
    monkeypatch.setattr(build_dists, "run", run)

    with pytest.raises(SystemExit, match="exactly one wheel"):
        build_dists.smoke_test(dist)

    run.assert_not_called()


@pytest.fixture
def verification() -> published._Verification:
    return published._Verification("0.0.3", "repository", deadline=20.0)


@pytest.fixture
def attestations(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Record each file sent for verification without contacting the service."""
    checks: list[tuple[str, str]] = []

    def verify(filename: str, repository: str) -> None:
        checks.append((filename, repository))

    monkeypatch.setattr(published, "_verify_attestation", verify)
    return checks


@pytest.fixture
def no_remote_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    refuse = Mock(side_effect=AssertionError("unexpected publication check"))
    monkeypatch.setattr(published, "_verify_attestation", refuse)
    monkeypatch.setattr(published.urllib.request, "urlopen", refuse)


@pytest.mark.usefixtures("no_remote_checks")
@pytest.mark.parametrize("copies", [0, 2])
def test_release_checks_all_local_artifacts_before_remote_work(
    tmp_path: Path, copies: int
) -> None:
    *files, (_, last) = build_dists.expected_files("0.0.3")
    for _, filename in files:
        (tmp_path / filename).write_bytes(b"built")
    for index in range(copies):
        directory = tmp_path / str(index)
        directory.mkdir()
        (directory / last).write_bytes(b"built")

    with pytest.raises(SystemExit, match="exactly one"):
        published.verify_release("0.0.3", tmp_path)


def test_published_verification_preserves_attestation_only_mode(
    attestations: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    refuse = Mock(side_effect=AssertionError("unexpected digest lookup"))
    monkeypatch.setattr(published.urllib.request, "urlopen", refuse)

    published.verify_release("0.0.3", repository="repository")

    files = build_dists.expected_files("0.0.3")
    assert attestations == [(filename, "repository") for _, filename in files]


@pytest.mark.parametrize("kind", ["wheel", "sdist"])
def test_archive_sizes_count_member_bytes(tmp_path: Path, kind: str) -> None:
    payload = b"archive member\n"
    if kind == "wheel":
        path = tmp_path / "demo-1-py3-none-any.whl"
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("demo.py", payload)
    else:
        path = tmp_path / "demo-1.tar.gz"
        with tarfile.open(path, "w:gz") as archive:
            member = tarfile.TarInfo("demo-1/demo.py")
            member.size = len(payload)
            archive.addfile(member, io.BytesIO(payload))
    measured = build_dists.archive_size(path)
    assert measured.filename == path.name
    assert measured.compressed_bytes == path.stat().st_size
    assert measured.unpacked_bytes == len(payload)


def test_size_summary_reports_numeric_rows_and_appends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wheel = tmp_path / "demo-1-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("demo.py", b"abc")
    directory = tmp_path / "nested"
    directory.mkdir()
    other = directory / "other-1-py3-none-any.whl"
    with zipfile.ZipFile(other, "w") as archive:
        archive.writestr("other.py", b"12345")
    summary = tmp_path / "summary.md"
    summary.write_bytes(b"existing\n")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    build_dists.report_sizes(tmp_path)

    expected = [
        (wheel.stat().st_size, 3),
        (other.stat().st_size, 5),
        (wheel.stat().st_size + other.stat().st_size, 8),
    ]
    for rendered in (capsys.readouterr().out, summary.read_text()):
        rows = [
            line.split("|") for line in rendered.splitlines() if line.startswith("|")
        ]
        numeric = [
            (int(row[2]), int(row[3])) for row in rows if row[2].strip().isdigit()
        ]
        assert numeric == expected
    assert summary.read_bytes().startswith(b"existing\n")


def _json_response(entries: list[tuple[str, str | None]]) -> io.BytesIO:
    """Return a real response stream with PyPI's file-digest shape."""
    return io.BytesIO(
        json.dumps(
            {
                "urls": [
                    {"filename": filename, "digests": {"sha256": digest}}
                    for filename, digest in entries
                ]
            }
        ).encode()
    )


def test_release_reuses_package_json_but_not_across_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attestations: list[tuple[str, str]]
) -> None:
    files = build_dists.expected_files("0.0.3rc1")
    digest = hashlib.sha256(b"built").hexdigest()
    for _, filename in files:
        (tmp_path / filename).write_bytes(b"built")

    requests: list[str] = []

    def urlopen(url: str, *, timeout: int) -> io.BytesIO:
        requests.append(url)
        name = url.split("/")[-3]
        return _json_response(
            [(filename, digest) for package, filename in files if package == name]
        )

    monkeypatch.setattr(published.urllib.request, "urlopen", urlopen)

    published.main(["v0.0.3-rc1", "--dist-dir", str(tmp_path)])

    assert len(requests) == len(build_dists.PACKAGES)
    assert attestations == [(filename, published.REPOSITORY) for _, filename in files]

    published.verify_release("0.0.3-rc1", tmp_path)

    assert len(requests) == 2 * len(build_dists.PACKAGES)
    assert len(attestations) == 2 * len(files)


def test_missing_file_refreshes_json_on_every_retry(
    verification: published._Verification,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    attestations: list[tuple[str, str]],
) -> None:
    sdist, wheel = "nab-0.0.3.tar.gz", "nab-0.0.3-py3-none-any.whl"
    digest = hashlib.sha256(b"built").hexdigest()
    (tmp_path / wheel).write_bytes(b"built")
    urlopen = Mock(
        side_effect=[
            _json_response([(sdist, digest)]),
            _json_response([(sdist, digest)]),
            _json_response([(sdist, digest), (wheel, digest)]),
        ]
    )
    monkeypatch.setattr(published.urllib.request, "urlopen", urlopen)
    waits: list[float] = []
    clock = iter([0.0, 20.0])
    monkeypatch.setattr(published.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(published.time, "sleep", waits.append)

    assert verification.published_sha256("nab", sdist) == digest
    verification.check_file("nab", wheel, tmp_path / wheel)

    assert urlopen.call_count == 3
    assert attestations == [(wheel, "repository")]
    assert waits == [15.0]


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.HTTPError(
            "https://pypi.org", 404, "pending", Message(), io.BytesIO()
        ),
        urllib.error.URLError("offline"),
        TimeoutError(),
        http.client.IncompleteRead(b"{"),
    ],
)
def test_transient_json_failures_are_not_cached(
    verification: published._Verification,
    monkeypatch: pytest.MonkeyPatch,
    error: OSError | http.client.HTTPException,
) -> None:
    digest = hashlib.sha256(b"built").hexdigest()
    response = _json_response([("file.whl", digest)])
    urlopen = Mock(side_effect=[error, response])
    monkeypatch.setattr(published.urllib.request, "urlopen", urlopen)

    with pytest.raises(published.NotYetAvailableError):
        verification.published_sha256("nab", "file.whl")

    assert verification.digests == {}
    assert verification.published_sha256("nab", "file.whl") == digest
    assert urlopen.call_count == 2


@pytest.mark.usefixtures("attestations")
@pytest.mark.parametrize(
    "digest", [None, "wrong", hashlib.sha256(b"different").hexdigest()]
)
def test_invalid_published_digest_never_waits(
    verification: published._Verification,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    digest: str | None,
) -> None:
    filename = "nab-0.0.3.tar.gz"
    (tmp_path / filename).write_bytes(b"built")
    response = _json_response([(filename, digest)])
    monkeypatch.setattr(
        published.urllib.request, "urlopen", Mock(return_value=response)
    )
    waits: list[float] = []
    monkeypatch.setattr(published.time, "sleep", waits.append)
    monkeypatch.setattr(published.time, "monotonic", lambda: 0.0)

    with pytest.raises(published.VerificationError):
        verification.check_file("nab", filename, tmp_path / filename)

    assert waits == []


@pytest.mark.usefixtures("attestations")
def test_release_reports_a_missing_download_after_preflight(
    verification: published._Verification, tmp_path: Path
) -> None:
    filename = "nab-0.0.3.tar.gz"
    verification.digests["nab"] = {filename: hashlib.sha256(b"built").hexdigest()}

    with pytest.raises(published.VerificationError) as failure:
        verification.check_file("nab", filename, tmp_path / filename)

    assert isinstance(failure.value.__cause__, FileNotFoundError)


@pytest.mark.usefixtures("attestations")
def test_pending_json_still_obeys_the_shared_deadline(
    verification: published._Verification,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    filename = "nab-0.0.3.tar.gz"
    (tmp_path / filename).write_bytes(b"built")
    responses = [_json_response([]) for _ in range(3)]
    monkeypatch.setattr(
        published.urllib.request, "urlopen", Mock(side_effect=responses)
    )
    times = iter([0.0, 15.0, 20.0])
    monkeypatch.setattr(published.time, "monotonic", lambda: next(times))
    waits: list[float] = []
    monkeypatch.setattr(published.time, "sleep", waits.append)

    with pytest.raises(published.VerificationError, match="retry budget"):
        verification.check_file("nab", filename, tmp_path / filename)

    assert waits == [15.0, 5.0]


@pytest.mark.parametrize(
    "payload",
    [
        b"{",
        b"\xff",
        b"[]",
        b"{}",
        b'{"urls": null}',
        b'{"urls": {}}',
        b'{"urls": [false]}',
        b'{"urls": [{"filename": 7}]}',
        b'{"urls": [{"filename": "file.whl", "digests": null}]}',
        b'{"urls": [{"filename": "file.whl", "digests": {"sha256": 7}}]}',
        b'{"urls": [{"filename": "file.whl", "digests": {"sha256": "short"}}]}',
    ],
)
def test_malformed_release_is_never_pending_or_cached(
    verification: published._Verification,
    monkeypatch: pytest.MonkeyPatch,
    payload: bytes,
) -> None:
    response = io.BytesIO(payload)
    monkeypatch.setattr(
        published.urllib.request, "urlopen", Mock(return_value=response)
    )

    with pytest.raises(published.VerificationError):
        verification.published_sha256("nab", "file.whl")

    assert response.closed
    assert verification.digests == {}


def test_duplicate_filenames_cannot_hide_a_digest_mismatch(
    verification: published._Verification,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = hashlib.sha256(b"other").hexdigest()
    last = hashlib.sha256(b"built").hexdigest()
    response = _json_response([("file.whl", first), ("file.whl", last)])
    monkeypatch.setattr(
        published.urllib.request, "urlopen", Mock(return_value=response)
    )

    with pytest.raises(published.VerificationError):
        verification.published_sha256("nab", "file.whl")


@pytest.mark.parametrize(
    "message",
    [
        "A required policy was not found",
        "Could not find the artifact 'other.whl' on PyPI",
    ],
)
def test_unrelated_verification_errors_are_final(
    monkeypatch: pytest.MonkeyPatch, message: str
) -> None:
    result = subprocess.CompletedProcess(["verify"], 1, "", message)
    monkeypatch.setattr(published.subprocess, "run", Mock(return_value=result))

    with pytest.raises(published.VerificationError):
        published._verify_attestation("file.whl", "repository")


@pytest.mark.parametrize(
    "message",
    [
        "Could not find the artifact 'file.whl' on PyPI",
        'Provenance for file "file.whl" was not found',
    ],
)
def test_retry_unavailable_attestation(
    verification: published._Verification, monkeypatch: pytest.MonkeyPatch, message: str
) -> None:
    pending = subprocess.CompletedProcess(["verify"], 1, "", message)
    success = subprocess.CompletedProcess(["verify"], 0, "", "")
    run = Mock(side_effect=[pending, success])
    monkeypatch.setattr(published.subprocess, "run", run)
    waits: list[float] = []
    monkeypatch.setattr(published.time, "sleep", waits.append)
    monkeypatch.setattr(published.time, "monotonic", lambda: 0.0)

    verification.check_file("nab", "file.whl", None)

    assert waits == [15.0]
    assert run.call_count == 2
    command = run.call_args.args[0]
    assert command[-3:] == ["--repository", "repository", "pypi:file.whl"]


def test_verification_reports_permanent_failures_after_checking_every_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attestations: list[tuple[str, str]]
) -> None:
    files = build_dists.expected_files("0.0.3")
    for _, filename in files:
        (tmp_path / filename).write_bytes(b"built")

    failure = urllib.error.HTTPError(
        "https://pypi.org", 403, "denied", Message(), io.BytesIO()
    )
    responses = [failure, *(io.BytesIO(b"null") for _ in files[1:])]
    monkeypatch.setattr(
        published.urllib.request, "urlopen", Mock(side_effect=responses)
    )
    monkeypatch.setattr(published.time, "sleep", Mock(side_effect=AssertionError))

    with pytest.raises(SystemExit, match=f"{len(files)} published file"):
        published.verify_release("0.0.3", tmp_path)

    assert failure.closed
    assert attestations == [(filename, published.REPOSITORY) for _, filename in files]
