"""Partition each marker axis into representative values and truth vectors."""

from __future__ import annotations

__lazy_modules__ = (
    "itertools",
    "nab_markersets._algebra.formula",
    "nab_markersets._algebra.samples",
    "nab_markersets.errors",
    "nab_markersets.python_versions",
)

from itertools import pairwise
from typing import TYPE_CHECKING, NamedTuple

from packaging.version import InvalidVersion, Version

from ..errors import IntractableMarkerSet
from ..python_versions import supports_python_version
from .formula import (
    AXIS_CONTAINS,
    AXIS_SET,
    AXIS_VALUE,
    DOMAIN_REGISTRY,
    DOMAIN_STRING,
    DOMAIN_TWIN,
    DOMAIN_VERSION,
    MEMBERSHIP_OPERATORS,
    compares_versions,
    guard_version_literals,
    guard_version_sample_precision,
    requires_versions,
)
from .samples import substring_cost, substrings

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence
    from typing import TypeAlias

    from .formula import Atom
    from .operations import Memo

    Axis: TypeAlias = "tuple[str, ...]"
    CellPoint: TypeAlias = "str | frozenset[str] | bool"


VERSION_GAP_MAX_UNITS = 4096
_VERSION_GAP_FIXED_UNITS = 8
VERSION_POOL_MAX_UNITS = 4096
_VERSION_POOL_FIXED_UNITS = 12
_PYTHON_RELEASE_PARTS = 3


class Cell(NamedTuple):
    """A representative point of an axis's domain and its truth vector."""

    point: CellPoint
    vector: tuple[bool, ...]


def _truth(atom: Atom, point: CellPoint, memo: Memo) -> bool:
    """Return an atom's truth on one point, memoised for a value atom."""
    if atom.kind != AXIS_VALUE:
        return atom.holds(point)

    key = (atom, str(point))
    hit = memo.truths.get(key)
    if hit is None:
        hit = memo.truths[key] = atom.holds(point)
    return hit


def _pooled_version(text: str, memo: Memo) -> Version | None:
    """Return ``text`` parsed as a version, or None, memoised.

    Keyed on text alone where :func:`_apply` also keys on the int-string limit,
    because a parse-limit guard bounds every text pooled here before its read.
    """
    versions = memo.versions
    if text not in versions:
        try:
            versions[text] = Version(text)
        except InvalidVersion:
            versions[text] = None
    return versions[text]


def _release_between(vlow: Version, vhigh: Version) -> str:
    """Return a plain release ranking above every variant of ``vlow``.

    Release ordering runs ahead of pre, post, dev and local, so ``vlow``'s
    release extended by one outranks ``vlow`` whatever suffix it carries. There
    is no lowest such release: another zero can always be padded in. Within one
    epoch the padding runs to the wider of the two releases, which is the
    deepest place ``vhigh`` can differ, so the result stays under it whenever
    the two releases differ at all. Across an epoch boundary ``vhigh``'s release
    does not bound the candidate, so ``vlow``'s own width is enough. The caller
    checks the ordering either way.
    """
    low = vlow.release
    width = len(low) if vlow.epoch != vhigh.epoch else max(len(low), len(vhigh.release))
    parts = (*low, *(0,) * (width - len(low)), 1)
    prefix = f"{vlow.epoch}!" if vlow.epoch else ""
    return prefix + ".".join(str(part) for part in parts)


def _between(vlow: Version, low: str, vhigh: Version, memo: Memo) -> str | None:
    """Return a point strictly between two adjacent pool points, or None.

    The plain release comes first because an exclusive ordered comparison
    excludes its own bound's post, local, pre and dev variants, so a band whose
    two ends share a release is the only one the suffixed candidates can fill.
    Where the ends differ, a candidate must have a release distinct from
    both ends; suffixes of ``vlow`` are rejected.
    """
    for candidate in (
        _release_between(vlow, vhigh),
        f"{low}.post0",
        f"{low}+m",
        f"{low}.dev1",
        f"{low}.1",
        f"{low}a1",
    ):
        parsed = _pooled_version(candidate, memo)
        if parsed is not None and vlow < parsed < vhigh:
            return candidate
    return None


# The fixed low and high points every pool starts from.
_POOL_ANCHORS: tuple[tuple[Version, str], ...] = tuple(
    (Version(text), text) for text in ("0", "0.dev0", "99999")
)


def _cached_version_gap(
    vlow: Version, low: str, vhigh: Version, high: str, memo: Memo
) -> str | None:
    """Reuse completed gap candidates within the operation's later pools."""
    # Pool endpoint text preserves the full release width, unlike Version equality.
    key = (low, high)
    if memo.gaps is not None:
        try:
            return memo.gaps[key]
        except KeyError:
            pass

    result = _between(vlow, low, vhigh, memo)
    # Units cover retained references and text characters, not bytes.
    units = _VERSION_GAP_FIXED_UNITS + len(low) + len(high) + len(result or "")
    if units <= memo.gap_remaining:
        if memo.gaps is None:
            memo.gaps = {}
        memo.gaps[key] = result
        memo.gap_remaining -= units
    return result


def _pool_cache_key(seen: set[str], memo: Memo) -> frozenset[str] | None:
    """Return an endpoint key whose extra references fit the pool budget."""
    # Retained keys remain eligible after the budget is spent.
    ceiling = VERSION_POOL_MAX_UNITS if memo.pools is not None else memo.pool_remaining
    if _VERSION_POOL_FIXED_UNITS + len(seen) > ceiling:
        return None
    return frozenset(seen)


def _remember_version_pool(memo: Memo, key: frozenset[str], points: list[str]) -> None:
    """Retain completed pool text within the operation's reference/character budget."""
    units = _VERSION_POOL_FIXED_UNITS + len(key) + len(points)
    if units > memo.pool_remaining:
        return

    units += sum(map(len, key)) + sum(map(len, points))
    if units > memo.pool_remaining:
        return
    if memo.pools is None:
        memo.pools = {}
    memo.pools[key] = tuple(points)
    memo.pool_remaining -= units


def _version_pool(
    entries: Iterable[tuple[Version, str]],
    *,
    memo: Memo,
) -> list[str]:
    """Build ordered candidates from endpoints paired with their full version text."""
    parsed: list[tuple[Version, str]] = list(_POOL_ANCHORS)
    seen: set[str] = {text for _, text in _POOL_ANCHORS}
    for version, text in entries:
        if text in seen:
            continue
        seen.add(text)
        parsed.append((version, text))

    # Defer cache setup until the operation needs a second pool.
    reuse = memo.version_pool_seen
    key = _pool_cache_key(seen, memo) if reuse else None
    if key is not None and memo.pools is not None:
        cached = memo.pools.get(key)
        if cached is not None:
            return list(cached)

    parsed.sort()
    memo.version_pool_seen = True
    extra: list[str] = []
    for (vlow, slow), (vhigh, shigh) in pairwise(parsed):
        if vlow == vhigh:
            continue
        if reuse:
            mid = _cached_version_gap(vlow, slow, vhigh, shigh, memo)
        else:
            mid = _between(vlow, slow, vhigh, memo)
        if mid is not None:
            extra.append(mid)

    result = [text for _, text in parsed] + extra
    if key is not None:
        _remember_version_pool(memo, key, result)
    return result


def _membership_candidates(
    atoms: Sequence[Atom], max_cells: int, memo: Memo
) -> tuple[list[str], set[str]]:
    """Enumerate bounded substrings and collect the raw members on version axes."""
    points: list[str] = []
    version_members: set[str] = set()
    spent = 0
    for atom in atoms:
        if atom.kind != AXIS_VALUE or atom.op not in MEMBERSHIP_OPERATORS:
            continue
        spent += substring_cost(atom.literal)
        if spent > max_cells:
            msg = f"substring enumeration exceeds max_cells={max_cells}"
            raise IntractableMarkerSet(msg)

        subs = substrings(atom.literal)
        if atom.derive_mm:
            # A derived major.minor is always a version.
            subs = [
                s
                for s in subs
                if _pooled_version(s.removesuffix(".*"), memo) is not None
            ]
        elif compares_versions(atom.variable):
            version_members.update(subs)
        points.extend(subs)
    return points, version_members


def _nonmember_versions(members: set[str], memo: Memo) -> Iterator[str]:
    """Represent each parseable member outside every raw membership literal."""
    for text in sorted(members):
        version = _pooled_version(text, memo)
        if version is None:
            continue

        # Leading zeroes preserve the version and the number of release components.
        alias = str(version)
        while alias in members:
            alias = f"0{alias}"
        yield alias


def _dedupe_candidates(
    candidates: Iterable[str], *, variable: str, max_cells: int, memo: Memo
) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        # Python axes exclude versions no supported target can report.
        if requires_versions(variable):
            version = _pooled_version(candidate, memo)
            if version is None or not supports_python_version(
                version, variable=variable
            ):
                continue
        seen.add(candidate)
        ordered.append(candidate)
        if len(ordered) > max_cells:
            msg = f"value candidate set exceeds max_cells={max_cells}"
            raise IntractableMarkerSet(msg)
    return ordered


def _other_representative(literals: Sequence[str]) -> str:
    """Return a string equal to no literal on the axis and parsing as no version."""
    width = max((len(literal) for literal in literals), default=0) + 1
    return "z" * width


def _unused_character(literals: Iterable[str]) -> str:
    """Return a character none of ``literals`` uses, counting up from ``!``.

    A marker literal can hold any character its quote style admits, so the walk
    can run past printable ASCII; the point only has to be a string no atom on
    the axis matches by accident, and any unused character serves.
    """
    used = {char for literal in literals for char in literal}
    code = ord("!")
    while chr(code) in used:
        code += 1
    return chr(code)


def _contains_candidates(
    atoms: Sequence[Atom], literals: Sequence[str], max_cells: int
) -> list[str]:
    """Mint a point for each substring pattern the axis's contains atoms allow.

    A separator none of ``literals`` uses joins one subset of the substring
    literals, so every occurrence inside the point falls in one piece: it
    embeds that subset and whatever the subset embeds, equals no literal, and
    is a substring of none. Any string embeds what one subset does, so with the
    literals and their substrings the axis reaches every combination its atoms
    can realise together.
    """
    names: list[str] = []
    seen: set[str] = set()
    for atom in atoms:
        if atom.kind == AXIS_CONTAINS and atom.literal not in seen:
            seen.add(atom.literal)
            names.append(atom.literal)
    if not names:
        return []

    count = len(names)
    if (1 << count) > max_cells:
        msg = f"substring subsets over {count} literals exceeds max_cells={max_cells}"
        raise IntractableMarkerSet(msg)

    separator = _unused_character(literals)
    return [
        separator + separator.join(names[i] for i in range(count) if mask & (1 << i))
        for mask in range(1 << count)
    ]


def _reduce_work_exceeds(
    variable: str, literals: Sequence[str], atom_count: int, max_cells: int, memo: Memo
) -> bool:
    """Whether the axis's guaranteed reduce work already exceeds ``max_cells``.

    Every distinct literal is one point, so its count times the atom count
    lower-bounds the ``_reduce_cells`` work. A pure-version axis counts only the
    version-parseable literals.
    """
    pure = requires_versions(variable)
    seen: set[str] = set()
    for literal in literals:
        key = literal.removesuffix(".*") if pure else literal
        if key in seen or (pure and _pooled_version(key, memo) is None):
            continue
        seen.add(key)
        if len(seen) * atom_count > max_cells:
            return True
    return False


def _python_release_aliases(
    entries: Sequence[tuple[Version, str]],
) -> list[tuple[Version, str]]:
    """Seed supported releases equivalent to zero-padded Python bounds."""
    aliases = []
    for version, _text in entries:
        release = version.release
        if len(release) > _PYTHON_RELEASE_PARTS and not any(
            release[_PYTHON_RELEASE_PARTS:]
        ):
            alias = version.__replace__(release=release[:_PYTHON_RELEASE_PARTS])
            aliases.append((alias, str(alias)))
    return aliases


def _value_candidates(
    variable: str, atoms: Sequence[Atom], max_cells: int, memo: Memo
) -> list[str]:
    literals = [atom.literal for atom in atoms]

    guard_version_literals(variable, literals)
    if _reduce_work_exceeds(variable, literals, len(atoms), max_cells, memo):
        msg = f"axis work over {len(atoms)} atoms exceeds max_cells={max_cells}"
        raise IntractableMarkerSet(msg)

    candidates: list[str] = []
    raw_kind = DOMAIN_REGISTRY[variable]

    # The OTHER cell exists only where the domain admits arbitrary strings.
    if raw_kind in (DOMAIN_STRING, DOMAIN_TWIN):
        candidates.append(_other_representative(literals))
    candidates.extend(literals)

    substrings, version_members = _membership_candidates(atoms, max_cells, memo)
    candidates.extend(substrings)
    candidates.extend(_contains_candidates(atoms, literals, max_cells))

    if compares_versions(variable):
        guard_version_sample_precision(literals)
        entries: list[tuple[Version, str]] = []
        for atom in atoms:
            entries.extend(atom.pool_entries())
        if raw_kind == DOMAIN_VERSION:
            entries.extend(_python_release_aliases(entries))
        candidates.extend(
            _version_pool(
                entries,
                memo=memo,
            )
        )
    if version_members:
        candidates.extend(_nonmember_versions(version_members, memo))
    return _dedupe_candidates(
        candidates,
        variable=variable,
        max_cells=max_cells,
        memo=memo,
    )


def _scalar_truth_vector(
    atoms: Sequence[Atom], point: CellPoint, memo: Memo
) -> tuple[bool, ...]:
    """Read a scalar point's value-atom vector through the existing truth cache."""
    truths = memo.truths
    text = str(point)
    vector = []
    for atom in atoms:
        key = (atom, text)
        value = truths.get(key)
        if value is None:
            value = truths[key] = atom.holds(point)
        vector.append(value)
    return tuple(vector)


def _check_axis_work(point_count: int, atom_count: int, max_cells: int) -> None:
    """Refuse point-by-atom work before building its truth vectors."""
    if point_count * atom_count > max_cells:
        msg = (
            f"axis work {point_count}x{atom_count} atoms exceeds max_cells={max_cells}"
        )
        raise IntractableMarkerSet(msg)


def _reduce_cells(
    points: Iterable[CellPoint],
    atoms: Sequence[Atom],
    max_cells: int,
    memo: Memo,
    *,
    value_points: bool = False,
) -> list[Cell]:
    """Return one cell per distinct truth vector ``atoms`` take over ``points``.

    Points agreeing on every atom decide the same way, so the first of them
    stands for the rest.

    ``value_points`` permits reuse of owned plain-string candidates.
    """
    if not value_points or type(points) is not list:
        points = list(points)

    _check_axis_work(len(points), len(atoms), max_cells)

    scalar = (
        value_points
        and len(atoms) > 1
        and all(atom.kind == AXIS_VALUE for atom in atoms)
    )
    representatives: dict[tuple[bool, ...], CellPoint] = {}
    for point in points:
        vector = (
            _scalar_truth_vector(atoms, point, memo)
            if scalar
            else tuple(_truth(atom, point, memo) for atom in atoms)
        )
        representatives.setdefault(vector, point)
        # With all 2**len(atoms) vectors represented, later points only repeat one.
        if len(representatives) == 1 << len(atoms):
            break
    return [Cell(point, vector) for vector, point in representatives.items()]


def _mentioned_names(atoms: Sequence[Atom]) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for atom in atoms:
        if atom.literal not in seen:
            seen.add(atom.literal)
            names.append(atom.literal)
    return names


def partition_value_axis(
    variable: str, atoms: Sequence[Atom], max_cells: int, memo: Memo
) -> list[Cell]:
    """Cells of a version/string value axis."""
    return _reduce_cells(
        _value_candidates(variable, atoms, max_cells, memo),
        atoms,
        max_cells,
        memo,
        value_points=True,
    )


def checked_set_names(atoms: Sequence[Atom], max_cells: int) -> list[str]:
    """Return a set axis's names after its powerset and vector-work guards."""
    names = _mentioned_names(atoms)
    count = len(names)
    if (1 << count) > max_cells:
        msg = f"set powerset over {count} names exceeds max_cells={max_cells}"
        raise IntractableMarkerSet(msg)

    _check_axis_work(1 << count, len(atoms), max_cells)
    return names


def partition_set_axis(
    names: Sequence[str], atoms: Sequence[Atom], max_cells: int, memo: Memo
) -> list[Cell]:
    """Build cells over names admitted by :func:`checked_set_names`."""
    count = len(names)
    subsets = [
        frozenset(names[i] for i in range(count) if mask & (1 << i))
        for mask in range(1 << count)
    ]
    return _reduce_cells(subsets, atoms, max_cells, memo)


def partition_boolean_axis(
    atoms: Sequence[Atom], max_cells: int, memo: Memo
) -> list[Cell]:
    """Cells of an opaque boolean (contains) axis: the two truth values."""
    return _reduce_cells((False, True), atoms, max_cells, memo)


def build_partition(
    axis: Axis, atoms: Sequence[Atom], max_cells: int, memo: Memo
) -> list[Cell]:
    """Build one axis's partition by evaluating its representative points."""
    kind = axis[0]
    if kind == AXIS_VALUE:
        return partition_value_axis(axis[1], atoms, max_cells, memo)
    if kind == AXIS_SET:
        names = checked_set_names(atoms, max_cells)
        return partition_set_axis(names, atoms, max_cells, memo)
    return partition_boolean_axis(atoms, max_cells, memo)
