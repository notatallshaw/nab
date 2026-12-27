"""Exercise one library import and its first use in a fresh interpreter."""

from __future__ import annotations

import gc
import sys
from contextlib import contextmanager
from functools import partial
from importlib import import_module
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from zipfile import ZipFile

if TYPE_CHECKING:
    from collections.abc import Callable, Generator


@contextmanager
def _first_use(dependency: str) -> Generator[None, None, None]:
    # Before Python 3.15 these imports are eager.
    assert (dependency in sys.modules) == (sys.version_info < (3, 15)), dependency
    yield  # noqa: RUF075 - propagate first-use failures before checking imports
    assert dependency in sys.modules, dependency


def _resolver_decision() -> None:
    from nab_resolver._search import decide

    with _first_use("nab_resolver._search.incompat_index"):
        from packaging.ranges import VersionRange
        from packaging.version import Version

        from nab_provider.provider import Provider
        from nab_provider.testing import make_coordinator
        from nab_resolver.resolver import Resolver

        provider = Provider(make_coordinator())
        resolver = Resolver(
            provider, range_type=VersionRange, root_version=Version("0")
        )
        decide.record_no_versions(resolver, "missing", had_pending=False)
        assert len(resolver.incompatibilities) == 1


def _marker_python_versions() -> None:
    from nab_markersets import python_versions

    with _first_use("packaging.version"):
        python_versions.validate_python_version("3.12")


def _provider_extra_keys() -> None:
    from nab_provider import extra_keys

    with _first_use("packaging.utils"):
        assert extra_keys.join_extra("pkg", "SOME_Extra") == "pkg[some-extra]"


def _index_json() -> None:
    from nab_index import _json_decode

    with _first_use("json"):
        assert _json_decode.decode_json(b"[]") == []


def _remote_build() -> None:
    from nab_project._build import remote

    with _first_use("nab_resolver.diagnostics"):
        from nab_provider.errors import UnsupportedSdistError
        from nab_provider.testing import make_coordinator

        archive = BytesIO()
        with ZipFile(archive, "w") as sdist:
            sdist.writestr("example-1/pyproject.toml", "[")
        port = make_coordinator(sdist_archive=archive.getvalue())
        try:
            remote.build_remote_sdist(
                port, "example", "1", "https://example.invalid/example-1.zip", (), None
            )
        except UnsupportedSdistError as exc:
            if "could not read pyproject.toml" not in str(exc):
                raise
        else:
            msg = "building a source archive with invalid TOML succeeded"
            raise AssertionError(msg)


def _project_dependencies() -> None:
    from nab_project.project_input import pyproject as pyproject_files

    with _first_use("nab_provider.requirements.project"):
        requirements = pyproject_files.project_dependencies(
            {"project": {"dependencies": ["foo==1"]}}
        )
        assert requirements[0].name == "foo"

    if sys.version_info >= (3, 15):
        assert "nab_provider.requirements.expand" not in sys.modules


def _cli_lock() -> None:
    from nab._commands import lock as _lock

    with _first_use("nab_project.lockfile.pylock"), TemporaryDirectory() as temporary:
        project = Path(temporary)
        source = project / "pyproject.toml"
        source.write_text(
            '[project]\nname = "example"\nversion = "1"\n', encoding="utf-8"
        )
        output = project / "pylock.toml"

        _lock.lock(source, output=output, offline=True, cache=False)
        assert output.is_file()


def _cli_native_lock(output_format: str) -> None:
    from nab.cli import run

    with TemporaryDirectory() as temporary:
        project = Path(temporary)
        source = project / "pyproject.toml"
        source.write_text(
            '[project]\nname = "example"\nversion = "1"\nrequires-python = ">=3.10"\n',
            encoding="utf-8",
        )
        output = project / f"{output_format}.lock"

        status = run(
            (
                "lock",
                str(source),
                "--format",
                output_format,
                "--offline",
                "--no-cache",
                "--output",
                str(output),
            )
        )

        assert status == 0
        assert output.is_file()

    loaded = {
        name
        for name in ("pdm", "poetry", "uv")
        if f"nab_project.lockfile.native.{name}" in sys.modules
    }
    assert loaded == {output_format}, loaded


def _lock_policy() -> None:
    from nab_project.lockfile.policy import LockPolicy

    assert LockPolicy.RESOLVE.value == "resolve"
    assert "nab_project.lockfile.check" not in sys.modules
    assert "nab_project.lockfile.model" not in sys.modules
    assert "packaging.pylock" not in sys.modules


def _cli_plain_output() -> None:
    from nab._cli.parse import UsageError

    assert "nab_resolver.diagnostics" not in sys.modules

    from nab.output import Printer

    assert Printer().format_message("plain output") == "plain output"
    assert "nab_resolver.diagnostics" not in sys.modules

    UsageError("nab", "unknown option")
    assert "nab_resolver.diagnostics" in sys.modules


def _cli_option_registry() -> None:
    from typing import Literal, get_type_hints

    from nab._commands.lock import lock
    from nab.config.registry import OPTIONS

    assert any(option.key == "mode" for option in OPTIONS)
    annotations = get_type_hints(lock)
    assert annotations["project_mode"] == (Literal["specific", "universal"] | None)
    assert "nab.flagtypes" in sys.modules

    definition_modules = {
        name for name in sys.modules if name.startswith("nab._cli.definition.")
    }
    assert definition_modules == {"nab._cli.definition.model"}


def _cli_flagtypes() -> None:
    from nab import flagtypes

    assert flagtypes.__name__ == "nab.flagtypes"
    cli_modules = {name for name in sys.modules if name.startswith("nab.")}
    assert cli_modules == {"nab.flagtypes"}


def _plan_schema() -> None:
    from nab.config.lock_plans import LockPlan

    plan = LockPlan.read("lint", {"lint": {"groups": ["style"]}})

    assert plan.groups == ("style",)
    assert "nab_project.project_input.dependencies" not in sys.modules
    assert "nab_project.project_input.sources" not in sys.modules


def _index_configuration() -> None:
    from nab_provider.index.config import IndexConfig, SimpleSerialization

    index = IndexConfig("example", "https://example.org/simple/")

    assert index.serialization is SimpleSerialization.NEGOTIATE
    assert "nab_index.simple.files" not in sys.modules
    assert "nab_index.simple.snapshot" not in sys.modules
    assert "nab_provider.index.store" not in sys.modules


def _entry_import(module: str, callable_name: str = "") -> None:
    assert "nab" not in sys.modules
    entry = import_module(module)
    if callable_name:
        assert callable(getattr(entry, callable_name))


def _cli_import_failure() -> None:
    """Verify startup cleanup when the installed CLI module raises on import."""
    from nab._entry import console_entry

    try:
        console_entry()
    except ImportError as error:
        if error.name != "nab.cli":
            raise
    else:
        msg = "The fixture CLI did not fail on import"
        raise AssertionError(msg)

    assert gc.isenabled()


CASES: dict[str, Callable[[], None]] = {
    "entry-cli": partial(_entry_import, "nab.cli"),
    "entry-run": partial(_entry_import, "nab._run"),
    "entry-resolve": partial(_entry_import, "nab._resolve"),
    "entry-config": partial(_entry_import, "nab._commands.config"),
    "entry-lock": partial(_entry_import, "nab._commands.lock", "lock"),
    "entry-download": partial(_entry_import, "nab._commands.download", "download"),
    "cli-plain-output": _cli_plain_output,
    "cli-option-registry": _cli_option_registry,
    "cli-flagtypes": _cli_flagtypes,
    "plan-schema": _plan_schema,
    "index-configuration": _index_configuration,
    "resolver-decision": _resolver_decision,
    "marker-python-versions": _marker_python_versions,
    "provider-extra-keys": _provider_extra_keys,
    "index-json": _index_json,
    "remote-build": _remote_build,
    "project-dependencies": _project_dependencies,
    "cli-lock": _cli_lock,
    "cli-native-pdm": partial(_cli_native_lock, "pdm"),
    "cli-native-poetry": partial(_cli_native_lock, "poetry"),
    "cli-native-uv": partial(_cli_native_lock, "uv"),
    "lock-policy": _lock_policy,
}


def main(case: str) -> None:
    """Run one case and check that the interpreter's import policy survives."""
    check = CASES[case]
    if sys.version_info >= (3, 15):
        assert sys.get_lazy_imports() == "normal"
        import_filter = sys.get_lazy_imports_filter()
        check()
        assert sys.get_lazy_imports() == "normal"
        assert sys.get_lazy_imports_filter() is import_filter
    else:
        check()


if __name__ == "__main__":
    case = sys.argv[1]
    if case == "cli-import-failure":
        _cli_import_failure()
    else:
        main(case)
