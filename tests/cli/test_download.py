from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest

from nab._commands.download import download
from nab_index.http.transport import AsyncHttpTransport
from nab_provider.testing import make_metadata

from .._local_artifacts import make_wheel_archive
from .support import SidecarResponse, SidecarTransport, make_pyproject, run_cli


class _ConcurrentDownloads:
    """Keep each download open for one event-loop turn and record overlap."""

    def __init__(self, bodies: dict[str, bytes]) -> None:
        self._transport = SidecarTransport(bodies)
        self._active = 0
        self.peak = 0

    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> SidecarResponse:
        self._active += 1
        self.peak = max(self.peak, self._active)
        try:
            # The downloader schedules all ready entries before any fetch runs.
            await asyncio.sleep(0)
            return await self._transport.get(url, headers=headers)
        finally:
            self._active -= 1

    async def aclose(self) -> None:
        await self._transport.aclose()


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
        make_pyproject(hermetic_roots, '[project]\nname="app"\nversion="1.0"\n')

        run_cli("download", "--offline", "--no-cache", "--output", output_path)

        assert (hermetic_roots / "-").is_dir()
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize(
        ("flags", "env_limit", "expected_peak"),
        [
            pytest.param(("--max-concurrency", "1"), None, 1, id="flag-serial"),
            pytest.param(("--max-concurrency", "2"), None, 2, id="flag-parallel"),
            pytest.param((), "2", 2, id="environment"),
            pytest.param(("--max-concurrency", "1"), "2", 1, id="flag-wins"),
        ],
    )
    def test_download_limits_concurrent_requests(
        self,
        hermetic_roots: Path,
        monkeypatch: pytest.MonkeyPatch,
        flags: tuple[str, ...],
        env_limit: str | None,
        expected_peak: int,
    ) -> None:
        names = ["pkg0", "pkg1", "pkg2", "pkg3"]
        index = "https://packages.example.test/simple/"
        listings: dict[str, bytes] = {}
        artifacts: dict[str, bytes] = {}
        wheels: dict[str, bytes] = {}
        for name in names:
            filename = f"{name}-1.0-py3-none-any.whl"
            url = f"{index}{name}/{filename}"
            metadata = make_metadata(name, "1.0")
            wheel = make_wheel_archive(name, "1.0", metadata, "py3-none-any")
            listing = {
                "files": [
                    {
                        "filename": filename,
                        "url": url,
                        "hashes": {"sha256": hashlib.sha256(wheel).hexdigest()},
                        "core-metadata": True,
                    }
                ]
            }
            listings[f"{index}{name}/"] = json.dumps(listing).encode()
            listings[f"{url}.metadata"] = metadata.encode()
            artifacts[url] = wheels[filename] = wheel

        project = make_pyproject(
            hermetic_roots,
            '[project]\nname = "root"\nversion = "0"\n'
            f"dependencies = {json.dumps(names)}\n"
            f'[[tool.nab.indexes]]\nname = "fixture"\nurl = "{index}"\n',
        )
        output = hermetic_roots / "wheels"
        downloads = _ConcurrentDownloads(artifacts)
        clients = iter((SidecarTransport(listings), downloads))
        selected_backends: list[str] = []

        def transport_for(backend: str) -> AsyncHttpTransport:
            selected_backends.append(backend)
            return next(clients)

        monkeypatch.setattr("nab._commands.download.make_transport", transport_for)
        if env_limit is not None:
            monkeypatch.setenv("NAB_MAX_CONCURRENCY", env_limit)

        run_cli(
            "download",
            str(project),
            "--no-cache",
            "--http-backend",
            "httpx",
            "--output",
            str(output),
            *flags,
        )

        assert selected_backends == ["httpx", "httpx"]
        assert downloads.peak == expected_peak
        assert {path.name: path.read_bytes() for path in output.iterdir()} == wheels

    def test_project_override_uses_download_wording(
        self,
        hermetic_roots: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A CLI PROJECT override on ``nab download`` uses the no-lock wording."""
        pyproject = make_pyproject(
            hermetic_roots, '[project]\nname = "app"\nversion = "1"\n'
        )
        out = hermetic_roots / "vendor"
        run_cli(
            "download",
            str(pyproject),
            "--offline",
            "--output",
            str(out),
            "--project-resolution",
            "lowest",
        )

        err = capsys.readouterr().err
        assert "the values below reflect that override" in err
        assert "the lock they produce" not in err
        assert "--project-resolution -> lowest" in err

    def test_universal_config_error_during_resolve_exits(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A required extra selection is checked before downloading."""
        pyproject = make_pyproject(
            hermetic_roots,
            '[project]\nname = "app"\nversion = "1"\n'
            "[project.optional-dependencies]\ncpu = []\ngpu = []\n"
            "[tool.nab]\nconflicts = ["
            '{members = [{extra = "cpu"}, {extra = "gpu"}], policy = "exactly-one"}]\n'
            '[tool.nab.matrix]\npython = "==3.12"\nplatforms = ["linux_x86_64"]\n',
        )

        run_cli("download", str(pyproject), "--offline", status=1)

        assert "exactly one of extra 'cpu', extra 'gpu' must be selected" in (
            capsys.readouterr().err
        )

    @pytest.mark.parametrize("bad", [0, -1])
    def test_non_positive_max_concurrency_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], bad: int
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            download(pyproject, max_concurrency=bad)
        assert "--max-concurrency must be at least 1" in capsys.readouterr().err

    def test_output_is_existing_file_exits(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """--output colliding with a file exits 1 without a traceback."""
        pyproject = make_pyproject(
            hermetic_roots, '[project]\nname = "app"\nversion = "1"\n'
        )
        out = hermetic_roots / "wheels"
        out.write_text("not a directory", encoding="utf-8")

        run_cli("download", str(pyproject), "--output", str(out), "--offline", status=1)

        assert "cannot write to output directory" in capsys.readouterr().err
        assert out.read_text(encoding="utf-8") == "not a directory"
