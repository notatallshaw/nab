"""Inspect dependency marker syntax without constructing marker sets."""

from __future__ import annotations

from typing import TYPE_CHECKING

from packaging._parser import Value, Variable
from packaging.markers import Marker

if TYPE_CHECKING:
    from packaging._parser import MarkerList

__all__ = ["requires_named_extra"]


def requires_named_extra(marker: Marker) -> bool:
    """Whether an equality in the marker requires a nonempty extra.

    An unrecognized comparison may hold without an extra. In a disjunction
    each alternative must require an extra before the whole marker does.
    """
    if type(marker) is not Marker:
        return False

    # Read the parsed operands: a quote inside a literal can look like another
    # comparison if the marker is formatted and parsed a second time.
    return _requires_named_extra(marker._markers)  # noqa: SLF001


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
            lhs, op, rhs = item
            if op.value == "==":
                if isinstance(lhs, Variable) and lhs.value == "extra":
                    required |= isinstance(rhs, Value) and bool(rhs.value)
                elif isinstance(rhs, Variable) and rhs.value == "extra":
                    required |= isinstance(lhs, Value) and bool(lhs.value)
    return required
