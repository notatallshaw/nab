"""Inspect dependency marker syntax without constructing marker sets."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from packaging._parser import Value, Variable
from packaging.markers import Marker

if TYPE_CHECKING:
    from packaging._parser import MarkerItem, MarkerList

__all__ = ["extra_equality_name", "requires_named_extra"]

NATIVE_MARKER_STR: Final = Marker.__str__


def marker_terms(marker: Marker) -> MarkerList:
    """Read the parsed comparison operands without serializing them."""
    return marker._markers  # noqa: SLF001


def extra_equality_name(marker: Marker) -> str | None:
    """Return the normalized name for ``extra == "name"`` or its reverse."""
    if type(marker) is not Marker:
        return None

    terms = marker_terms(marker)
    if len(terms) == 1 and isinstance(terms[0], tuple):
        return _extra_equality(terms[0])
    return None


def _extra_equality(atom: MarkerItem) -> str | None:
    left, op, right = atom
    if isinstance(right, Variable):
        left, right = right, left

    if (
        op.value == "=="
        and isinstance(left, Variable)
        and left.value == "extra"
        and isinstance(right, Value)
    ):
        return right.value or None
    return None


def requires_named_extra(marker: Marker) -> bool:
    """Whether an equality in the marker requires a nonempty extra.

    An unrecognized comparison may hold without an extra. In a disjunction
    each alternative must require an extra before the whole marker does.
    """
    if type(marker) is not Marker:
        return False

    # Read the parsed operands: a quote inside a literal can look like another
    # comparison if the marker is formatted and parsed a second time.
    return _requires_named_extra(marker_terms(marker))


def _requires_named_extra(node: MarkerList) -> bool:
    required = False
    for item in node:
        if item == "or":
            if not required:
                return False

            required = False
        elif isinstance(item, list):
            required |= _requires_named_extra(item)
        elif not isinstance(item, str):
            required |= _extra_equality(item) is not None
    return required
