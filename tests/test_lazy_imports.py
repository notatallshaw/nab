"""Library imports defer work without changing the interpreter's import policy."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from ._subprocess import unmeasured_subprocess_env
from .lazy_import_checks import CASES


@pytest.mark.parametrize("case", CASES)
def test_library_import_in_a_fresh_interpreter(case: str) -> None:
    script = Path(__file__).with_name("lazy_import_checks.py")
    options = ["-X", "lazy_imports=normal"] if sys.version_info >= (3, 15) else []
    subprocess.run(  # noqa: S603 - run the checked cases in a fresh interpreter
        [sys.executable, *options, str(script), case],
        env=unmeasured_subprocess_env(),
        check=True,
    )
