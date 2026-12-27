"""Predict which wheel a target environment would install.

Resolution needs the install-time wheel selection answer without a
live interpreter, so a declared target's tag set is computed from
:class:`PlatformSpec` and the implementation name directly, never from
the interpreter running nab. CPython tags come from
``packaging.tags.cpython_tags``. PyPy and GraalPy use their own
interpreter names and native ABIs. All three add
interpreter-agnostic tags from ``packaging.tags.compatible_tags``.
Platform tags use ``mac_platforms`` for macOS and expand the declared
libc family's tags on Linux, in the order ``sys_tags`` uses, so the
declared path and the host path rank the same wheel first. A wheel
matches the target iff its parsed tags share a member with the target's
accepted tag set.

:class:`TagSet` is that accepted set, in install-preference order. The
host builds one from ``packaging.tags.sys_tags``; a target Python on
the host machine keeps the host's platform axis and moves only the
interpreter and abi, which is what pip's ``--python-version`` does.
"""

from __future__ import annotations

__lazy_modules__ = ("hashlib", "json", "packaging.version")

import enum
import hashlib
import json
import re
from collections.abc import Callable, Iterable
from functools import cache, cached_property, lru_cache
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Literal, Protocol, TypeVar

from packaging import tags as ptags
from packaging.version import Version

from nab_candidates.records import HashableRecord

from .platforms import PLATFORM_ARCH, PLATFORM_KIND

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from packaging.tags import Tag


__all__ = [
    "DEFAULT_LIBC",
    "FREE_THREADED_MIN_PYTHON",
    "LIBC_MAJOR",
    "Libc",
    "PlatformSpec",
    "TagSet",
    "TagsSource",
    "check_free_threaded",
    "parse_wheel_tag_set",
    "platform_kind",
    "python_axis_accepts",
    "supports_free_threading",
    "wheel_tag_set",
]

Libc = Literal["glibc", "musl"]

# The free-threaded build ships from CPython 3.13 (PEP 703).
FREE_THREADED_MIN_PYTHON = (3, 13)

# A caller can supply the host tags for an explicit interpreter.
TagsSource = Callable[[], "Iterable[Tag]"]


# PEP 427: a wheel filename's last 3 dash-separated segments are the tag
# suffix (pythontag-abitag-platformtag), behind a name, a version, and an
# optional build tag, so the whole filename has at least 5 segments.
_WHEEL_TAG_SEGMENTS = 3

# A PEP 425 compressed tag set is a cross product, so an index-supplied
# filename naming 40 interpreters, 40 abis and 40 platforms would parse into
# 64000 tags.  No real wheel comes close to this bound.
_MAX_WHEEL_TAGS = 4096

# PEP 427: a build tag adds a sixth dash-separated segment at index 2, and
# starts with a digit (captured here for ordering).
_WHEEL_PARTS_WITH_BUILD = 6
_BUILD_TAG_RE = re.compile(r"(\d+)(.*)", re.ASCII)

# runs-on-libc (or runs-on-macos) names a system the lock must run on.  A
# wheel is a member iff it runs there: the target accepts every
# manylinux/musllinux (or macosx) tag at or below the named level and drops a
# wheel that needs something newer.  Unset, the knob names no system and a
# wheel of any level is accepted, deferring compatibility to install time, the
# way uv resolves.
DEFAULT_LIBC: Libc = "glibc"
# The only major each family has shipped.  Tags expand within the declared
# major, so a foreign major names platform tags no wheel is built for.
LIBC_MAJOR: Mapping[Libc, int] = MappingProxyType({"glibc": 2, "musl": 1})

# The oldest macOS each arch can name a wheel tag for.  ``mac_platforms``
# yields no x86_64 binary format below 10.4, and Apple Silicon shipped at
# 11.0, so below these there is no machine to model.  An empty platform list
# also reads to packaging as "unset", which would silently hand the target
# the tags of whatever host nab is running on.
_MACOS_TAG_FLOOR: Mapping[str, tuple[int, int]] = MappingProxyType(
    {"x86_64": (10, 4), "arm64": (11, 0)}
)


# Legacy manylinux aliases (PEPs 513/571/599) keyed by the glibc they mean.
_LEGACY_MANYLINUX: dict[tuple[int, int], str] = {
    (2, 17): "manylinux2014",
    (2, 12): "manylinux2010",
    (2, 5): "manylinux1",
}

# A tag list runs one entry per version below the declared one, so a typo
# like "2.99999999" would build tags until it ran out of memory.  No libc or
# macOS release is anywhere near this max.
_MAX_VERSION_PART = 99

# packaging.tags.android_platforms emits one tag per API level down to 16.
# Apply the same expansion budget as for libc and macOS versions.
_MIN_ANDROID_API_LEVEL = 16

# The no-limit sentinel an unset knob stands in for.  A tag generator reads a
# version as a max and yields it and every older one, so the sentinel admits
# every real tag.  macOS enumerates on the major for 11+, so the sentinel major
# is 11 or newer; the minor is 0, which is all mac_platforms emits above 11.
_MACOS_NO_LIMIT = (_MAX_VERSION_PART, 0)


def _libc_no_limit(libc: Libc) -> tuple[int, int]:
    """Return a libc family's no-limit sentinel: its major at the max minor."""
    return (LIBC_MAJOR[libc], _MAX_VERSION_PART)


# packaging._manylinux enumerates glibc versions down to 2.17 outside x86.
# Only x86_64 and i686 also have manylinux1 and manylinux2010 tags.
_X86_MANYLINUX_ARCHS = frozenset({"x86_64", "i686"})
_X86_GLIBC2_MINOR_FLOOR = 5
_OTHER_GLIBC2_MINOR_FLOOR = 17


class PlatformSpec(HashableRecord):
    """Concrete tag knobs for one matrix platform_id.

    ``libc`` names the C library the Linux target runs; a machine links one,
    so the target emits that family's wheel tags and never the other's.
    ``runs_on_libc`` names a glibc or musl the lock must run on: a wheel built
    against it or an older libc runs there and is accepted, and one built
    against a newer libc is dropped.  Unset, the knob names no system and a
    wheel of any level is accepted, deferring compatibility to install time.
    ``runs_on_macos`` reads the same way for macOS: a macOS the lock must run
    on. On Android, ``android_api_level`` selects the newest API level
    accepted by the target.

    ``platform_release`` and ``platform_version`` set the corresponding PEP 508
    marker values.  Left empty, a kernel-conditioned marker
    (``platform_release >= "5.10"``) evaluates False and its dependency is
    dropped, so a target that does have that kernel has to declare it.

    ``pypy_abi`` names the exact PyPy ABI suffix, such as ``pp80``. Unset,
    native wheels for any PyPy ABI of the declared Python minor are admitted.

    ``graalpy_abi`` names the prefix of a native GraalPy ABI, such as
    ``graalpy253``. Unset, any native GraalPy ABI for that minor is eligible.

    ``free_threaded`` picks the ``cpXYt`` ABI (and ``abi3t`` in place of
    ``abi3``) of a CPython 3.13+ free-threaded build.
    """

    __match_args__ = (
        "platform_id",
        "libc",
        "runs_on_libc",
        "runs_on_macos",
        "platform_release",
        "platform_version",
        "free_threaded",
        "pypy_abi",
        "graalpy_abi",
        "android_api_level",
    )

    platform_id: Final[str]
    libc: Final[Libc]
    runs_on_libc: Final[tuple[int, int] | None]  # any libc version
    runs_on_macos: Final[tuple[int, int] | None]  # any macOS version
    platform_release: Final[str]
    platform_version: Final[str]
    free_threaded: Final[bool]
    pypy_abi: Final[str | None]
    graalpy_abi: Final[str | None]
    android_api_level: Final[int | None]

    def __init__(  # noqa: PLR0913 - One argument per record field.
        self,
        platform_id: str,
        *,
        libc: Libc = DEFAULT_LIBC,
        runs_on_libc: tuple[int, int] | None = None,
        runs_on_macos: tuple[int, int] | None = None,
        platform_release: str = "",
        platform_version: str = "",
        free_threaded: bool = False,
        pypy_abi: str | None = None,
        graalpy_abi: str | None = None,
        android_api_level: int | None = None,
    ) -> None:
        """Declare one platform's wheel compatibility settings."""
        self.platform_id = platform_id
        self.libc = libc
        self.runs_on_libc = runs_on_libc
        self.runs_on_macos = runs_on_macos
        self.platform_release = platform_release
        self.platform_version = platform_version
        self.free_threaded = free_threaded
        self.pypy_abi = pypy_abi
        self.graalpy_abi = graalpy_abi
        self.android_api_level = android_api_level
        self.__post_init__()

    def __post_init__(self) -> None:
        """Reject a knob the declared platform cannot carry.

        The tag generator reads a libc only on Linux and a macOS version
        only on macOS, so a knob on the wrong platform changes no wheel it
        selects.  It does reach the target's label and the lock's
        provenance, which would then name a machine nothing modelled.

        An unrecognised ``platform_id`` passes: the matrix reports the
        whole unknown set at once, and that says more than a complaint
        about a knob on a platform that does not exist.
        """
        if self.pypy_abi is not None and not _PYPY_ABI_RE.fullmatch(self.pypy_abi):
            msg = f"pypy-abi must be a suffix like 'pp80', got {self.pypy_abi!r}"
            raise ValueError(msg)

        if self.graalpy_abi is not None and not _GRAALPY_ABI_RE.fullmatch(
            self.graalpy_abi
        ):
            msg = f"expected graalpy-abi like 'graalpy253', got {self.graalpy_abi!r}"
            raise ValueError(msg)

        kind = platform_kind(self.platform_id)
        if kind is None:
            return

        if kind == "linux":
            self._check_runs_on_libc()
        elif self.libc != DEFAULT_LIBC or self.runs_on_libc is not None:
            msg = (
                "libc and runs-on-libc are Linux knobs, and"
                f" {self.platform_id} is not Linux"
            )
            raise ValueError(msg)

        if kind == "macos":
            self._check_runs_on_macos()
        elif self.runs_on_macos is not None:
            msg = f"runs-on-macos is a macOS knob, and {self.platform_id} is not macOS"
            raise ValueError(msg)

        if self.android_api_level is not None:
            self._check_android_api_level(kind, self.android_api_level)

    def _check_android_api_level(self, kind: str, level: int) -> None:
        """Reject API levels that would produce an empty or oversized tag list."""
        if kind != "android":
            msg = (
                f"android-api-level requires an Android target, got {self.platform_id}"
            )
            raise ValueError(msg)
        if not _MIN_ANDROID_API_LEVEL <= level <= _MAX_VERSION_PART:
            msg = (
                f"android-api-level must be between {_MIN_ANDROID_API_LEVEL}"
                f" and {_MAX_VERSION_PART}, got {level}"
            )
            raise ValueError(msg)

    def _check_runs_on_libc(self) -> None:
        """Reject a libc version outside its family's only major."""
        if self.runs_on_libc is None:
            return
        major = LIBC_MAJOR[self.libc]
        if self.runs_on_libc[0] != major:
            msg = (
                f"{self.libc} has only a {major}.x series, so runs-on-libc"
                f" {_version_tag(self.runs_on_libc)} names platform tags"
                f" nothing is built for"
            )
            raise ValueError(msg)
        _check_version_max("runs-on-libc", self.runs_on_libc)

    def _check_runs_on_macos(self) -> None:
        """Reject a macOS version below the oldest this arch can name a tag for."""
        if self.runs_on_macos is None:
            return
        floor = _MACOS_TAG_FLOOR[self.arch]
        if self.runs_on_macos < floor:
            msg = (
                f"runs-on-macos {_version_tag(self.runs_on_macos)} is below"
                f" {_version_tag(floor)}, the oldest macOS {self.arch} runs"
            )
            raise ValueError(msg)
        _check_version_max("runs-on-macos", self.runs_on_macos)

    def check_implementation(self, implementation: str) -> None:
        """Reject a native ABI declared for a different implementation."""
        if self.pypy_abi is not None and implementation != "pypy":
            msg = "pypy-abi requires a PyPy target"
            raise ValueError(msg)
        if self.graalpy_abi is not None and implementation != "graalpy":
            msg = "graalpy-abi requires a GraalPy target"
            raise ValueError(msg)

    @property
    def arch(self) -> str:
        """The architecture suffix used in platform tags."""
        return PLATFORM_ARCH[self.platform_id]

    @property
    def label(self) -> str:
        """Render the spec as its label: the id, plus what sets it apart.

        The suffix encodes every knob the spec declares, so two distinct
        specs never render one label.  A spec that declares none is just
        its id.
        """
        parts: list[str] = [self.platform_id]
        if self.free_threaded:
            parts.append("-ft")

        # The family shows even without a version, so a musl target never
        # renders the label of a glibc one.
        if self.libc != DEFAULT_LIBC or self.runs_on_libc is not None:
            parts.append(f"-{self.libc}{_version_tag(self.runs_on_libc)}")

        if self.android_api_level is not None:
            parts.append(f"-api{self.android_api_level}")

        fields = (
            ("pypyabi", self.pypy_abi or ""),
            ("abi", self.graalpy_abi or ""),
            ("macos", _version_tag(self.runs_on_macos)),
            ("rel", _escape_label_value(self.platform_release)),
            ("ver", _escape_label_value(self.platform_version)),
        )
        parts += [f"-{tag}{value}" for tag, value in fields if value]
        return "".join(parts)


def _check_version_max(key: str, version: tuple[int, int]) -> None:
    """Reject a version so high the tag list it names would exhaust memory."""
    if max(version) > _MAX_VERSION_PART:
        msg = (
            f"{key} {_version_tag(version)} is higher than any release,"
            f" and one tag is named per version below it"
        )
        raise ValueError(msg)


def platform_kind(platform_id: str) -> str | None:
    """Return a platform id's kind, or ``None`` if nab does not know the id."""
    return PLATFORM_KIND.get(platform_id)


def _version_tag(version: tuple[int, int] | None) -> str:
    """Render a ``(major, minor)`` pair as ``major.minor``, or ``""`` if unset."""
    return f"{version[0]}.{version[1]}" if version is not None else ""


def _escape_label_value(value: str) -> str:
    """Escape a free-form marker value for a label suffix field.

    Alphanumerics and ``.`` pass through, ``_`` doubles itself, and any
    other character becomes ``_<hex codepoint>_``.  This keeps the
    encoding injective and the output free of ``-``, so a value can
    never forge a field boundary and collapse two distinct specs onto
    one label.
    """
    out: list[str] = []
    for ch in value:
        if ch == "_":
            out.append("__")
        elif ch.isalnum() or ch == ".":
            out.append(ch)
        else:
            out.append(f"_{ord(ch):x}_")
    return "".join(out)


def _manylinux_platform_tags(arch: str, glibc_version: tuple[int, int]) -> list[str]:
    """Generate the manylinux tags a glibc target accepts, newest first.

    Emits each legacy alias right after its equivalent PEP 600 tag so a
    legacy-named wheel ranks at its own glibc, matching packaging.tags.
    The target stops at the arch's oldest tag: 2.5 for x86, 2.17 otherwise.
    """
    major, minor = glibc_version
    floor_minor = (
        _X86_GLIBC2_MINOR_FLOOR
        if arch in _X86_MANYLINUX_ARCHS
        else _OTHER_GLIBC2_MINOR_FLOOR
    )
    out: list[str] = []
    for m in range(minor, floor_minor - 1, -1):
        out.append(f"manylinux_{major}_{m}_{arch}")
        legacy = _LEGACY_MANYLINUX.get((major, m))
        if legacy is not None:
            out.append(f"{legacy}_{arch}")
    return out


def _linux_platform_tags(
    arch: str, *, libc: Libc, libc_version: tuple[int, int]
) -> list[str]:
    """Generate plain linux plus the declared libc family's tags, for an arch.

    The order is ``packaging.tags.sys_tags``': the plain ``linux_<arch>``
    tag first, then the family's tags from the highest libc version down
    to the oldest the family and arch allow.  A tag set predicts which
    wheel an installer picks on the target, and an installer reads its
    tags off ``sys_tags``, which yields the plain tag before any
    manylinux one (``_linux_platforms``).  A declared target that ranked
    manylinux first would predict a wheel the target machine does not
    install.  It only shows on an index that serves plain ``linux_*``
    wheels; PyPI rejects them.

    A target links one C library, so a glibc target emits no musllinux
    tags and a musl target emits no manylinux tags; the other family's
    wheels do not run there.
    """
    major, minor = libc_version
    out = [f"linux_{arch}"]
    if libc == "musl":
        # musllinux_X_Y: PEP 656.
        out += [f"musllinux_{major}_{m}_{arch}" for m in range(minor, -1, -1)]
    else:
        # manylinux_X_Y: PEP 600.
        out += _manylinux_platform_tags(arch, libc_version)
    return out


def _deployment_floor(spec: PlatformSpec, platform: str) -> tuple[int, int]:
    """Return the first deployment accepting this already matched platform tag."""
    kind, _, version = platform.partition("_")
    if kind == "android" and spec.android_api_level is None:
        return (0, int(version.partition("_")[0]) - _MIN_ANDROID_API_LEVEL)

    if kind == "macosx" and spec.runs_on_macos is None:
        major, minor, _ = version.split("_", 2)
        level = (int(major), int(minor))
        return level if level > _MACOS_TAG_FLOOR[spec.arch] else (0, 0)

    if spec.runs_on_libc is None:
        if kind in {"manylinux", "musllinux"}:
            major, minor, _ = version.split("_", 2)
            return (
                (0, 0)
                if kind == "musllinux" and minor == "0"
                else (int(major), int(minor))
            )

        for level, alias in _LEGACY_MANYLINUX.items():
            if kind == alias:
                return level

    # A fixed deployment, a plain Linux wheel or a portable wheel.
    return (0, 0)


def _platform_tags_for_spec(spec: PlatformSpec) -> list[str]:
    """Build the platform-tag list for ``spec`` in preference order."""
    kind = PLATFORM_KIND[spec.platform_id]
    arch = spec.arch

    if kind == "linux":
        # Unset runs-on-libc names no system: enumerate to the max so a wheel
        # of any manylinux/musllinux level is a set member.
        libc_version = (
            spec.runs_on_libc
            if spec.runs_on_libc is not None
            else _libc_no_limit(spec.libc)
        )
        return _linux_platform_tags(arch, libc=spec.libc, libc_version=libc_version)

    if kind == "macos":
        # Unset runs-on-macos names no system; the sentinel accepts every macosx
        # tag.  mac_platforms treats the version as a max and yields older.
        macos_version = (
            spec.runs_on_macos if spec.runs_on_macos is not None else _MACOS_NO_LIMIT
        )
        return list(ptags.mac_platforms(version=macos_version, arch=arch))

    if kind == "windows":
        return ["win32" if arch == "x86" else f"win_{arch}"]

    if kind == "android":
        level = spec.android_api_level or _MAX_VERSION_PART
        return list(ptags.android_platforms(api_level=level, abi=arch))

    # Every registered platform kind must have a tag rule.
    msg = f"Unknown platform kind: {kind}"
    raise ValueError(msg)


# These ABI families vary independently of the Python language version.
_PYPY_ABI_RE = re.compile(r"pp[0-9]+", re.ASCII)
_GRAALPY_ABI_RE = re.compile(r"graalpy[0-9]+", re.ASCII)

# CPython carried the pymalloc flag in its ABI tag through 3.7, so its wheels
# are tagged cp37m, not cp37.  3.8 dropped the flag.  Left to packaging the
# flag would come from the config vars of the host interpreter, which says
# nothing about a declared target.
_PYMALLOC_ABI_SUFFIX = "m"
_PYMALLOC_LAST_VERSION = (3, 7)

# The PEP 425 interpreter prefix each implementation names itself with.
_IMPLEMENTATION_FOR_PREFIX: Mapping[str, str] = MappingProxyType(
    {"cp": "cpython", "pp": "pypy", "graalpy": "graalpy"}
)
_FREE_THREADED_ABI_SUFFIX = "t"

# The implementations nab has tag rules for, read off the prefix map so the
# two never name different sets.
_TAG_RULE_IMPLEMENTATIONS = frozenset(_IMPLEMENTATION_FOR_PREFIX.values())

# The platform tag of an interpreter-agnostic wheel.  It is not a
# machine, so it never seeds the platform axis of another target.
_ANY_PLATFORM = "any"

# Stands in for the platform axis while a target's tag order is derived.  No
# platform tag can contain a NUL, so it never collides with a real one.
_PLATFORM_PLACEHOLDER = "\x00platform"

# The shared Tag instances every target's tag order draws from, keyed by
# (interpreter, abi) and then by platform.
_TARGET_TAGS: dict[tuple[str, str], dict[str, Tag]] = {}


@lru_cache(maxsize=4096)
def _intern_tag(tag: Tag) -> Tag:
    """Return a shared :class:`Tag` for ``tag``.

    ``packaging.tags.parse_tag`` constructs fresh :class:`Tag` instances
    on every call.  The set of distinct (interpreter, abi, platform)
    triples in a single PyPI scan is small compared with the wheels
    visited, so sharing the canonical instance collapses the duplicates.
    ``Tag`` is immutable (``__slots__``) so the shared instance is safe.
    """
    return tag


@lru_cache(maxsize=8192)
def _parse_tag_str(tag_str: str) -> frozenset[Tag] | None:
    """Cache ``parse_tag`` keyed on the wheel's ``python-abi-platform``.

    Many distinct wheel filenames share the same tag suffix
    (e.g. ``cp310-cp310-manylinux2014_x86_64``), so caching by tag
    string deduplicates more aggressively than caching by filename.
    Returns ``None`` for unparseable input.
    """
    try:
        raw = ptags.parse_tag(tag_str, limit=_MAX_WHEEL_TAGS)
    except Exception:  # noqa: BLE001 - never trust upstream parser
        return None
    return frozenset(_intern_tag(t) for t in raw)


def parse_wheel_tag_set(filename: str) -> frozenset[Tag] | None:
    """Parse a wheel filename into the set of tags it advertises.

    Per PEP 427 the filename's last three dash-separated segments
    are ``python-abi-platform``; per PEP 425 each can be a
    dot-separated compressed set.  Returns ``None`` for a non-wheel
    filename or one with too few segments.

    ``wheel_tag_set`` memoizes filenames. ``parse_wheel_tag_set`` reuses
    only the tag-suffix cache.
    """
    if not filename.endswith(".whl"):
        return None

    head = filename.rsplit("-", _WHEEL_TAG_SEGMENTS)[0]
    if "-" not in head:  # fewer than five segments
        return None

    return _parse_tag_str(filename[len(head) + 1 : -4])


wheel_tag_set = lru_cache(maxsize=65536)(parse_wheel_tag_set)
# Keep the cached entry point's import name for pickling.
wheel_tag_set.__name__ = "wheel_tag_set"
wheel_tag_set.__qualname__ = "wheel_tag_set"


def _build_tag_sort_key(filename: str) -> tuple[int, str]:
    """Return a PEP 427 build-tag sort key; an absent tag sorts lowest.

    The build tag is the third dash-separated segment when present.
    A missing or malformed tag sorts below every real build number.
    """
    parts = filename[:-4].split("-")
    if len(parts) != _WHEEL_PARTS_WITH_BUILD:
        return (-1, "")
    match = _BUILD_TAG_RE.match(parts[2])
    if match is None:
        return (-1, "")

    number, suffix = match.groups("")
    # int() refuses a digit run past CPython's conversion limit.
    try:
        build_number = int(number)
    except ValueError:
        return (-1, "")

    return build_number, suffix


def _cpython_abi(py_version: tuple[int, int], *, free_threaded: bool) -> str:
    """Return the ABI a CPython target loads."""
    abi = f"cp{py_version[0]}{py_version[1]}"
    if free_threaded:
        return abi + _FREE_THREADED_ABI_SUFFIX
    if py_version <= _PYMALLOC_LAST_VERSION:
        return abi + _PYMALLOC_ABI_SUFFIX
    return abi


class _NamedWheel(Protocol):
    """A record carrying a wheel's filename.

    Both an index listing's wheel and a lockfile's wheel artefact
    satisfy it, so :meth:`TagSet.pick` orders either.
    """

    @property
    def filename(self) -> str:
        """The wheel's PEP 427 filename."""
        ...


_Wheel = TypeVar("_Wheel", bound=_NamedWheel)


# One line of a target's tag order with the platform axis projected out:
# interpreter, abi, and either the entry's own platform or None where the
# platform axis multiplies it. A None ABI matches any native ABI of
# that interpreter; the open family occupies one preference block.
_AxisEntry = tuple[str, str | None, None] | tuple[str, str, str]


# Stands in for "not looked up yet" in ``TagSet._placed``, which holds a real
# None for a tag set the target accepts nothing from. An enum member, so a
# checker narrows the lookup's result once the sentinel is ruled out.
class _Unplaced(enum.Enum):
    TOKEN = enum.auto()


_UNPLACED: Final = _Unplaced.TOKEN


class _AxisIndex(HashableRecord):
    """Where a tag sits in a target's preference order.

    ``multiplied`` holds the first index of each interpreter/abi block the
    platform axis multiplies, ``fixed`` the index of each tag that names a
    platform of its own, and ``platforms`` each platform tag's offset within
    a block. Each table keeps the first occurrence so repeating a tag
    cannot lower a wheel's preference.
    """

    __match_args__ = ("multiplied", "fixed", "platforms")
    __slots__ = __match_args__

    multiplied: Mapping[tuple[str, str | None], int]
    fixed: Mapping[Tag, int]
    platforms: Mapping[str, int]

    def __init__(
        self,
        multiplied: Mapping[tuple[str, str | None], int],
        fixed: Mapping[Tag, int],
        platforms: Mapping[str, int],
    ) -> None:
        """Record the three tables :meth:`of` reads."""
        self.multiplied = multiplied
        self.fixed = fixed
        self.platforms = platforms

    def of(self, tag: Tag) -> int | None:
        """Return ``tag``'s preference index, or None if unaccepted.

        A tag can occur on its own and in a block of platforms. Keep
        whichever comes first in the expanded order.
        """
        fixed = self.fixed.get(tag)
        offset = self.platforms.get(tag.platform)
        if offset is None:
            return fixed

        base = self.multiplied.get((tag.interpreter, tag.abi))
        if base is None:
            # Only an open ABI needs to parse the wheel's native tag.
            base = self.multiplied.get((tag.interpreter, None))
            if base is None or _native_abi_family(tag) is None:
                return fixed

        position = base + offset
        return position if fixed is None or position < fixed else fixed


class TagSet(HashableRecord):
    """The wheel tags one target accepts, in install-preference order.

    A target's tags are the cross product of its interpreter/abi axis with
    its platform axis, and the product is far larger than either: a
    ``macos_x86_64`` target with no declared macOS version crosses 29
    multiplied interpreter/abi entries with 612 platform tags on CPython
    3.13, for 17,764 tags.  So the set is held as the two axes and a wheel's
    tags are placed by dict lookup, and the product is built only for a
    caller that asks for :attr:`ordered`.

    ``_entries`` is the interpreter/abi axis, as :func:`_tag_order_template`
    returns it, and ``_platforms`` the platform axis. ``ordered`` enumerates
    the finite tags. An unset PyPy or GraalPy ABI admits an open family
    of native tags. Both ``accepts`` and ``wheel_rank`` match the whole family
    in one preference block ahead of the interpreter's ``none`` tags.
    """

    # No __slots__: the cached properties below need a __dict__.
    __match_args__ = ("_entries", "_platforms")

    _entries: tuple[_AxisEntry, ...]
    _platforms: tuple[str, ...]

    def __init__(
        self, _entries: tuple[_AxisEntry, ...], _platforms: tuple[str, ...] = ()
    ) -> None:
        """Record the two axes whose cross product the target accepts."""
        self._entries = _entries
        self._platforms = _platforms

    @cached_property
    def cache_key(self) -> str:
        """Identify the ordered interpreter, ABI and platform axes of this target."""
        data = json.dumps((self._entries, self._platforms), separators=(",", ":"))
        return hashlib.sha256(data.encode()).hexdigest()

    @cached_property
    def ordered(self) -> tuple[Tag, ...]:
        """The finite tags, most specific first; an open ABI is not enumerated."""
        return tuple(_expand_axes(self._entries, self._platforms))

    def ordered_for_wheels(self, wheels: Iterable[_NamedWheel]) -> tuple[Tag, ...]:
        """Supply concrete tags to a selector that cannot match open ABIs."""
        if all(abi is not None for _, abi, _ in self._entries):
            return self.ordered

        # A compressed filename can mix accepted and foreign tags. Rank each
        # tag separately so other wheels cannot match through a foreign tag.
        ranks = {
            tag: rank
            for wheel in wheels
            for tag in wheel_tag_set(wheel.filename) or ()
            if (rank := self._index.of(tag)) is not None
        }
        return tuple(sorted(ranks, key=ranks.__getitem__))

    @cached_property
    def members(self) -> frozenset[Tag]:
        """The finite tags as a set; use ``accepts`` for open ABIs."""
        return frozenset(self.ordered)

    @cached_property
    def rank(self) -> Mapping[Tag, int]:
        """Preference index per finite tag; the lowest index wins."""
        return {
            tag: i for tag in self.ordered if (i := self._index.of(tag)) is not None
        }

    @cached_property
    def _index(self) -> _AxisIndex:
        """The lookup tables that place one wheel tag in preference order."""
        multiplied: dict[tuple[str, str | None], int] = {}
        fixed: dict[Tag, int] = {}
        base = 0

        for entry in self._entries:
            if entry[2] is None:
                interpreter, abi, _ = entry
                multiplied.setdefault((interpreter, abi), base)
                base += len(self._platforms)
            else:
                fixed.setdefault(ptags.Tag(*entry), base)
                base += 1

        return _AxisIndex(multiplied, fixed, _platform_offsets(self._platforms))

    @cached_property
    def _placed(self) -> dict[frozenset[Tag], int | None]:
        """The index this target gives each wheel tag set it has been asked about.

        A resolve asks about far fewer tag sets than a target accepts tags,
        and :func:`wheel_tag_set` hands out one shared set per distinct
        ``python-abi-platform`` suffix, so the table fills from :attr:`_index`
        as the wheels arrive.
        """
        return {}

    def _place(self, wheel_tags: frozenset[Tag]) -> int | None:
        """Work out the index this target gives ``wheel_tags``, and remember it.

        Split out so a hit costs no Python call: the callers read
        :attr:`_placed` inline and come here only on a miss.
        """
        index = self._index
        rank_index: int | None = None
        for tag in wheel_tags:
            tag_index = index.of(tag)
            if tag_index is not None and (rank_index is None or tag_index < rank_index):
                rank_index = tag_index
        self._placed[wheel_tags] = rank_index
        return rank_index

    def accepts(self, wheel_filename: str) -> bool:
        """Whether ``wheel_filename`` matches the target's declared tag constraints.

        A filename that is not a parseable wheel is never accepted.
        """
        wheel_tags = wheel_tag_set(wheel_filename)
        if wheel_tags is None:
            return False
        rank_index = self._placed.get(wheel_tags, _UNPLACED)
        if rank_index is _UNPLACED:
            rank_index = self._place(wheel_tags)
        return rank_index is not None

    def accepts_listing_wheel(self, filename: str) -> bool:
        """Check a bulk listing without retaining every wheel filename."""
        group = parse_wheel_tag_set(filename)
        return group is not None and self.accepts_tags(group)

    def accepts_tags(self, wheel_tags: frozenset[Tag]) -> bool:
        """Whether an already-parsed wheel tag group matches this target."""
        rank_index = self._placed.get(wheel_tags, _UNPLACED)
        if rank_index is _UNPLACED:
            rank_index = self._place(wheel_tags)
        return rank_index is not None

    def _rank_index(self, wheel_filename: str) -> int | None:
        """Return the rank of the most specific tag the wheel and target share.

        None when the filename is not a wheel, or names no tag the target
        accepts.
        """
        wheel_tags = wheel_tag_set(wheel_filename)
        if not wheel_tags:
            return None
        rank_index = self._placed.get(wheel_tags, _UNPLACED)
        if rank_index is _UNPLACED:
            rank_index = self._place(wheel_tags)
        return rank_index

    def wheel_rank(self, wheel_filename: str) -> tuple[int, tuple[int, str]] | None:
        """Return the target's install-preference key for a wheel, or None.

        The key is ``(min_rank_index, build_key)``: the index of the most
        specific tag the target accepts (lowest wins), then the PEP 427
        build key (an absent tag sorts lowest).  None means the target
        accepts no tag the wheel carries, or the filename is not a wheel.

        Two wheels the target's own rules cannot order return an equal,
        non-None key, so an equal, non-None pair is exactly a tie.
        """
        rank_index = self._rank_index(wheel_filename)
        if rank_index is None:
            return None
        return (rank_index, _build_tag_sort_key(wheel_filename))

    def variant_wheels(
        self, spec: PlatformSpec, wheels: Iterable[_Wheel]
    ) -> Iterable[_Wheel]:
        """Yield the preferred wheels as an unpinned ABI or deployment level varies."""
        # Rank each part of a compressed tag independently. A lower-ranked
        # part may keep the same wheel eligible on an older system.
        choices: dict[tuple[int, str], tuple[tuple[int, str], _Wheel, str]] = {}
        for wheel in wheels:
            build = _build_tag_sort_key(wheel.filename)
            for tag in wheel_tag_set(wheel.filename) or ():
                rank = self._index.of(tag)
                if rank is None:
                    continue

                family = (
                    tag.abi
                    if (tag.interpreter, None) in self._index.multiplied
                    and tag.abi != "none"
                    else ""
                )
                key = rank, family
                if key not in choices or build > choices[key][0]:
                    choices[key] = build, wheel, tag.platform

        # Open native ABIs precede every generic tag. Each family competes
        # independently, and a runtime without a native match uses the generic
        # block. Within a block, a later tag can win only on an older system.
        floors: dict[str, tuple[int, int]] = {}
        seen: set[str] = set()
        for key in sorted(choices):
            _, family = key
            _, wheel, platform = choices[key]
            floor = _deployment_floor(spec, platform)
            if family in floors and floor >= floors[family]:
                continue

            floors[family] = floor
            if wheel.filename not in seen:
                seen.add(wheel.filename)
                yield wheel

    def pick(self, wheels: Iterable[_Wheel]) -> _Wheel | None:
        """Pick the most-specific compatible wheel for the target, or None.

        Implements PEP 425 preference: wheels matching earlier
        (more-specific) tags in :attr:`ordered` win over those matching
        later (more-generic) tags.  Within the same tag rank, the wheel
        with the highest PEP 427 build tag wins (an absent tag sorts
        lowest); exact ties keep input order.

        ``wheels`` is anything carrying a ``filename``: an index
        listing's wheel or a lockfile's wheel artefact.
        """
        best_wheel: _Wheel | None = None
        best_rank = 0  # ignored until best_wheel is set
        best_build: tuple[int, str] | None = None

        for wheel in wheels:
            rank_index = self._rank_index(wheel.filename)
            if rank_index is None:
                continue

            if best_wheel is None or rank_index < best_rank:
                best_wheel, best_rank, best_build = wheel, rank_index, None
            elif rank_index == best_rank:
                # A build tag settles nothing but a tie, so derive it only here.
                if best_build is None:
                    best_build = _build_tag_sort_key(best_wheel.filename)
                build_key = _build_tag_sort_key(wheel.filename)
                if build_key > best_build:
                    best_wheel, best_build = wheel, build_key

        return best_wheel

    @classmethod
    def for_spec(
        cls,
        *,
        python_version: str,
        spec: PlatformSpec,
        implementation: str = "cpython",
    ) -> TagSet:
        """Return the tags a declared (python, platform, impl) target accepts."""
        spec.check_implementation(implementation)
        return cls(
            _tag_order_template(
                python_version,
                implementation,
                free_threaded=spec.free_threaded,
                abi_family=spec.pypy_abi or spec.graalpy_abi,
            ),
            _platform_axis(spec),
        )

    @classmethod
    def for_host(cls, *, tags_source: TagsSource = ptags.sys_tags) -> TagSet:
        """Return the tags the running interpreter accepts.

        ``packaging.tags.sys_tags`` already answers this for the live
        machine, libc probing and all, so nothing is re-derived here, and
        each tag becomes an entry naming its own platform.
        """
        return cls(
            tuple((tag.interpreter, tag.abi, tag.platform) for tag in tags_source())
        )

    @classmethod
    def for_host_python(
        cls, python: str, *, tags_source: TagsSource = ptags.sys_tags
    ) -> TagSet:
        """Return the host's tags with the interpreter moved to ``python``.

        The machine is still the host, so its platform tags carry over
        unchanged (the ``any`` platform is not a machine and is
        re-derived with the rest of the interpreter-agnostic tags); only
        the interpreter and abi axes move.  This is what pip's
        ``--python-version`` targets.  The host's implementation and
        free-threaded build are read back off its own tags.
        """
        host = tuple(tags_source())
        if not host:
            msg = "tags_source yielded no tags, so the host platform is unknown"
            raise ValueError(msg)

        platforms = [
            platform
            for platform in dict.fromkeys(tag.platform for tag in host)
            if platform != _ANY_PLATFORM
        ]

        # sys_tags yields the most specific tag first, so the running
        # interpreter names itself in the first entry.
        implementation = _host_implementation(host[0].interpreter)

        # The host's free-threaded ABI only carries to a Python that has one:
        # ``cp310t`` has never existed, and a target advertising it matches no
        # wheel at all.  The declared-target path refuses the same combination.
        free_threaded = host[0].abi.removesuffix("d").endswith(
            _FREE_THREADED_ABI_SUFFIX
        ) and supports_free_threading(python)

        family = _native_abi_family(host[0])
        entries = _tag_order_template(
            python, implementation, free_threaded=free_threaded, abi_family=family
        )

        # A host without a native ABI cannot supply one for another Python.
        if implementation != "cpython" and family is None:
            entries = tuple(entry for entry in entries if entry[1] is not None)
        return cls(entries, tuple(platforms))


@cache
def _platform_axis(spec: PlatformSpec) -> tuple[str, ...]:
    """Return ``spec``'s platform tags, shared across the targets naming it.

    A matrix pairs one platform spec with every Python minor it resolves for,
    and the platform axis is the same list each time.
    """
    return tuple(_platform_tags_for_spec(spec))


@cache
def _platform_offsets(platforms: tuple[str, ...]) -> Mapping[str, int]:
    """Return each platform tag's offset within a block, shared across targets.

    A matrix's targets differ on the interpreter/abi axis and share the
    platform one, so one table serves every target built from ``platforms``.
    """
    offsets: dict[str, int] = {}
    for index, platform in enumerate(platforms):
        offsets.setdefault(platform, index)
    return offsets


def _python_pair(python_version: str) -> tuple[int, int]:
    """Return ``(major, minor)`` for a ``3.12`` or ``3.12.5`` version."""
    release = Version(python_version).release
    major, minor = (*release, 0)[:2]
    return major, minor


def _host_implementation(interpreter: str) -> str:
    """Return the implementation for a PEP 425 interpreter tag.

    An interpreter nab has no tag rules for cannot be resolved for: guessing
    CPython would hand it a ``cpXY`` tag set it can load none of.
    """
    prefix = interpreter.rstrip("0123456789")
    implementation = _IMPLEMENTATION_FOR_PREFIX.get(prefix)
    if implementation is None:
        msg = (
            f"unsupported interpreter {interpreter!r}:"
            f" nab resolves for CPython, PyPy and GraalPy"
        )
        raise ValueError(msg)
    return implementation


def supports_free_threading(python_version: str) -> bool:
    """Whether ``python_version`` has a free-threaded build at all (:pep:`703`)."""
    return _python_pair(python_version) >= FREE_THREADED_MIN_PYTHON


def _expand_axes(
    entries: Sequence[_AxisEntry], platforms: Sequence[str]
) -> Iterable[Tag]:
    """Yield an interpreter/abi axis crossed with a platform axis.

    An entry with no platform of its own is multiplied by ``platforms``.
    Each tag is built once and then shared across targets: the Python minors
    of one platform spec re-derive most of each other's tags, and
    ``Tag.__init__`` lowercases all three fields and precomputes a hash on
    every call.
    """
    for interpreter, abi, fixed_platform in entries:
        if abi is None:
            continue
        instances = _TARGET_TAGS.setdefault((interpreter, abi), {})
        axis_platforms = platforms if fixed_platform is None else (fixed_platform,)
        for platform_ in axis_platforms:
            tag = instances.get(platform_)
            if tag is None:
                tag = instances[platform_] = ptags.Tag(interpreter, abi, platform_)
            yield tag


@cache
def _tag_order_template(
    python_version: str,
    implementation: str,
    *,
    free_threaded: bool,
    abi_family: str | None = None,
) -> tuple[_AxisEntry, ...]:
    """Return a target's tag order with the platform axis projected out.

    ``cpython_tags`` and ``compatible_tags`` pair each (interpreter, abi) with
    the whole platform list before moving to the next, so deriving the order
    against a single placeholder platform and expanding each placeholder entry
    back over the real list reproduces the sequence tag for tag.  A ``None``
    ABI reserves an open native ABI block. A ``None``
    platform marks an entry the platform axis multiplies; the rest
    (``cpXY-none-any``, ``py3-none-any``) name a platform of their own.

    That pairing is not guaranteed by construction: ``cpython_tags`` loops the
    platforms outside the abi choice in its abi3 backfill, and holds the
    pairing there only because ``abi3`` and ``abi3t`` never apply to the same
    build.  ``TestSharedTagInstances`` pins the expansion against packaging's
    own output rather than trusting it.
    """
    open_abi: tuple[_AxisEntry, ...] = ()
    if implementation in {"pypy", "graalpy"} and abi_family is None:
        major, minor = _python_pair(python_version)
        prefix = "pp" if implementation == "pypy" else "graalpy"
        open_abi = ((f"{prefix}{major}{minor}", None, None),)
    return open_abi + tuple(
        (tag.interpreter, tag.abi, None)
        if tag.platform == _PLATFORM_PLACEHOLDER
        else (tag.interpreter, tag.abi, tag.platform)
        for tag in _packaging_tags(
            python_version,
            (_PLATFORM_PLACEHOLDER,),
            implementation,
            free_threaded=free_threaded,
            abi_family=abi_family,
        )
    )


def _packaging_tags(
    python_version: str,
    platforms: Sequence[str],
    implementation: str,
    *,
    free_threaded: bool,
    abi_family: str | None = None,
) -> Iterable[Tag]:
    """Yield a target's tags as packaging derives them.

    CPython targets use ``packaging.tags.cpython_tags`` (cpXY-cpXY,
    cpXY-abi3 forward-compat, cpXY-none), with the abi named from the
    declared target (``cpXYt`` when free-threaded); left to packaging it
    would come from the config vars of the host interpreter. PyPy and
    GraalPy use generic tags with their own ABI formats.
    """
    py_version = _python_pair(python_version)
    major, minor = py_version

    if implementation in {"pypy", "graalpy"}:
        # sys_tags adds pp3-none-any on PyPy and no equivalent on GraalPy.
        if implementation == "pypy":
            interpreter = f"pp{major}{minor}"
            abi = f"pypy{major}{minor}_{abi_family}"
            compat_interpreter = f"pp{major}"
        else:
            interpreter = f"graalpy{major}{minor}"
            abi = f"{abi_family}_{major}{minor}_native"
            compat_interpreter = None

        yield from ptags.generic_tags(
            interpreter=interpreter,
            abis=() if abi_family is None else (abi,),
            platforms=platforms,
        )
    elif implementation == "cpython":
        interpreter = f"cp{major}{minor}"
        abi = _cpython_abi(py_version, free_threaded=free_threaded)
        yield from ptags.cpython_tags(
            python_version=py_version, abis=[abi], platforms=platforms
        )
        compat_interpreter = interpreter
    else:
        msg = f"unsupported interpreter {implementation!r} for declared wheel tags"
        raise ValueError(msg)

    yield from ptags.compatible_tags(
        python_version=py_version,
        interpreter=compat_interpreter,
        platforms=platforms,
    )


@cache
def _python_axis_tags(
    python_version: str, implementation: str
) -> frozenset[tuple[str, str | None]]:
    """Project away the platform, retaining open native ABI entries.

    A marker environment cannot distinguish free-threaded builds, so include
    both CPython variants where available.
    """
    builds = (False, True) if supports_free_threading(python_version) else (False,)
    return frozenset(
        (interpreter, abi)
        for free_threaded in builds
        for interpreter, abi, _ in _tag_order_template(
            python_version, implementation, free_threaded=free_threaded
        )
    )


def python_axis_accepts(
    python_version: str, implementation: str, wheel_filename: str
) -> bool:
    """Whether a Python axis accepts a wheel filename's tags, on any platform.

    The platform axis is ignored.  That is what a target whose tags a marker
    overlay disowned can still be asked: an overlay cannot rebuild the
    platform tags, but ``python_version`` and ``implementation_name`` survive
    it (see :meth:`~nab_provider.targets.model.ResolveTarget.with_marker_overrides`).
    A filename that does not parse as a wheel is admitted; it carries no tags
    to reject it by.

    An implementation nab has no tag rules for gets no opinion either, for the
    same reason :func:`_host_implementation` refuses to guess one: CPython's
    tag rules would admit the wheels such a target cannot load and reject the
    ones it can.  Only a marker overlay reaches here with one; every other
    route builds the Python axis from an interpreter nab has rules for.
    """
    if implementation not in _TAG_RULE_IMPLEMENTATIONS:
        return True
    tags = wheel_tag_set(wheel_filename)
    if not tags:
        return True
    return _python_axis_accepts_tags(python_version, implementation, tags)


@lru_cache(maxsize=8192)
def _python_axis_accepts_tags(
    python_version: str, implementation: str, tags: frozenset[Tag]
) -> bool:
    """Return whether the Python axis accepts any wheel tag."""
    accepted = _python_axis_tags(python_version, implementation)
    for tag in tags:
        if (tag.interpreter, tag.abi) in accepted:
            return True
        if (tag.interpreter, None) in accepted and _native_abi_family(tag) is not None:
            return True
    return False


def _native_abi_family(tag: Tag) -> str | None:
    """Return the ABI family if the interpreter and ABI agree on the Python minor."""
    # PyPy puts the ABI family last (pypy311_pp80), GraalPy first
    # (graalpy253_313_native). Validate the family as for a declared target.
    prefix, _, suffix = tag.abi.partition("_")
    if tag.interpreter.startswith("pp"):
        minor = tag.interpreter.removeprefix("pp")
        if prefix == f"pypy{minor}" and _PYPY_ABI_RE.fullmatch(suffix):
            return suffix
    elif tag.interpreter.startswith("graalpy"):
        minor = tag.interpreter.removeprefix("graalpy")
        if suffix == f"{minor}_native" and _GRAALPY_ABI_RE.fullmatch(prefix):
            return prefix

    return None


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
