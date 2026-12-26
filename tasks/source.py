"""Read the syntax tree of a module in the checkout."""

from __future__ import annotations

import ast
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


def parse_module(path: Path) -> ast.Module:
    """Keep the source docstrings even when the tool runs under Python -OO."""
    source = path.read_bytes()
    if sys.version_info >= (3, 13):
        return ast.parse(source, filename=str(path), optimize=0)

    return ast.parse(source, filename=str(path))
