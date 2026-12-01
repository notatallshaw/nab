"""Accept solver failures only when they carry a conflict proof."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nab_resolver.errors import ResolutionError, ResolutionTerminatedError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from packaging.ranges import VersionRange
    from packaging.version import Version

    from nab_resolver.resolver import Resolver


def resolve_or_prove_conflict(
    resolver: Resolver[str, Version], requirements: Mapping[str, VersionRange]
) -> dict[str, Version] | None:
    """Return the selected versions or None for a proved dependency conflict."""
    try:
        return resolver.resolve(requirements)
    except ResolutionError as error:
        if (
            isinstance(error, ResolutionTerminatedError)
            or error.incompatibility is None
        ):
            raise

        return None
