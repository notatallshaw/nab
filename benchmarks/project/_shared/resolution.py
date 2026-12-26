"""Shared decisions about resolver outcomes in the project benchmarks."""

from __future__ import annotations

from nab_resolver.errors import ResolutionError, ResolutionTerminatedError


def proved_conflict(error: BaseException | None) -> bool:
    """Distinguish a conflict proof from a limit or fault's diagnostic graph."""
    return (
        isinstance(error, ResolutionError)
        and not isinstance(error, ResolutionTerminatedError)
        and error.incompatibility is not None
    )
