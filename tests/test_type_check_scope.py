"""Keep type checkers pointed at the source trees and standalone test files.

Nox passes the file list directly to mypy, ty, pyrefly and zuban. Pyright
reads only its configuration, so compare its include list with both path lists.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import tomli

REPO_ROOT = Path(__file__).resolve().parents[1]
NOXFILE = REPO_ROOT / "noxfile.py"
PYPROJECT = REPO_ROOT / "pyproject.toml"


def _nox_paths(name: str) -> set[str]:
    """Read a path list shared by the command-line checkers."""
    module = ast.parse(NOXFILE.read_text(encoding="utf-8"))
    for node in module.body:
        if not isinstance(node, ast.Assign):
            continue
        if any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return set(ast.literal_eval(node.value))

    msg = f"noxfile.py defines no {name}"
    raise AssertionError(msg)


def _tool_config(tool: str) -> dict[str, Any]:
    """One ``[tool.<name>]`` table from the root pyproject."""
    return tomli.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"][tool]


def test_pyright_include_covers_typed_trees_and_test_scripts() -> None:
    """pyright is run with no path argument, so include is its whole scope."""
    checked = _nox_paths("TYPED_TREES") | _nox_paths("TYPED_TEST_FILES")

    assert checked <= set(_tool_config("pyright")["include"])


def test_pyrefly_project_includes_covers_every_typed_tree() -> None:
    """A bare ``pyrefly check`` takes its scope from here, not from noxfile.py."""
    assert _nox_paths("TYPED_TREES") <= set(_tool_config("pyrefly")["project-includes"])


def test_mypy_path_covers_every_typed_tree() -> None:
    """Each tree is a package base; mypy and zuban both read this setting."""
    assert _nox_paths("TYPED_TREES") <= set(_tool_config("mypy")["mypy_path"])
