"""Check which modules a fresh CLI process loads at startup and on dispatch."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

import nab

from ._subprocess import unmeasured_subprocess_env

pytestmark = pytest.mark.skipif(
    sys.implementation.name != "cpython", reason="uses CPython's -X importtime"
)

_RUNTIME_PACKAGES = {
    "nab_candidates",
    "nab_index",
    "nab_markersets",
    "nab_project",
    "nab_provider",
    "nab_resolver",
    "truststore",
    "urllib3",
}
_STARTUP_IMPORTS = {
    "dataclasses",
    "datetime",
    "difflib",
    "enum",
    "html.parser",
    "pathlib",
    "re",
    "shutil",
    "textwrap",
    "tomli",
    "typing",
    "urllib.request",
}
_RESOLUTION_IMPORTS = {
    "nab_index.simple.client",
    "nab_index.simple.local",
    "nab_project.lockfile.model",
    "nab_project.lockfile.pylock",
    "nab_project.resolve",
    "nab_provider.provider",
    "nab_provider.requirements.expand",
    "tomli_w",
    "zipfile",
}
_DIAGNOSTICS = {"nab_resolver._compat", "nab_resolver.diagnostics"}

_ENTRY_IMPORTS = {"gc", "nab._entry", "nab.cli"}
_PARSER_IMPORTS = {"nab._cli", "nab._cli.parse", "nab._cli.spec"}
# Some supported Python releases load collections through collections.abc.
_COLLECTIONS_IMPORTS = {
    "_collections",
    "_operator",
    "collections",
    "collections.abc",
    "itertools",
    "keyword",
    "operator",
    "reprlib",
}
_HELP_IMPORTS = (
    _ENTRY_IMPORTS
    | _PARSER_IMPORTS
    | _COLLECTIONS_IMPORTS
    | {"nab._cli.render", "nab.env"}
)


def _trace_imports(
    module: str,
    *arguments: str,
    cwd: Path,
    status: int = 0,
    interpreter_options: tuple[str, ...] = (),
) -> set[str]:
    """Trace imports in the same process that serves the command."""
    env = {
        name: value
        for name, value in unmeasured_subprocess_env().items()
        if not name.startswith("NAB_")
    }
    env["XDG_CONFIG_HOME"] = str(cwd / "config")
    env["XDG_CACHE_HOME"] = str(cwd / "cache")

    options = ["-X", "lazy_imports=normal"] if sys.version_info >= (3, 15) else []
    result = subprocess.run(  # noqa: S603 - run the current interpreter and the installed CLI
        [
            sys.executable,
            *interpreter_options,
            *options,
            "-X",
            "importtime",
            "-m",
            module,
            *arguments,
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
        env=env,
    )

    assert result.returncode == status, (result.stdout, result.stderr)
    imports = {
        line.rpartition("|")[2].strip()
        for line in result.stderr.splitlines()
        if line.startswith("import time:") and "|" in line
    }

    assert "nab" in imports
    return imports


@pytest.fixture(scope="module")
def cli_startup_imports(tmp_path_factory: pytest.TempPathFactory) -> set[str]:
    return _trace_imports("nab.cli", cwd=tmp_path_factory.mktemp("cli-startup"))


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "0.1"\ndependencies = []\n',
        encoding="utf-8",
    )
    return tmp_path


def test_cli_startup_defers_runtime_packages(cli_startup_imports: set[str]) -> None:
    roots = {name.partition(".")[0] for name in cli_startup_imports}

    assert not roots & _RUNTIME_PACKAGES
    assert not cli_startup_imports & _STARTUP_IMPORTS
    assert "nab._commands" not in cli_startup_imports
    assert not any(
        name.startswith("nab._cli.definition.") for name in cli_startup_imports
    )


def test_entry_module_does_not_load_typing() -> None:
    # Skip site initialization because editable install hooks may load typing.
    package_root = Path(nab.__file__).resolve().parent.parent
    imports = _trace_imports(
        "nab._entry", cwd=package_root, interpreter_options=("-E", "-S")
    )

    assert "typing" not in imports


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        pytest.param(
            ("--version",),
            _ENTRY_IMPORTS | _PARSER_IMPORTS | {"nab._version"},
            id="version",
        ),
        pytest.param(("--help",), _HELP_IMPORTS, id="help"),
        pytest.param(("lock", "--help"), _HELP_IMPORTS, id="lock-help"),
    ],
)
def test_help_and_version_load_only_their_renderers(
    arguments: tuple[str, ...],
    expected: set[str],
    cli_startup_imports: set[str],
    tmp_path: Path,
) -> None:
    imports = _trace_imports("nab", *arguments, cwd=tmp_path)
    unexpected = imports - cli_startup_imports - expected

    assert not unexpected, sorted(unexpected)


def test_unknown_option_leaves_output_module_unloaded(tmp_path: Path) -> None:
    imports = _trace_imports("nab", "lock", "--nope", cwd=tmp_path, status=2)

    assert "nab.output" not in imports


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param(("cache", "dir"), id="cache-dir"),
        pytest.param(("config", "list"), id="config-list"),
    ],
)
def test_settings_commands_do_not_load_resolving_or_index_readers(
    arguments: tuple[str, ...], project: Path
) -> None:
    imports = _trace_imports("nab", *arguments, cwd=project)
    resolver_modules = {name for name in imports if name.startswith("nab_resolver.")}
    command_modules = {name for name in imports if name.startswith("nab._commands.")}

    assert not imports & _RESOLUTION_IMPORTS
    assert resolver_modules <= _DIAGNOSTICS
    assert command_modules == {f"nab._commands.{arguments[0]}"}


def test_empty_offline_lock_defers_archive_metadata_and_http_readers(
    project: Path,
) -> None:
    imports = _trace_imports("nab", "lock", "--offline", "--no-cache", cwd=project)

    assert (project / "pylock.toml").is_file()
    assert not imports & {
        "email",
        "nab_index.http.urllib3",
        "tarfile",
        "truststore",
        "urllib3",
        "zipfile",
    }


def test_named_plan_without_archives_defers_archive_readers(project: Path) -> None:
    with (project / "pyproject.toml").open("a", encoding="utf-8") as manifest:
        manifest.write('\n[tool.nab.plans.minimal]\noutput = "pylock.minimal.toml"\n')

    imports = _trace_imports(
        "nab", "lock", "--offline", "--plan", "minimal", cwd=project
    )

    assert (project / "pylock.minimal.toml").is_file()
    assert not imports & {"tarfile", "zipfile"}


def test_cache_verify_does_not_load_file_selection(tmp_path: Path) -> None:
    imports = _trace_imports(
        "nab", "cache", "verify", "--cache-dir", str(tmp_path), cwd=tmp_path
    )

    assert "nab_index.cache._store" in imports
    assert "nab_provider.index.store" not in imports
