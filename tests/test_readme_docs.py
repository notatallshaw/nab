"""Parsed documentation examples and documentation links."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import tomli

from nab.config.model import plan_targets, read_pyproject_config
from nab.config.registry import OPTIONS
from nab_provider.sources.vcs_admission import (
    UnsupportedVcsError,
    VcsConfig,
    admit_vcs_url,
)

from ._markdown import fenced_blocks

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
INDEX = ROOT / "docs" / "README.md"
TUTORIAL = ROOT / "docs" / "tutorial" / "getting-started.md"
USE_THE_LOCK = ROOT / "docs" / "how-to" / "use-the-lock.md"
ARCHIVE_SOURCES = ROOT / "docs" / "how-to" / "archive-sources.md"
VCS_GUIDE = ROOT / "docs" / "how-to" / "vcs.md"

SITE_PAGES = (INDEX, TUTORIAL, USE_THE_LOCK, ARCHIVE_SOURCES)

PINNED_URL = f"git+https://github.com/myorg/pkg.git@{'0' * 40}"

_MARKDOWN_LINK = re.compile(r"\[[^]]+\]\((?P<target>[^)#]+\.md)(?:#[^)]*)?\)")
_STABLE_DOCS_ROOT = "https://nab.readthedocs.io/en/stable/"
_STABLE_DOCS_LINK = re.compile(rf"{re.escape(_STABLE_DOCS_ROOT)}[^)\s>]*")


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _heading_slugs(path: Path) -> set[str]:
    """Return the URL slugs for Markdown headings in ``path``."""
    slugs: set[str] = set()
    fenced = False

    for line in _text(path).splitlines():
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced and re.match(r"^#{1,6} ", line):
            heading = line.lstrip("#").strip()
            slug = re.sub(r"-+", "-", re.sub(r"[^\w]+", "-", heading.casefold()))
            slugs.add(slug.strip("-"))

    return slugs


def _section(path: Path, title: str) -> str:
    """Return a level-two section, including any nested headings."""
    body: list[str] = []
    found = False
    fenced = False

    for line in _text(path).splitlines():
        if not fenced and line.startswith("## "):
            heading = line.removeprefix("## ").replace("`", "").strip()
            heading = heading.removesuffix(" (default)")
            if found:
                break
            found = heading == title
            continue

        if found:
            body.append(line)
        if line.startswith("```"):
            fenced = not fenced

    assert found, f"{path.relative_to(ROOT)} has no {title!r} section"
    return "\n".join(body).strip()


def _documented_vcs_default() -> VcsConfig:
    """Parse the default VCS block through nab's configuration registry."""
    blocks = [
        body
        for lang, body in fenced_blocks(_section(VCS_GUIDE, "Default VCS policy"))
        if lang == "toml"
    ]
    assert len(blocks) == 1, "the default VCS section must contain one TOML block"

    spec = next(option for option in OPTIONS if option.key == "vcs")
    table = tomli.loads(blocks[0])["tool"]["nab"]["vcs"]
    parsed = spec.parse(table, "docs/how-to/vcs.md")

    assert isinstance(parsed, VcsConfig)
    return parsed


def test_documented_vcs_default_is_the_shipped_default() -> None:
    """The documented VCS block matches every shipped default."""
    assert _documented_vcs_default() == VcsConfig()


def test_documented_vcs_default_requires_a_declaration() -> None:
    """A pin alone cannot grant permission to a direct URL."""
    with pytest.raises(UnsupportedVcsError, match=r'vcs\.policy is "declared"'):
        admit_vcs_url(PINNED_URL, _documented_vcs_default())


@pytest.mark.parametrize("page", [README, TUTORIAL], ids=lambda page: page.name)
def test_intro_project_plans_universal_targets(tmp_path: Path, page: Path) -> None:
    """The complete example must load and plan its declared matrix."""
    blocks = [
        block
        for language, block in fenced_blocks(_text(page))
        if language == "toml" and "project" in tomli.loads(block)
    ]

    assert len(blocks) == 1

    path = tmp_path / "pyproject.toml"
    path.write_text(blocks[0], encoding="utf-8")
    config = read_pyproject_config(path, discover_workspace=False)

    assert len(plan_targets(config)) == 8


def test_readme_stable_documentation_links_exist_locally() -> None:
    """Every stable documentation URL names a page built from this tree."""
    missing: list[str] = []
    for url in _STABLE_DOCS_LINK.findall(_text(README)):
        relative, _, fragment = url.removeprefix(_STABLE_DOCS_ROOT).partition("#")
        page = (
            INDEX
            if not relative
            else ROOT / "docs" / f"{relative.removesuffix('.html')}.md"
        )
        if not page.is_file() or (fragment and fragment not in _heading_slugs(page)):
            missing.append(url)

    assert missing == []


@pytest.mark.parametrize("page", SITE_PAGES, ids=lambda path: path.name)
def test_relative_document_links_exist(page: Path) -> None:
    """Every linked Markdown page resolves from the page carrying it."""
    missing = [
        target
        for target in _MARKDOWN_LINK.findall(_text(page))
        if not (page.parent / target).is_file()
    ]
    assert missing == []
