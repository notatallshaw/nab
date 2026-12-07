from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from nab._commands.download import download
from nab.config.discovery import SourceRoots
from nab_project.download import DownloadResult
from nab_project.lockfile.model import (
    IndexPin,
    PinShape,
    TargetLock,
    WheelArtifact,
)
from nab_project.resolve import (
    ResolveResult,
    TargetResult,
)
from nab_provider.targets.model import (
    ResolveTarget,
)

from .support import (
    SidecarResponse,
    V,
    make_pylock_with_groups,
    make_pyproject,
    mismatched_local_source_project,
    run_cli,
    source_name_mismatch_message,
    stub_resolve_result,
)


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
    ) -> SidecarResponse:
        del headers
        self._in_flight += 1
        self.peak = max(self.peak, self._in_flight)

        for _ in range(len(self._payloads)):
            await asyncio.sleep(0)

        self._in_flight -= 1
        return SidecarResponse(self._payloads[url], url)

    async def aclose(self) -> None:
        return None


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

    def test_http_backend_reaches_both_transports(self, tmp_path: Path) -> None:
        """``--http-backend`` reaches both resolution and download."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "vendor"
        download_result = DownloadResult(written=(), skipped=())

        resolve_transport = MagicMock(name="resolve_transport")
        fetch_transport = MagicMock(name="fetch_transport")

        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
            ) as mock_resolve,
            patch(
                "nab._commands.download.download_lock", return_value=download_result
            ) as mock_dl,
            patch(
                "nab._commands.download.make_transport",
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
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "vendor"
        result, payloads = _fetchable_resolve_result(4)
        transport = _ConcurrencyProbeTransport(payloads)

        with (
            patch("nab._resolve.resolve_for_targets", return_value=result),
            patch("nab._commands.download.make_transport", return_value=transport),
        ):
            download(pyproject, output=out, max_concurrency=cap)

        assert transport.peak == cap
        assert len(list(out.iterdir())) == len(payloads)

    def test_env_max_concurrency_caps_parallel_fetches(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``NAB_MAX_CONCURRENCY`` caps the download the way the flag does."""
        pyproject = make_pyproject(tmp_path)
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
            patch("nab._commands.download.make_transport", return_value=transport),
        ):
            download(pyproject, output=out)

        assert transport.peak == 2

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

    def test_local_source_naming_another_project_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A local source whose tree is a different project exits 1, not a traceback."""
        pyproject = make_pyproject(tmp_path, mismatched_local_source_project(tmp_path))
        with pytest.raises(SystemExit, match="1"):
            download(pyproject, offline=True, output=tmp_path / "vendor", cache=False)
        err = capsys.readouterr().err
        assert err.splitlines() == [
            source_name_mismatch_message(tmp_path, "cannot download")
        ]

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

    def test_missing_project_table_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path, "[build-system]\nrequires = []\n")
        with pytest.raises(SystemExit, match="1"):
            download(pyproject, offline=True, cache=False)
        assert "has no [project] table" in capsys.readouterr().err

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
        pylock = make_pylock_with_groups(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            download(pylock, **kwargs)
        assert "is a PEP 751 lockfile" in capsys.readouterr().err
