"""Exercise the build policies on project source trees."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest
from packaging.version import Version

from nab_project import build_backend
from nab_project._sources import materialize as sources
from nab_project.project_input.workspace import read_workspace_members
from nab_provider.errors import SourceBuildPolicyError
from nab_provider.metadata import WheelMetadata
from nab_provider.policy import BuildPolicy
from nab_provider.sources.model import SourceRequest
from nab_test_support.coordinator import make_coordinator

DYNAMIC_PYPROJECT = '[project]\nname = "pkg"\ndynamic = ["dependencies"]\n'
BUILT = WheelMetadata(name="pkg", version=Version("1.0"))


def _admitted_kinds(policy: BuildPolicy, tree: Path) -> frozenset[str]:
    """Return source kinds that policy sends to a backend."""
    kinds: set[str] = set()
    for kind in ("archive", "local", "vcs"):
        try:
            metadata = sources.extract_source_metadata(
                tree,
                descriptor=f"{kind} source 'pkg'",
                policy=policy,
                kind=kind,
                offline=True,
                build_config=None,
            )
        except SourceBuildPolicyError:
            continue
        assert metadata is BUILT
        kinds.add(kind)
    return frozenset(kinds)


@pytest.fixture(autouse=True)
def _metadata_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(build_backend, "extract_metadata", Mock(return_value=BUILT))


def test_build_policy_admits_source_routes(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(DYNAMIC_PYPROJECT, encoding="utf-8")

    assert {policy: _admitted_kinds(policy, tmp_path) for policy in BuildPolicy} == {
        BuildPolicy.NEVER: set(),
        BuildPolicy.BUILD_LOCAL: {"local"},
        BuildPolicy.BUILD_REMOTE: {"local", "vcs", "archive"},
    }


def test_workspace_member_uses_local_build_policy(tmp_path: Path) -> None:
    """Workspace discovery reaches the local-source build policy."""
    root = tmp_path / "pyproject.toml"
    root.write_text(
        '[project]\nname = "root"\n[tool.nab.workspace]\nmembers = ["member"]\n',
        encoding="utf-8",
    )
    member = tmp_path / "member"
    member.mkdir()
    (member / "pyproject.toml").write_text(DYNAMIC_PYPROJECT, encoding="utf-8")

    (source,) = read_workspace_members(root)
    port = make_coordinator()
    admitting: set[BuildPolicy] = set()
    for policy in BuildPolicy:
        request = SourceRequest(
            package="pkg",
            source=source,
            build_policy=policy,
            vcs_cache_dir=None,
            archive_cache_dir=None,
            require_pin=False,
        )
        try:
            materialized = sources.materialize_source(port, request, None)
        except SourceBuildPolicyError:
            continue
        assert materialized.metadata is BUILT
        admitting.add(policy)

    assert admitting == {BuildPolicy.BUILD_LOCAL, BuildPolicy.BUILD_REMOTE}
