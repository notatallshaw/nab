from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from .._http_server import serve_directory


@pytest.fixture
def directory_index(tmp_path: Path) -> Iterator[tuple[Path, str]]:
    """Serve a local package fixture through the ordinary HTTP index client."""
    index = tmp_path / "simple"
    index.mkdir()
    with serve_directory(index) as url:
        yield index, url
