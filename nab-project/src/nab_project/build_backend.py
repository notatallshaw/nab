"""Metadata extraction for source trees.

Hand a source directory to :func:`extract_metadata` and get back a
:class:`WheelMetadata`. The static pyproject.toml reader runs first;
a directory :func:`extract_static_metadata` returns ``None`` for falls
through to a PEP 517 backend invocation inside
:class:`~nab_project._build.env.environment.NabBuildEnv`. The dynamic path needs the
settings a resolve runs under.
"""

from __future__ import annotations

__lazy_modules__ = (
    "nab_project._build.errors",
    "nab_project._build.pyproject",
    "nab_resolver.diagnostics",
)

from typing import TYPE_CHECKING

from nab_resolver.diagnostics import DiagnosticMessage, Suggestion

from ._build.errors import BuildBackendError
from ._build.pyproject import extract_static_metadata, project_metadata

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from nab_index.http.transport import AsyncHttpTransport
    from nab_provider.metadata import WheelMetadata

    from .inputs import ResolveInputs

__all__ = [
    "BuildBackendError",
    "extract_metadata",
    "extract_static_metadata",
    "project_metadata",
]


def extract_metadata(
    source_dir: Path,
    *,
    config: ResolveInputs | None = None,
    offline: bool = False,
    transport_factory: Callable[[], AsyncHttpTransport] | None = None,
    on_metadata: Callable[[WheelMetadata, str], None] | None = None,
) -> WheelMetadata:
    """Extract metadata for a source directory.

    Tries the static path first (:func:`extract_static_metadata`).
    When that returns ``None``, the dynamic-build path is taken:
    the project's PEP 517 backend is invoked in an isolated venv
    via :func:`nab_project._build.runner.run_build_backend`.  That
    needs a :class:`~nab_project.inputs.ResolveInputs`; callers that
    cannot provide one get a :class:`BuildBackendError` instead.
    ``offline`` bars that path from fetching the backend's build
    requirements.

    The build env owns its own HTTP transport (see
    :class:`~nab_project._build.env.environment.NabBuildEnv` for why); callers
    may supply ``transport_factory`` to create its clients.
    """
    static = extract_static_metadata(source_dir)
    if static is not None:
        return static
    if config is None:
        report = DiagnosticMessage(
            f"Reading package metadata from {source_dir} requires a build backend.",
            suggestions=(
                Suggestion(
                    "Pass the project's build settings (ResolveInputs) "
                    "as the config argument to extract_metadata()."
                ),
            ),
        )
        raise BuildBackendError(report)

    # Static metadata needs neither the wheel installer nor the hook caller.
    from ._build.runner import run_build_backend  # noqa: PLC0415

    return run_build_backend(
        source_dir,
        config=config,
        offline=offline,
        transport_factory=transport_factory,
        on_metadata=on_metadata,
    )
