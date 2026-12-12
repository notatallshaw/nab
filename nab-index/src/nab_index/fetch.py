"""Transport prefetch settings and wheel metadata read outcomes."""

from __future__ import annotations

import enum

from ._records import Record


class PrefetchSettings:
    """Version windows to prefetch; None leaves the caller's default in place."""

    __slots__ = ("lookahead_versions", "metadata_versions", "root_metadata_versions")

    def __init__(
        self,
        *,
        metadata_versions: int | None = None,
        lookahead_versions: int | None = None,
        root_metadata_versions: int | None = None,
    ) -> None:
        """Set the listing, root and lookahead windows. Zero disables a window."""
        if metadata_versions is not None and metadata_versions < 0:
            msg = "metadata_versions must be non-negative"
            raise ValueError(msg)
        if lookahead_versions is not None and lookahead_versions < 0:
            msg = "lookahead_versions must be non-negative"
            raise ValueError(msg)
        if root_metadata_versions is not None and root_metadata_versions < 0:
            msg = "root_metadata_versions must be non-negative"
            raise ValueError(msg)

        self.metadata_versions = metadata_versions
        self.lookahead_versions = lookahead_versions
        self.root_metadata_versions = root_metadata_versions


class RangeOutcome(enum.Enum):
    """How a read obtained a remote wheel's metadata."""

    PARTIAL = "partial"
    FULL_BODY = "full-body"
    UNSUPPORTED = "unsupported"
    MISSING = "missing"


class RangeMetadataResult(Record):
    """The recovered METADATA text and the outcome that produced it."""

    __slots__ = __match_args__ = ("text", "outcome")

    text: str | None
    outcome: RangeOutcome

    def __init__(self, text: str | None, outcome: RangeOutcome) -> None:
        """Pair recovered metadata with its acquisition outcome."""
        self.text = text
        self.outcome = outcome
