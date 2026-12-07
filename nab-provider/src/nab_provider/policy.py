"""Configuration policies for dependency resolution."""

from __future__ import annotations

import enum

__all__ = [
    "BuildPolicy",
    "DecisionOrder",
    "DistPolicy",
    "ExtrasMode",
    "MetadataPolicy",
    "ResolutionStrategy",
    "ResolveMode",
]


class ExtrasMode(enum.Enum):
    """How to handle missing extras (not in Provides-Extra)."""

    WARN = "warn"
    """Log a warning and drop the extra, as pip does."""

    ERROR_USER = "error_user"
    """Error for user-provided extras, warn for transitive."""

    BACKTRACK = "backtrack"
    """Error for user-provided extras; reject the version for a transitive one."""


class ResolveMode(enum.Enum):
    """How many targets one resolve covers."""

    SPECIFIC = "specific"
    """One target: the host, or an impersonated marker environment (default)."""

    UNIVERSAL = "universal"
    """One target per tuple declared in ``[tool.nab.matrix]``.

    The multi-target lockfile format it produces is *experimental*.
    """


class DistPolicy(enum.Enum):
    """Installation artifacts for a selected release."""

    WHEEL_ONLY = "wheel-only"
    """Reject sdists; wheels only.  Mirrors pip's ``--only-binary <pkg>``."""

    WHEEL_OR_SDIST = "wheel-or-sdist"
    """Record available wheels and the sdist for the selected release (default)."""

    SDIST_IF_NEEDED = "sdist-if-needed"
    """Keep an sdist unless compatible wheels cover the required targets."""

    SDIST_ONLY = "sdist-only"
    """Require an sdist for installation; metadata policy controls wheel reads."""


class MetadataPolicy(enum.Enum):
    """Which artifact supplies dependency metadata for a selected release."""

    MATCH_ARTIFACT = "match-artifact"
    """Use the target's preferred install artifact, including source-only policy."""

    PREFER_WHEEL = "prefer-wheel"
    """Allow compatible wheel metadata when installation requires an sdist."""


class BuildPolicy(enum.Enum):
    """How permissive the resolver is about invoking PEP 517 backends.

    Three levels, strictest to most permissive.  Every level reads static
    metadata from every source it admits; they differ in what may fall through
    to a backend when that read returns nothing usable.
    """

    NEVER = "never"
    """Static metadata only.

    Wheels, sdists, local checkouts, VCS clones and archive sources are all
    read statically.  One that cannot be read that way raises
    :class:`UnsupportedSdistError`, which skips a PyPI sdist version but ends
    the resolve for a declared source.
    """

    BUILD_LOCAL = "build-local"
    """Static metadata everywhere, plus PEP 517 builds on local checkouts (default).

    Adds backend invocation for ``[[tool.nab.local-sources]]`` entries and
    workspace members when their ``pyproject.toml`` cannot be read
    statically.  VCS clones, archive sources, and remote PyPI sdists remain
    static-only.
    """

    BUILD_REMOTE = "build-remote"
    """Builds extend to VCS clones, archive sources and remote PyPI sdists.

    The backend runs on those trees when their metadata is dynamic and has no
    static fallback.
    """


class ResolutionStrategy(enum.Enum):
    """Which version the resolver picks within an allowed range.

    Mirrors uv's ``--resolution`` flag.  ``LOWEST_DIRECT`` catches missing
    ``>=`` bounds without dragging the whole transitive graph to its floor.
    """

    HIGHEST = "highest"
    """Newest compatible version (default)."""

    LOWEST = "lowest"
    """Oldest compatible version, transitively."""

    LOWEST_DIRECT = "lowest-direct"
    """Oldest for direct deps; newest for transitive deps."""


class DecisionOrder(enum.Enum):
    """Whether arrived listings may steer which package is decided next."""

    ARRIVAL = "arrival"
    """Rank on what has already landed, so the search keeps moving."""

    STABLE = "stable"
    """Wait for each listing, so the sort key cannot see arrival order (default)."""
