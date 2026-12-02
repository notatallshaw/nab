"""Sphinx configuration for the nab documentation site."""

from __future__ import annotations

import os

project = "nab"
author = "Damian Shaw"
copyright = "2026, Damian Shaw"  # noqa: A001 - Sphinx convention

extensions = [
    "myst_parser",
    "sphinx.ext.intersphinx",
    "sphinx_copybutton",
    "sphinx_design",
]

myst_enable_extensions = [
    "alert",
    "colon_fence",
    "deflist",
    "linkify",
    "tasklist",
]

myst_heading_anchors = 6

# These Markdown pages also render directly on GitHub. Their .rst wrappers
# include them and add Sphinx sidebar navigation at the published URLs.
exclude_patterns = [
    "_build",
    "README.md",
    "how-to/index.md",
    "reference/configuration.md",
    "reference/lockfile.md",
]

intersphinx_mapping = {
    "python": ("https://docs.python.org/3", None),
    "packaging": ("https://packaging.pypa.io/en/stable", None),
}

html_theme = "furo"
html_title = "nab"
html_static_path: list[str] = ["_static"]
html_css_files = ["custom.css"]

# Read the Docs serves several versions from one domain.  Without a canonical
# URL, search engines and link previews pick an arbitrary one.
html_baseurl = os.environ.get("READTHEDOCS_CANONICAL_URL", "")

source_suffix = {
    ".md": "markdown",
    ".rst": "restructuredtext",
}
