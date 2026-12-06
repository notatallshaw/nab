"""Index errors identify the failing endpoint without exposing credentials."""

from __future__ import annotations

import base64
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING

import pytest

from nab.cli import run

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_CREDENTIALS = ("index-test-user", "index-test-password")
_USERINFO = ":".join(_CREDENTIALS)
_AUTHORIZATION = "Basic " + base64.b64encode(_USERINFO.encode()).decode()
_RESPONSES = {
    "status": (401, "application/json", b""),
    "no-content": (204, "application/json", b""),
    "serialization": (200, "text/html", b"<html></html>"),
    "malformed": (200, "application/json", b"{"),
}


class _IndexHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.headers.get("Authorization") != _AUTHORIZATION:
            self.send_error(403)
            return

        case = self.path.split("/", 2)[1]
        status, content_type, content = _RESPONSES[case]
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


@pytest.fixture
def index_port() -> Iterator[int]:
    with ThreadingHTTPServer(("127.0.0.1", 0), _IndexHandler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("status", "HTTP 401"),
        ("no-content", "HTTP 204"),
        ("serialization", "pinned to serialization"),
        ("malformed", "malformed Simple-API response"),
    ],
)
@pytest.mark.parametrize("backend", ["httpx", "urllib3"])
def test_index_error_hides_credentials_but_shows_the_endpoint(
    hermetic_roots: Path,
    index_port: int,
    capsys: pytest.CaptureFixture[str],
    case: str,
    reason: str,
    backend: str,
) -> None:
    endpoint = f"127.0.0.1:{index_port}/{case}/simple/"
    project = hermetic_roots / "pyproject.toml"
    project.write_text(
        '[project]\nname = "example"\nversion = "1"\ndependencies = ["pkg==1"]\n'
        '[[tool.nab.indexes]]\nname = "mirror"\nserialization = "json"\n'
        f'url = "http://{_USERINFO}@{endpoint}"\n',
        encoding="utf-8",
    )

    status = run(["lock", str(project), "--http-backend", backend, "--no-cache"])
    captured = capsys.readouterr()

    assert status == 1
    assert reason in captured.err
    assert all(credential not in captured.err for credential in _CREDENTIALS)
    assert f"http://{endpoint}" in captured.err
