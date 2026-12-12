"""Commands exercised through the real dispatcher."""

import json
from pathlib import Path
from typing import NoReturn

from nab.output import printer


def report_arguments(**values: object) -> None:
    """Report the received arguments, distinguishing paths from strings."""
    arguments = {
        name: {"path": str(value)} if isinstance(value, Path) else value
        for name, value in values.items()
    }
    printer().data(json.dumps(arguments))


def exit_command(code: int | str | None) -> NoReturn:
    """Exit with the supplied command result."""
    raise SystemExit(code)
