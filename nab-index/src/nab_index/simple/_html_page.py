"""HTML tokenizing for :pep:`503` project pages.

Imported only when an HTML project page is parsed.
"""

from __future__ import annotations

from html.parser import HTMLParser

from nab_candidates.records import Record

from .._compat import override
from ._repository_version import check_repository_version

__all__ = [
    "Anchor",
    "ProjectPageParser",
]

_REQUIRES_PYTHON_ATTR = "data-requires-python"
_YANKED_ATTR = "data-yanked"
_CORE_METADATA_ATTR = "data-core-metadata"
_LEGACY_METADATA_ATTR = "data-dist-info-metadata"
_UPLOAD_TIME_ATTR = "data-upload-time"
_REPOSITORY_VERSION_META = "pypi:repository-version"

# HTML's ASCII whitespace set: a URL attribute's value may be surrounded by it.
_HTML_WHITESPACE = "\t\n\f\r "


class Anchor(Record):
    """One ``<a>`` link on a project page.

    ``metadata`` is the :pep:`714` ``data-core-metadata`` value, falling back
    to the legacy ``data-dist-info-metadata`` when only that is set, and
    ``None`` when the anchor declares neither.

    ``upload_time`` is the ``data-upload-time`` value. No specification
    covers it (:pep:`700` defines ``upload-time`` for the JSON serialization
    only), so an index is free to omit it, and PyPI and download.pytorch.org
    both do. It is read because it is the only upload time an HTML page can
    carry.
    """

    __slots__ = __match_args__ = (
        "href",
        "requires_python",
        "metadata",
        "yanked",
        "upload_time",
    )

    href: str
    requires_python: str | None
    metadata: str | None
    yanked: bool | str
    upload_time: str | None

    def __init__(
        self,
        href: str,
        *,
        requires_python: str | None,
        metadata: str | None,
        yanked: bool | str,
        upload_time: str | None,
    ) -> None:
        self.href = href
        self.requires_python = requires_python
        self.metadata = metadata
        self.yanked = yanked
        self.upload_time = upload_time


def _anchor(attrs: list[tuple[str, str | None]]) -> Anchor | None:
    """Return an :class:`Anchor`, or ``None`` if ``href`` is absent or bare."""
    fields = dict(attrs)
    href = fields.get("href")
    if href is None:
        return None

    metadata = fields.get(_CORE_METADATA_ATTR)
    if metadata is None:
        metadata = fields.get(_LEGACY_METADATA_ATTR)

    yanked = fields.get(_YANKED_ATTR, False)
    if yanked is None or yanked == "":
        yanked = True

    return Anchor(
        href.strip(_HTML_WHITESPACE),
        requires_python=fields.get(_REQUIRES_PYTHON_ATTR),
        metadata=metadata,
        yanked=yanked,
        upload_time=fields.get(_UPLOAD_TIME_ATTR),
    )


class ProjectPageParser(HTMLParser):
    """Collect a project page's anchors and its first ``<base href>``.

    Also records whether the page declares the :pep:`629` repository version.
    """

    def __init__(self, page_url: str) -> None:
        super().__init__()
        self._page_url = page_url
        self.anchors: list[Anchor] = []
        self.base_href: str | None = None
        self.declares_repository_version = False

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "meta":
            fields = dict(attrs)
            if fields.get("name") == _REPOSITORY_VERSION_META:
                self.declares_repository_version = True
                check_repository_version(fields.get("content"), self._page_url)
            return

        if tag == "base":
            if self.base_href is None:
                for name, value in attrs:
                    if name == "href":
                        self.base_href = (
                            None if value is None else value.strip(_HTML_WHITESPACE)
                        )
                        break
            return

        if tag != "a":
            return
        anchor = _anchor(attrs)
        if anchor is not None:
            self.anchors.append(anchor)
