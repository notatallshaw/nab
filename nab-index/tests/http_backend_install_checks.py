"""Check optional HTTP clients in the installed distribution."""

from __future__ import annotations

import asyncio
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import find_spec
from threading import Thread

from nab_index.http.httpx import HttpxAsyncTransport
from nab_index.http.httpx2 import Httpx2AsyncTransport


class _Handler(BaseHTTPRequestHandler):
    """Return the requested path as the response body."""

    def do_GET(self) -> None:
        body = self.path.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _check_missing_h2(
    factory: type[Httpx2AsyncTransport | HttpxAsyncTransport],
) -> None:
    """The installed wheel must report the missing optional dependency."""
    try:
        factory()
    except ModuleNotFoundError as exc:
        if exc.name != "h2":
            raise
    else:
        msg = "The transport accepted HTTP/2 without its dependency"
        raise AssertionError(msg)


async def _check_requests(url: str, *, http2: bool) -> None:
    for transport in (
        Httpx2AsyncTransport(http2=http2),
        HttpxAsyncTransport(http2=http2),
    ):
        try:
            response = await transport.get(url)
            assert response.status_code == 200
            assert response.content == b"/demo"
        finally:
            await transport.aclose()


def check_installed_backends(*, http2: bool) -> None:
    """Check unused imports, the HTTP/2 dependency, and a loopback request."""
    unused = Httpx2AsyncTransport(http2=http2)
    assert unused.close_without_loop()
    assert "httpx2" not in sys.modules
    assert "h2" not in sys.modules

    assert (find_spec("h2") is not None) is http2
    if not http2:
        _check_missing_h2(Httpx2AsyncTransport)
        _check_missing_h2(HttpxAsyncTransport)

    with ThreadingHTTPServer(("127.0.0.1", 0), _Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            asyncio.run(
                _check_requests(
                    f"http://127.0.0.1:{server.server_port}/demo", http2=http2
                )
            )
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    if "--without-urllib3" in sys.argv[1:]:
        assert find_spec("urllib3") is None

    check_installed_backends(http2="--with-http2" in sys.argv[1:])
