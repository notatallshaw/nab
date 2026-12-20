"""One resolution target's markers, wheel tags and identity.

Host targets use the running interpreter's environment. Declared targets derive
their markers from the selected Python version, platform and implementation.
"""

from __future__ import annotations

__lazy_modules__ = (
    "nab_markersets.marker_syntax",
    "nab_markersets.python_versions",
    "nab_provider.conflict_kind",
    "nab_provider.targets.boundaries",
    "nab_provider.targets.environment",
    "nab_provider.targets.python",
    "nab_provider.targets.tags",
    "packaging.ranges",
    "packaging.specifiers",
    "packaging.version",
)

from typing import TYPE_CHECKING, ClassVar, Final
from urllib.parse import quote

from packaging import tags as ptags
from packaging.markers import Marker, default_environment
from packaging.ranges import VersionRange
from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion, Version

from nab_candidates.records import HashableRecord, replace_record
from nab_markersets.marker_syntax import requires_named_extra
from nab_markersets.python_versions import validate_python_version

from ..conflict_kind import EMPTY_MEMBERSHIP_SETS, MARKER_VARIABLE_FOR_KIND
from ..requirements.pep508 import MARKER_COMPARISON
from .boundaries import (
    LOCAL_BUILD,
    PUBLIC_BUILD,
    clause_interval_literal,
    clause_parts,
    patch_bounds,
)
from .environment import host_environment
from .python import (
    apply_python_axis_overlay,
    check_python_patch,
    language_level,
    names_a_micro,
    python_axis_environment,
)
from .tags import PlatformSpec, TagSet

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from .environment import EnvironmentSource
    from .tags import TagsSource

__all__ = [
    "IMPLEMENTATION_MARKERS",
    "PLATFORM_MARKERS",
    "ResolveTarget",
    "declared_environment",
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
    "graalpy": {
        "platform_python_implementation": "GraalVM",
        "implementation_name": "graalpy",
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
_IMPLEMENTATION_PREFIX: dict[str, str] = {
    "cpython": "py",
    "pypy": "pp",
    "graalpy": "graalpy",
}
_DEFAULT_IMPLEMENTATION_PREFIX = "py"

# The platform half of a label naming the machine nab itself runs on.
_HOST_PLATFORM_LABEL = "host"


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
    :attr:`environment_marker_string` so different implementations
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
        :func:`language_level` and the target through its
        ``python_version``.  Every kind of target answers the same way, so a
        micro floor like ``>= "3.13.2"`` admits 3.13 whether the target is a
        bare minor, a patch-level pin, or the running host.
        """
        return language_level(spec).contains(self.python_version)

    def covered_by_requires_python(self, specifiers: Iterable[SpecifierSet]) -> bool:
        """Prove that the specifiers cover this target's version range."""
        if self.is_minor_interval:
            constraints = [f"=={self.python_version}.*"]
            if not self.micro_clauses:
                constraints.append(f">={self.python_version}.0")
            # A split target carries its own bounds and can contain only prereleases.
            for clause in self.micro_clauses:
                # A local label does not change the numeric bounds of its slice.
                if clause in (LOCAL_BUILD, PUBLIC_BUILD):
                    continue
                atom = MARKER_COMPARISON.fullmatch(clause)
                if atom is None:
                    return False
                parsed = clause_interval_literal(
                    clause_parts(atom), frozenset({"python_full_version"}), self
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
        """The target's interpreter implementation name."""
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
            patch_bounds(self, exclude_local_builds=False)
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
        return replace_record(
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
        return replace_record(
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
        return replace_record(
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
    come from the :class:`~nab_provider.targets.tags.PlatformSpec`; both default to
    ``""`` so kernel-conditioned markers evaluate False unless the user
    declares a target kernel or OS version.

    A declared target uses the Python version for ``implementation_version``.
    PyPy and GraalPy report their own release at runtime, so a marker testing
    this variable can evaluate differently. The lock omits the synthetic value.
    See :func:`~nab_provider.targets.selectors.unboundable_variables`.
    """
    if python_full_version is None:
        full = f"{python_version}.0"
    else:
        check_python_patch(python_version, python_full_version)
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
