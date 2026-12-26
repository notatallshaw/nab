"""In-memory fetch coordinator for project and CLI tests.

Use the provider's in-memory index with the project's source, build and wheel
handlers. Tests supply the sdist's pyproject as TOML text.
"""

from __future__ import annotations

from asyncio import run
from typing import TYPE_CHECKING

from nab_index.simple.local import LocalIndexClient
from nab_project._build.remote import build_remote_sdist
from nab_project._sources.materialize import materialize_source
from nab_project.toml_io import loads_if_valid
from nab_provider.testing import make_coordinator as _make_coordinator

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from typing_extensions import TypedDict, TypeVar, Unpack

    from nab_project.inputs import ResolveInputs
    from nab_provider.fetch_port import RangeMetadataResult
    from nab_provider.index.files import SdistFile, WheelFile
    from nab_provider.testing import FakeFetchPort

    _BuildInputs = TypeVar("_BuildInputs", bound=ResolveInputs | None, default=None)
    _Listing = Sequence[WheelFile | SdistFile]

    class _IndexFixtures(TypedDict, total=False, closed=True):
        """Provider fixtures the project can supply in addition to its handlers."""

        package: str
        listings: Mapping[str, _Listing] | None
        metadata_text: str | None
        metadata_by_version: Mapping[str, str | None] | None
        metadata_by_url: Mapping[str, str | None] | None
        auto_metadata: bool
        sdist_pkg_info: str | None
        sdist_pkg_info_by_version: Mapping[str, str | None] | None
        range_result: RangeMetadataResult | None
        range_error: BaseException | None
        range_by_url: Mapping[str, RangeMetadataResult] | None
        sdist_archive: bytes | None
        sdist_archive_error: BaseException | None
        offline: bool
        pending_listings: Mapping[str, _Listing] | None


__all__ = ["make_coordinator"]


def _read_wheel(path: Path) -> str | None:
    """Exercise the real local index for a wheel served by the fixture."""
    client = LocalIndexClient(path.parent.as_uri())
    return run(client.get_metadata_text("", "", path.as_uri()))


def make_coordinator(
    wheels: _Listing | None = None,
    *,
    build_config: _BuildInputs | None = None,
    sdist_pyproject_toml: str | None = None,
    **responses: Unpack[_IndexFixtures],
) -> FakeFetchPort[_BuildInputs]:
    """Build the provider's fake with nab-project's host handlers wired in."""
    return _make_coordinator(
        wheels,
        build_config=build_config,
        sdist_pyproject=(
            None
            if sdist_pyproject_toml is None
            else loads_if_valid(sdist_pyproject_toml)
        ),
        materialize=materialize_source,
        build_sdist=build_remote_sdist,
        read_wheel=_read_wheel,
        **responses,
    )
