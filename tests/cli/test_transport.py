from __future__ import annotations

import asyncio
import builtins
import os
from pathlib import Path
from unittest.mock import DEFAULT, patch

import pytest

from nab._resolve import (
    make_resolve_transport,
    make_transport,
)
from nab.cli import run
from nab_index.http.httpx import HttpxAsyncTransport
from nab_index.http.httpx2 import Httpx2AsyncTransport
from nab_index.http.urllib3 import Urllib3AsyncTransport
from nab_project.fetch.coordinator import FetchCoordinator
from nab_provider.errors import HttpError

from .support import make_pyproject


class TestMakeTransport:
    """Each HttpBackend value resolves to its corresponding transport class."""

    @pytest.mark.parametrize("command", ["lock", "download"])
    def test_cli_reports_transport_initialization_failure(
        self,
        command: str,
        hermetic_roots: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A malformed proxy fails cleanly; absent and valid proxies build clients."""
        pyproject = make_pyproject(
            hermetic_roots,
            '[project]\nname = "root"\nversion = "0"\ndependencies = []\n',
        )
        for name in tuple(os.environ):
            if name.lower().endswith("_proxy"):
                monkeypatch.delenv(name)

        output = hermetic_roots / ("pylock.toml" if command == "lock" else "wheels")
        arguments = (
            command,
            str(pyproject),
            "--offline",
            "--no-cache",
            "--no-workspace-discovery",
            "--http-backend",
            "httpx",
            "--output",
            str(output),
        )
        for proxy in (None, "http://proxy.example:8080"):
            if proxy is not None:
                monkeypatch.setenv("HTTPS_PROXY", proxy)
            transport = make_transport("httpx")
            asyncio.run(transport.aclose())
        assert capsys.readouterr().err == ""

        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:wrong")
        assert run(arguments) == 1

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "cannot initialize httpx transport" in captured.err
        assert "Invalid port: 'wrong'" in captured.err
        assert "Traceback" not in captured.err

    @pytest.mark.parametrize(
        ("backend", "transport_type"),
        [("httpx", HttpxAsyncTransport), ("httpx2", Httpx2AsyncTransport)],
    )
    def test_optional_backend(
        self,
        backend: str,
        transport_type: type[HttpxAsyncTransport | Httpx2AsyncTransport],
    ) -> None:
        transport = make_transport(backend)
        try:
            assert isinstance(transport, transport_type)
        finally:
            asyncio.run(transport.aclose())

    def test_urllib3(self) -> None:
        """``"urllib3"`` resolves to :class:`Urllib3AsyncTransport`."""
        transport = make_transport("urllib3")
        try:
            assert isinstance(transport, Urllib3AsyncTransport)
        finally:
            asyncio.run(transport.aclose())

    @pytest.mark.parametrize("backend", ["httpx", "httpx2"])
    def test_optional_transport_import_failure_names_the_cause(
        self,
        capsys: pytest.CaptureFixture[str],
        backend: str,
    ) -> None:
        """A broken adapter reports the original import error."""

        def reject_backend(name: str, *args: object, **kwargs: object) -> object:
            if name == f"nab_index.http.{backend}":
                raise ImportError("incompatible dependency")

            return DEFAULT

        with (
            patch(
                "builtins.__import__",
                wraps=builtins.__import__,
                side_effect=reject_backend,
            ),
            pytest.raises(SystemExit) as info,
        ):
            make_transport(backend)

        assert info.value.code == 1
        assert f"cannot initialize {backend} transport: incompatible dependency" in (
            capsys.readouterr().err
        )


class TestResolveTransportCleanup:
    """Command-owned clients close even when preparation refuses the project."""

    @pytest.mark.parametrize("command", ["lock", "download"])
    @pytest.mark.parametrize(
        ("requirements", "selection", "diagnostic"),
        [
            ('["demo =>1"]', (), "invalid requirement in [project].dependencies"),
            ("[]", ("--groups", "typo"), "Dependency group 'typo' not found"),
        ],
        ids=["invalid-requirement", "unknown-group"],
    )
    def test_preparation_failure_closes_client(
        self,
        hermetic_roots: Path,
        capsys: pytest.CaptureFixture[str],
        command: str,
        requirements: str,
        selection: tuple[str, ...],
        diagnostic: str,
    ) -> None:
        pyproject = make_pyproject(
            hermetic_roots,
            '[project]\nname = "demo"\nversion = "1.0"\n'
            f"dependencies = {requirements}\n[dependency-groups]\ndev = []\n",
        )
        transport = HttpxAsyncTransport(http2=False)
        factory = (
            "nab._resolve.make_transport"
            if command == "lock"
            else "nab._commands.download.make_transport"
        )
        try:
            with (
                patch(factory, return_value=transport) as make,
                patch.object(transport, "get") as get,
                patch.object(transport, "aclose", wraps=transport.aclose) as close,
                patch(
                    "nab_project.resolve.FetchCoordinator", wraps=FetchCoordinator
                ) as coordinator,
            ):
                status = run(
                    (
                        command,
                        str(pyproject),
                        "--offline",
                        "--no-cache",
                        "--http-backend",
                        "httpx",
                        *selection,
                    )
                )

                assert status == 1
                captured = capsys.readouterr()
                assert captured.out == ""
                assert diagnostic in captured.err
                assert "Traceback" not in captured.err

                make.assert_called_once_with("httpx")
                coordinator.assert_not_called()
                get.assert_not_awaited()
                close.assert_awaited_once_with()
        finally:
            asyncio.run(transport.aclose())

    @pytest.mark.parametrize(
        "fetch_fails", [False, True], ids=["success", "fetch-failure"]
    )
    def test_coordinator_keeps_cleanup_on_its_loop(
        self,
        hermetic_roots: Path,
        capsys: pytest.CaptureFixture[str],
        fetch_fails: bool,
    ) -> None:
        requirements = '["demo"]' if fetch_fails else "[]"
        pyproject = make_pyproject(
            hermetic_roots,
            '[project]\nname = "root"\nversion = "1.0"\n'
            f"dependencies = {requirements}\n",
        )
        transport = HttpxAsyncTransport(http2=False)
        original_close = transport.aclose
        close_loops: list[asyncio.AbstractEventLoop] = []
        request_loops: list[asyncio.AbstractEventLoop] = []

        async def fail_get(url: str, *, headers: dict[str, str] | None = None) -> None:
            request_loops.append(asyncio.get_running_loop())
            raise HttpError("request failed")

        async def close_client() -> None:
            await original_close()
            close_loops.append(asyncio.get_running_loop())

        try:
            with (
                patch("nab._resolve.make_transport", return_value=transport),
                patch.object(transport, "get", side_effect=fail_get) as get,
                patch.object(transport, "aclose", side_effect=close_client),
                patch(
                    "nab_project.resolve.FetchCoordinator", wraps=FetchCoordinator
                ) as coordinator,
            ):
                status = run(
                    (
                        "lock",
                        str(pyproject),
                        "--no-cache",
                        "--http-backend",
                        "httpx",
                        "--output",
                        str(hermetic_roots / "pylock.toml"),
                    )
                )

                assert status == int(fetch_fails)
                if fetch_fails:
                    assert "request failed" in capsys.readouterr().err
                    get.assert_awaited_once()
                    assert request_loops == [close_loops[0]]
                else:
                    get.assert_not_awaited()
                    assert (hermetic_roots / "pylock.toml").is_file()

                coordinator.assert_called_once()
                assert close_loops
                assert len(set(close_loops)) == 1
                assert close_loops[0].is_closed()
        finally:
            asyncio.run(original_close())


def test_optional_resolve_transport_is_ready_before_requests() -> None:
    transport = make_resolve_transport("httpx")
    try:
        assert isinstance(transport, HttpxAsyncTransport)
    finally:
        asyncio.run(transport.aclose())
