"""Write PEP 751 package locks."""

from __future__ import annotations

__lazy_modules__ = (
    "datetime",
    "nab_index.atomic",
    "nab_project.lockfile._emission.artifacts",
    "nab_project.lockfile._emission.projection",
    "nab_project.lockfile.builder",
    "nab_project.lockfile.errors",
    "nab_project.lockfile.evidence",
    "nab_project.lockfile.model",
    "nab_project.toml_writer",
    "nab_provider.targets.markers",
    "packaging.markers",
    "packaging.pylock",
    "packaging.specifiers",
    "packaging.utils",
    "packaging.version",
    "pathlib",
)

from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from packaging.markers import Marker
from packaging.pylock import Pylock, PylockValidationError
from packaging.specifiers import Specifier, SpecifierSet
from packaging.utils import canonicalize_name, is_normalized_name
from packaging.version import Version

from nab_index.atomic import atomic_write_text
from nab_provider.targets.markers import intractable_as_error

from .. import toml_writer
from ._emission.artifacts import index_fields, index_package, pin_to_package
from ._emission.projection import project_rows
from .builder import require_artifact_hashes
from .errors import LockValidationError
from .evidence import make_validation_record
from .model import LOCK_VERSION, IndexPin, LockInput, TargetLock

if TYPE_CHECKING:
    import os
    from collections.abc import Iterable, Mapping, Sequence

    from packaging.utils import NormalizedName
    from typing_extensions import TypedDict

    from ._emission.artifacts import ArtifactFields, IndexFields
    from .model import PinShape

    class _RootFields(TypedDict, closed=True):
        """Shared top-level policy values for native and direct document outputs."""

        lock_version: Version
        environments: tuple[Marker, ...] | None
        requires_python: SpecifierSet | None
        extras: tuple[NormalizedName, ...] | None
        dependency_groups: tuple[NormalizedName, ...] | None
        default_groups: tuple[NormalizedName, ...] | None
        created_by: str
        tool: Mapping[str, object] | None


__all__ = ["build_pylock", "render_lock", "write_lock"]


class _DocumentPackage:
    """An index document retaining typed identity until marker checks finish."""

    __slots__ = ("_fields", "marker", "name", "version")

    def __init__(self, fields: IndexFields) -> None:
        self._fields = fields
        self.name = fields["name"]
        self.version = fields["version"]
        self.marker = fields["marker"]

    def to_document(self) -> dict[str, object]:
        """Stringify the selected fields only in the serialization phase."""
        fields = self._fields
        python = fields["requires_python"]
        sdist = fields["sdist"]
        wheels = fields["wheels"]
        values: dict[str, object] = {
            "name": self.name,
            "version": str(self.version),
            "marker": str(self.marker) if self.marker is not None else None,
            "requires-python": str(python) if python is not None else None,
            "dependencies": fields["dependencies"],
            "index": fields["index"],
            "sdist": _artifact_document(sdist) if sdist is not None else None,
            "wheels": tuple(_artifact_document(wheel) for wheel in wheels)
            if wheels
            else None,
        }
        return {name: value for name, value in values.items() if value is not None}


def _artifact_document(fields: ArtifactFields) -> dict[str, object]:
    """Emit the already-validated artifact values, preserving zero and empty values."""
    return {
        name.replace("_", "-"): value
        for name, value in fields.items()
        if value is not None
    }


def write_lock(
    lock_input: LockInput,
    *,
    output_path: str | os.PathLike[str] | None = None,
) -> str:
    """Serialise ``lock_input`` to PEP 751 TOML text.

    Returns the TOML text.  When ``output_path`` is provided, also
    writes it there; the caller chooses the path (PEP 751 does not
    mandate one).  The write is staged and renamed into place, so a
    failed write leaves any existing file intact.

    Directory, wheel and sdist paths are written relative to
    ``output_path``'s parent so the lockfile stays portable between
    machines (PEP 751 records those paths relative to the lock file).
    With no ``output_path`` the current directory is the base.

    Raises :class:`LockValidationError` when the input would not build a
    valid lock, before anything is written.
    """
    lock_dir = Path(output_path).parent if output_path is not None else None
    text = render_lock(lock_input, lock_dir=lock_dir)
    if output_path is not None:
        atomic_write_text(Path(output_path), text)
    return text


def render_lock(lock_input: LockInput, *, lock_dir: Path | None = None) -> str:
    """Serialise ``lock_input`` to PEP 751 TOML text without writing a file.

    ``lock_dir`` is the directory the lock will live in; directory, wheel
    and sdist paths are emitted relative to it so the lock stays portable.
    Defaults to the current directory.

    Raises :class:`LockValidationError` when the document it would build
    does not satisfy PEP 751, and
    :class:`~nab_provider.targets.markers.IntractableMarkerError` when a marker
    overruns the algebra's budget.
    """
    require_artifact_hashes(lock_input)
    _check_extra_names(lock_input.extras)
    if _index_only(lock_input):
        with intractable_as_error():
            packages = project_rows(
                lock_input, lock_dir=lock_dir, package_output=_pin_to_document
            )
            fields = _root_fields(lock_input)
        document = _index_document(fields, packages)
    else:
        with intractable_as_error():
            pylock = build_pylock(lock_input, lock_dir=lock_dir)
        document = dict(pylock.to_dict())

    try:
        tool = Pylock.from_dict(document).tool
    except PylockValidationError as e:
        raise LockValidationError(str(e)) from e

    if lock_input.validation_inputs is not None:
        # Extend the serialized block without modifying the caller's provenance.
        nab = dict(tool["nab"]) if tool is not None else {}
        nab["validation"] = make_validation_record(
            document, lock_input.validation_inputs
        )
        document["tool"] = {"nab": nab}
    return toml_writer.dumps(document)


def _index_only(lock_input: LockInput) -> bool:
    """Inspect only native containers and records before choosing direct output."""
    if type(lock_input) is not LockInput:
        return False
    targets = lock_input.targets
    if type(targets) is not dict:
        return False
    for lock in targets.values():
        if type(lock) is not TargetLock:
            return False
        pins = lock.pins
        if type(pins) is not dict:
            return False
        if any(type(pin) is not IndexPin for pin in pins.values()):
            return False
    return True


def _index_document(
    fields: _RootFields, packages: Sequence[_DocumentPackage]
) -> dict[str, object]:
    """Serialize the shared policy output after all marker checks have finished."""
    if not _plain_document_fields(fields, packages):
        native = Pylock(
            packages=[index_package(package._fields) for package in packages],
            **fields,
        )
        return dict(native.to_dict())

    environments = fields["environments"]
    python = fields["requires_python"]
    values: dict[str, object] = {
        "lock-version": str(fields["lock_version"]),
        "environments": [str(marker) for marker in environments]
        if environments is not None
        else None,
        "requires-python": str(python) if python is not None else None,
        "extras": fields["extras"],
        "dependency-groups": fields["dependency_groups"],
        "default-groups": fields["default_groups"],
        "created-by": fields["created_by"],
        "packages": [package.to_document() for package in packages],
        "tool": fields["tool"],
    }
    return {name: value for name, value in values.items() if value is not None}


def _plain_document_fields(
    fields: _RootFields, packages: Sequence[_DocumentPackage]
) -> bool:
    """Trust packaging values only in fields normalized by lock policy."""
    if not _plain_values([fields["tool"]], packaging_values=False):
        return False
    pending: list[object] = [value for name, value in fields.items() if name != "tool"]
    pending.extend(package._fields for package in packages)
    return _plain_values(pending, packaging_values=True)


def _plain_values(pending: list[object], *, packaging_values: bool) -> bool:
    """Refuse values whose native copying can change serialization."""
    containers: set[int] = set()
    while pending:
        value = pending.pop()
        kind = type(value)
        if value is None or kind is str or kind is bool or kind is int or kind is float:
            continue
        if packaging_values and _plain_packaging_value(value):
            continue

        if type(value) is datetime:
            if value.tzinfo is None or value.tzinfo is timezone.utc:
                continue
            return False

        if type(value) is dict:
            if id(value) in containers:
                return False
            containers.add(id(value))
            pending.extend(value.keys())
            pending.extend(value.values())
        elif type(value) is list or type(value) is tuple:
            if id(value) in containers:
                return False
            containers.add(id(value))
            pending.extend(value)
        else:
            return False

    return True


def _plain_packaging_value(value: object) -> bool:
    """Require native specifier members and plain public component strings."""
    kind = type(value)
    if kind is Version or kind is Marker:
        return True
    if type(value) is not SpecifierSet:
        return False
    return all(
        type(specifier) is Specifier
        and type(specifier.operator) is str
        and type(specifier.version) is str
        for specifier in value
    )


def _check_extra_names(extras: Sequence[str]) -> None:
    """Refuse an extra whose canonical form PEP 751 will not accept as a name.

    The lock's ``extras`` array holds canonical names, so the message quotes
    the declared name alongside the one that fails.
    """
    for extra in extras:
        canonical = canonicalize_name(extra)
        if not is_normalized_name(canonical):
            msg = (
                f"extra {extra!r} normalizes to {canonical!r}, which PEP 751 "
                "does not accept in 'extras'; a name must start and end with "
                "a letter or digit."
            )
            raise LockValidationError(msg)


def build_pylock(lock_input: LockInput, *, lock_dir: Path | None = None) -> Pylock:
    """Build the native PEP 751 models with paths relative to the lock directory."""
    packages = project_rows(
        lock_input, lock_dir=lock_dir, package_output=pin_to_package
    )
    return Pylock(packages=packages, **_root_fields(lock_input))


def _pin_to_document(
    pin: PinShape,
    marker: Marker | None = None,
    *,
    lock_dir: Path,
    _labels: Sequence[str] = (),
    dependencies: list[dict[str, str]] | None = None,
) -> _DocumentPackage:
    """Build the admitted index output without allocating native artifact models."""
    if not isinstance(pin, IndexPin):
        msg = f"Index document output cannot represent {pin!r}"
        raise TypeError(msg)
    return _DocumentPackage(
        index_fields(pin, marker, lock_dir=lock_dir, dependencies=dependencies)
    )


def _root_fields(lock_input: LockInput) -> _RootFields:
    """Prepare the top-level PEP 751 document fields."""
    tool: dict[str, object] | None = (
        {"nab": lock_input.provenance.to_block()}
        if lock_input.provenance is not None
        else None
    )
    return {
        "lock_version": Version(LOCK_VERSION),
        "environments": tuple(lock_input.environments) or None,
        "requires_python": (
            SpecifierSet(lock_input.requires_python)
            if lock_input.requires_python
            else None
        ),
        "extras": _name_array(lock_input.extras),
        "dependency_groups": _group_array(
            lock_input.dependency_groups,
            lock_input.base_group,
            lock_input.build_group,
        ),
        "default_groups": _group_array(
            lock_input.default_groups,
            lock_input.base_group if not lock_input.default_groups else None,
        ),
        "created_by": lock_input.created_by,
        "tool": tool,
    }


def _name_array(names: Iterable[str]) -> tuple[NormalizedName, ...] | None:
    """Return ``names`` canonicalized, deduplicated and sorted, or ``None`` if empty.

    PEP 751 gives these arrays no ordering semantics, so the order a
    selection was typed in must not reach the file.
    """
    return tuple(sorted({canonicalize_name(name) for name in names})) or None


def _group_array(
    groups: Sequence[str], *configured: str | None
) -> tuple[NormalizedName, ...] | None:
    """Return canonical groups including the configured special groups."""
    return _name_array([*groups, *(name for name in configured if name is not None)])
