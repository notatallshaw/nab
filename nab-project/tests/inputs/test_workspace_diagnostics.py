"""Diagnostics for version bounds that workspace policy can relax."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from packaging.ranges import VersionRange
from packaging.requirements import Requirement

from nab_project._resolve.engine import (
    _augment_resolution_error,
    _workspace_version_suggestions,
)
from nab_project.inputs import ResolveInputs
from nab_project.project_input.plan import plan_project_inputs
from nab_project.resolve import resolve_with_coordinator
from nab_provider.overrides import PackageOverride
from nab_provider.provider import Provider
from nab_provider.sources.model import LocalSource
from nab_provider.targets.model import ResolveTarget
from nab_provider.testing import make_metadata, make_wheel
from nab_resolver.diagnostics import error_message
from nab_resolver.errors import ResolutionError
from nab_resolver.types import Incompatibility, IncompatibilityCause, Term
from nab_test_support.coordinator import make_coordinator

if TYPE_CHECKING:
    from pathlib import Path


def _member(
    root: Path, name: str, metadata: str, *, workspace: bool = True
) -> LocalSource:
    path = root / name
    path.mkdir()
    (path / "pyproject.toml").write_text(
        f'[project]\nname="{name}"\nversion="1"\n{metadata}', encoding="utf-8"
    )
    return LocalSource(
        name, str(path), workspace_member_path=name if workspace else None
    )


def _actions(error: ResolutionError) -> tuple[str, ...]:
    return tuple(suggestion.action for suggestion in error_message(error).suggestions)


@pytest.mark.parametrize(
    "declaring_source",
    ["workspace", "registry", "explicit-local", "metadata-override"],
)
def test_only_workspace_dependency_bounds_get_the_hint(
    tmp_path: Path, declaring_source: str
) -> None:
    demo = _member(tmp_path, "demo", "[project.optional-dependencies]\nfeature=[]\n")
    sources = (demo,)
    overrides = ()
    if declaring_source != "registry":
        dependencies = 'dependencies=["demo[feature]>=2"]\n'
        if declaring_source == "metadata-override":
            dependencies = 'dependencies=["demo[feature]>=1"]\n'
            overrides = (
                PackageOverride(
                    name="api",
                    requirement=Requirement("api"),
                    version_range=VersionRange.full(),
                    dependencies=(Requirement("demo[feature]>=2"),),
                ),
            )
        sources += (
            _member(
                tmp_path,
                "api",
                dependencies,
                workspace=declaring_source != "explicit-local",
            ),
        )

    port = make_coordinator(
        listings={"api": [make_wheel("1", package="api")]},
        metadata_text=make_metadata("api", "1", "demo[feature]>=2"),
    )
    result = resolve_with_coordinator(
        port,
        [ResolveTarget.for_host()],
        [Requirement("api==1")],
        inputs=ResolveInputs(
            local_sources=sources,
            package_overrides=overrides,
            workspace_version_overrides=frozenset(),
        ),
    )

    error = result.target_results[0].error
    assert error is not None
    assert any("ignore-version-bounds" in action for action in _actions(error)) == (
        declaring_source == "workspace"
    )


def test_python_mismatch_cannot_be_fixed_by_ignoring_the_version(
    tmp_path: Path,
) -> None:
    demo = _member(tmp_path, "demo", 'requires-python=">=4"\n')
    result = resolve_with_coordinator(
        make_coordinator(),
        [ResolveTarget.for_host_python("3.14.0")],
        [Requirement("demo>=2")],
        inputs=ResolveInputs(
            local_sources=(demo,), workspace_version_overrides=frozenset()
        ),
    )

    error = result.target_results[0].error
    assert error is not None
    assert not _actions(error)


def test_build_group_bound_cannot_be_fixed_by_the_workspace_flag(
    tmp_path: Path,
) -> None:
    demo = _member(tmp_path, "demo", "")
    root = tmp_path / "pyproject.toml"
    root.write_text(
        '[project]\nname="root"\nversion="1"\n[build-system]\nrequires=["demo>=2"]\n',
        encoding="utf-8",
    )
    inputs = ResolveInputs(
        local_sources=(demo,),
        workspace_version_overrides=frozenset(),
        base_group="runtime",
        build_group="build",
    )
    targets = [ResolveTarget.for_host()]
    plan = plan_project_inputs(root, inputs, targets)
    result = resolve_with_coordinator(
        make_coordinator(),
        targets,
        inputs=plan.inputs,
        forks=plan.forks,
        base_requirements=plan.base_requirements,
    )

    error = result.target_results[0].error
    assert error is not None
    assert not _actions(error)


def test_hint_needs_the_materialized_checkout_version(tmp_path: Path) -> None:
    demo = _member(tmp_path, "demo", "")
    inputs = ResolveInputs(
        local_sources=(demo,), workspace_version_overrides=frozenset()
    )
    target = ResolveTarget.for_host()
    provider = Provider(make_coordinator(), target=target, local_sources=[demo])
    root_requirement = Incompatibility(
        [
            Term("root", VersionRange.full(), positive=True),
            Term("demo", Requirement("demo>=2").specifier.to_range(), positive=False),
        ],
        cause=IncompatibilityCause.ROOT,
    )
    error = ResolutionError("the requirements conflict", root_requirement)

    assert not _workspace_version_suggestions(error, provider, inputs, target)

    provider.fetch_versions("demo")
    suggestions = _workspace_version_suggestions(error, provider, inputs, target)
    _augment_resolution_error(error, provider, suggestions)

    assert "workspace member 'demo'" in str(error)


def test_self_dependency_is_not_a_workspace_edge_hint(tmp_path: Path) -> None:
    demo = _member(tmp_path, "demo", 'dependencies=["demo>=2"]\n')
    result = resolve_with_coordinator(
        make_coordinator(),
        [ResolveTarget.for_host()],
        [Requirement("demo==1")],
        inputs=ResolveInputs(
            local_sources=(demo,), workspace_version_overrides=frozenset()
        ),
    )

    error = result.target_results[0].error
    assert error is not None
    assert not _actions(error)


def test_already_opted_in_workspace_member_does_not_get_another_hint(
    tmp_path: Path,
) -> None:
    demo = _member(tmp_path, "demo", "")
    source = LocalSource(
        demo.name,
        demo.path,
        workspace_member_path=demo.workspace_member_path,
        workspace_version_overrides=frozenset({"demo"}),
    )
    port = make_coordinator(
        listings={"api": [make_wheel("1", package="api")]},
        metadata_text=make_metadata("api", "1", "demo>=2"),
    )
    result = resolve_with_coordinator(
        port,
        [ResolveTarget.for_host()],
        [Requirement("api")],
        inputs=ResolveInputs(local_sources=(source,)),
    )

    error = result.target_results[0].error
    assert error is not None
    assert not _actions(error)
