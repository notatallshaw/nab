"""Files and availability from one index lookup."""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from nab_provider.records import SdistFile, WheelFile

__all__ = ["ListingDiagnostics", "ListingResult"]


class ListingDiagnostics(NamedTuple):
    """File availability reported by one completed index lookup."""

    unreadable_only: bool = False
    unreachable_only: bool = False
    all_yanked: bool = False
    no_usable_file: bool = False

    def merge(self, other: ListingDiagnostics) -> ListingDiagnostics:
        """Combine availability reported by indexes consulted in one lookup."""
        return ListingDiagnostics(
            unreadable_only=self.unreadable_only or other.unreadable_only,
            unreachable_only=self.unreachable_only or other.unreachable_only,
            all_yanked=self.all_yanked or other.all_yanked,
            no_usable_file=self.no_usable_file or other.no_usable_file,
        )


_EMPTY_DIAGNOSTICS = ListingDiagnostics()


class ListingResult(NamedTuple):
    """The records and diagnostics from one index listing."""

    files: list[WheelFile | SdistFile]
    diagnostics: ListingDiagnostics = _EMPTY_DIAGNOSTICS
