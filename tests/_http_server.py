"""Run HTTP fixtures over a loopback socket."""

from __future__ import annotations

from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path


@contextmanager
def serving(server: ThreadingHTTPServer) -> Generator[int, None, None]:
    """Serve requests until the fixture exits, then join the listener."""
    with server:
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def serve_directory(root: Path) -> Generator[str, None, None]:
    """Expose a directory over HTTP and return its base URL."""
    handler = partial(SimpleHTTPRequestHandler, directory=str(root))
    with serving(ThreadingHTTPServer(("127.0.0.1", 0), handler)) as port:
        yield f"http://127.0.0.1:{port}"
