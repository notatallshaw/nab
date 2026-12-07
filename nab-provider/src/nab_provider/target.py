"""The environments one resolve runs against.

A :class:`ResolveTarget` is a complete PEP 508 marker environment plus
the wheel tags that environment accepts.  A resolve runs against a list
of them: the host interpreter alone, the one target
``[tool.nab.environment]`` declares, or one per (python, platform,
implementation) point a :class:`Matrix` expands to.  They all feed the
same provider, so the resolver has a single notion of "the environment
we are resolving for".

A declared target synthesizes its markers from the platform and
implementation it names, never from the interpreter running nab: a
matrix that models linux/3.11 must answer the same way on a macOS host.
A host target takes them from ``packaging.markers.default_environment``
untouched, and says so through :attr:`ResolveTarget.host_faithful`,
which is what tells a caller whether running a build backend here would
report metadata for the target or for someone else.
"""

from __future__ import annotations

__lazy_modules__ = (
    "nab_markersets.marker_syntax",
    "nab_markersets.markersets",
    "nab_markersets.python_versions",
    "nab_provider.conflict_kind",
    "nab_provider.environment",
    "nab_provider.marker_holds",
    "nab_provider.tags",
    "packaging.ranges",
    "packaging.specifiers",
    "packaging.version",
)

from bisect import bisect_right
from functools import lru_cache
from typing import TYPE_CHECKING, ClassVar, Final, NamedTuple
from urllib.parse import quote

from packaging import tags as ptags
from packaging.markers import Marker, default_environment
from packaging.ranges import VersionRange
from packaging.specifiers import (
    InvalidSpecifier,
    Specifier,
    SpecifierSet,
)
from packaging.version import InvalidVersion, Version

from nab_candidates.records import HashableRecord, Record
from nab_markersets.marker_syntax import requires_named_extra
from nab_markersets.markersets import variable_names
from nab_markersets.python_versions import validate_python_version

from .conflict_kind import EMPTY_MEMBERSHIP_SETS, MARKER_VARIABLE_FOR_KIND
from .environment import (
    EnvironmentSource,
    host_environment,
)
from .marker_holds import IntractableMarkerError, UnevaluableMarkerError
from .pep508 import MARKER_COMPARISON
from .tags import (
    FREE_THREADED_MIN_PYTHON,
    PlatformSpec,
    TagSet,
    supports_free_threading,
)
from .value import replace

if TYPE_CHECKING:
    import re
    from collections.abc import Iterable, Iterator, Mapping, Sequence

    from .tags import TagsSource


__all__ = [
    "IMPLEMENTATION_MARKERS",
    "KNOWN_PYTHON_MINORS",
    "PEP508_MARKER_VARIABLES",
    "PLATFORM_MARKERS",
    "UNBOUNDABLE_MARKER_VARIABLES",
    "EnvironmentSource",
    "ImplementationOverride",
    "IntractableMarkerError",
    "Matrix",
    "MatrixInclude",
    "MicroBoundaries",
    "NonIntervalMarkerError",
    "ResolveTarget",
    "UnevaluableMarkerError",
    "apply_python_axis_overlay",
    "check_free_threaded",
    "declared_environment",
    "declared_range_marker",
    "environment_declaration",
    "host_environment",
    "marker_variables",
    "micro_boundaries",
    "micro_boundary_points",
    "names_a_micro",
    "python_axis_environment",
    "slices_from_points",
    "unboundable_variables",
]


# The OS/arch PEP 508 marker values per matrix platform id.  These are
# the most common values for the named machine; they drive marker
# evaluation only, never the resolver's own constraints.
PLATFORM_MARKERS: dict[str, dict[str, str]] = {
    "linux_x86_64": {
        "sys_platform": "linux",
        "platform_system": "Linux",
        "platform_machine": "x86_64",
        "os_name": "posix",
    },
    "linux_aarch64": {
        "sys_platform": "linux",
        "platform_system": "Linux",
        "platform_machine": "aarch64",
        "os_name": "posix",
    },
    "macos_arm64": {
        "sys_platform": "darwin",
        "platform_system": "Darwin",
        "platform_machine": "arm64",
        "os_name": "posix",
    },
    "macos_x86_64": {
        "sys_platform": "darwin",
        "platform_system": "Darwin",
        "platform_machine": "x86_64",
        "os_name": "posix",
    },
    "windows_amd64": {
        "sys_platform": "win32",
        "platform_system": "Windows",
        "platform_machine": "AMD64",
        "os_name": "nt",
    },
    "windows_arm64": {
        "sys_platform": "win32",
        "platform_system": "Windows",
        "platform_machine": "ARM64",
        "os_name": "nt",
    },
    "linux_i686": {
        "sys_platform": "linux",
        "platform_system": "Linux",
        "platform_machine": "i686",
        "os_name": "posix",
    },
    "linux_armv7l": {
        "sys_platform": "linux",
        "platform_system": "Linux",
        "platform_machine": "armv7l",
        "os_name": "posix",
    },
}


# The interpreter-identity PEP 508 marker values per implementation.
IMPLEMENTATION_MARKERS: dict[str, dict[str, str]] = {
    "cpython": {
        "platform_python_implementation": "CPython",
        "implementation_name": "cpython",
    },
    "pypy": {
        "platform_python_implementation": "PyPy",
        "implementation_name": "pypy",
    },
}


# The PEP 508 markers a wheel-tag set encodes: the python version, the
# interpreter, and the machine.  A marker overlay that moves one of these
# leaves the tags describing a different target than the markers do.
_TAG_AXIS_MARKERS: tuple[str, ...] = (
    "implementation_name",
    "os_name",
    "platform_machine",
    "platform_python_implementation",
    "platform_system",
    "python_version",
    "sys_platform",
)


# PEP 425 interpreter short tag per implementation, used in the label so
# targets differing only by implementation stay distinct.
_IMPLEMENTATION_PREFIX: dict[str, str] = {"cpython": "py", "pypy": "pp"}
_DEFAULT_IMPLEMENTATION_PREFIX = "py"

# The platform half of a label naming the machine nab itself runs on.
_HOST_PLATFORM_LABEL = "host"

# PEP 508 ``python_version`` is the ``major.minor`` pair;
# ``python_full_version`` is the full ``major.minor.micro`` release.
_PYTHON_VERSION_PARTS = 2
_PYTHON_FULL_VERSION_PARTS = 3

# The Python minors a :class:`Matrix` can expand to.  A minor outside this
# set cannot be modelled (nab has no tag knobs for it), so a declared range
# that names one raises rather than silently skipping it.
KNOWN_PYTHON_MINORS: tuple[str, ...] = (
    "3.8",
    "3.9",
    "3.10",
    "3.11",
    "3.12",
    "3.13",
    "3.14",
    "3.15",
)


# Every environment variable PEP 508 defines.  A lock declares the target's
# value for each one the resolve consulted, so the set has to be the spec's.
PEP508_MARKER_VARIABLES: frozenset[str] = frozenset(
    {
        "implementation_name",
        "implementation_version",
        "os_name",
        "platform_machine",
        "platform_python_implementation",
        "platform_release",
        "platform_system",
        "platform_version",
        "python_full_version",
        "python_version",
        "sys_platform",
    }
)

# ``platform_release`` and ``platform_version`` name one machine's kernel
# build (``6.18.33-microsoft-standard-WSL2``), so a lock cannot bound them:
# declaring the resolving machine's value would refuse every other machine,
# and omitting it leaves the axis open.  A marker that consults one is
# reported to the user rather than declared.
UNBOUNDABLE_MARKER_VARIABLES: frozenset[str] = frozenset(
    {"platform_release", "platform_version"}
)


def unboundable_variables(target: ResolveTarget) -> frozenset[str]:
    """Return the variables the lock cannot bound for ``target``.

    Always the kernel axes.  On a non-CPython target ``implementation_version``
    joins them: :func:`declared_environment` sets it to the target's Python
    level, but a released PyPy reports its own release (7.3.x) there, so a
    clause bounded on the synthetic value would refuse the very interpreter
    the lock was resolved for.  CPython's ``implementation_version`` is its
    Python micro, so it stays declarable by constraint.
    """
    if target.implementation == "cpython":
        return UNBOUNDABLE_MARKER_VARIABLES
    return UNBOUNDABLE_MARKER_VARIABLES | {"implementation_version"}


# Declared whether or not a marker consults them: these are the axes the
# package set was chosen for, so a lock that leaves them open is one any
# environment would accept.
_ALWAYS_DECLARED: tuple[str, ...] = (
    "python_version",
    "sys_platform",
    "platform_machine",
)

# A minor interval uses its slice bounds for these axes. An explicit patch
# target uses its full version for both on CPython.
_BY_CONSTRAINT = ("python_full_version", "implementation_version")


@lru_cache(maxsize=8192)
def marker_variables(marker_text: str) -> frozenset[str]:
    """Return the PEP 508 environment variables ``marker_text`` names.

    Parses the marker and reads the variables its operands name, keeping
    only the PEP 508 environment variables: the set variables ``extra`` /
    ``extras`` / ``dependency_groups`` are not lock-environment axes (a lock
    cannot pin them), so they drop out.  A quoted name on the right of a
    variable comparison (``sys_platform == "python_version"``) is a value the
    marker compares against, not a variable it reads, and is not returned; but
    packaging reads the right operand of a literal-only comparison
    (``"3.9" == "python_version"``) as an environment key, so that name is
    returned.  The result is an
    over-approximation of semantic support: a tautology such as
    ``python_version >= "0"`` still reports ``python_version``.
    Over-declaring narrows the lock, which is the safe direction to be
    wrong in.

    Every call site passes a serialised :class:`Marker`; an input that is not
    a valid marker raises :class:`InvalidMarker`.

    Memoised on the text, which a matrix lock asks for again on every
    target.  The keys are marker texts out of resolved metadata, so the
    distinct texts one resolve sees stay well short of ``maxsize``.
    """
    return variable_names(marker_text) & PEP508_MARKER_VARIABLES


def environment_declaration(target: ResolveTarget, consulted: Iterable[Marker]) -> str:
    """Render the PEP 751 ``environments`` marker for ``target``.

    Declares :data:`_ALWAYS_DECLARED`, ``implementation_name`` when the
    target names a non-default interpreter (see
    :attr:`ResolveTarget.declares_implementation`), and every variable the
    ``consulted`` markers named.  The resolve dropped every dependency whose
    marker was False here, so a lock that let an installer answer one of
    those variables differently would miss deps; the declaration refuses it.

    Most variables are declared by value (a ``platform_system`` marker pins
    the OS). An explicit patch target declares its full version. A minor target
    uses its :attr:`~ResolveTarget.micro_clauses` when a consulted marker splits
    the minor, or a plain ``python_version`` row when unsplit. A host target
    declares the interval containing its interpreter when one exists. On CPython a
    consulted ``implementation_version`` uses the same bounds.

    The variables :func:`unboundable_variables` names are dropped: the kernel
    axes always, and ``implementation_version`` on a non-CPython target (its
    value there is the Python level, not the interpreter's release), so a dep
    gated on that axis may be missed at install.
    """
    texts = sorted({str(marker) for marker in consulted})
    variables: set[str] = set()
    for text in texts:
        variables |= marker_variables(text)

    always = list(_ALWAYS_DECLARED)
    if target.declares_implementation:
        always.append("implementation_name")
    by_value = variables - set(always) - unboundable_variables(target)
    names = [*always, *sorted(by_value - set(_BY_CONSTRAINT))]

    clauses = [f'{name} == "{target.marker_env[name]}"' for name in names]

    bounds = target.micro_clauses
    consulted_version = not by_value.isdisjoint(_BY_CONSTRAINT)
    if target.concrete_micro:
        bounds = _patch_bounds(target, exclude_local_builds=consulted_version)
    elif target.host_faithful and consulted_version:
        bounds = _host_patch_bounds(target, texts)
    clauses.extend(bounds)
    if "implementation_version" in variables and target.implementation == "cpython":
        clauses.extend(
            clause.replace("python_full_version", "implementation_version")
            for clause in bounds
        )
    if consulted_version and (target.concrete_micro or target.host_faithful):
        lexical = _version_membership_bounds(target, texts)
        clauses.extend(sorted(lexical.difference(clauses)))
    return " and ".join(clauses)


def _version_membership_bounds(target: ResolveTarget, texts: Sequence[str]) -> set[str]:
    """Require the installer's version text to give the same membership answers."""
    variables = _scanned_version_variables(target)
    bounds: set[str] = set()
    for text in texts:
        if " in " not in text:
            continue
        for atom in MARKER_COMPARISON.finditer(text):
            lhs, op, rhs = _clause_parts(atom)
            if op not in {"in", "not in"}:
                continue
            if lhs.startswith(('"', "'")):
                # Packaging reads the right operand as an environment key here.
                rhs = rhs.strip("\"'")
                variable = rhs
            else:
                variable = lhs
            if variable not in variables:
                continue

            test = Marker(f"{lhs} in {rhs}")
            membership = "in" if test.evaluate_prepared(target.marker_env) else "not in"
            bounds.add(f"{lhs} {membership} {rhs}")
    return bounds


def _patch_bounds(
    target: ResolveTarget, *, exclude_local_builds: bool
) -> tuple[str, ...]:
    """Match one Python patch and distinguish local builds when needed."""
    version = target.python_full_version
    bounds = (f'python_full_version == "{version}"',)
    if exclude_local_builds and "+" not in version:
        # A public version pin alone also admits local builds (PEP 440).
        return (*bounds, '"+" not in python_full_version')
    return bounds


def _host_patch_bounds(target: ResolveTarget, texts: Sequence[str]) -> tuple[str, ...]:
    """Find the host interval or pin its build when the comparison requires it."""
    try:
        points = sorted(_minor_version_boundaries(target, texts).versions)
    except NonIntervalMarkerError:
        return _patch_bounds(target, exclude_local_builds=True)

    if not points:
        return ()

    floor = Version(f"{target.python_version}.0.dev0")
    index = bisect_right(points, Version(target.python_full_version))
    low = points[index - 1] if index else floor
    high = points[index] if index < len(points) else None
    return _slice_bounds(low, high, floor)


def declared_range_marker(target: ResolveTarget) -> str:
    """Render the environment a target resolved for, on its whole declared range.

    Pins every boundable environment axis to the target's value. A minor
    interval leaves the micro release open, so python_version pins the whole
    minor; a whole target (host, or a python-patches micro pin) adds the
    concrete python_full_version it resolved at.
    """
    skip = UNBOUNDABLE_MARKER_VARIABLES | set(_BY_CONSTRAINT)
    clauses = [
        f'{name} == "{value}"'
        for name, value in sorted(target.marker_env.items())
        if name not in skip
    ]
    if not target.is_minor_interval:
        clauses.append(f'python_full_version == "{target.python_full_version}"')
    return " and ".join(clauses)


def _clause_parts(atom: re.Match[str]) -> tuple[str, str, str]:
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
        bounds = _slice_bounds(low, high, floor)
        slices.append(target.with_micro_slice(str(representative), bounds))
    return slices


def _slice_bounds(
    low: Version, high: Version | None, floor: Version
) -> tuple[str, ...]:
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


def _scanned_version_variables(target: ResolveTarget) -> frozenset[str]:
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


_LOCAL_BUILD = '"+" in python_full_version'
_PUBLIC_BUILD = '"+" not in python_full_version'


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
        local = target.with_micro_slice(f"{version}+local", (*bounds, _LOCAL_BUILD))
        if any(
            marker.evaluate_prepared(interval.marker_env)
            != marker.evaluate_prepared(local.marker_env)
            for marker in boundaries.local_comparisons
        ):
            result.append(target.with_micro_slice(version, (*bounds, _PUBLIC_BUILD)))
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
    return _minor_version_boundaries(target, sorted(map(str, consulted)))


def _minor_version_boundaries(
    target: ResolveTarget, texts: Sequence[str]
) -> MicroBoundaries:
    """Find version transitions for the declared minor in marker-text order."""
    minor_release = Version(target.python_version).release[:_PYTHON_VERSION_PARTS]
    floor = Version(f"{target.python_version}.0")
    scanned = _scanned_version_variables(target)

    points: set[Version] = set()
    local_comparisons: set[Marker] = set()
    for text in texts:
        for atom in MARKER_COMPARISON.finditer(text):
            parts = _clause_parts(atom)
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
    parsed = _clause_interval_literal(parts, scanned, target)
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

    release = (*version.release, 0, 0)[:_PYTHON_FULL_VERSION_PARTS]
    if version.epoch != floor.epoch or release[:_PYTHON_VERSION_PARTS] != minor_release:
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
        and point.release[:_PYTHON_VERSION_PARTS] == minor_release
        and point > floor
    )


def _clause_interval_literal(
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


def python_axis_environment(python_version: str) -> dict[str, str]:
    """Map an explicit Python version to its PEP 508 marker keys.

    ``python_version`` is padded to two components and
    ``python_full_version`` to three so patch-precision markers evaluate
    the same here as in the universal matrix. Raises ``InvalidVersion``
    if the input is not a supported Python version.
    """
    try:
        validate_python_version(python_version)
        parsed = Version(python_version)
    except InvalidVersion as exc:
        msg = f"python_version {python_version!r} is not a valid version: {exc}"
        raise InvalidVersion(msg) from exc
    release = parsed.release
    minor = ".".join(str(part) for part in (*release, 0)[:_PYTHON_VERSION_PARTS])
    if len(release) >= _PYTHON_FULL_VERSION_PARTS:
        full = python_version
    else:
        # Qualifiers live outside the release tuple.
        padded = ".".join(
            str(part) for part in (*release, 0, 0)[:_PYTHON_FULL_VERSION_PARTS]
        )
        suffix = str(parsed)[len(parsed.base_version) :]
        full = f"{padded}{suffix}"
    return {"python_version": minor, "python_full_version": full}


def apply_python_axis_overlay(
    environment: dict[str, str], overlay: Mapping[str, str]
) -> None:
    """Merge ``overlay`` into ``environment``, keeping the python axis in sync.

    When the overlay moves only ``python_version`` (or only
    ``python_full_version``) the untouched key would keep the host patch
    level and the two would describe different interpreters. Re-derive both
    from whichever axis key the overlay supplies (``python_full_version``
    wins when both are present), so an overlay of ``python_version`` ``3.8``
    yields ``python_full_version`` ``3.8.0`` like the universal matrix.

    Changing the language version on CPython, or switching to CPython, sets
    ``implementation_version`` to the resulting ``python_full_version``.
    Other implementations retain their previous implementation version. An
    explicit ``implementation_version`` always takes precedence. A patch-level
    ``python_version`` such as ``3.10.5`` normalizes to major.minor.
    """
    source = overlay.get("python_full_version", overlay.get("python_version"))
    axis = python_axis_environment(source) if source is not None else None
    previous_implementation = environment.get("implementation_name")
    environment.update(overlay)

    if axis is not None:
        environment.update(axis)
    elif environment.get("implementation_name") == previous_implementation:
        return

    # The selected implementation decides whether its version follows Python.
    if (
        environment.get("implementation_name") == "cpython"
        and "implementation_version" not in overlay
        and "python_full_version" in environment
    ):
        environment["implementation_version"] = environment["python_full_version"]


def _language_minor(version: Version) -> str:
    """Return ``version`` as an epoch-preserving ``major.minor`` string.

    ``3.13.7`` and ``3.13rc1`` both give ``3.13``; a version written with
    only a major (``3``) gives ``3.0``.  The epoch survives because
    ``1!3.13`` and ``3.13`` name different languages.
    """
    release = version.release
    minor = release[1] if len(release) >= _PYTHON_VERSION_PARTS else 0
    epoch = f"{version.epoch}!" if version.epoch else ""
    return f"{epoch}{release[0]}.{minor}"


def names_a_micro(version: Version) -> bool:
    """Whether ``version`` names a point inside a minor rather than the minor.

    ``3.13.7`` and ``3.13.0`` name one micro, ``3.13rc1`` one prerelease of
    one; ``3.13`` and ``3`` name the minor itself.
    """
    return (
        len(version.release) > _PYTHON_VERSION_PARTS
        or version.pre is not None
        or version.post is not None
        or version.dev is not None
        or version.local is not None
    )


def _arbitrary_at_the_minor(raw: str) -> str:
    """Rewrite a ``===`` version, which names one interpreter build.

    A version PEP 440 cannot parse is kept as written.  ``===`` compares by
    string, so it goes on matching nothing.
    """
    try:
        named = Version(raw)
    except InvalidVersion:
        return f"==={raw}"
    return f"=={_language_minor(named)}"


def _prefix_at_the_minor(operator: str, raw: str) -> str | None:
    """Rewrite an ``==``/``!=`` prefix match to the minor its prefix names.

    ``== "3.*"`` carries no minor of its own and already matches whole
    major.minor values, so it is kept as written.  A prefix reaching past
    the minor names micros of it, so it reads like the point clause of the
    same operator: ``== "3.13.4.*"`` still admits 3.13, while
    ``!= "3.13.0.*"`` leaves the rest of the minor and drops.
    """
    prefix = Version(raw.removesuffix(".*"))
    if len(prefix.release) < _PYTHON_VERSION_PARTS:
        return f"{operator}{raw}"
    if operator == "!=" and names_a_micro(prefix):
        return None
    return f"{operator}{_language_minor(prefix)}"


def _bound_at_the_minor(operator: str, version: Version, minor: str) -> str:
    """Rewrite an ordered clause to bound whole minors.

    A bound anywhere inside a minor still leaves micros of that minor on its
    admitted side, so ``> "3.13.9"`` becomes ``>= "3.13"``.  Only an upper
    bound at or below the minor's ``.0`` floor excludes the minor outright.
    """
    if operator in {">", ">="}:
        return f">={minor}"
    floor = Version(minor)
    admits_a_micro = version > floor if operator == "<" else version >= floor
    return f"<={minor}" if admits_a_micro else f"<{minor}"


def _language_level_clause(clause: Specifier) -> str | None:
    """Rewrite one ``Requires-Python`` clause to name language versions.

    Returns ``None`` for a clause that constrains only micros, which says
    nothing about any minor and so drops out of the set.
    """
    operator, raw = clause.operator, clause.version
    if operator == "===":
        return _arbitrary_at_the_minor(raw)
    if raw.endswith(".*"):
        return _prefix_at_the_minor(operator, raw)

    version = Version(raw)
    minor = _language_minor(version)
    if operator in {">", ">=", "<", "<="}:
        return _bound_at_the_minor(operator, version, minor)
    if operator == "!=":
        return None if names_a_micro(version) else f"!={minor}"

    # ~= "3.13.4" is >= "3.13.4", == "3.13.*": exactly the 3.13 minor.
    if operator == "~=" and len(version.release) > _PYTHON_VERSION_PARTS:
        return f"=={minor}"

    # ~= "3.13" and == "3.13" already say what they mean about the minor.
    return f"{operator}{minor}"


def _language_level(spec: SpecifierSet) -> SpecifierSet:
    """Reduce a ``Requires-Python`` specifier to language (major.minor) level.

    ``Requires-Python`` states which Python language a distribution runs on,
    so nab reads it at that granularity: ``>= "3.13.2"`` supports the 3.13
    language, and a micro segment neither adds a version nor takes one away.
    The result is compared against a target's ``python_version``, which is
    itself a bare ``major.minor``.

    A version no ``int()`` can hold raises :class:`ValueError` here, as
    comparing against the raw specifier does.
    """
    clauses = (_language_level_clause(clause) for clause in spec)
    return SpecifierSet(",".join(clause for clause in clauses if clause is not None))


def _check_comparable(label: str, name: str, value: str) -> None:
    """Reject unsupported Python values, naming their target and marker."""
    try:
        validate_python_version(value, variable=name)
    except InvalidVersion as exc:
        msg = f"target {label!r} names unsupported {name} {value!r}: {exc}"
        raise ValueError(msg) from exc


class ResolveTarget(HashableRecord):
    """One environment a resolve runs against: markers, wheel tags, a name.

    ``label`` names the target (``host``, ``py312-linux_x86_64``) and is
    the key a universal lock records its pins under, so it carries every
    axis that makes one target differ from another, including the
    conflict-fork ``selection``.

    ``selection`` is the conflict-fork this target belongs to: the
    ``(kind, name)`` members (``kind`` is ``"extra"`` or ``"group"``)
    active in this fork's resolve, empty for an unforked one.  When set,
    it adds a ``'name' in extras`` / ``'name' in dependency_groups``
    clause to :attr:`marker_string`; the lockfile emitter builds the
    per-package marker from the members themselves, keeping only the sets
    the package varies over and negating their co-members.

    ``platform_spec`` is set on a declared (matrix) target and names the
    tag knobs it was expanded from; a host target has none.
    ``multi_implementation`` says the matrix models more than one
    implementation, which pins ``implementation_name`` on
    :attr:`environment_marker_string` so the CPython and PyPy entries
    for one python/platform stay mutually exclusive.

    ``tags_faithful`` says :attr:`tags` still describes the machine
    :attr:`marker_env` does.  Only :meth:`with_marker_overrides` can
    break that, and a provider given such a target filters no wheel by
    tag: see there.
    """

    __record_compare_fields__: ClassVar[tuple[str, ...] | None] = ("label", "selection")

    __match_args__ = (
        "label",
        "marker_env",
        "tags",
        "host_faithful",
        "selection",
        "platform_spec",
        "multi_implementation",
        "tags_faithful",
        "concrete_micro",
        "micro_clauses",
    )

    label: Final[str]
    marker_env: Final[Mapping[str, str]]
    tags: Final[TagSet]
    host_faithful: Final[bool]
    selection: Final[tuple[tuple[str, str], ...]]
    platform_spec: Final[PlatformSpec | None]
    multi_implementation: Final[bool]
    tags_faithful: Final[bool]
    # python_full_version was pinned to a concrete micro (a matrix python-patches
    # value or a declared patch level), not synthesized as a bare minor's ``.0``
    # floor.  A pinned ``X.Y.0`` equals that floor by value, so only this flag
    # tells the two apart.
    concrete_micro: Final[bool]
    # The python_full_version clauses bounding this target's micro slice, set
    # by :meth:`MicroBoundaries.slices` when a consulted marker splits the minor.
    # Empty for an ordinary target.  Appended to
    # :attr:`environment_marker_string` so the per-package pins of one slice
    # do not leak onto another slice of the same python/platform.
    micro_clauses: Final[tuple[str, ...]]

    def __init__(  # noqa: PLR0913 - One argument per record field.
        self,
        label: str,
        *,
        marker_env: Mapping[str, str],
        tags: TagSet,
        host_faithful: bool,
        selection: tuple[tuple[str, str], ...] = (),
        platform_spec: PlatformSpec | None = None,
        multi_implementation: bool = False,
        tags_faithful: bool = True,
        concrete_micro: bool = False,
        micro_clauses: tuple[str, ...] = (),
    ) -> None:
        """Declare an environment and validate its Python version."""
        self.label = label
        self.marker_env = marker_env
        self.tags = tags
        self.host_faithful = host_faithful
        self.selection = selection
        self.platform_spec = platform_spec
        self.multi_implementation = multi_implementation
        self.tags_faithful = tags_faithful
        self.concrete_micro = concrete_micro
        self.micro_clauses = micro_clauses
        self.__post_init__()

    def __post_init__(self) -> None:
        """Reject a python the resolve cannot compare Requires-Python against.

        Every candidate's ``Requires-Python`` is tested against
        ``python_version`` and every version marker against
        ``python_full_version``, so an unparseable value has to fail here,
        naming itself, rather than as an ``InvalidVersion`` raised per
        candidate deep in the listing.
        """
        _check_comparable(self.label, "python_version", self.python_version)
        _check_comparable(self.label, "python_full_version", self.python_full_version)

    @property
    def python_version(self) -> str:
        """The PEP 508 ``python_version``: the target's ``major.minor``."""
        return self.marker_env["python_version"]

    @property
    def python_full_version(self) -> str:
        """The PEP 508 ``python_full_version``: the target's full release."""
        return self.marker_env["python_full_version"]

    @property
    def is_minor_interval(self) -> bool:
        """Whether this target is a bare minor resolved as a micro interval.

        A host reports a real interpreter and a python-patches pin names a
        concrete micro; both are whole and resolve at one point.  A bare minor
        synthesizes ``{minor}.0`` and stands for every real micro of the minor,
        so the micro line can be split on it and the emitted markers leave the
        micro open.  A slice off that minor carries ``micro_clauses`` and still
        stands for every interpreter its bounds admit, so it too is an
        interval.

        A pinned ``X.Y.0`` reads as the synthetic floor by string alone, so the
        concrete-micro flag, not the value, decides: a python-patches pin is
        whole even when its micro is ``.0``.
        """
        if self.host_faithful or self.concrete_micro:
            return False
        if self.micro_clauses:
            return True
        return self.python_full_version == f"{self.python_version}.0"

    def patch_marker_requires_extra(self, marker: Marker) -> bool:
        """Whether this minor's patch boundary can wait for an optional dependency."""
        text = str(marker)
        return (
            "extra" in text
            and ("python_full_version" in text or "implementation_version" in text)
            and self.is_minor_interval
            and requires_named_extra(marker)
        )

    def file_filter_identity(self, tags: TagSet) -> tuple[str, str] | None:
        """Identify native Python admission and wheel tag matching for a saved view."""
        if type(self) is ResolveTarget and type(tags) is TagSet:
            return self.python_version, tags.cache_key

        return None

    def admits_requires_python(self, spec: SpecifierSet) -> bool:
        """Whether a candidate's ``Requires-Python`` admits this target.

        Both sides are read at the language minor: ``spec`` through
        :func:`_language_level` and the target through its
        ``python_version``.  Every kind of target answers the same way, so a
        micro floor like ``>= "3.13.2"`` admits 3.13 whether the target is a
        bare minor, a patch-level pin, or the running host.
        """
        return _language_level(spec).contains(self.python_version)

    def covered_by_requires_python(self, specifiers: Iterable[SpecifierSet]) -> bool:
        """Prove that the specifiers cover this target's version range."""
        if self.is_minor_interval:
            constraints = [f"=={self.python_version}.*"]
            if not self.micro_clauses:
                constraints.append(f">={self.python_version}.0")
            # A split target carries its own bounds and can contain only prereleases.
            for clause in self.micro_clauses:
                # A local label does not change the numeric bounds of its slice.
                if clause in (_LOCAL_BUILD, _PUBLIC_BUILD):
                    continue
                atom = MARKER_COMPARISON.fullmatch(clause)
                if atom is None:
                    return False
                parsed = _clause_interval_literal(
                    _clause_parts(atom), frozenset({"python_full_version"}), self
                )
                if parsed is None:
                    return False
                constraints.append(str(parsed[1]))
        else:
            constraints = [f"=={self.python_full_version}"]
        required = SpecifierSet(",".join(constraints), prereleases=True).to_range()

        covered = VersionRange.empty(prereleases=True)
        for specifier in specifiers:
            covered |= SpecifierSet(str(specifier), prereleases=True).to_range()
        return required.is_subset(covered)

    @property
    def implementation(self) -> str:
        """The target's interpreter implementation (``cpython``, ``pypy``)."""
        return self.marker_env["implementation_name"]

    @property
    def selection_slug(self) -> str:
        """The conflict fork this target belongs to, as a label slug.

        ``extra-cpu``, ``group-black22.group-isort5``, empty when
        unforked.  It is the tail of :attr:`label` without the leading
        separator.
        """
        return _selection_slug(self.selection)

    @property
    def platform_id(self) -> str:
        """The matrix platform this target names, or ``host`` for the host."""
        if self.platform_spec is None:
            return _HOST_PLATFORM_LABEL
        return self.platform_spec.platform_id

    def env_with_membership(self) -> dict[str, str | frozenset[str]]:
        """Return the marker env seeded with the empty membership sets.

        ``extras`` and ``dependency_groups`` are defined only when
        consuming a lockfile, so a dependency marker that tests one
        evaluates False here rather than raising (see
        :data:`~nab_provider.conflict_kind.EMPTY_MEMBERSHIP_SETS`).
        """
        return {**self.marker_env, **EMPTY_MEMBERSHIP_SETS}

    @property
    def declares_implementation(self) -> bool:
        """Whether the interpreter is an axis this target has to name.

        CPython alone is the default, so a lone CPython target leaves the
        axis open.  A matrix modelling more than one implementation, or a
        target on any other interpreter, has to say which one it is, or its
        markers would also select the interpreter it is not.
        """
        return self.multi_implementation or self.implementation != "cpython"

    @property
    def environment_marker_string(self) -> str:
        """Return the PEP 508 marker for this target's environment only.

        Combines ``python_version``, ``sys_platform`` and
        ``platform_machine``, plus ``implementation_name`` when
        :attr:`declares_implementation`. An exact target adds its Python patch,
        and a split minor adds its :attr:`micro_clauses`. Fork selections
        add their extra and group clauses in :attr:`marker_string`.
        """
        env = self.marker_env
        marker = (
            f'python_version == "{self.python_version}"'
            f' and sys_platform == "{env["sys_platform"]}"'
            f' and platform_machine == "{env["platform_machine"]}"'
        )
        if self.declares_implementation:
            marker += f' and implementation_name == "{self.implementation}"'
        bounds = (
            _patch_bounds(self, exclude_local_builds=False)
            if self.concrete_micro
            else self.micro_clauses
        )
        for clause in bounds:
            marker += f" and {clause}"
        return marker

    @property
    def marker_string(self) -> str:
        """Return :attr:`environment_marker_string` plus a bare membership clause.

        Each ``(kind, name)`` member of :attr:`selection` adds
        ``'name' in extras`` / ``'name' in dependency_groups`` in sorted
        order.  The clause is bare: it names the members this fork
        selects, not the co-members it excludes.  The lockfile emitter
        derives the mutually-exclusive per-package marker, which also
        negates the co-members of the conflict sets that forbid
        co-selection, from the target's environment and selection.
        """
        marker = self.environment_marker_string
        for kind, name in sorted(self.selection):
            variable = MARKER_VARIABLE_FOR_KIND[kind]
            marker += f' and "{name}" in {variable}'
        return marker

    def with_marker_overrides(self, overrides: Mapping[str, str]) -> ResolveTarget:
        """Return this target with ``overrides`` merged into its marker env.

        The python axis is re-derived when the overlay moves it, so
        ``python_version`` and ``python_full_version`` never describe two
        different interpreters.  The tag set does not move with it: an
        overlay names no runs-on libc or macOS, so it cannot rebuild the
        wheel-tag axis.  The result is no longer
        host-faithful; a build backend run under it reports the host's
        metadata, not the impersonated target's.

        An overlay that moves a marker the tag set encodes (the python
        version, the implementation, or the machine) leaves the tags
        describing one machine and the markers another, so the result is
        not :attr:`tags_faithful` and a provider filters no wheel by tag
        under it: filtering by a tag set the markers disown would drop
        wheels the impersonated target installs and admit ones it cannot.
        Overlaying a value the target already has moves nothing and keeps
        the tags faithful.  ``[tool.nab.environment]`` and ``--python``
        do not come through here; they rebuild the tag axis (see
        :meth:`for_declared` and :meth:`for_host_python`).
        """
        if not overrides:
            return self
        env = dict(self.marker_env)
        apply_python_axis_overlay(env, overrides)
        moved = any(
            env.get(name) != self.marker_env.get(name) for name in _TAG_AXIS_MARKERS
        )
        return replace(
            self,
            marker_env=env,
            host_faithful=False,
            tags_faithful=self.tags_faithful and not moved,
        )

    def with_selection(self, selection: tuple[tuple[str, str], ...]) -> ResolveTarget:
        """Return this target under a conflict fork's active members.

        The label gains one ``kind-name`` clause per member, joined by
        ``.`` in sorted order, so the forks of one target stay distinct:
        ``py311-linux_x86_64-group-black22.group-isort5``.  The ``.``
        separator and the ``kind`` prefix keep it unambiguous, since
        canonical member names are ``[a-z0-9-]`` only: two selections
        that differ in how their names split on ``-`` (or an extra and a
        group of the same name) cannot collide onto one label and
        silently overwrite each other's pins.
        """
        base = self.label
        if self.selection:
            base = base[: -len(_selection_suffix(self.selection))]
        return replace(
            self,
            label=base + _selection_suffix(selection),
            selection=selection,
        )

    def with_micro_slice(
        self, python_full_version: str, clauses: tuple[str, ...]
    ) -> ResolveTarget:
        """Return this target moved onto one micro slice of its minor.

        ``python_full_version`` is the representative release the slice
        resolves at (its lower bound), and ``clauses`` are the
        python_full_version bounds that fence the slice off from the others,
        appended to :attr:`environment_marker_string`.  The label gains a
        ``-pfXYZ`` suffix so each slice pins under its own key.  The python
        axis is re-derived, so ``python_version`` stays the minor and only
        the micro (and, on CPython, ``implementation_version``) moves; the
        wheel tags do not move with the micro, so they stay faithful.
        """
        env = dict(self.marker_env)
        apply_python_axis_overlay(env, {"python_full_version": python_full_version})
        selection = _selection_suffix(self.selection) if self.selection else ""
        label = self.label.removesuffix(selection)
        if self.micro_clauses:
            previous = self.python_full_version.replace(".", "")
            label = label.removesuffix(f"-pf{previous}")

        compact = python_full_version.replace(".", "")
        return replace(
            self,
            label=f"{label}-pf{compact}{selection}",
            marker_env=env,
            micro_clauses=clauses,
        )

    @classmethod
    def for_host(
        cls,
        *,
        env_source: EnvironmentSource = default_environment,
        tags_source: TagsSource = ptags.sys_tags,
    ) -> ResolveTarget:
        """Return the target the running interpreter is.

        Both sources are injected so a caller can model an interpreter
        other than the one running, and so tests do not have to resolve
        against whatever machine they happen to be on.
        """
        return cls(
            label=_HOST_PLATFORM_LABEL,
            marker_env=host_environment(env_source),
            tags=TagSet.for_host(tags_source=tags_source),
            host_faithful=True,
        )

    @classmethod
    def for_host_python(
        cls,
        python: str,
        *,
        env_source: EnvironmentSource = default_environment,
        tags_source: TagsSource = ptags.sys_tags,
    ) -> ResolveTarget:
        """Return the host with its interpreter moved to ``python``.

        The machine stays the host: its markers and platform tags carry
        over, and only the python axis (``python_version``,
        ``python_full_version``, and the tags' interpreter/abi) moves.
        This is what pip's ``--python-version`` targets.

        A bare minor ("3.10") resolves as a micro interval off its ``.0``
        floor; a named patch level ("3.10.5", "3.13.0") is one concrete
        micro resolved whole, so an ``X.Y.0`` pin is not the synthetic floor.
        """
        env = host_environment(env_source)
        apply_python_axis_overlay(env, python_axis_environment(python))
        concrete = names_a_micro(Version(python))
        label = _python_label(
            env["python_version"],
            env["implementation_name"],
            env["python_full_version"] if concrete else None,
        )
        return cls(
            label=f"{label}-{_HOST_PLATFORM_LABEL}",
            marker_env=env,
            tags=TagSet.for_host_python(python, tags_source=tags_source),
            host_faithful=False,
            concrete_micro=concrete,
        )

    @classmethod
    def for_declared(
        cls,
        *,
        python_version: str,
        spec: PlatformSpec,
        implementation: str = "cpython",
        python_full_version: str | None = None,
        multi_implementation: bool = False,
    ) -> ResolveTarget:
        """Return a target declared as (python, platform, implementation).

        A bare minor resolves as a micro interval: its ``python_full_version``
        floor is ``{minor}.0`` and a consulted ``python_full_version`` marker
        splits it at the boundary it names.  Passing ``python_full_version``
        pins the target to one concrete deployment micro and resolves it whole,
        the manual single-point alternative to splitting.
        """
        label = _python_label(python_version, implementation, python_full_version)
        return cls(
            label=f"{label}-{spec.label}",
            marker_env=declared_environment(
                python_version, spec, implementation, python_full_version
            ),
            tags=TagSet.for_spec(
                python_version=python_version,
                spec=spec,
                implementation=implementation,
            ),
            host_faithful=False,
            platform_spec=spec,
            multi_implementation=multi_implementation,
            concrete_micro=python_full_version is not None,
        )


def _check_python_patch(minor: str, full: str) -> None:
    """Require a patch pin to identify an interpreter of the declared minor."""
    try:
        validate_python_version(minor, variable="python_version")
        validate_python_version(full)
        patch_minor = _language_minor(Version(full))
        declared_minor = _language_minor(Version(minor))
    except ValueError as exc:
        msg = f"python-patches expects version strings, got {minor!r}: {full!r}: {exc}"
        raise ValueError(msg) from exc

    if patch_minor != declared_minor:
        msg = f"python-patches value {full!r} is not a patch release of {minor!r}"
        raise ValueError(msg)


def declared_environment(
    python_version: str,
    spec: PlatformSpec,
    implementation: str,
    python_full_version: str | None = None,
) -> dict[str, str]:
    """Build a complete PEP 508 marker environment for a declared target.

    Combines the platform's OS/arch markers and the implementation's
    interpreter-identity markers with the python-axis values derived from
    ``python_version``.  ``platform_release`` and ``platform_version``
    come from the :class:`~nab_provider.tags.PlatformSpec`; both default to
    ``""`` so kernel-conditioned markers evaluate False unless the user
    declares a target kernel or OS version.

    ``implementation_version`` is set to the Python version for every
    implementation; for non-CPython this is the interpreter's Python
    level, not its own release (PyPy 7.3.x), so the rare
    ``implementation_version`` marker on PyPy may misevaluate during the
    resolve.  The lock does not carry the synthetic value: see
    :func:`unboundable_variables`.
    """
    if python_full_version is None:
        full = f"{python_version}.0"
    else:
        _check_python_patch(python_version, python_full_version)
        full = python_full_version
    return {
        **PLATFORM_MARKERS[spec.platform_id],
        **IMPLEMENTATION_MARKERS[implementation],
        "python_version": python_version,
        "python_full_version": full,
        "implementation_version": full,
        "platform_release": spec.platform_release,
        "platform_version": spec.platform_version,
    }


class ImplementationOverride(Record):
    """Replace selected matrix defaults for one interpreter implementation."""

    __match_args__ = ("python", "platforms", "free_threaded")

    python: str | None
    platforms: tuple[PlatformSpec, ...] | None
    free_threaded: bool | tuple[bool, ...] | None

    def __init__(
        self,
        python: str | None = None,
        platforms: tuple[PlatformSpec, ...] | None = None,
        *,
        free_threaded: bool | tuple[bool, ...] | None = None,
    ) -> None:
        """Replace only the supplied interpreter-axis defaults."""
        self.python = python
        self.platforms = platforms
        self.free_threaded = free_threaded


class MatrixInclude(Record):
    """One additional target group, inheriting omitted axes from its matrix."""

    __match_args__ = ("python", "platforms", "implementations", "free_threaded")

    python: str | None
    platforms: tuple[PlatformSpec, ...] | None
    implementations: tuple[str, ...] | None
    free_threaded: bool | tuple[bool, ...] | None

    def __init__(
        self,
        python: str | None = None,
        platforms: tuple[PlatformSpec, ...] | None = None,
        implementations: tuple[str, ...] | None = None,
        *,
        free_threaded: bool | tuple[bool, ...] | None = None,
    ) -> None:
        """Record explicit axes; omitted values inherit from the base entry."""
        self.python = python
        self.platforms = platforms
        self.implementations = implementations
        self.free_threaded = free_threaded


class _MatrixAxes(Record):
    """The effective axes for one implementation within a target group."""

    __match_args__ = ("python_versions", "platforms", "implementation")

    python_versions: tuple[str, ...]
    platforms: tuple[PlatformSpec, ...]
    implementation: str

    def __init__(
        self,
        python_versions: tuple[str, ...],
        platforms: tuple[PlatformSpec, ...],
        implementation: str,
    ) -> None:
        self.python_versions = python_versions
        self.platforms = platforms
        self.implementation = implementation


class _MatrixPoint(NamedTuple):
    """An exact coordinate used for target deduplication and axis ordering."""

    python: str
    platform: PlatformSpec
    implementation: str


class Matrix(Record):
    """Declare a base target group and additional groups with inherited defaults.

    Each group expands Python minors, platforms and implementations independently.
    An explicit include axis replaces its inherited value. Global Python order and
    patch pins apply to every group; overlapping groups emit each coordinate once.
    ``free_threaded`` overrides the platform's build setting when supplied.
    """

    __match_args__ = (
        "python",
        "platforms",
        "python_order",
        "python_patches",
        "implementations",
        "implementation_overrides",
        "free_threaded",
        "include",
    )

    python: str
    platforms: tuple[PlatformSpec, ...]
    python_order: str
    python_patches: dict[str, str] | None
    implementations: tuple[str, ...]
    implementation_overrides: Mapping[str, ImplementationOverride] | None
    free_threaded: bool | tuple[bool, ...] | None
    include: tuple[MatrixInclude, ...]

    def __init__(
        self,
        python: str,
        platforms: tuple[PlatformSpec, ...],
        python_order: str = "asc",
        python_patches: dict[str, str] | None = None,
        implementations: tuple[str, ...] = ("cpython",),
        implementation_overrides: Mapping[str, ImplementationOverride] | None = None,
        *,
        free_threaded: bool | tuple[bool, ...] | None = None,
        include: tuple[MatrixInclude, ...] = (),
    ) -> None:
        """Declare base axes, global ordering and independent target groups."""
        self.python = python
        self.platforms = platforms
        self.python_order = python_order
        self.python_patches = python_patches
        self.implementations = implementations
        self.implementation_overrides = implementation_overrides
        self.free_threaded = free_threaded
        self.include = include

    def expand(self) -> list[ResolveTarget]:
        """Validate and expand the declared target groups in stable axis order."""
        ordered = self._points()
        patches = self.python_patches or {}
        implementations = {point.implementation for point in ordered}
        return [
            ResolveTarget.for_declared(
                python_version=point.python,
                spec=point.platform,
                implementation=point.implementation,
                python_full_version=patches.get(point.python),
                multi_implementation=len(implementations) > 1,
            )
            for point in ordered
        ]

    def target_count(self) -> int:
        """Validate the declarations and count their distinct target coordinates."""
        points = self._points()
        # Full expansion checks the ABI when it builds each target's wheel tags.
        for point in points:
            point.platform.check_implementation(point.implementation)
        return len(points)

    def _points(self) -> list[_MatrixPoint]:
        """Expand the matrix axes in the order shared by counting and resolution."""
        if self.python_order not in {"asc", "desc"}:
            msg = f"python_order must be 'asc' or 'desc'; got {self.python_order!r}"
            raise ValueError(msg)

        patches = self.python_patches or {}
        unknown_patches = [
            minor for minor in patches if minor not in KNOWN_PYTHON_MINORS
        ]
        if unknown_patches:
            msg = (
                f"Unknown python_patches minors: {unknown_patches!r};"
                " keys must be major.minor like '3.11'"
            )
            raise ValueError(msg)

        # Check dormant pins as well as the ones selected by this matrix.
        for minor, full in patches.items():
            _check_python_patch(minor, full)

        self._validate_defaults_and_overrides()
        python_order = {
            minor: index
            for index, minor in enumerate(
                reversed(KNOWN_PYTHON_MINORS)
                if self.python_order == "desc"
                else KNOWN_PYTHON_MINORS
            )
        }
        points = self._entry_points(MatrixInclude(), "matrix", python_order)
        for index, entry in enumerate(self.include):
            points.extend(
                self._entry_points(entry, f"matrix.include[{index}]", python_order)
            )

        # Preserve each group's order while merging exact coordinates across groups.
        return sorted(
            dict.fromkeys(points), key=lambda point: python_order[point.python]
        )

    def _validate_defaults_and_overrides(self) -> None:
        """Validate even dormant bodies without enabling their implementations."""
        unknown_platforms = [
            spec.platform_id
            for spec in self.platforms
            if spec.platform_id not in PLATFORM_MARKERS
        ]
        if unknown_platforms:
            msg = f"Unknown platform ids: {unknown_platforms!r}"
            raise ValueError(msg)

        unknown = [
            impl for impl in self.implementations if impl not in IMPLEMENTATION_MARKERS
        ]
        if unknown:
            msg = f"Unknown implementations: {unknown!r}"
            raise ValueError(msg)

        if self.free_threaded is not None:
            _free_threaded_values(selection=self.free_threaded)

        # Validate range syntax even when implementation overrides replace it.
        tuple(_pythons_in_range(self.python))
        for impl, override in (self.implementation_overrides or {}).items():
            if impl not in IMPLEMENTATION_MARKERS:
                msg = f"Unknown implementation_overrides implementations: {[impl]!r}"
                raise ValueError(msg)
            if override.free_threaded is not None:
                _free_threaded_values(selection=override.free_threaded)
            if override.python is not None:
                tuple(_pythons_in_range(override.python))
            if override.platforms is not None:
                _validate_override_platforms(impl, override.platforms)

    def _entry_points(
        self, entry: MatrixInclude, label: str, python_order: Mapping[str, int]
    ) -> list[_MatrixPoint]:
        """Apply implementation defaults, then the entry's explicit axes."""
        implementations = (
            self.implementations
            if entry.implementations is None
            else entry.implementations
        )
        if not implementations:
            msg = f"{label} must list at least one implementation"
            raise ValueError(msg)

        groups = []
        for impl in implementations:
            override = (self.implementation_overrides or {}).get(
                impl, ImplementationOverride()
            )

            # Explicit entry values take precedence over implementation defaults.
            effective = MatrixInclude(
                python=entry.python if entry.python is not None else override.python,
                platforms=entry.platforms
                if entry.platforms is not None
                else override.platforms,
                free_threaded=entry.free_threaded
                if entry.free_threaded is not None
                else override.free_threaded,
            )
            axes_label = (
                f"implementation {impl!r}"
                if bool(self.implementation_overrides) and label == "matrix"
                else label
            )
            groups.append(self._axes(effective, axes_label, impl))
        return self._order_entry_points(groups, python_order)

    def _order_entry_points(
        self, groups: Sequence[_MatrixAxes], python_order: Mapping[str, int]
    ) -> list[_MatrixPoint]:
        """Retain implementation-override ordering and each entry's declared axes."""
        if bool(self.implementation_overrides):
            # Overrides retain the shared platform-ID order before adding new IDs.
            ids = dict.fromkeys(spec.platform_id for spec in self.platforms)
            for group in groups:
                for spec in group.platforms:
                    ids.setdefault(spec.platform_id, None)
            positions = {name: index for index, name in enumerate(ids)}
            platforms = {
                spec: positions[spec.platform_id]
                for group in groups
                for spec in group.platforms
            }
        else:
            specs = dict.fromkeys(spec for group in groups for spec in group.platforms)
            platforms = {spec: index for index, spec in enumerate(specs)}

        names = dict.fromkeys(group.implementation for group in groups)
        implementations = {impl: index for index, impl in enumerate(names)}

        points = [
            _MatrixPoint(minor, spec, group.implementation)
            for group in groups
            for minor in group.python_versions
            for spec in group.platforms
        ]
        return sorted(
            points,
            key=lambda point: (
                python_order[point.python],
                platforms[point.platform],
                implementations[point.implementation],
            ),
        )

    def _axes(
        self, entry: MatrixInclude, label: str, implementation: str
    ) -> _MatrixAxes:
        """Apply one entry's explicit values and reject unsupported combinations."""
        python = self.python if entry.python is None else entry.python
        platforms = self.platforms if entry.platforms is None else entry.platforms
        threaded = (
            self.free_threaded if entry.free_threaded is None else entry.free_threaded
        )
        if threaded is not None:
            # Keep build variants adjacent within each platform.
            choices = _free_threaded_values(selection=threaded)
            platforms = tuple(
                replace(spec, free_threaded=selected)
                for spec in platforms
                for selected in choices
            )

        unknown = [
            spec.platform_id
            for spec in platforms
            if spec.platform_id not in PLATFORM_MARKERS
        ]
        if unknown:
            msg = f"Unknown platform ids in {label}: {unknown!r}"
            raise ValueError(msg)
        if not platforms:
            msg = f"{label} must list at least one platform"
            raise ValueError(msg)
        if implementation not in IMPLEMENTATION_MARKERS:
            msg = f"Unknown implementations in {label}: {[implementation]!r}"
            raise ValueError(msg)

        versions = tuple(_pythons_in_range(python))
        try:
            check_free_threaded(
                platforms=platforms,
                implementations=(implementation,),
                python_versions=versions,
            )
        except ValueError as exc:
            msg = f"{label}: {exc}"
            raise ValueError(msg) from exc

        if not versions:
            msg = f"No known Python versions match {label}: {python!r}"
            raise ValueError(msg)

        return _MatrixAxes(versions, platforms, implementation)


def _free_threaded_values(*, selection: bool | tuple[bool, ...]) -> tuple[bool, ...]:
    """Normalize a scalar feature selection and reject empty or repeated values."""
    if isinstance(selection, bool):
        return (selection,)
    if not selection or len(set(selection)) != len(selection):
        msg = "free_threaded must select at least one boolean without duplicates"
        raise ValueError(msg)
    return selection


def _validate_override_platforms(
    implementation: str, platforms: Sequence[PlatformSpec]
) -> None:
    """Reject empty axes and unknown or repeated IDs in an implementation body."""
    if not platforms:
        msg = f"Implementation {implementation!r} must list at least one platform"
        raise ValueError(msg)
    seen: set[str] = set()
    for spec in platforms:
        if spec.platform_id not in PLATFORM_MARKERS:
            msg = (
                f"Unknown platform id {spec.platform_id!r} in implementation"
                f" {implementation!r}"
            )
            raise ValueError(msg)
        if spec.platform_id in seen:
            msg = (
                f"Duplicate platform id {spec.platform_id!r} in implementation"
                f" {implementation!r}"
            )
            raise ValueError(msg)
        seen.add(spec.platform_id)


def check_free_threaded(
    *,
    platforms: Sequence[PlatformSpec],
    implementations: Sequence[str],
    python_versions: Sequence[str],
) -> None:
    """Reject a free-threaded platform no interpreter build can satisfy.

    The ``cpXYt`` ABI ships only from CPython 3.13, and the rule needs all
    three axes: the platform carries the flag, and only the declaration
    around it knows the implementation and the python versions.  Both
    declaring surfaces (the matrix and the single environment) call this.
    """
    if not any(spec.free_threaded for spec in platforms):
        return

    foreign = [i for i in implementations if i != "cpython"]
    if foreign:
        msg = (
            f"a free-threaded platform needs CPython, not {foreign!r};"
            f" only CPython has a free-threaded build"
        )
        raise ValueError(msg)

    floor = ".".join(str(p) for p in FREE_THREADED_MIN_PYTHON)
    too_old = [py for py in python_versions if not supports_free_threading(py)]
    if too_old:
        msg = (
            f"a free-threaded platform needs CPython {floor} or newer, not {too_old!r}"
        )
        raise ValueError(msg)


def _pythons_in_range(spec: str) -> Iterable[str]:
    """Yield the known Python minors that satisfy ``spec``.

    ``spec`` is a PEP 440 specifier set, e.g. ``">=3.11, <3.14"``.
    """
    parsed = SpecifierSet(spec)
    for minor in KNOWN_PYTHON_MINORS:
        # Test membership on the .0 patch so a >=3.11 specifier admits
        # "3.11" through "3.11.0".
        if Version(f"{minor}.0") in parsed:
            yield minor


def _python_label(
    python_version: str, implementation: str, full_version: str | None
) -> str:
    """Include the explicit patch when naming a single interpreter build."""
    prefix = _IMPLEMENTATION_PREFIX.get(implementation, _DEFAULT_IMPLEMENTATION_PREFIX)
    minor = prefix + python_version.replace(".", "")
    if full_version is None:
        return minor
    return f"{minor}-patch{quote(full_version, safe='+')}"


def _selection_slug(selection: tuple[tuple[str, str], ...]) -> str:
    """Render a conflict-fork selection as a slug, empty when unforked."""
    return ".".join(f"{kind}-{name}" for kind, name in sorted(selection))


def _selection_suffix(selection: tuple[tuple[str, str], ...]) -> str:
    """Render a conflict-fork selection as a label suffix, empty when unforked."""
    slug = _selection_slug(selection)
    return f"-{slug}" if slug else ""
