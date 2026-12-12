"""Select the declaration format read by resolution and lock validation."""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING

from .. import toml_io

if TYPE_CHECKING:
    from pathlib import Path

    from .prepared import PreparedProjectInput

__all__ = [
    "InputFormat",
    "read_input_document",
]


class InputFormat(Enum):
    """The declaration format of a local resolution input."""

    PROJECT = "project"
    SCRIPT = "script"


def read_input_document(
    path: Path,
    *,
    input_format: InputFormat = InputFormat.PROJECT,
    project_input: PreparedProjectInput | None = None,
) -> dict[str, object]:
    """Read declarations in the project-shaped view used by the lock pipeline."""
    if project_input is not None:
        if input_format is InputFormat.SCRIPT:
            msg = "a script cannot use a prepared project input"
            raise ValueError(msg)
        return project_input.read(path)
    if input_format is InputFormat.SCRIPT:
        # Only script inputs need Python's encoding detection and the PEP 723 parser.
        from .script import read_script_metadata  # noqa: PLC0415

        return read_script_metadata(path).project_document()
    return toml_io.load_path(path)
