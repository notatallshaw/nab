"""Read target environments, platform tags, and matrix axes."""

from __future__ import annotations

__lazy_modules__ = (
    "nab.config.values.scalars",
    "nab_markersets.python_versions",
    "nab_provider.targets.matrix",
    "nab_provider.targets.model",
    "nab_provider.targets.tags",
    "packaging.specifiers",
    "packaging.version",
)

from types import MappingProxyType
from typing import TYPE_CHECKING

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import Version

from nab_candidates.records import HashableRecord
from nab_markersets.python_versions import validate_python_version
from nab_provider.targets.matrix import (
    ImplementationOverride,
    Matrix,
    MatrixInclude,
)
from nab_provider.targets.model import (
    PLATFORM_MARKERS,
)
from nab_provider.targets.tags import (
    DEFAULT_LIBC,
    LIBC_MAJOR,
    Libc,
    PlatformSpec,
    platform_kind,
)

from ..errors import SourceConfigError
from .scalars import parse_optional_bool, parse_string_list, require_string

if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import TypedDict

    from typing_extensions import Unpack

    class EnvironmentAxes(TypedDict, total=False):
        """The single target's optional Python, platform, and implementation."""

        python: str
        platform: object
        implementation: str

    class _PlatformOptions(TypedDict, total=False):
        libc: Libc
        runs_on_libc: tuple[int, int] | None
        runs_on_macos: tuple[int, int] | None
        platform_release: str
        platform_version: str
        free_threaded: bool
        pypy_abi: str | None


class MatrixConfig(HashableRecord):
    """Shared matrix defaults and independently expanded include entries."""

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
        """Keep explicit feature settings separate from inherited defaults."""
        self.python = python
        self.platforms = platforms
        self.python_order = python_order
        self.python_patches = python_patches
        self.implementations = implementations
        self.implementation_overrides = implementation_overrides
        self.free_threaded = free_threaded
        self.include = include


def matrix_from_config(matrix: MatrixConfig) -> Matrix:
    """Build the expandable matrix from its parsed declaration."""
    return Matrix(
        python=matrix.python,
        platforms=matrix.platforms,
        python_order=matrix.python_order,
        python_patches=(
            dict(matrix.python_patches) if matrix.python_patches is not None else None
        ),
        implementations=matrix.implementations,
        implementation_overrides=matrix.implementation_overrides,
        free_threaded=matrix.free_threaded,
        include=matrix.include,
    )


def _reject_duplicates(where: str, items: tuple[str, ...]) -> None:
    seen: set[str] = set()
    for item in items:
        if item in seen:
            msg = f"{where} has duplicate entry: {item!r}"
            raise SourceConfigError(msg)
        seen.add(item)


_ENVIRONMENT_KEYS = frozenset({"python", "platform", "implementation"})


def parse_environment(value: object, where: str) -> EnvironmentAxes:
    """Parse ``[tool.nab.environment]``: the one environment to resolve for.

    The registry treats the table as one value. ``platform`` accepts either a
    bare id or the wheel-tag table used by ``matrix.platforms``.
    """
    if not isinstance(value, dict):
        msg = f"{where} must be a table, got {type(value).__name__}"
        raise SourceConfigError(msg)

    unknown = sorted(set(value) - _ENVIRONMENT_KEYS)
    if unknown:
        msg = (
            f"{where} has unknown keys: {unknown!r};"
            f" expected {sorted(_ENVIRONMENT_KEYS)!r}"
        )
        raise SourceConfigError(msg)

    out: EnvironmentAxes = {}
    if "python" in value:
        out["python"] = require_string(f"{where}.python", value["python"])
    if "platform" in value:
        out["platform"] = value["platform"]
    if "implementation" in value:
        out["implementation"] = require_string(
            f"{where}.implementation", value["implementation"]
        )

    _validate_environment_values(out)
    return out


def parse_platform(value: object, where: str) -> PlatformSpec:
    """Build a platform from an ID or a table of explicit tag settings."""
    if isinstance(value, str):
        return _platform_spec(where, value)
    if isinstance(value, dict):
        return _parse_platform_table(where, value)
    msg = f"{where} must be a platform id or a table, got {type(value).__name__}"
    raise SourceConfigError(msg)


def _validate_environment_values(environment: EnvironmentAxes) -> None:
    """Validate each declared axis before it enters the configuration ladder."""
    python = environment.get("python")
    if python is not None:
        try:
            validate_python_version(python)
        except ValueError as exc:
            msg = (
                "environment.python must be a version like '3.12' or"
                f" '3.12.4', got {python!r}: {exc}"
            )
            raise SourceConfigError(msg) from exc

    platform = environment.get("platform")
    if platform is not None:
        platform_id = parse_platform(platform, "environment.platform").platform_id
        if platform_id not in PLATFORM_MARKERS:
            valid = sorted(PLATFORM_MARKERS)
            msg = (
                f"unknown environment.platform {platform_id!r};"
                f" expected one of {valid!r}"
            )
            raise SourceConfigError(msg)

    implementation = environment.get("implementation")
    if implementation is not None and implementation not in IMPLEMENTATIONS:
        valid = list(IMPLEMENTATIONS)
        msg = (
            f"unknown environment.implementation {implementation!r};"
            f" expected one of {valid!r}"
        )
        raise SourceConfigError(msg)


def _parse_python_patches(value: object, where: str) -> dict[str, str] | None:
    if value is None:
        return None

    label = f"{where}.python-patches"
    if not isinstance(value, dict):
        msg = (
            f"{label} must be a table of minor -> full version, got"
            f" {type(value).__name__}"
        )
        raise SourceConfigError(msg)

    out: dict[str, str] = {}
    for k, v in value.items():
        if not isinstance(k, str) or not isinstance(v, str):
            msg = f"{label} entries must be string -> string, got {k!r}: {v!r}"
            raise SourceConfigError(msg)
        out[k] = v
    return out


_MINOR_RELEASE_PARTS = 2


def _python_patches_location(where: str, table: str | None) -> str:
    """Return the source label for python-patches."""
    if where.endswith("*"):
        return f"{where[:-1]}python-patches"
    if table is None:
        return "this plan's settings.matrix table under the python-patches key"
    return f"[{table}.python-patches]"


def _validate_matrix_python(
    spec: str, where: str, table: str | None, *, key: str = "python"
) -> None:
    """Reject a python axis finer than major.minor.

    The axis lists language (minor) Python versions; patch pins belong in
    the python-patches key.
    """
    try:
        specifier_set = SpecifierSet(spec)
    except InvalidSpecifier as exc:
        msg = f"{where}.{key} must be a PEP 440 specifier, got {spec!r}"
        raise SourceConfigError(msg) from exc
    for clause in specifier_set:
        try:
            version = Version(clause.version.removesuffix(".*"))
        except ValueError as exc:
            msg = f"{where}.{key} clause {clause} is not a valid version"
            raise SourceConfigError(msg) from exc

        # Reject pre/post/dev/local qualifiers and patch-level release tuples.
        finer = (
            version.epoch != 0,
            version.pre is not None,
            version.post is not None,
            version.dev is not None,
            version.local is not None,
        )
        if len(version.release) > _MINOR_RELEASE_PARTS or any(finer):
            msg = (
                f"{where}.{key} axis is a language (minor) version only; "
                f"{clause} is finer than major.minor. Put patch versions in "
                f"{_python_patches_location(where, table)}."
            )
            raise SourceConfigError(msg)


_PLATFORM_TABLE_KEYS = frozenset(
    {
        "id",
        "libc",
        "runs-on-libc",
        "runs-on-macos",
        "platform-release",
        "platform-version",
        "free-threaded",
        "pypy-abi",
    }
)
# The platform kind that reads each knob key; any other kind rejects it.
_PLATFORM_KNOB_OWNER: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "linux": frozenset({"libc", "runs-on-libc"}),
        "macos": frozenset({"runs-on-macos"}),
    }
)


def _parse_matrix_platforms(value: object, label: str) -> tuple[PlatformSpec, ...]:
    """Parse ``matrix.platforms``: bare ids, tables, or a mix of both.

    A bare id takes the platform's default tag knobs; the table form declares
    them (libc family, the libc and macOS the lock must run on, kernel
    marker values, free-threaded build).  Both become a :class:`PlatformSpec`,
    so everything downstream reads one shape.
    """
    if not isinstance(value, list):
        msg = f"{label}.platforms must be a list, got {type(value).__name__}"
        raise SourceConfigError(msg)

    return tuple(
        parse_platform(item, f"{label}.platforms[{i}]") for i, item in enumerate(value)
    )


def _platform_spec(
    where: str, platform_id: str, **knobs: Unpack[_PlatformOptions]
) -> PlatformSpec:
    """Build a :class:`PlatformSpec`, reporting its knob check as a config error."""
    try:
        return PlatformSpec(platform_id, **knobs)
    except ValueError as exc:
        msg = f"invalid {where}: {exc}"
        raise SourceConfigError(msg) from exc


def _parse_platform_table(where: str, value: Mapping[str, object]) -> PlatformSpec:
    """Parse one ``matrix.platforms`` table entry into a :class:`PlatformSpec`."""
    unknown = sorted(set(value) - _PLATFORM_TABLE_KEYS)
    if unknown:
        msg = (
            f"{where} has unknown keys: {unknown!r};"
            f" expected {sorted(_PLATFORM_TABLE_KEYS)!r}"
        )
        raise SourceConfigError(msg)
    if "id" not in value:
        msg = f"{where} missing required key 'id'"
        raise SourceConfigError(msg)

    platform_id = require_string(f"{where}.id", value["id"])
    _reject_foreign_knobs(where, value, platform_id)

    return _platform_spec(
        where,
        platform_id,
        libc=_parse_libc(f"{where}.libc", value.get("libc")),
        runs_on_libc=_parse_major_minor(
            f"{where}.runs-on-libc", value.get("runs-on-libc")
        ),
        runs_on_macos=_parse_major_minor(
            f"{where}.runs-on-macos", value.get("runs-on-macos")
        ),
        platform_release=require_string(
            f"{where}.platform-release", value.get("platform-release", "")
        ),
        platform_version=require_string(
            f"{where}.platform-version", value.get("platform-version", "")
        ),
        pypy_abi=(
            require_string(f"{where}.pypy-abi", value["pypy-abi"])
            if "pypy-abi" in value
            else None
        ),
        free_threaded=parse_optional_bool(
            f"{where}.free-threaded", value.get("free-threaded"), default=False
        ),
    )


def _reject_foreign_knobs(
    where: str, value: Mapping[str, object], platform_id: str
) -> None:
    """Reject a knob key the declared platform's kind cannot read.

    :class:`PlatformSpec` refuses a knob whose *value* moves a platform that
    ignores it, but it cannot see a key written at its own default.  The
    table can, and a key that selects no wheel is a mistake either way.  An
    unknown ``platform_id`` is left to the matrix, which names the whole
    unknown set at once.
    """
    kind = platform_kind(platform_id)
    if kind is None:
        return

    for owner, keys in _PLATFORM_KNOB_OWNER.items():
        if kind == owner:
            continue
        foreign = sorted(keys & set(value))
        if foreign:
            msg = (
                f"{where} declares {foreign!r}, which only a {owner} platform"
                f" reads, but its id is {platform_id!r}"
            )
            raise SourceConfigError(msg)


def _parse_libc(key: str, value: object) -> Libc:
    """Parse a libc family name; an absent key takes the default family."""
    if value is None:
        return DEFAULT_LIBC
    text = require_string(key, value)
    for family in LIBC_MAJOR:
        if text == family:
            return family

    msg = f"{key} must be one of {sorted(LIBC_MAJOR)!r}, got {text!r}"
    raise SourceConfigError(msg)


def _parse_major_minor(key: str, value: object) -> tuple[int, int] | None:
    """Parse a ``major.minor`` string into a pair; ``None`` passes through."""
    if value is None:
        return None
    text = require_string(key, value)
    try:
        version = Version(text)
    except ValueError as exc:
        msg = f"{key} must be a 'major.minor' version, got {text!r}"
        raise SourceConfigError(msg) from exc
    release = version.release
    two_part = len(release) == _MINOR_RELEASE_PARTS
    # str() renders the normalized version, so an epoch or a pre/post/dev/local
    # qualifier shows up as a mismatch here.
    if not two_part or str(version) != f"{release[0]}.{release[1]}":
        msg = f"{key} must be exactly 'major.minor', got {text!r}"
        raise SourceConfigError(msg)
    return (release[0], release[1])


# The two tokens matrix.python-order takes; ``nab.flagtypes`` spells the
# same pair as a Literal.
PYTHON_ORDERS = ("asc", "desc")

# The interpreter implementations both the matrix and the environment model.
IMPLEMENTATIONS = ("cpython", "pypy")

_MATRIX_KEYS = frozenset(
    {
        "python",
        "platforms",
        "python-order",
        "python-patches",
        "implementations",
        "include",
        "free-threaded",
        "overrides",
    }
)


def parse_matrix(
    value: object, where: str, *, table: str | None = "tool.nab.matrix"
) -> MatrixConfig:
    """Parse a matrix table.

    ``table`` supplies the header used in sub-table errors. Plan settings
    pass ``None`` because either project file can declare the plan.
    """
    if not isinstance(value, dict):
        msg = f"{where} must be a table, got {type(value).__name__}"
        raise SourceConfigError(msg)
    unknown = sorted(set(value) - _MATRIX_KEYS)
    if unknown:
        msg = (
            f"{where} has unknown keys: {unknown!r}; expected {sorted(_MATRIX_KEYS)!r}"
        )
        raise SourceConfigError(msg)

    try:
        python = value["python"]
        platforms_raw = value["platforms"]
    except KeyError as missing:
        msg = f"{where} missing required key {missing!s}"
        raise SourceConfigError(msg) from None
    if not isinstance(python, str):
        msg = f"{where}.python must be a string PEP 440 specifier"
        raise SourceConfigError(msg)
    _validate_matrix_python(python, where, table)
    platforms = _parse_matrix_platform_axis(platforms_raw, where)
    python_order = require_string(
        f"{where}.python-order", value.get("python-order", "asc")
    )
    if python_order not in PYTHON_ORDERS:
        msg = f"{where}.python-order must be 'asc' or 'desc', got {python_order!r}"
        raise SourceConfigError(msg)

    patches = _parse_python_patches(value.get("python-patches"), where)
    implementations = _parse_implementations(value.get("implementations"), where)
    include = _parse_matrix_include(value.get("include"), where, table)
    config = MatrixConfig(
        python=python,
        platforms=platforms,
        python_order=python_order,
        python_patches=patches,
        implementations=implementations,
        implementation_overrides=_parse_matrix_overrides(
            value.get("overrides"), where, table
        ),
        free_threaded=_parse_matrix_free_threaded(value, where),
        include=include,
    )
    _validate_matrix_axes(config, where)
    return config


def _parse_matrix_platform_axis(value: object, where: str) -> tuple[PlatformSpec, ...]:
    """Read a nonempty platform axis with distinguishable platform IDs."""
    platforms = _parse_matrix_platforms(value, where)
    if not platforms:
        msg = f"{where}.platforms must list at least one platform id"
        raise SourceConfigError(msg)

    # PEP 508 cannot distinguish libc or threading variants of one platform.
    _reject_duplicates(f"{where}.platforms", tuple(p.platform_id for p in platforms))
    return platforms


def _parse_matrix_overrides(
    value: object, where: str, table: str | None
) -> dict[str, ImplementationOverride] | None:
    """Read the implementation category from the matrix override container."""
    if value is None:
        return None
    label = f"{where}.overrides"
    if not isinstance(value, dict):
        msg = f"{label} must be a table"
        raise SourceConfigError(msg)
    unknown = sorted(set(value) - {"implementations"})
    if unknown:
        msg = f"{label} has unknown keys: {unknown!r}; expected ['implementations']"
        raise SourceConfigError(msg)
    return _parse_implementation_overrides(value.get("implementations"), where, table)


def _parse_implementation_overrides(
    value: object, where: str, table: str | None
) -> dict[str, ImplementationOverride] | None:
    """Read keyed implementation bodies using the shared matrix axis parsers."""
    if value is None:
        return None
    label = f"{where}.overrides.implementations"
    if not isinstance(value, dict):
        msg = f"{label} must be a table keyed by implementation name"
        raise SourceConfigError(msg)

    overrides: dict[str, ImplementationOverride] = {}
    for implementation, body in value.items():
        if implementation not in IMPLEMENTATIONS:
            msg = (
                f"{label} has unknown implementation {implementation!r}; "
                f"expected {list(IMPLEMENTATIONS)!r}"
            )
            raise SourceConfigError(msg)

        item_label = f"{label}.{implementation}"
        if not isinstance(body, dict):
            msg = f"{item_label} must be a table"
            raise SourceConfigError(msg)

        overrides[implementation] = _parse_implementation_body(
            body, item_label, where, table, implementation
        )
    return overrides


def _parse_implementation_body(
    body: Mapping[str, object],
    label: str,
    where: str,
    table: str | None,
    implementation: str,
) -> ImplementationOverride:
    """Parse the axes one implementation replaces; omitted axes remain unset."""
    unknown = sorted(set(body) - {"python", "platforms", "free-threaded"})
    if unknown:
        msg = (
            f"{label} has unknown keys: {unknown!r};"
            " expected ['free-threaded', 'platforms', 'python']"
        )
        raise SourceConfigError(msg)

    python: str | None = None
    if "python" in body:
        raw_python = body["python"]
        if not isinstance(raw_python, str):
            msg = f"{label}.python must be a string PEP 440 specifier"
            raise SourceConfigError(msg)
        python = raw_python
        _validate_matrix_python(
            python,
            where,
            table,
            key=f"overrides.implementations.{implementation}.python",
        )

    platforms = (
        _parse_matrix_platform_axis(body["platforms"], label)
        if "platforms" in body
        else None
    )
    return ImplementationOverride(
        python=python,
        platforms=platforms,
        free_threaded=_parse_matrix_free_threaded(body, label),
    )


def _parse_matrix_include(
    value: object, where: str, table: str | None
) -> tuple[MatrixInclude, ...]:
    """Parse independently expanded target groups with optional inherited axes."""
    if value is None:
        return ()

    label = f"{where}.include"
    if not isinstance(value, list):
        msg = f"{label} must be an array of tables"
        raise SourceConfigError(msg)

    entries = []
    for index, body in enumerate(value):
        item_label = f"{label}[{index}]"
        if not isinstance(body, dict):
            msg = f"{item_label} must be a table"
            raise SourceConfigError(msg)
        entries.append(_parse_matrix_include_body(body, where, table, index))

    return tuple(entries)


def _parse_matrix_include_body(
    body: Mapping[str, object], where: str, table: str | None, index: int
) -> MatrixInclude:
    """Read only the axes the entry explicitly replaces."""
    label = f"{where}.include[{index}]"
    keys = {"python", "platforms", "implementations", "free-threaded"}
    unknown = sorted(set(body) - keys)
    if unknown:
        msg = f"{label} has unknown keys: {unknown!r}; expected {sorted(keys)!r}"
        raise SourceConfigError(msg)

    python: str | None = None
    if "python" in body:
        raw_python = body["python"]
        if not isinstance(raw_python, str):
            msg = f"{label}.python must be a string PEP 440 specifier"
            raise SourceConfigError(msg)
        python = raw_python
        _validate_matrix_python(python, where, table, key=f"include[{index}].python")

    platforms = (
        _parse_matrix_platform_axis(body["platforms"], label)
        if "platforms" in body
        else None
    )
    implementations = (
        _parse_implementations(body["implementations"], label)
        if "implementations" in body
        else None
    )
    return MatrixInclude(
        python=python,
        platforms=platforms,
        implementations=implementations,
        free_threaded=_parse_matrix_free_threaded(body, label),
    )


def _parse_matrix_free_threaded(
    body: Mapping[str, object], where: str
) -> bool | tuple[bool, ...] | None:
    """Read a feature axis, preserving omitted settings for inheritance."""
    if "free-threaded" not in body:
        return None

    value = body["free-threaded"]
    if isinstance(value, bool):
        return value
    msg = f"{where}.free-threaded must be a boolean or a list of booleans"
    if not isinstance(value, list):
        raise SourceConfigError(msg)

    choices: list[bool] = []
    for item in value:
        if not isinstance(item, bool):
            raise SourceConfigError(msg)
        choices.append(item)

    if not choices or len(set(choices)) != len(choices):
        msg = (
            f"{where}.free-threaded must select at least one boolean without duplicates"
        )
        raise SourceConfigError(msg)

    if len(choices) == 1:
        return choices[0]
    return tuple(choices)


def _validate_matrix_axes(config: MatrixConfig, where: str) -> None:
    """Validate the matrix axes before returning the parsed configuration."""
    matrix = matrix_from_config(config)
    try:
        matrix.target_count()
    except ValueError as exc:
        msg = f"{where} is invalid: {exc}"
        raise SourceConfigError(msg) from exc


def _parse_implementations(value: object, where: str) -> tuple[str, ...]:
    if value is None:
        return ("cpython",)
    label = f"{where}.implementations"
    impls = parse_string_list(value, label)
    if not impls:
        msg = f"{label} must list at least one implementation"
        raise SourceConfigError(msg)
    _reject_duplicates(label, impls)
    unknown = sorted(set(impls) - set(IMPLEMENTATIONS))
    if unknown:
        msg = (
            f"{label} has unknown entries: {unknown!r}; "
            f"expected {list(IMPLEMENTATIONS)!r}"
        )
        raise SourceConfigError(msg)
    return impls
