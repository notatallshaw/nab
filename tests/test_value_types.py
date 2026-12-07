"""The hand-written value types of the ``[tool.nab]`` surface and the lockfile.

They subclass :class:`nab_project.value.ValueType` rather than applying
``@dataclass(slots=True)``, so field order, equality, hashing, repr and the
defaults are pinned here instead of left to the decorator.
"""

from __future__ import annotations

import copy
import pickle
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from packaging.requirements import Requirement

from nab._cli.definition.model import Kind, Opt, Scope, VType
from nab.config import discovery, hooks, ladder, model
from nab.config.discovery import SourceRoots
from nab.config.ladder import EffectiveValue, Layer, Origin, RejectedLayer, SourceKind
from nab.config.model import EnvironmentConfig, NabProjectConfig
from nab.config.registry import SUB_ROWS
from nab.config.subflags import build_cli_tables
from nab.config.values import targets
from nab.config.values.targets import MatrixConfig
from nab_project import conflicts, inputs
from nab_project.conflicts import (
    ConflictFork,
    ConflictKind,
    ConflictMember,
    ConflictPolicy,
    ConflictSet,
)
from nab_project.inputs import ResolveInputs
from nab_project.lockfile import model as lock_model
from nab_project.lockfile.model import (
    ArchivePin,
    IndexPin,
    LocalPin,
    Provenance,
    SdistArtifact,
    VcsPin,
    WheelArtifact,
)
from nab_project.project_input import script as script_metadata
from nab_project.project_input.document import InputFormat
from nab_project.project_input.script import ScriptMetadata
from nab_project.project_input.workspace import WorkspaceConfig
from nab_project.value import ValueType
from nab_provider.index.config import IndexConfig
from nab_provider.overrides import IndexOverride, PackageOverride
from nab_provider.policy import (
    BuildPolicy,
    DecisionOrder,
    DistPolicy,
    MetadataPolicy,
    ResolutionStrategy,
    ResolveMode,
)
from nab_provider.sources.model import ArchiveSource, LocalSource, VcsSource
from nab_provider.sources.vcs_admission import VcsConfig, VcsPolicy
from nab_provider.targets.matrix import ImplementationOverride, MatrixInclude
from nab_provider.targets.tags import PlatformSpec


def _parse(value: Any, where: str) -> Any:
    return value


def _render(value: Any) -> str:
    return str(value)


def _option(name: str) -> Opt:
    """A layered row, the kind :data:`nab.config.registry.OPTIONS` holds."""
    return Opt(
        name,
        scope=Scope.PROJECT,
        kind=Kind.VALUE,
        vtype=VType.CHOICE,
        choices=("specific", "universal"),
        commands=("lock",),
        default=None,
        rdefault="specific",
        parse=_parse,
        render=_render,
        type_label="enum(specific|universal)",
        help="which resolve the project wants",
        docs="reference/configuration.md",
    )


def _round_trip_pickle(instance: Any) -> Any:
    """A pickled and restored copy of ``instance``."""
    return pickle.loads(pickle.dumps(instance))  # noqa: S301


_OVERRIDDEN_REQUIREMENT = Requirement("foo>=1")
PACKAGE_OVERRIDE = PackageOverride(
    requirement=_OVERRIDDEN_REQUIREMENT,
    name="foo",
    version_range=_OVERRIDDEN_REQUIREMENT.specifier.to_range(),
)

ORIGIN = Origin(SourceKind.PYPROJECT, "/p/pyproject.toml")
OTHER_ORIGIN = Origin(SourceKind.USER_TOML, "/u/nab.toml")
SPEC = _option("mode")

# One key a ``--project-matrix-*`` line set, as the fold records it.
CLI_TABLE = build_cli_tables(
    {
        **{str(row.cli_param): None for row in SUB_ROWS},
        "project_matrix_platforms": ("linux_x86_64",),
    }
)["matrix"]

LOCKED_AT = datetime(2026, 1, 1, tzinfo=timezone.utc)
LATER = datetime(2026, 2, 1, tzinfo=timezone.utc)

WHEEL = WheelArtifact(
    "acme-1.0-py3-none-any.whl",
    "https://acme.test/acme-1.0-py3-none-any.whl",
    (("sha256", "a" * 64),),
)
SDIST = SdistArtifact(
    "acme-1.0.tar.gz", "https://acme.test/acme-1.0.tar.gz", (("sha256", "b" * 64),)
)
MATRIX = MatrixConfig("3.12", (PlatformSpec("linux_x86_64"),))
ENVIRONMENT = EnvironmentConfig(python="3.12", platform=PlatformSpec("macos_arm64"))


class Case(NamedTuple):
    """One value type, a full set of field values, and a different value each.

    ``fields`` is in declaration order, which is what ``__match_args__``
    and ``__slots__`` are checked against.  ``alternates`` supplies one
    differing value per field so equality can be varied a field at a
    time.  ``hashable`` is False where one of the field values is itself
    unhashable, and ``positional`` False where not every field can be passed
    positionally.
    """

    cls: type[ValueType]
    fields: dict[str, Any]
    alternates: dict[str, Any]
    hashable: bool = True
    positional: bool = True

    @property
    def id(self) -> str:
        return self.cls.__name__

    def build(self, **overrides: Any) -> ValueType:
        return self.cls(**{**self.fields, **overrides})


CASES = [
    Case(
        MatrixConfig,
        {
            "python": "3.12",
            "platforms": (PlatformSpec("linux_x86_64"),),
            "python_order": "asc",
            "python_patches": None,
            "implementations": ("cpython",),
            "implementation_overrides": None,
            "free_threaded": None,
            "include": (),
        },
        {
            "python": "3.13",
            "platforms": (PlatformSpec("macos_arm64"),),
            "python_order": "desc",
            "python_patches": {"3.12": "3.12.4"},
            "implementations": ("pypy",),
            "implementation_overrides": {
                "pypy": ImplementationOverride(python="==3.12")
            },
            "free_threaded": True,
            "include": (MatrixInclude(python="==3.12"),),
        },
        positional=False,
    ),
    Case(
        ConflictMember,
        {"kind": ConflictKind.EXTRA, "name": "cpu"},
        {"kind": ConflictKind.GROUP, "name": "gpu"},
    ),
    Case(
        ConflictSet,
        {
            "members": (ConflictMember(ConflictKind.EXTRA, "cpu"),),
            "policy": ConflictPolicy.AT_MOST_ONE,
        },
        {
            "members": (ConflictMember(ConflictKind.GROUP, "cpu"),),
            "policy": ConflictPolicy.EXACTLY_ONE,
        },
    ),
    Case(
        ConflictFork,
        {
            "selection": (("extra", "cpu"),),
            "active_extras": ("cpu",),
            "active_groups": ("dev",),
            "active_configured": ("base",),
        },
        {
            "selection": (("extra", "gpu"),),
            "active_extras": ("gpu",),
            "active_groups": ("docs",),
            "active_configured": ("build",),
        },
    ),
    Case(
        Origin,
        {"kind": SourceKind.PYPROJECT, "label": "/p/pyproject.toml"},
        {"kind": SourceKind.USER_TOML, "label": "/u/nab.toml"},
    ),
    Case(
        Layer,
        {
            "origin": ORIGIN,
            "values": {"mode": "specific"},
            "raw": {"matrix": {"python": "==3.11"}},
        },
        {
            "origin": OTHER_ORIGIN,
            "values": {"mode": "universal"},
            "raw": {},
        },
        hashable=False,
    ),
    Case(
        RejectedLayer,
        {"origin": ORIGIN, "key": "mode", "reason": "not allowed here"},
        {"origin": OTHER_ORIGIN, "key": "resolution", "reason": "unknown"},
    ),
    Case(
        EffectiveValue,
        {
            "spec": SPEC,
            "value": "specific",
            "origin": ORIGIN,
            "stack": ((ORIGIN, "specific"),),
            "rejected": (RejectedLayer(ORIGIN, "mode", "unknown"),),
            "cli_table": None,
        },
        {
            "spec": _option("resolution"),
            "value": "universal",
            "origin": OTHER_ORIGIN,
            "stack": (),
            "rejected": (),
            "cli_table": CLI_TABLE,
        },
    ),
    Case(
        ResolveInputs,
        {
            "archive_sources": (ArchiveSource("acme", "https://acme.test/a-1.zip"),),
            "assume_universal_deps": True,
            "assume_consistent_metadata": True,
            "cache_built_metadata": True,
            "allow_zip_sdists": True,
            "base_group": "project",
            "build_group": "build",
            "build_policy": BuildPolicy.BUILD_REMOTE,
            "build_requires_depth": 1,
            "conflicts": (ConflictSet((ConflictMember(ConflictKind.EXTRA, "cpu"),)),),
            "constraints": ("pip<26",),
            "decision_order": DecisionOrder.STABLE,
            "default_groups": ("dev",),
            "dist_policy": DistPolicy.WHEEL_ONLY,
            "metadata_policy": MetadataPolicy.MATCH_ARTIFACT,
            "index_overrides": {
                "private": IndexOverride(build_policy=BuildPolicy.NEVER)
            },
            "indexes": (IndexConfig("private", "https://private.test/simple/"),),
            "local_sources": (LocalSource("alpha", "alpha"),),
            # A ``PackageOverride`` holds a ``VersionRange``, which refuses to
            # rebuild from a pickle, so the copy cases carry none.
            "package_overrides": (),
            "requires_python": ">=3.10",
            "resolution": ResolutionStrategy.LOWEST,
            "trust_unverified_sdist_deps": True,
            "uploaded_prior_to": datetime(2026, 1, 1, tzinfo=timezone.utc),
            "vcs": VcsConfig(policy=VcsPolicy.ALLOW),
            "vcs_sources": (VcsSource("beta", "git+https://beta.test/beta"),),
            "workspace_version_overrides": frozenset({"alpha"}),
            "uv_packages": {"alpha": True},
            "workspace_root_members": ("alpha",),
        },
        {
            "archive_sources": (ArchiveSource("acme", "https://acme.test/a-2.zip"),),
            "assume_universal_deps": False,
            "assume_consistent_metadata": False,
            "cache_built_metadata": False,
            "allow_zip_sdists": False,
            "base_group": "runtime",
            "build_group": "buildreqs",
            "build_policy": BuildPolicy.NEVER,
            "build_requires_depth": 2,
            "conflicts": (ConflictSet((ConflictMember(ConflictKind.GROUP, "cpu"),)),),
            "constraints": ("pip<25",),
            "decision_order": DecisionOrder.ARRIVAL,
            "default_groups": ("docs",),
            "dist_policy": DistPolicy.SDIST_ONLY,
            "metadata_policy": MetadataPolicy.PREFER_WHEEL,
            "index_overrides": {"private": IndexOverride(build_policy=None)},
            "indexes": (IndexConfig("public", "https://public.test/simple/"),),
            "local_sources": (LocalSource("beta", "beta"),),
            "package_overrides": (PACKAGE_OVERRIDE,),
            "requires_python": ">=3.11",
            "resolution": ResolutionStrategy.HIGHEST,
            "trust_unverified_sdist_deps": False,
            "uploaded_prior_to": None,
            "vcs": VcsConfig(policy=VcsPolicy.BLOCK),
            "vcs_sources": (VcsSource("beta", "git+https://beta.test/gamma"),),
            "workspace_version_overrides": None,
            "uv_packages": {},
            "workspace_root_members": (),
        },
        hashable=False,
        positional=False,
    ),
    Case(
        EnvironmentConfig,
        {
            "python": "3.12",
            "platform": PlatformSpec("linux_x86_64"),
            "implementation": "cpython",
        },
        {
            "python": "3.13",
            "platform": PlatformSpec("macos_arm64"),
            "implementation": "pypy",
        },
    ),
    Case(
        NabProjectConfig,
        {
            "mode": ResolveMode.SPECIFIC,
            "constraints": ("pip<26",),
            "default_groups": ("dev",),
            "base_group": "project",
            "build_group": "build",
            "requires_python": ">=3.10",
            "requires_python_source": "[tool.nab] requires-python",
            "requires_python_declarations": ((">=3.10", "[tool.nab] requires-python"),),
            "uploaded_prior_to": LOCKED_AT,
            "dist_policy": DistPolicy.WHEEL_ONLY,
            "metadata_policy": MetadataPolicy.MATCH_ARTIFACT,
            "allow_zip_sdists": True,
            "build_policy": BuildPolicy.BUILD_REMOTE,
            "build_requires_depth": 1,
            "trust_unverified_sdist_deps": True,
            "assume_universal_deps": True,
            "assume_consistent_metadata": True,
            "cache_built_metadata": True,
            "environment": ENVIRONMENT,
            "indexes": (IndexConfig("private", "https://private.test/simple/"),),
            "vcs": VcsConfig(policy=VcsPolicy.ALLOW),
            "local_sources": (LocalSource("alpha", "alpha"),),
            "vcs_sources": (VcsSource("beta", "git+https://beta.test/beta"),),
            "archive_sources": (ArchiveSource("acme", "https://acme.test/a-1.zip"),),
            "matrix": None,
            "resolution": ResolutionStrategy.LOWEST,
            "decision_order": DecisionOrder.STABLE,
            "workspace": WorkspaceConfig(("packages/*",)),
            "conflicts": (ConflictSet((ConflictMember(ConflictKind.EXTRA, "cpu"),)),),
            "package_overrides": (),
            "index_overrides": {
                "private": IndexOverride(build_policy=BuildPolicy.NEVER)
            },
            "workspace_member_names": frozenset({"alpha"}),
            "workspace_version_overrides": frozenset({"alpha"}),
            "uv_packages": {"alpha": True},
            "import_uv_packages": True,
            "import_pdm_settings": True,
            "import_poetry_settings": False,
            "workspace_root_members": ("alpha",),
        },
        {
            "mode": ResolveMode.UNIVERSAL,
            "constraints": ("pip<25",),
            "default_groups": ("docs",),
            "base_group": "runtime",
            "build_group": "buildreqs",
            "requires_python": ">=3.11",
            "requires_python_source": "[project] requires-python",
            "requires_python_declarations": ((">=3.11", "[project] requires-python"),),
            "uploaded_prior_to": None,
            "dist_policy": DistPolicy.SDIST_ONLY,
            "metadata_policy": MetadataPolicy.PREFER_WHEEL,
            "allow_zip_sdists": False,
            "build_policy": BuildPolicy.NEVER,
            "build_requires_depth": 2,
            "trust_unverified_sdist_deps": False,
            "assume_universal_deps": False,
            "assume_consistent_metadata": False,
            "cache_built_metadata": False,
            "environment": None,
            "indexes": (IndexConfig("public", "https://public.test/simple/"),),
            "vcs": VcsConfig(policy=VcsPolicy.BLOCK),
            "local_sources": (LocalSource("beta", "beta"),),
            "vcs_sources": (VcsSource("beta", "git+https://beta.test/gamma"),),
            "archive_sources": (ArchiveSource("acme", "https://acme.test/a-2.zip"),),
            "matrix": MATRIX,
            "resolution": ResolutionStrategy.HIGHEST,
            "decision_order": DecisionOrder.ARRIVAL,
            "workspace": None,
            "conflicts": (ConflictSet((ConflictMember(ConflictKind.GROUP, "cpu"),)),),
            "package_overrides": (PACKAGE_OVERRIDE,),
            "index_overrides": {"private": IndexOverride(build_policy=None)},
            "workspace_member_names": frozenset(),
            "workspace_version_overrides": None,
            "uv_packages": {},
            "import_uv_packages": False,
            "import_pdm_settings": False,
            "import_poetry_settings": True,
            "workspace_root_members": (),
        },
        hashable=False,
        positional=False,
    ),
    Case(
        SourceRoots,
        {
            "system_toml": Path("/etc/nab.toml"),
            "user_toml": Path("/u/nab.toml"),
            "project_dir": Path("/p"),
            "pyproject": Path("/p/pyproject.toml"),
            "input_format": InputFormat.PROJECT,
        },
        {
            "system_toml": None,
            "user_toml": None,
            "project_dir": Path("/q"),
            "pyproject": None,
            "input_format": InputFormat.SCRIPT,
        },
    ),
    Case(
        ScriptMetadata,
        {
            "dependencies": (Requirement("demo>=1"),),
            "requires_python": ">=3.11",
            "tool": {"nab": {"dist-policy": "wheel-only"}},
        },
        {"dependencies": (), "requires_python": None, "tool": {}},
        hashable=False,
    ),
    Case(
        WheelArtifact,
        {
            "filename": "acme-1.0-py3-none-any.whl",
            "url": "https://acme.test/acme-1.0-py3-none-any.whl",
            "hashes": (("sha256", "a" * 64),),
            "size": 1024,
            "upload_time": LOCKED_AT,
            "local_path": Path("/w/acme-1.0-py3-none-any.whl"),
        },
        {
            "filename": "acme-2.0-py3-none-any.whl",
            "url": "https://acme.test/acme-2.0-py3-none-any.whl",
            "hashes": (("sha256", "b" * 64),),
            "size": 2048,
            "upload_time": LATER,
            "local_path": None,
        },
    ),
    Case(
        SdistArtifact,
        {
            "filename": "acme-1.0.tar.gz",
            "url": "https://acme.test/acme-1.0.tar.gz",
            "hashes": (("sha256", "b" * 64),),
            "size": 4096,
            "upload_time": LOCKED_AT,
            "local_path": Path("/w/acme-1.0.tar.gz"),
        },
        {
            "filename": "acme-2.0.tar.gz",
            "url": "https://acme.test/acme-2.0.tar.gz",
            "hashes": (("sha256", "c" * 64),),
            "size": 8192,
            "upload_time": LATER,
            "local_path": None,
        },
    ),
    Case(
        IndexPin,
        {
            "name": "acme",
            "version": "1.0",
            "index": "https://acme.test/simple/",
            "sdist": SDIST,
            "wheels": (WHEEL,),
            "requires_python": ">=3.10",
        },
        {
            "name": "beta",
            "version": "2.0",
            "index": "https://beta.test/simple/",
            "sdist": None,
            "wheels": (),
            "requires_python": ">=3.11",
        },
    ),
    Case(
        LocalPin,
        {
            "name": "alpha",
            "version": "1.0",
            "path": "/p/alpha",
            "editable": True,
            "subdirectory": "packages/alpha",
        },
        {
            "name": "beta",
            "version": "2.0",
            "path": "/p/beta",
            "editable": False,
            "subdirectory": None,
        },
        positional=False,
    ),
    Case(
        VcsPin,
        {
            "name": "gamma",
            "version": "1.0",
            "repo_url": "git+https://g.test/gamma@" + "c" * 40,
            "bare_repo_url": "https://g.test/gamma",
            "commit_id": "c" * 40,
            "subdirectory": "packages/gamma",
            "requested_revision": "main",
            "vcs_type": "git",
        },
        {
            "name": "delta",
            "version": "2.0",
            "repo_url": "git+https://d.test/delta@" + "d" * 40,
            "bare_repo_url": "https://d.test/delta",
            "commit_id": "d" * 40,
            "subdirectory": None,
            "requested_revision": "release",
            "vcs_type": "hg",
        },
    ),
    Case(
        ArchivePin,
        {
            "name": "epsilon",
            "version": "1.0",
            "url": "https://e.test/epsilon-1.0.zip",
            "hashes": (("sha256", "e" * 64),),
            "subdirectory": "packages/epsilon",
        },
        {
            "name": "zeta",
            "version": "2.0",
            "url": "https://e.test/zeta-2.0.zip",
            "hashes": (("sha256", "f" * 64),),
            "subdirectory": None,
        },
    ),
    Case(
        Provenance,
        {
            "nab_version": "0.0.7",
            "created_at": LOCKED_AT,
            "command_line": ("nab", "lock"),
            "input_path": "/p/pyproject.toml",
            "mode": "specific",
            "python_specifier": ">=3.10",
            "platforms": ("linux_x86_64",),
            "cli_project_overrides": (("--project-resolution", "lowest"),),
            "package_metadata_overrides": (("foo>=1", ("requires-dist",)),),
        },
        {
            "nab_version": "0.0.8",
            "created_at": LATER,
            "command_line": ("nab", "lock", "--upgrade"),
            "input_path": "/q/pyproject.toml",
            "mode": "universal",
            "python_specifier": ">=3.11",
            "platforms": ("macos_arm64",),
            "cli_project_overrides": (),
            "package_metadata_overrides": (),
        },
        positional=False,
    ),
]

BY_ID = pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])

DEFAULTS = [
    (
        MatrixConfig,
        {"python": "3.12", "platforms": ()},
        {
            "python_order": "asc",
            "python_patches": None,
            "implementations": ("cpython",),
            "free_threaded": None,
            "include": (),
        },
    ),
    (ConflictSet, {"members": ()}, {"policy": ConflictPolicy.AT_MOST_ONE}),
    (
        EnvironmentConfig,
        {},
        {"python": None, "platform": None, "implementation": None},
    ),
    (
        NabProjectConfig,
        {},
        {
            "mode": ResolveMode.SPECIFIC,
            "constraints": (),
            "default_groups": (),
            "base_group": None,
            "build_group": None,
            "requires_python": None,
            "requires_python_source": "[tool.nab] requires-python",
            "requires_python_declarations": (),
            "uploaded_prior_to": None,
            "dist_policy": DistPolicy.WHEEL_OR_SDIST,
            "metadata_policy": MetadataPolicy.MATCH_ARTIFACT,
            "build_policy": BuildPolicy.BUILD_LOCAL,
            "build_requires_depth": 0,
            "trust_unverified_sdist_deps": False,
            "assume_universal_deps": False,
            "assume_consistent_metadata": False,
            "cache_built_metadata": False,
            "environment": None,
            "indexes": (IndexConfig("pypi", "https://pypi.org/simple/"),),
            "vcs": VcsConfig(),
            "local_sources": (),
            "vcs_sources": (),
            "archive_sources": (),
            "matrix": None,
            "resolution": ResolutionStrategy.HIGHEST,
            "decision_order": DecisionOrder.STABLE,
            "workspace": None,
            "conflicts": (),
            "package_overrides": (),
            "index_overrides": {},
            "workspace_member_names": frozenset(),
            "workspace_version_overrides": None,
            "uv_packages": {},
            "import_uv_packages": False,
            "import_pdm_settings": False,
            "import_poetry_settings": False,
            "workspace_root_members": (),
        },
    ),
    (
        ConflictFork,
        {"selection": (), "active_extras": (), "active_groups": ()},
        {"active_configured": ()},
    ),
    (
        Layer,
        {"origin": ORIGIN, "values": {}},
        {"raw": {}},
    ),
    (
        EffectiveValue,
        {"spec": SPEC, "value": 1, "origin": ORIGIN, "stack": ()},
        {"rejected": (), "cli_table": None},
    ),
    (
        SourceRoots,
        {},
        {
            "system_toml": None,
            "user_toml": None,
            "project_dir": None,
            "pyproject": None,
            "input_format": InputFormat.PROJECT,
        },
    ),
]


def test_the_cases_cover_every_value_type() -> None:
    """A subclass these modules name and ``CASES`` omits would go unchecked."""
    declared = {
        obj
        for module in (
            discovery,
            hooks,
            ladder,
            model,
            targets,
            conflicts,
            inputs,
            lock_model,
            script_metadata,
        )
        for obj in vars(module).values()
        if isinstance(obj, type) and issubclass(obj, ValueType) and obj is not ValueType
    }

    assert declared == {case.cls for case in CASES}


@BY_ID
def test_the_field_names_are_declared_once_in_order(case: Case) -> None:
    """``__slots__`` and ``__match_args__`` are the one field tuple."""
    names = tuple(case.fields)

    assert case.cls.__match_args__ == names
    assert case.cls.__slots__ == names


@BY_ID
def test_instances_carry_no_dict(case: Case) -> None:
    with pytest.raises(AttributeError):
        _ = case.build().__dict__


@BY_ID
def test_positional_construction_binds_the_declared_order(case: Case) -> None:
    """A signature binding in a different order than the field tuple shows up here."""
    if not case.positional:
        with pytest.raises(TypeError):
            case.cls(*case.fields.values())
        return

    assert case.cls(*case.fields.values()) == case.build()


@BY_ID
def test_repr_names_every_field_in_order(case: Case) -> None:
    rendered = ", ".join(f"{name}={value!r}" for name, value in case.fields.items())

    assert repr(case.build()) == f"{case.cls.__qualname__}({rendered})"


def test_repr_leads_with_the_qualified_name() -> None:
    """Every case is module-level, so only a nested class separates the two names."""

    class Nested(ValueType):
        __slots__ = __match_args__ = ("value",)

        value: int

        def __init__(self, value: int) -> None:
            self.value = value

    assert "." in Nested.__qualname__
    assert repr(Nested(1)) == f"{Nested.__qualname__}(value=1)"


@BY_ID
def test_equality_varies_with_every_field(case: Case) -> None:
    """One field at a time, so no field can drop out of ``__eq__``."""
    assert case.alternates.keys() == case.fields.keys()

    instance = case.build()
    assert instance == case.build()

    for name, value in case.alternates.items():
        assert instance != case.build(**{name: value}), name


@BY_ID
def test_equality_declines_another_type(case: Case) -> None:
    assert case.build().__eq__("not a value type") is NotImplemented


@BY_ID
def test_a_subclass_holding_the_same_fields_is_not_equal(case: Case) -> None:
    """Equality is by exact class, so a subclass never compares equal."""

    class Subclass(case.cls):  # type: ignore[misc, name-defined]
        __slots__ = ()

    assert case.build() != Subclass(**case.fields)


@BY_ID
def test_hashing_follows_equality(case: Case) -> None:
    instance = case.build()
    if not case.hashable:
        with pytest.raises(TypeError):
            hash(instance)
        return

    assert hash(instance) == hash(case.build())
    assert {instance, case.build()} == {instance}


@BY_ID
def test_an_undeclared_name_cannot_be_set(case: Case) -> None:
    """Without ``__slots__ = ()`` on the base every instance would carry a dict."""
    with pytest.raises(AttributeError):
        case.build().unknown = 1  # type: ignore[attr-defined]


def _comparable(instance: ValueType) -> object:
    """``instance``, or a field map when it holds a declaration row.

    ``EffectiveValue`` holds an :class:`~nab._cli.definition.model.Opt`, which carries no
    equality of its own, so a copied one compares equal to nothing.  Reading
    its slots out compares the row a copy produced field by field; every other
    case compares with :meth:`~nab_project.value.ValueType.__eq__`.
    """
    if not isinstance(instance, EffectiveValue):
        return instance
    fields: dict[str, Any] = {
        name: getattr(instance, name) for name in instance.__match_args__
    }
    fields["spec"] = {name: getattr(instance.spec, name) for name in Opt.__slots__}
    return fields


@BY_ID
def test_copying_and_unpickling_restore_every_field(case: Case) -> None:
    """All three rebuild an instance from its slots, with no state hook of its own."""
    instance = case.build()
    restored = [
        copy.copy(instance),
        copy.deepcopy(instance),
        _round_trip_pickle(instance),
    ]

    for other in restored:
        assert other is not instance
        assert type(other) is case.cls
        assert _comparable(other) == _comparable(instance)


def test_default_project_config_can_be_copied_and_pickled() -> None:
    config = NabProjectConfig()
    assert copy.deepcopy(config) == config
    assert _round_trip_pickle(config) == config
    assert config.index_overrides is not NabProjectConfig().index_overrides


@pytest.mark.parametrize(
    ("cls", "required", "expected"),
    DEFAULTS,
    ids=[cls.__name__ for cls, _, _ in DEFAULTS],
)
def test_the_optional_fields_keep_their_defaults(
    cls: type[ValueType], required: dict[str, Any], expected: dict[str, Any]
) -> None:
    instance = cls(**required)

    assert {name: getattr(instance, name) for name in expected} == expected


def test_a_conflict_member_deduplicates_by_canonical_identity() -> None:
    """``_check_conflict_member_uniqueness`` holds members in a set."""
    member = ConflictMember(ConflictKind.EXTRA, "cpu")
    same = ConflictMember(ConflictKind.EXTRA, "cpu")
    other_kind = ConflictMember(ConflictKind.GROUP, "cpu")

    assert same in {member}
    assert other_kind not in {member}


def test_a_conflict_set_renders_its_policy_and_members() -> None:
    """The form an error message and ``nab config list`` both print."""
    members = (
        ConflictMember(ConflictKind.EXTRA, "cpu"),
        ConflictMember(ConflictKind.EXTRA, "gpu"),
    )

    assert str(ConflictSet(members)) == "at-most-one (extra 'cpu', extra 'gpu')"


def test_matrix_config_accepts_positional_shared_axes() -> None:
    matrix = MatrixConfig(
        "3.12", (PlatformSpec("linux_x86_64"),), "asc", None, ("cpython",)
    )
    assert matrix == MATRIX
    assert matrix.free_threaded is None
    assert matrix.include == ()
