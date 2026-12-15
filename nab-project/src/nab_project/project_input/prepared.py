"""Operation-owned project declarations with change detection."""

from __future__ import annotations

from copy import copy
from typing import TYPE_CHECKING, NamedTuple

from .. import toml_io
from .errors import InputChangedError

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from pathlib import Path

__all__ = ["LocalInputSnapshot", "PreparedProjectInput"]


def _read_optional_file(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


class LocalInputSnapshot(NamedTuple):
    """Record a declaration path, the file it named, and its contents."""

    path: Path
    resolved_path: Path
    text: str | None

    @classmethod
    def capture(cls, path: Path) -> LocalInputSnapshot:
        """Record a local declaration file, including its absence."""
        path = path.absolute()
        resolved = path.resolve()
        return cls(path, resolved, _read_optional_file(resolved))

    def is_current(self) -> bool:
        """Check the resolved destination and text still match."""
        resolved = self.path.resolve()
        return (
            resolved == self.resolved_path
            and _read_optional_file(resolved) == self.text
        )


class PreparedProjectInput:
    """Keep a derived declaration view attached to its original source files."""

    def __init__(
        self,
        path: Path,
        original: Mapping[str, object],
        document: Mapping[str, object],
        *,
        identity: Mapping[str, object],
        local_inputs: Iterable[LocalInputSnapshot],
    ) -> None:
        """Own the declaration snapshot and the local files read to prepare it."""
        self._path = path.parent.resolve() / path.name
        self._original: Mapping[str, object] | bytes = toml_io.copy_table(original)
        self._document = toml_io.copy_table(document)
        self.identity: Mapping[str, object] = toml_io.copy_table(identity)
        self._local_inputs = tuple(local_inputs)

    def with_identity(self, identity: Mapping[str, object]) -> PreparedProjectInput:
        """Use another output identity with the same checked files and declarations."""
        prepared = copy(self)
        prepared.identity = toml_io.copy_table(identity)
        return prepared

    def read(self, path: Path) -> dict[str, object]:
        """Refuse changed source data before returning an independent document."""
        if path.parent.resolve() / path.name != self._path:
            msg = f"prepared input belongs to {self._path}, not {path}"
            raise InputChangedError(msg)

        contents = toml_io.project_bytes(self._path)
        original = self._original
        if contents != original:
            if isinstance(original, bytes):
                original = toml_io.loads(original.decode())
            if not toml_io.values_match(original, toml_io.loads(contents.decode())):
                msg = f"project inputs changed while locking: {self._path}"
                raise InputChangedError(msg)

            # Keep the verified file bytes so unchanged reads need no TOML parsing.
            self._original = contents

        for source in self._local_inputs:
            if not source.is_current():
                msg = f"project inputs changed while locking: {source.path}"
                raise InputChangedError(msg)

        return toml_io.copy_table(self._document)
