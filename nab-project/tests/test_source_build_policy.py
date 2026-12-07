"""Exercise the build policies on project source trees."""

from __future__ import annotations

from pathlib import Path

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


@pytest.fixture
def admitted_additions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[BuildPolicy, frozenset[str]]:
    """Return the source kinds each successive policy starts building."""
    (tmp_path / "pyproject.toml").write_text(DYNAMIC_PYPROJECT, encoding="utf-8")
    monkeypatch.setattr(
        build_backend, "extract_metadata", lambda *args, **kwargs: BUILT
    )

    admitted = {policy: _admitted_kinds(policy, tmp_path) for policy in BuildPolicy}
    additions: dict[BuildPolicy, frozenset[str]] = {}
    below: frozenset[str] = frozenset()
    for policy, kinds in admitted.items():
        assert kinds >= below, "build policies must nest from strictest to loosest"
        additions[policy] = kinds - below
        below = kinds
    return additions


def test_build_policy_admits_source_routes(
    admitted_additions: dict[BuildPolicy, frozenset[str]],
) -> None:
    assert admitted_additions == {
        BuildPolicy.NEVER: frozenset(),
        BuildPolicy.BUILD_LOCAL: frozenset({"local"}),
        BuildPolicy.BUILD_REMOTE: frozenset({"vcs", "archive"}),
    }


def test_workspace_member_uses_local_build_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Workspace discovery reaches the local-source build policy."""
    root = tmp_path / "pyproject.toml"
    root.write_text(
        '[project]\nname = "root"\n[tool.nab.workspace]\nmembers = ["member"]\n',
        encoding="utf-8",
    )
    member = tmp_path / "member"
    member.mkdir()
    (member / "pyproject.toml").write_text(DYNAMIC_PYPROJECT, encoding="utf-8")
    monkeypatch.setattr(
        build_backend, "extract_metadata", lambda *args, **kwargs: BUILT
    )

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
