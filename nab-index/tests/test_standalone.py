"""Exercise the installed index client without an HTTP backend or resolver."""

from __future__ import annotations

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from nab_index.simple.files import WheelFile, with_requires_python
from nab_index.simple.local import LocalIndexClient
from nab_index.simple.yanked import mark_yanked


def test_local_wheelhouse() -> None:
    with TemporaryDirectory() as directory:
        root = Path(directory)
        wheel = root / "demo-1.0-py3-none-any.whl"
        wheel.touch()

        client = LocalIndexClient(root.as_uri())
        listing = asyncio.run(client.get_listing("demo"))

        (file,) = listing.files
        assert isinstance(file, WheelFile)
        assert file.local_path == wheel

        withdrawn = mark_yanked(file, reason="broken")
        updated = with_requires_python(withdrawn, ">=3.11")

        assert withdrawn != file
        assert updated.yanked == "broken"
        assert updated.requires_python == ">=3.11"
        assert withdrawn.requires_python is None


if __name__ == "__main__":
    test_local_wheelhouse()
