"""Library imports defer work without changing the interpreter's import policy."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from .lazy_import_checks import CASES


@pytest.mark.parametrize("case", CASES)
def test_library_import_in_a_fresh_interpreter(case: str) -> None:
    script = Path(__file__).with_name("lazy_import_checks.py")
    options = ["-X", "lazy_imports=normal"] if sys.version_info >= (3, 15) else []
    subprocess.run(  # noqa: S603 - run the checked cases in a fresh interpreter
        [sys.executable, *options, str(script), case], check=True
    )


@pytest.mark.skipif(sys.implementation.name != "cpython", reason="uses -X importtime")
def test_cache_verify_does_not_load_file_selection(tmp_path: Path) -> None:
    result = subprocess.run(  # noqa: S603 - Run the cache command in a fresh interpreter.
        [
            sys.executable,
            "-X",
            "importtime",
            "-m",
            "nab",
            "cache",
            "verify",
            "--cache-dir",
            str(tmp_path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    modules = {
        line.rpartition("|")[2].strip()
        for line in result.stderr.splitlines()
        if line.startswith("import time:")
    }
    assert "nab_index.cache._store" in modules
    assert "nab_provider.store" not in modules
