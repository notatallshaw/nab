"""Observe console shutdown and its resume callback in a dedicated process."""

import atexit
import sys
from pathlib import Path

from nab.cli import console_entry


def resume() -> None:
    """Write a buffered marker each time the console resumes the caller."""
    sys.stderr.write("+")
    if Path("fail-on-resume").is_file():
        message = "resume could not restore the caller"
        raise ValueError(message)


if __name__ == "__main__":
    atexit.register(Path("atexit.txt").touch)
    if Path("close-stdout").is_file():
        sys.stdout.close()
    console_entry(resume)
