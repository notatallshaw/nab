"""In-memory fetch coordinator for project and CLI tests.

Wraps :func:`nab_provider.testing.make_coordinator` with the handlers a host
owns, wired to what nab-project runs in production: declared-source
materialisation, the remote-sdist build, and reading a wheel off disk.

``sdist_pyproject_toml`` replaces the provider's ``sdist_pyproject``: it takes
TOML text and hands the fake the parsed table.
"""

from __future__ import annotations

from asyncio import run
from typing import TYPE_CHECKING, Any

from nab_index.simple.local import LocalIndexClient
from nab_project._build.remote import build_remote_sdist
from nab_project._sources.materialize import materialize_source
from nab_project.toml_io import loads_if_valid
from nab_provider.testing import make_coordinator as _make_coordinator

if TYPE_CHECKING:
    from pathlib import Path

    from nab_provider.testing import FakeFetchPort

__all__ = ["make_coordinator"]


def _read_wheel(path: Path) -> str | None:
    """Exercise the real local index for a wheel served by the fixture."""
    client = LocalIndexClient(path.parent.as_uri())
    return run(client.get_metadata_text("", "", path.as_uri()))


def make_coordinator(
    *args: Any,
    sdist_pyproject_toml: str | None = None,
    **kwargs: Any,
) -> FakeFetchPort:
    """Build the provider's fake with nab-project's host handlers wired in."""
    return _make_coordinator(
        *args,
        sdist_pyproject=(
            None
            if sdist_pyproject_toml is None
            else loads_if_valid(sdist_pyproject_toml)
        ),
        materialize=materialize_source,
        build_sdist=build_remote_sdist,
        read_wheel=_read_wheel,
        **kwargs,
    )
