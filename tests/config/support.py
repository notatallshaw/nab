from __future__ import annotations

from pathlib import Path
from typing import Any

from nab.cli import run
from nab.config.discovery import SourceRoots, discover_layers, read_env_layer
from nab.config.ladder import (
    EffectiveValue,
    RejectedLayer,
    build_cli_layer,
    resolve_config,
)
from nab.config.report import render_get
from nab.config.subflags import CliTable, build_cli_tables

# Every sub-flag parameter the assembler reads, none of them written.
_TABLE_PARAMS: dict[str, object] = {
    "project_matrix_python": None,
    "project_matrix_platforms": (),
    "project_matrix_implementations": (),
    "project_matrix_free_threaded": (),
    "project_matrix_python_order": None,
    "project_matrix_python_patches": (),
    "project_environment_python": None,
    "project_environment_platform": (),
    "project_environment_implementation": None,
}


def _cli_table(parent: str, prefix: str, written: dict[str, object]) -> CliTable:
    """Assemble the table a ``--project-<parent>-*`` line writes.

    Built through the assembler rather than by hand so a case carries the
    flags and tokens the fold and every message read off it.
    """
    params = {**_TABLE_PARAMS}
    params.update({f"{prefix}{key}": value for key, value in written.items()})
    return build_cli_tables(params)[parent]


def assemble_matrix_flags(**written: object) -> CliTable:
    """The ``matrix`` table the named ``--project-matrix-*`` flags write."""
    return _cli_table("matrix", "project_matrix_", written)


def assemble_environment_flags(**written: object) -> CliTable:
    """The ``environment`` table the named environment flags write."""
    return _cli_table("environment", "project_environment_", written)


def write_pyproject(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "pyproject.toml"
    # TOML is UTF-8 by spec and nab reads the file in binary, so the fixture
    # must not pick up the platform default (cp1252 on Windows).
    p.write_text(body, encoding="utf-8")
    return p


UNIVERSAL_MATRIX = (
    '[tool.nab.matrix]\npython = ">=3.11,<3.12"\nplatforms = ["linux_x86_64"]\n'
)


def inspect_setting(path: Path, key: str) -> str:
    """Render ``nab config get <key>`` the way the inspector would.

    Discovers the same project-dir ladder ``read_pyproject_config`` reads
    (pyproject + project-dir ``nab.toml``) and renders the effective value,
    so a test can assert the inspector reports exactly what the resolve
    consumes.
    """
    roots = SourceRoots(project_dir=path.parent.resolve(), pyproject=path.resolve())
    layers = discover_layers(roots)
    effective = resolve_config(layers, read_env_layer({}), build_cli_layer({}))
    return render_get(effective, key).strip()


def write_toml(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def resolve_with_rejections(
    roots: SourceRoots,
    *,
    environ: dict[str, str] | None = None,
    cli: dict[str, object] | None = None,
    collect_rejected: bool = False,
) -> tuple[dict[str, EffectiveValue], list[RejectedLayer]]:
    rejected: list[RejectedLayer] = []
    sink = rejected if collect_rejected else None
    layers = discover_layers(roots, rejections=sink)
    env_layer = read_env_layer(environ or {}, rejections=sink)
    cli_layer = build_cli_layer(cli or {})
    return resolve_config(layers, env_layer, cli_layer, rejected=rejected), rejected


def resolve_layers(
    roots: SourceRoots,
    *,
    environ: dict[str, str] | None = None,
    cli: dict[str, object] | None = None,
    collect_rejected: bool = False,
) -> dict[str, EffectiveValue]:
    eff, _ = resolve_with_rejections(
        roots, environ=environ, cli=cli, collect_rejected=collect_rejected
    )
    return eff


def write_project_with_settings(tmp_path: Path, tool_nab: str = "") -> Path:
    body = '[project]\nname = "x"\nversion = "0"\ndependencies = []\n'
    if tool_nab:
        body += f"[tool.nab]\n{tool_nab}"
    return write_toml(tmp_path / "pyproject.toml", body)


# Every sub-flag parameter the assembler reads, none of them written.  A
# case names the ones it sets and takes the rest from here.
TABLE_PARAMS: dict[str, Any] = {
    "project_matrix_python": None,
    "project_matrix_platforms": (),
    "project_matrix_implementations": (),
    "project_matrix_free_threaded": (),
    "project_matrix_python_order": None,
    "project_matrix_python_patches": (),
    "project_environment_python": None,
    "project_environment_platform": (),
    "project_environment_implementation": None,
}


def table_params(**written: Any) -> dict[str, Any]:
    """The sub-flag parameter map, with ``written`` replacing what a case sets."""
    return {**TABLE_PARAMS, **written}


def matrix_table(**written: Any) -> CliTable:
    """The ``matrix`` table the named ``--project-matrix-*`` flags write."""
    return build_cli_tables(table_params(**written))["matrix"]


def run_cli(*arguments: str, status: int = 0) -> None:
    """Drive the CLI the way ``main`` does, asserting how it ended."""
    assert run(arguments) == status
