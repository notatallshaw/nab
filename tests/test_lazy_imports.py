"""Library imports defer work without changing the interpreter's import policy."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from ._subprocess import run_python, unmeasured_subprocess_env
from .lazy_import_checks import CASES


@pytest.mark.parametrize("case", CASES)
def test_library_import_in_a_fresh_interpreter(case: str) -> None:
    script = Path(__file__).with_name("lazy_import_checks.py")
    options = ["-X", "lazy_imports=normal"] if sys.version_info >= (3, 15) else []

    result = run_python(*options, script, case, env=unmeasured_subprocess_env())

    assert result.returncode == 0, result.stderr
