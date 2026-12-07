"""Resolve with an in-memory port that builds metadata only on request."""

from __future__ import annotations

from typing import TYPE_CHECKING

from packaging.requirements import Requirement
from packaging.version import Version

from nab_project.inputs import ResolveInputs
from nab_project.resolve import ProjectFetchPort, resolve_with_coordinator
from nab_provider.sources.model import LocalSource
from nab_provider.targets.model import ResolveTarget
from nab_provider.testing import make_coordinator, make_wheel

if TYPE_CHECKING:
    from pathlib import Path


def test_project_resolves_with_a_port_that_cannot_prepare_builds(
    tmp_path: Path,
) -> None:
    port = make_coordinator(
        [make_wheel("1", package="demo")], package="demo", auto_metadata=True
    )
    assert isinstance(port, ProjectFetchPort)

    sources = []
    for name in ("local-one", "local-two"):
        source = tmp_path / name
        source.mkdir()
        (source / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "1"\n', encoding="utf-8"
        )
        sources.append(LocalSource(name, str(source)))

    result = resolve_with_coordinator(
        port,
        [ResolveTarget.for_host()],
        [Requirement("demo")],
        inputs=ResolveInputs(local_sources=tuple(sources)),
        cache_dir=tmp_path / "cache",
    )

    [target] = result.target_results
    assert target.success
    assert target.pins == {"demo": Version("1")}
