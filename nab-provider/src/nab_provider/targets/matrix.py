"""Expand declared Python, platform and implementation axes into targets."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_provider.targets.model",
    "nab_provider.targets.python",
    "nab_provider.targets.tags",
    "packaging.specifiers",
    "packaging.version",
)

from typing import TYPE_CHECKING, NamedTuple

from packaging.specifiers import SpecifierSet
from packaging.version import Version

from nab_candidates.records import HashableRecord, Record

from ..value import replace
from .model import IMPLEMENTATION_MARKERS, PLATFORM_MARKERS, ResolveTarget
from .python import check_python_patch
from .tags import check_free_threaded

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from .tags import PlatformSpec

__all__ = [
    "KNOWN_PYTHON_MINORS",
    "ImplementationOverride",
    "Matrix",
    "MatrixInclude",
]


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


class Matrix(HashableRecord):
    """Declare a base target group and additional groups with inherited defaults.

    Each group expands Python minors, platforms and implementations independently.
    An explicit include axis replaces its inherited value. Global Python order and
    patch pins apply to every group; overlapping groups emit each coordinate once.
    ``free_threaded`` overrides the platform's build setting when supplied.
    """

    __slots__ = __match_args__ = (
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
    python_patches: Mapping[str, str] | None
    implementations: tuple[str, ...]
    implementation_overrides: Mapping[str, ImplementationOverride] | None
    free_threaded: bool | tuple[bool, ...] | None
    include: tuple[MatrixInclude, ...]

    def __init__(
        self,
        python: str,
        platforms: tuple[PlatformSpec, ...],
        python_order: str = "asc",
        python_patches: Mapping[str, str] | None = None,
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
            check_python_patch(minor, full)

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
