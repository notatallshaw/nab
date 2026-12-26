"""Read source-distribution metadata from real tar and ZIP archives."""

from __future__ import annotations

import io
import tarfile
from typing import TYPE_CHECKING

import pytest

from nab_index.archive.sdist import _sdist_member_top_level, read_sdist_metadata
from nab_test_support import get_int_max_str_digits
from nab_test_support.archives import build_tarball, build_zip

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

requires_int_limit = pytest.mark.skipif(
    get_int_max_str_digits() == 0, reason="requires an enabled integer conversion limit"
)


@pytest.mark.parametrize("build_archive", [build_tarball, build_zip])
@pytest.mark.parametrize(
    ("members", "expected"),
    [
        ([("pkg-1/PKG-INFO", b"metadata")], ("metadata", None)),
        (
            [("pkg-1/PKG-INFO", b"metadata"), ("pkg-1/pyproject.toml", b"project")],
            ("metadata", "project"),
        ),
        (
            [("pkg-1/PKG-INFO", b"first"), ("pkg-1/PKG-INFO", b"second")],
            ("first", None),
        ),
        (
            [
                ("pkg-1/PKG-INFO", b"one"),
                ("other-1/PKG-INFO", b"two"),
                ("other-1/pyproject.toml", b"project"),
            ],
            (None, None),
        ),
        (
            [("pkg-1/PKG-INFO", b"metadata"), ("other-1/pyproject.toml", b"other")],
            ("metadata", None),
        ),
        (
            [
                ("PKG-INFO", b"root"),
                ("pkg-1/deep/PKG-INFO", b"deep"),
                ("pkg-1/deep/pyproject.toml", b"deep"),
                ("pkg-1/setup.py", b"setup"),
            ],
            (None, None),
        ),
        (
            [
                ("PKG-INFO", b"root"),
                ("pkg-1/setup.py", b"setup"),
                ("pkg-1/PKG-INFO", b"metadata"),
            ],
            ("metadata", None),
        ),
        ([("pkg-1/PKG-INFO", b"\xff")], None),
    ],
    ids=[
        "pkg-info",
        "paired",
        "duplicate",
        "ambiguous",
        "sibling-pyproject",
        "outside-root",
        "canonical-root",
        "invalid-utf8",
    ],
)
def test_sdist_metadata_comes_from_one_root(
    build_archive: Callable[[Iterable[tuple[str, bytes]]], bytes],
    members: list[tuple[str, bytes]],
    expected: tuple[str | None, str | None] | None,
) -> None:
    assert read_sdist_metadata(build_archive(members)) == expected


def test_tar_metadata_skips_a_directory_named_pkg_info() -> None:
    archive = build_tarball([("pkg-1/PKG-INFO", None), ("pkg-1/setup.py", b"setup")])
    assert read_sdist_metadata(archive) == (None, None)


def test_zip_metadata_skips_a_directory_named_pkg_info() -> None:
    archive = build_zip([("pkg-1/PKG-INFO/", b""), ("pkg-1/setup.py", b"setup")])
    assert read_sdist_metadata(archive) == (None, None)


@pytest.mark.parametrize("name", ["", "./", "/abs", "/"])
def test_sdist_member_top_level_rejects_empty_or_absolute(name: str) -> None:
    # Empty and absolute names have depth -1 so both readers skip them.
    assert _sdist_member_top_level(name) == (-1, "", "")


# A digit run just past CPython's int-from-string limit.
_OVERSIZED_DIGITS = "1" * (get_int_max_str_digits() or 4300) + "1"


def _build_pax_sparse_map_tarball(sparse_map: str) -> bytes:
    """Build a tar.gz whose first member carries a PAX ``GNU.sparse.map`` record.

    Include a valid PKG-INFO after the sparse member so the test reaches
    the unreadable-archive result even though the expected metadata is present.
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
        sparse = tarfile.TarInfo("pkg-1.0/sparse")
        sparse.pax_headers = {"GNU.sparse.map": sparse_map}
        tar.addfile(sparse, io.BytesIO(b""))
        pkg_info = b"Metadata-Version: 2.1\nName: pkg\n"
        info = tarfile.TarInfo("pkg-1.0/PKG-INFO")
        info.size = len(pkg_info)
        tar.addfile(info, io.BytesIO(pkg_info))
    return buf.getvalue()


class TestUnreadableTarMetadata:
    """Detect damaged source archives before caching their metadata."""

    def test_returns_none_on_tar_error(self) -> None:
        assert read_sdist_metadata(b"not-a-tarball") is None

    @pytest.mark.parametrize(
        "sparse_map",
        [
            pytest.param(
                _OVERSIZED_DIGITS + ",1",
                marks=requires_int_limit,
            ),
            "nope,1",
        ],
        ids=["digits-past-int-limit", "non-numeric"],
    )
    def test_returns_none_when_gnu_sparse_map_will_not_convert(
        self, sparse_map: str
    ) -> None:
        """A ``GNU.sparse.map`` that tarfile cannot convert reads as unreadable."""
        body = _build_pax_sparse_map_tarball(sparse_map)
        assert read_sdist_metadata(body) is None

    @pytest.mark.parametrize("link_type", [tarfile.SYMTYPE, tarfile.LNKTYPE])
    def test_returns_none_when_pkg_info_is_a_broken_link(
        self, link_type: bytes
    ) -> None:
        """A PKG-INFO that is a link to an absent member makes the archive unreadable."""
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            directory = tarfile.TarInfo("pkg-1.0")
            directory.type = tarfile.DIRTYPE
            tar.addfile(directory)
            link = tarfile.TarInfo("pkg-1.0/PKG-INFO")
            link.type = link_type
            link.linkname = "pkg-1.0/absent"
            tar.addfile(link)
        assert read_sdist_metadata(buf.getvalue()) is None

    @pytest.mark.parametrize(
        "links",
        [
            [("pkg-1.0/PKG-INFO", "PKG-INFO")],
            [("pkg-1.0/PKG-INFO", "other"), ("pkg-1.0/other", "PKG-INFO")],
        ],
        ids=["self", "two-member-cycle"],
    )
    def test_returns_none_when_pkg_info_symlinks_form_a_cycle(
        self, links: list[tuple[str, str]]
    ) -> None:
        """A PKG-INFO symlink cycle never resolves, so it makes the archive unreadable."""
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            directory = tarfile.TarInfo("pkg-1.0")
            directory.type = tarfile.DIRTYPE
            tar.addfile(directory)
            for name, linkname in links:
                link = tarfile.TarInfo(name)
                link.type = tarfile.SYMTYPE
                link.linkname = linkname
                tar.addfile(link)
        assert read_sdist_metadata(buf.getvalue()) is None
