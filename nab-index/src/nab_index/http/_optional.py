"""Check dependencies before opening an optional HTTP transport."""

from __future__ import annotations

from importlib.util import find_spec


def require_backend(backend: str, *, http2: bool) -> None:
    """Check the backend and, if requested, its HTTP/2 dependency."""
    required = (backend, "h2") if http2 else (backend,)
    for name in required:
        if find_spec(name) is None:
            msg = f"No module named {name!r}"
            raise ModuleNotFoundError(msg, name=name)
