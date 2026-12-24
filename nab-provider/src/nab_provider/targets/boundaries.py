"""Find interpreter-version boundaries and refine target rows."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_provider.targets.python",
    "packaging.specifiers",
    "packaging.version",
)

from typing import TYPE_CHECKING, NamedTuple

from packaging.markers import Marker
from packaging.specifiers import InvalidSpecifier, Specifier
from packaging.version import InvalidVersion, Version

from ..requirements.pep508 import MARKER_COMPARISON
from .python import PYTHON_FULL_VERSION_PARTS, PYTHON_VERSION_PARTS

if TYPE_CHECKING:
    import re
    from collections.abc import Iterable, Iterator, Sequence

    from .model import ResolveTarget

__all__ = [
    "MicroBoundaries",
    "NonIntervalMarkerError",
    "micro_boundaries",
    "micro_boundary_points",
    "slices_from_points",
]


def patch_bounds(
    target: ResolveTarget, *, exclude_local_builds: bool
) -> tuple[str, ...]:
    """Match one Python patch and distinguish local builds when needed."""
    version = target.python_full_version
    bounds = (f'python_full_version == "{version}"',)
    if exclude_local_builds and "+" not in version:
        # A public version pin alone also admits local builds (PEP 440).
        return (*bounds, '"+" not in python_full_version')
    return bounds


def clause_parts(atom: re.Match[str]) -> tuple[str, str, str]:
    """Return one clause's operands and its operator, whitespace normalized."""
    lhs, op, rhs = atom.group("lhs", "op", "rhs")
    return lhs, " ".join(op.split()), rhs


# The operators nab cannot tile into a micro interval: a membership or verbatim
# ``===`` test on python_full_version is not uniform across a slice.  A
# consulted marker using one on a minor interval is a loud crash.
_NON_INTERVAL_OPERATORS = frozenset({"===", "in", "not in"})

# The operators whose boundary lands at the literal. Interior prereleases
# need a representable cut. The development bounds emitted by the lock
# writer are handled in _clause_boundary_points.
_AT_LITERAL_OPERATORS = frozenset({"<", ">=", "==", "!=", "~="})

# ``<`` is dropped: a post-release sorts just above its release, so
# ``< "3.12.4.post1"`` lands its boundary on the next real micro (3.12.5) and
# tiles cleanly.  The other at-literal operators snap a post's boundary onto a
# micro whose truth does not flip there, so a post-release crashes on those.
_POST_AT_LITERAL_OPERATORS = _AT_LITERAL_OPERATORS - frozenset({"<"})

# PEP 508 lets either operand be the variable, and packaging preserves the
# written order, so ``python_full_version < "3.10.2"`` and its literal-first
# equivalent ``"3.10.2" > python_full_version`` both reach the scanner.  When
# the literal is on the left, an ordered or symmetric operator is mirrored back
# to the variable-on-left form; ``~=``/``===`` and the membership operators are
# absent because they cannot be mirrored, so a literal-first one of those is not
# tileable.
_MIRRORED_OPERATOR: dict[str, str] = {
    "<": ">",
    ">": "<",
    "<=": ">=",
    ">=": "<=",
    "==": "==",
    "!=": "!=",
}


class NonIntervalMarkerError(ValueError):
    """A consulted version marker cannot tile a minor interval.

    A minor target stands for every micro of its minor, and each consulted
    ``python_full_version`` (or, on CPython, ``implementation_version``)
    comparison has to partition that interval so every real interpreter reads
    it the same way its slice does.  A membership (``in``/``not in``), a
    verbatim ``===``, a non-version string comparison, a comparison against
    another variable, a pre- or post-release version literal that would carve
    a slice off a real micro, or a literal PEP 440 refuses under the operator
    it is written with (``< "3.12.*"``, ``~= "3"``) cannot be tiled, so the
    resolve stops loudly rather than pin the whole minor to one synthetic
    answer.
    """


def _non_interval(
    parts: tuple[str, str, str], target: ResolveTarget
) -> NonIntervalMarkerError:
    """Build the crash for a clause that cannot tile ``target``'s minor."""
    lhs, op, rhs = parts
    return NonIntervalMarkerError(
        f"consulted marker clause {lhs} {op} {rhs} cannot tile the"
        f" {target.label} minor interval: no micro boundary the lock can"
        " render comes from a python_full_version membership, a verbatim ===,"
        " a comparison against a variable, a pre- or post-release comparison,"
        " or a literal the operator cannot spell as a version bound"
    )


def slices_from_points(
    target: ResolveTarget, points: Sequence[Version]
) -> list[ResolveTarget]:
    """Refine a target at the given numeric patch boundaries."""
    return MicroBoundaries(frozenset(points)).slices(target)


def _numeric_slices(
    target: ResolveTarget, points: Sequence[Version]
) -> list[ResolveTarget]:
    """Partition the whole minor, preferring final releases as representatives."""
    if not points and not target.micro_clauses:
        return [target]

    floor = Version(f"{target.python_version}.0.dev0")
    slices: list[ResolveTarget] = []
    for low, high in zip([floor, *points], [*points, None], strict=True):
        final = Version.from_parts(release=low.release)
        representative = final if high is None or final < high else low
        bounds = slice_bounds(low, high, floor)
        slices.append(target.with_micro_slice(str(representative), bounds))
    return slices


def slice_bounds(low: Version, high: Version | None, floor: Version) -> tuple[str, ...]:
    """Render the marker clauses for one interval of a Python minor."""
    clauses: list[str] = []
    if low != floor:
        clauses.append(f'python_full_version >= "{low}"')
    if high is not None:
        if high.is_prerelease:
            # <X already excludes every prerelease of the final X.
            upper = (
                high.base_version if high.dev == 0 and high.pre is None else str(high)
            )
            clauses.append(f'python_full_version < "{upper}"')
        else:
            # PEP 440's <final excludes prereleases of that patch. Together
            # these bounds include them while excluding the final and its locals.
            clauses.extend(
                (
                    f'python_full_version <= "{high}"',
                    f'python_full_version != "{high}"',
                )
            )
    return tuple(clauses)


def scanned_version_variables(target: ResolveTarget) -> frozenset[str]:
    """Return the version variables whose comparisons split ``target``.

    Always ``python_full_version``.  On CPython ``implementation_version``
    tracks it, so a comparison on it mints the same boundary; on other
    implementations its value is synthetic (:func:`unboundable_variables`), so
    it is never split and its markers stay a known limitation.
    """
    if target.implementation == "cpython":
        return frozenset({"python_full_version", "implementation_version"})
    return frozenset({"python_full_version"})


def micro_boundary_points(
    target: ResolveTarget, consulted: Iterable[Marker]
) -> list[Version]:
    """Return the numeric transitions of the consulted interpreter-version clauses.

    A bare minor covers prereleases as well as final patch releases. For example,
    ``< "3.12.4"`` stops applying at 3.12.4.dev0, while ``>= "3.12.4"`` starts at
    3.12.4 itself. On CPython, implementation-version comparisons use the same
    boundaries. Exact targets are never split.

    A clause outside the supported interval comparisons raises NonIntervalMarkerError.
    Scan markers in text order to report the same offending clause on each run.
    """
    return sorted(micro_boundaries(target, consulted).versions)


LOCAL_BUILD = '"+" in python_full_version'
PUBLIC_BUILD = '"+" not in python_full_version'


class MicroBoundaries(NamedTuple):
    """Version transitions and comparisons that can distinguish a local Python build."""

    versions: frozenset[Version] = frozenset()
    local_comparisons: frozenset[Marker] = frozenset()

    def merge(self, other: MicroBoundaries) -> MicroBoundaries:
        """Combine the boundaries observed on two dependency paths."""
        return MicroBoundaries(
            self.versions | other.versions,
            self.local_comparisons | other.local_comparisons,
        )

    def slices(self, target: ResolveTarget) -> list[ResolveTarget]:
        """Refine a minor or an existing slice within its current bounds."""
        if (
            not (self.versions or self.local_comparisons)
            or not target.is_minor_interval
        ):
            return [target]

        if not target.micro_clauses:
            return _whole_minor_slices(target, self)

        restriction = Marker(" and ".join(target.micro_clauses))
        # Include the original edges so every resulting slice is either
        # entirely inside or entirely outside the requested target.
        combined = self.merge(micro_boundaries(target, (restriction,)))
        contained = [
            part
            for part in _whole_minor_slices(target, combined)
            if restriction.evaluate_prepared(part.marker_env)
        ]
        return contained if len(contained) > 1 else [target]


def _whole_minor_slices(
    target: ResolveTarget, boundaries: MicroBoundaries
) -> list[ResolveTarget]:
    """Split the minor along numeric and local-build boundaries."""
    intervals = _numeric_slices(target, sorted(boundaries.versions))
    if not boundaries.local_comparisons:
        return intervals

    result: list[ResolveTarget] = []
    for interval in intervals:
        version = interval.python_full_version
        bounds = interval.micro_clauses
        # A marker naming a specific local label was rejected during scanning.
        # All suffixes on this release therefore give the same result.
        local = target.with_micro_slice(f"{version}+local", (*bounds, LOCAL_BUILD))
        if any(
            marker.evaluate_prepared(interval.marker_env)
            != marker.evaluate_prepared(local.marker_env)
            for marker in boundaries.local_comparisons
        ):
            result.append(target.with_micro_slice(version, (*bounds, PUBLIC_BUILD)))
            result.append(local)
        else:
            result.append(interval)
    return result


def micro_boundaries(
    target: ResolveTarget, consulted: Iterable[Marker]
) -> MicroBoundaries:
    """Find the numeric and local-build distinctions a minor resolve must cover."""
    if not target.is_minor_interval:
        return MicroBoundaries()
    return minor_version_boundaries(target, sorted(map(str, consulted)))


def minor_version_boundaries(
    target: ResolveTarget, texts: Sequence[str]
) -> MicroBoundaries:
    """Find version transitions for the declared minor in marker-text order."""
    minor_release = Version(target.python_version).release[:PYTHON_VERSION_PARTS]
    floor = Version(f"{target.python_version}.0")
    scanned = scanned_version_variables(target)

    points: set[Version] = set()
    local_comparisons: set[Marker] = set()
    for text in texts:
        # Only comparisons involving a scanned variable can split this minor.
        if not any(variable in text for variable in scanned):
            continue

        for atom in MARKER_COMPARISON.finditer(text):
            parts = clause_parts(atom)
            lhs, op, rhs = parts
            if lhs.startswith(('"', "'")) and rhs.strip("\"'") in scanned:
                # Packaging uses the right operand as the bound even when it is quoted.
                if target.host_faithful:
                    raise _non_interval(parts, target)
                parts = lhs, op, rhs.strip("\"'")
                local_comparisons.add(Marker(" ".join(parts)))
                if lhs == '"+"' and op in {"in", "not in"}:
                    continue
            points.update(
                _clause_boundary_points(parts, scanned, minor_release, floor, target)
            )
    return MicroBoundaries(frozenset(points), frozenset(local_comparisons))


def _clause_boundary_points(
    parts: tuple[str, str, str],
    scanned: frozenset[str],
    minor_release: tuple[int, ...],
    floor: Version,
    target: ResolveTarget,
) -> set[Version]:
    """Compare the clause on either side of each possible change in this minor."""
    parsed = clause_interval_literal(parts, scanned, target)
    if parsed is None:
        return set()
    op, specifier, version = parsed

    if _in_minor(version, minor_release, floor):
        # A slice can use this exact development version as its boundary.
        rendered_dev_cut = (
            version.dev is not None
            and version.post is None
            and parts[0] in scanned
            and op in ("<", ">=")
        )
        if (
            version.is_prerelease
            and op in _AT_LITERAL_OPERATORS
            and not rendered_dev_cut
        ) or (version.is_postrelease and op in _POST_AT_LITERAL_OPERATORS):
            raise _non_interval(parts, target)

    release = (*version.release, 0, 0)[:PYTHON_FULL_VERSION_PARTS]
    if version.epoch != floor.epoch or release[:PYTHON_VERSION_PARTS] != minor_release:
        return set()

    if version.local is not None:
        lhs, operator, rhs = parts
        msg = (
            f"consulted marker clause {lhs} {operator} {rhs} distinguishes local"
            f" Python builds within the {target.label} minor interval, which nab"
            " cannot represent with patch version bounds"
        )
        raise NonIntervalMarkerError(msg)

    major, minor, micro = release
    patch = Version.from_parts(release=(major, minor, micro))
    minor_start = Version.from_parts(release=(*minor_release, 0), dev=0)
    candidates = {
        minor_start,
        Version.from_parts(release=patch.release, dev=0),
        patch,
        Version.from_parts(release=(major, minor, micro + 1), dev=0),
        *_prerelease_points(version, patch.release),
    }

    # Packaging preserves operand order. In particular, a literal-first
    # comparison need not agree with its mirror on a prerelease interpreter.
    comparison = Marker(" ".join(parts)) if parts[2] in scanned else None
    previous = None
    points: set[Version] = set()
    for point in sorted(candidates):
        admitted = (
            comparison.evaluate_prepared({parts[2]: str(point)})
            if comparison is not None
            else specifier.contains(point, prereleases=True)
        )
        if previous is not None and admitted != previous:
            points.add(point)
        previous = admitted
    return points


def _prerelease_points(version: Version, release: tuple[int, ...]) -> Iterator[Version]:
    """Yield a prerelease literal and the first supported version after it."""
    if version.dev is not None:
        successor = Version.from_parts(
            release=release, pre=version.pre, dev=version.dev + 1
        )
    elif version.pre is not None:
        phase, number = version.pre
        successor = Version.from_parts(release=release, pre=(phase, number + 1), dev=0)
    else:
        return

    literal = Version.from_parts(release=release, pre=version.pre, dev=version.dev)
    if literal == version:
        yield literal
        yield successor


def _in_minor(point: Version, minor_release: tuple[int, ...], floor: Version) -> bool:
    """Whether ``point`` is an interior micro of the minor above its floor.

    An epoch sorts above every version of a lower one, so a boundary with a
    different epoch is outside the minor whatever its release says:
    ``1!3.12.4`` is not in ``[3.12.0, 3.13.0)``.
    """
    return (
        point.epoch == floor.epoch
        and point.release[:PYTHON_VERSION_PARTS] == minor_release
        and point > floor
    )


def clause_interval_literal(
    parts: tuple[str, str, str], scanned: frozenset[str], target: ResolveTarget
) -> tuple[str, Specifier, Version] | None:
    """Return ``(op, specifier, version)`` for a version-boundary clause.

    ``None`` when the clause names no scanned version variable.  Raises
    :class:`NonIntervalMarkerError` when it names one but cannot tile an
    interval.  A literal-first clause has an ordered or symmetric operator
    mirrored back to variable-on-left form; ``~=``/``===`` and the membership
    operators cannot be mirrored, so a literal-first one of those is untileable.

    The specifier is built here rather than by the caller because PEP 508
    accepts literals PEP 440 refuses under the operator they are written with.
    A ``.*`` suffix is a specifier only under ``==``/``!=``, and ``~=`` needs
    two release components, so ``< "3.12.*"`` and ``~= "3"`` are valid markers
    with no specifier form; building it is what tells them from the clauses
    that have one.
    """
    lhs, op, rhs = parts
    if lhs in scanned:
        literal = rhs
    elif rhs in scanned:
        literal = lhs
        mirrored = _MIRRORED_OPERATOR.get(op)
        if mirrored is None:
            raise _non_interval(parts, target)
        op = mirrored
    else:
        return None

    if op in _NON_INTERVAL_OPERATORS or not literal.startswith('"'):
        raise _non_interval(parts, target)
    raw = literal.strip('"')
    base = raw.removesuffix(".*")
    try:
        version = Version(base)
        specifier = Specifier(f"{op}{raw}")
    except (InvalidVersion, InvalidSpecifier):
        raise _non_interval(parts, target) from None
    return op, specifier, version
