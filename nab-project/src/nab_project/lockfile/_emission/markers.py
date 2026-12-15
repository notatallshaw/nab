"""Factor, simplify, and validate lockfile markers over the install universe."""

from __future__ import annotations

__lazy_modules__ = (
    "collections",
    "nab_markersets.errors",
    "nab_markersets.markersets",
    "nab_project.lockfile.errors",
    "nab_provider.conflict_kind",
    "packaging.markers",
    "packaging.version",
)

import re
from collections import defaultdict
from functools import lru_cache
from typing import TYPE_CHECKING

from packaging.markers import MARKERS_REQUIRING_VERSION, Marker
from packaging.version import InvalidVersion, Version

from nab_candidates.records import Record
from nab_markersets.errors import IntractableMarkerSet, UnserializableMarkerSet
from nab_markersets.markersets import (
    MarkerSet,
    factor_membership_marker,
    intersect_markers,
    union_markers,
)
from nab_provider.conflict_kind import MARKER_VARIABLE_FOR_KIND

from ..errors import UnsoundSimplificationError

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from collections.abc import Set as AbstractSet

    from nab_markersets.conversions import PreparedMarkerSets
    from nab_markersets.markersets import DecisionStore
    from nab_provider.targets.model import ResolveTarget


_PINNED_ATOM = re.compile(r'\A(\w+) == "([^"]*)"\Z')


class GatedMarker(Record):
    """The environments paired with one package selection condition.

    ``condition`` also preserves negated conflict members.
    A ``None`` marker covers every declared environment.
    """

    __slots__ = __match_args__ = ("marker", "gate", "condition")

    marker: Marker | None
    gate: tuple[tuple[str, str], ...]
    condition: Marker | None

    def __init__(
        self,
        marker: Marker | None,
        gate: tuple[tuple[str, str], ...],
        condition: Marker | None = None,
    ) -> None:
        self.marker = marker
        self.gate = gate
        self.condition = condition


def prepare_environment_rows(
    environments: Sequence[Marker],
) -> tuple[list[MarkerSet], bool]:
    """Build rows and report whether their raw syntax names implementation_version."""
    rows: list[MarkerSet] = []
    uses_implementation_version = False
    for marker in environments:
        if uses_implementation_version:
            converted = MarkerSet.from_marker(marker)
        else:
            converted, names = MarkerSet.from_marker_with_variables(marker)
            uses_implementation_version = "implementation_version" in names
        rows.append(converted)
    return rows, uses_implementation_version


@lru_cache(maxsize=4096)
def parsed_marker(text: str) -> Marker:
    """Return a shared :class:`Marker` for ``text``.

    Emission rebuilds the same few marker expressions once per package that
    carries them, so the parse is memoised.  Nothing mutates a Marker after
    construction, so handing the same object to several callers is safe.
    """
    return Marker(text)


def finalize_marker(
    raw: Marker | None,
    within: MarkerSet,
    name: str = "",
    store: DecisionStore | None = None,
    *,
    prepared_sets: PreparedMarkerSets | None = None,
) -> Marker | None:
    """Simplify ``raw`` while preserving its meaning over ``within``.

    ``None`` passes through, and a set full over the universe serialises back to
    ``None``.  The simplified set is serialised, reparsed, and checked equivalent
    to ``raw`` over ``within``; a mismatch raises
    :class:`UnsoundSimplificationError`.

    Simplification is only a compaction, so every way the algebra can decline to
    answer ships ``raw`` instead: :class:`IntractableMarkerSet` when a decision
    overruns the cell budget or the marker nests past the stack, and
    :class:`UnserializableMarkerSet` when the simplified set has no marker
    representation. A marker selecting nothing in ``within`` collapses
    to that case.
    """
    if raw is None:
        return None

    convert = MarkerSet.from_marker if prepared_sets is None else prepared_sets.prepare
    try:
        source = convert(raw)
        simplified = source.simplify(within=within, store=store)
        text = simplified.to_marker_string(store=store)
        rebuilt = None if text is None else parsed_marker(text)
        emitted = MarkerSet.full() if rebuilt is None else convert(rebuilt)
        sound = source.equivalent_within(emitted, within, store=store)
    except (IntractableMarkerSet, UnserializableMarkerSet):
        return raw

    if not sound:
        shown = "no marker" if rebuilt is None else str(rebuilt)
        msg = (
            f"{name}: emitted marker {shown!r} is not equivalent to"
            f" {str(raw)!r} over the declared environments"
        )
        raise UnsoundSimplificationError(msg)

    return rebuilt


def _finalize_cached(
    raw: Marker | None,
    within: MarkerSet,
    name: str,
    memo: dict[str, Marker | None],
    store: DecisionStore,
    *,
    prepared_sets: PreparedMarkerSets | None = None,
) -> Marker | None:
    """:func:`finalize_marker` memoised for the span of one lock.

    ``within`` is fixed for a whole build, so two packages carrying the same raw
    marker have the same simplified form, and a universal lock repeats one
    platform or Python condition across many packages.
    """
    if raw is None:
        return None

    key = str(raw)
    if key not in memo:
        memo[key] = finalize_marker(
            raw, within, name, store, prepared_sets=prepared_sets
        )
    return memo[key]


def selection_marker(
    target: ResolveTarget,
    exclusion_groups: Sequence[AbstractSet[tuple[str, str]]],
    dropped: AbstractSet[tuple[str, str]] = frozenset(),
) -> str:
    """Render a fork's projected positive and negative selection conditions."""
    selected = set(target.selection) - set(dropped)

    co_members: set[tuple[str, str]] = set()
    for group in exclusion_groups:
        if group & selected:
            co_members.update(group - selected)

    clauses = []
    for kind, name in sorted(selected):
        variable = MARKER_VARIABLE_FOR_KIND[kind]
        clauses.append(f'"{name}" in {variable}')
    for kind, name in sorted(co_members):
        variable = MARKER_VARIABLE_FOR_KIND[kind]
        clauses.append(f'"{name}" not in {variable}')
    return " and ".join(clauses)


def _gate_clause(gate: Sequence[tuple[str, str]]) -> str:
    """Render a package's membership condition as a PEP 508 clause.

    Each ``(kind, name)`` member becomes ``'name' in extras`` or
    ``'name' in dependency_groups``; a package two selections reach
    disjoins them, since either one installs it.
    """
    return " or ".join(
        f'"{name}" in {MARKER_VARIABLE_FOR_KIND[kind]}' for kind, name in sorted(gate)
    )


def finalize_parts(
    parts: Sequence[GatedMarker],
    universe: MarkerSet,
    name: str,
    memo: dict[str, Marker | None],
    store: DecisionStore,
    *,
    prepared_sets: PreparedMarkerSets | None = None,
) -> Marker | None:
    """Simplify scalar support, then factor selectors sharing that support."""
    assembled: list[Marker] = []
    conditions_by_environment: defaultdict[Marker | None, list[Marker]] = defaultdict(
        list
    )
    for part in parts:
        simplified = _finalize_cached(
            part.marker, universe, name, memo, store, prepared_sets=prepared_sets
        )

        # Positive package selectors must stay attached to their conflict conditions.
        if part.condition is not None and not part.gate:
            conditions_by_environment[simplified].append(part.condition)
            continue

        if part.condition is not None:
            simplified = intersect_markers(simplified, part.condition)

        if not part.gate:
            # An unconditional alternative or a lone environment needs no assembly.
            if simplified is None or len(parts) == 1:
                return simplified

            assembled.append(simplified)
            continue

        assembled.append(_gated_marker(simplified, part.gate))

    for environment, conditions in conditions_by_environment.items():
        condition = _factored_condition(conditions)
        assembled.append(intersect_markers(environment, condition))

    return _finalize_cached(
        union_markers(assembled),
        universe,
        name,
        memo,
        store,
        prepared_sets=prepared_sets,
    )


def _factored_condition(conditions: Sequence[Marker]) -> Marker:
    """Factor complete conflict selectors before parsing their combined marker."""
    if len(conditions) == 1:
        return conditions[0]

    # The formatter parses its input; avoid parsing and caching it twice.
    text = " or ".join(f"({condition})" for condition in conditions)
    return parsed_marker(factor_membership_marker(text))


def _gated_marker(marker: Marker | None, gate: Sequence[tuple[str, str]]) -> Marker:
    """Conjoin a membership condition with its simplified environments.

    With no environments the condition is the marker. Otherwise they
    are parenthesised, since they may disjoin and ``and`` binds tighter.
    """
    if marker is None:
        return parsed_marker(_gate_clause(gate))
    return parsed_marker(with_gate(f"({marker})", gate))


def with_gate(marker: str, gate: Sequence[tuple[str, str]]) -> str:
    """AND a package's membership condition onto one target marker."""
    if not gate:
        return marker

    clause = _gate_clause(gate)
    if not marker:
        return clause
    if len(gate) > 1:
        clause = f"({clause})"
    return f"{marker} and {clause}"


def _pinned_values(text: str) -> dict[str, str] | None:
    """Return the value each variable of ``text`` is pinned to.

    ``None`` unless ``text`` is an ``and`` of ``variable == "value"`` atoms over
    distinct variables. An interval or disjunction leaves the point unspecified.
    """
    if "(" in text or " or " in text:
        return None

    pinned: dict[str, str] = {}
    for atom in text.split(" and "):
        match = _PINNED_ATOM.match(atom)
        if match is None or match[1] in pinned:
            return None
        pinned[match[1]] = match[2]
    return pinned


def pinned_env_rows(
    environments: Sequence[Marker],
) -> tuple[Mapping[str, str], ...] | None:
    """Return the values each declared environment row pins, or ``None``.

    ``None`` when nothing is declared, when a row is not a conjunction of
    equality atoms, or when two rows spell one version differently.  The table
    is matched by string, so those are the rows it can stand for.
    """
    if not environments:
        return None

    rows: list[Mapping[str, str]] = []
    for row in environments:
        pinned = _pinned_values(str(row))
        if pinned is None:
            return None
        rows.append(pinned)
    if _version_texts_collide(rows):
        return None
    return tuple(rows)


def _version_texts_collide(rows: Sequence[Mapping[str, str]]) -> bool:
    """Whether two rows write one version two ways on a version-compared name.

    ``==`` on those variables is PEP 440 comparison, so ``"3.10"`` and
    ``"3.10.0"`` each select the other's row while the table reads them as two
    values.  A value no specifier accepts compares as a string, so it keys on
    itself.
    """
    for name in MARKERS_REQUIRING_VERSION:
        version_texts: dict[object, str] = {}
        for row in rows:
            value = row.get(name)
            if value is None:
                continue
            try:
                key: object = Version(value)
            except InvalidVersion:
                key = value
            if version_texts.setdefault(key, value) != value:
                return True
    return False


def _pinned_points(
    texts: Sequence[str],
) -> tuple[tuple[str, ...], set[tuple[str, ...]]] | None:
    """Return the variables the non-empty ``texts`` pin and the points they name.

    ``None`` unless every text pins the same variables in the same order, which
    is what makes the points comparable across the declared rows.
    """
    first = _pinned_values(texts[0])
    if first is None:
        return None
    variables = tuple(first)
    points = {tuple(first.values())}
    for text in texts[1:]:
        pinned = _pinned_values(text)
        if pinned is None or tuple(pinned) != variables:
            return None
        points.add(tuple(pinned.values()))
    return variables, points


def _collapsed_env_marker(
    texts: Sequence[str], rows: tuple[Mapping[str, str], ...] | None
) -> str | None:
    """Return ``texts`` as one factored marker, or ``None`` to keep the ``or``.

    Each text pins the same variables to a point.  Read off the values those
    points give each variable and offer the product of those value sets: where
    the product selects exactly the declared rows the texts do, it is equivalent
    to their ``or``.  A variable already taking every value the rows take
    narrows nothing and drops out.

    ``None`` when the texts do not pin one variable set, when a row leaves one
    of those variables open, or when the product reaches a row the texts do not.
    """
    if rows is None or len(texts) <= 1:
        return None
    pinned = _pinned_points(texts)
    if pinned is None:
        return None

    variables, selected_points = pinned
    if any(name not in row for row in rows for name in variables):
        return None

    declared_points = {tuple(row[name] for name in variables) for row in rows}
    axes = range(len(variables))
    selected_values = [{point[axis] for point in selected_points} for axis in axes]

    # Factoring must select exactly the same points among the declared rows.
    matching_points = {
        point
        for point in declared_points
        if all(point[axis] in selected_values[axis] for axis in axes)
    }
    if matching_points != selected_points:
        return None

    constrained_axes = [
        axis
        for axis in axes
        if selected_values[axis] != {point[axis] for point in declared_points}
    ]
    if not constrained_axes:
        # Every row is named, so one variable's values already spell all of them.
        return _product_marker([(variables[0], selected_values[0])])

    return _product_marker(
        [(variables[axis], selected_values[axis]) for axis in constrained_axes]
    )


def _product_marker(factors: Sequence[tuple[str, AbstractSet[str]]]) -> str:
    """Render the marker selecting the product of ``factors``.

    Each factor is a variable and the values it may take.  ``and`` binds tighter
    than ``or``, so a variable given several values is parenthesised whenever
    there is more than one factor.
    """
    clauses = []
    for name, values in factors:
        clause = " or ".join(f'{name} == "{value}"' for value in sorted(values))
        clauses.append(
            f"({clause})" if len(values) > 1 and len(factors) > 1 else clause
        )
    return " and ".join(clauses)


def env_disjunction(
    texts: Sequence[str], rows: tuple[Mapping[str, str], ...] | None
) -> Marker:
    """Return the marker selecting the environments ``texts`` name."""
    collapsed = _collapsed_env_marker(texts, rows)
    if collapsed is not None:
        return parsed_marker(collapsed)

    return union_markers([parsed_marker(text) for text in texts])
