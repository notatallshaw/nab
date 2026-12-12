"""Track bounded formula work within one thread."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_markersets._algebra.formula",
    "nab_markersets.errors",
)

import threading
from contextlib import contextmanager
from typing import TYPE_CHECKING, NamedTuple

from ..errors import IntractableMarkerSet
from .formula import AndNode, AtomLeaf, NotNode, OrNode

if TYPE_CHECKING:
    from collections.abc import Generator

    from .formula import Formula


class _WorkMeter(threading.local):
    """Per-thread remaining logical work, or None for unmetered operations."""

    # Slots on threading.local subclasses would share this field between threads.
    remaining: int | None = None


meter = _WorkMeter()


@contextmanager
def budget(max_work: int | None, *, fresh: bool = False) -> Generator[None, None, None]:
    """Share an active budget or restore the previous limit after local work."""
    previous = meter.remaining
    own_budget = fresh or previous is None
    if own_budget:
        meter.remaining = max_work

    try:
        yield
    finally:
        if own_budget:
            meter.remaining = previous


def charge_work(units: int) -> None:
    """Charge logical work to the current bounded operation, if any."""
    remaining = meter.remaining
    if remaining is None:
        return

    remaining -= units
    meter.remaining = remaining
    if remaining < 0:
        msg = "marker operation work exceeds max_work"
        raise IntractableMarkerSet(msg)


class FormulaWork(NamedTuple):
    """Node count for comparison and total work charged for the raw traversal."""

    nodes: int
    units: int


def charge_formula_work(node: Formula) -> FormulaWork:
    """Count the work for each node before visiting its children."""
    nodes = 0
    payload_units = 0
    pending = [node]
    while pending:
        charge_work(1)
        current = pending.pop()
        nodes += 1
        if isinstance(current, AtomLeaf):
            atom = current.atom
            size = (
                len(atom.origin)
                + len(atom.op)
                + len(atom.literal)
                + len(atom.kind)
                + len(atom.variable)
            )
            charge_work(size)
            payload_units += size
        elif isinstance(current, NotNode):
            pending.append(current.child)
        elif isinstance(current, (AndNode, OrNode)):
            size = len(current.children)
            charge_work(size)
            payload_units += size
            pending.extend(current.children)
    return FormulaWork(nodes, nodes + payload_units)
