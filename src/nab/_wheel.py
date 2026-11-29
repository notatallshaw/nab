"""Build a wheel from a local source distribution."""

from __future__ import annotations

__lazy_modules__ = (
    "functools",
    "nab._resolve",
    "nab._run",
    "nab.config.model",
    "nab.config.values",
    "nab.output",
    "nab_project.build_backend",
)

from functools import partial
from pathlib import Path

from nab_project.build_backend import BuildBackendError, build_sdist_wheel

from ._resolve import _make_transport
from ._run import (
    _cli_overrides,
    _layered_run_settings,
    effective_config,
    exit_config_error,
    require_pyproject_file,
)
from .config.model import ConfigError, config_from_effective
from .config.values import SourceConfigError
from .output import printer


def wheel(
    archive: Path,
    *,
    project: Path | None = None,
    output: Path = Path("wheels"),
    digest: tuple[str, ...] = (),
    offline: bool | None = None,
) -> None:
    """Build a local sdist with nab resolving its PEP 517 build requirements."""
    overrides = _cli_overrides(
        cli_resolution=None,
        cli_http_backend=None,
        cli_cache_dir=None,
        cli_offline=offline,
    )
    if project is not None:
        require_pyproject_file(project)

    path = project or Path("pyproject.toml")
    try:
        effective = effective_config(path, cli_overrides=overrides)
        settings = _layered_run_settings(effective)
        config = config_from_effective(effective, pyproject_dir=path.resolve().parent)
    except SourceConfigError as exc:
        exit_config_error(exc)
    except ConfigError as exc:
        printer().error(exc)
        raise SystemExit(1) from None

    try:
        result = build_sdist_wheel(
            archive,
            output,
            digests=digest,
            config=config.resolve_inputs(),
            offline=settings.offline,
            transport_factory=partial(_make_transport, settings.http_backend),
        )
    except (BuildBackendError, OSError) as exc:
        printer().error(exc, prefix="cannot build wheel: ")
        raise SystemExit(1) from None

    printer().done(f"Built {result}")
