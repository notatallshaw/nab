"""Check the modules loaded by a fresh resolver import."""

from __future__ import annotations

import os
import subprocess
import sys
from importlib import import_module
from importlib.util import find_spec
from pkgutil import walk_packages


def test_resolver_import_footprint() -> None:
    """Import the resolver and check that it leaves unused modules unloaded."""
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in {"COVERAGE_PROCESS_CONFIG", "COVERAGE_PROCESS_START"}
    }
    subprocess.run([sys.executable, __file__], env=env, check=True)  # noqa: S603


def check_resolver_imports(*, stdlib_only: bool) -> None:
    """Import every resolver module in the fresh interpreter."""
    if stdlib_only:
        assert find_spec("typing_extensions") is None

    resolver = import_module("nab_resolver")
    modules = sorted(
        module.name for module in walk_packages(resolver.__path__, "nab_resolver.")
    )
    assert modules, "resolver installation exposes no submodules"
    for name in modules:
        import_module(name)

    assert "dataclasses" not in sys.modules
    assert "typing_extensions" not in sys.modules


if __name__ == "__main__":
    check_resolver_imports(stdlib_only="--stdlib-only" in sys.argv[1:])
