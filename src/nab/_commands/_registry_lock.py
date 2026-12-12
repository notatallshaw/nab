"""Reuse a fresh registry result from an earlier read-only solve."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sys
import time
from contextlib import contextmanager
from functools import partial
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING

from nab_index.atomic import atomic_write_text
from nab_index.cache import (
    LockResultCache,
    capture_cache_reads,
    invalidate_cache_reads,
    verify_cache_reads,
)
from nab_project import toml_io
from nab_project.lockfile.check import can_reuse_pylock_document

from .._compat import override

if TYPE_CHECKING:
    from collections.abc import Generator

    from nab_index.cache import CacheReadEvidence
    from nab_project.inputs import ResolveInputs
    from nab_project.lockfile.evidence import InputSnapshot
    from nab_project.lockfile.model import Provenance


_SOLVER_PACKAGES = (
    "nab",
    "nab_candidates",
    "nab_index",
    "nab_markersets",
    "nab_project",
    "nab_provider",
    "nab_resolver",
    "packaging",
)
_TIME_LINE = re.compile(r"(?m)^created-at = [0-9T:.+\-]+$")


def _solver_identity() -> str:
    """Separate releases and editable builds even when their versions match."""
    identity = hashlib.sha256(sys.version.encode())
    for name in _SOLVER_PACKAGES:
        spec = find_spec(name)
        if spec is None or spec.origin is None:
            msg = f"no source identity for {name}"
            raise ValueError(msg)

        source = Path(spec.origin).parent
        modules = (
            path for path in source.rglob("*") if path.suffix in (".py", ".so", ".pyd")
        )
        for path in sorted(modules):
            key = path.relative_to(source).as_posix()
            identity.update(f"{name}/{key}\0".encode())
            identity.update(hashlib.sha256(path.read_bytes()).digest())

    return identity.hexdigest()


class _CacheWarnings(logging.Handler):
    """Decline a saved result when it would hide a resolver warning."""

    @override
    def emit(self, record: logging.LogRecord) -> None:  # noqa: ARG002 - match Handler.emit
        invalidate_cache_reads()


class _ExpiredRegistryResultError(Exception):
    """The saved result became stale before it could replace the output."""


def _require_fresh(window: tuple[int, int]) -> None:
    if not window[0] <= int(time.time()) < window[1]:
        raise _ExpiredRegistryResultError


class RegistryLockReplay:
    """Bind a verified solve and emitted bytes to their cache and destination."""

    def __init__(
        self, directory: Path, target: Path, selection: tuple[str, ...]
    ) -> None:
        """Prepare the cache slot for a fresh PEP 751 file."""
        self.directory = directory
        self.target = target
        self._selection = list(selection)
        self._cache = LockResultCache(directory, target)
        self._capture_identity: str | None = None

    @contextmanager
    def capture(self) -> Generator[CacheReadEvidence, None, None]:
        """Collect disk evidence while the ordinary resolver is running."""
        root = logging.getLogger()
        handler = _CacheWarnings(logging.WARNING)
        root.addHandler(handler)
        try:
            with capture_cache_reads(self.directory) as evidence:
                try:
                    self._capture_identity = _solver_identity()
                except (OSError, ValueError):
                    evidence.invalidate()

                yield evidence
        finally:
            root.removeHandler(handler)

    def store(self, evidence: CacheReadEvidence, text: str, summary: str) -> None:
        """Publish the actual emitted text with the evidence for its solve."""
        if not (evidence.reusable and evidence.records):
            return

        try:
            identity = _solver_identity()
        except (OSError, ValueError):
            return
        if identity != self._capture_identity:
            return

        header = json.dumps(
            [identity, self._selection, evidence.records, summary],
            separators=(",", ":"),
        )
        self._cache.write(header.encode() + b"\n" + text.encode())

    def replay(  # noqa: PLR0911 - each verification failure declines reuse
        self,
        inputs: ResolveInputs,
        current_inputs: InputSnapshot,
        provenance: Provenance,
    ) -> str | None:
        """Write the verified result with this invocation's creation time."""
        saved = self._cache.read()
        if saved is None:
            return None

        try:
            header, raw_text = saved.split(b"\n", 1)
            identity, selection, records, summary = json.loads(header)
            if (
                not isinstance(records, dict)
                or not isinstance(summary, str)
                or selection != self._selection
            ):
                return None

            text = raw_text.decode()
            current = provenance.to_block()
            document = toml_io.loads(text)
            emitted = toml_io.require_table(
                toml_io.tool_nab_section(document), "cached lock [tool.nab]"
            )
            emitted["created-at"] = current["created-at"]
            if emitted != {**current, "validation": emitted["validation"]}:
                return None

            if not can_reuse_pylock_document(document, current_inputs, inputs):
                return None

            if identity != _solver_identity():
                return None

            fresh = verify_cache_reads(self.directory, records)
            if fresh is None:
                return None

            timestamp = current["created-at"].isoformat()
            text, count = _TIME_LINE.subn(f"created-at = {timestamp}", text)
            if count != 1 or toml_io.loads(text) != document:
                return None
        except (OSError, ValueError, TypeError, LookupError, RecursionError):
            return None

        # Validation and staging can both outlast the HTTP freshness window.
        try:
            atomic_write_text(
                self.target, text, before_replace=partial(_require_fresh, fresh)
            )
        except _ExpiredRegistryResultError:
            return None
        return summary
