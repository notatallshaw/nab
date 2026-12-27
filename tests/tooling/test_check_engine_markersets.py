"""Check how the engine's import walker follows marker-set imports."""

from pathlib import Path

import pytest
from tasks import check_engine_markersets as checker
from tasks.engine_markersets_fixtures import deferred, eager


@pytest.mark.parametrize(
    "entry",
    [
        eager.direct_import.__name__,
        eager.package_import.__name__,
        eager.no_markers.__name__,
    ],
)
def test_eager_conversion_imports_are_rejected(entry: str) -> None:
    module = checker.Module(
        checker.ENGINE_MODULE, Path(eager.__file__), is_package=False
    )

    assert checker.check_engine({module.name: module}, entry=entry) == 1


@pytest.mark.parametrize(
    ("entry", "status"),
    [
        (deferred.direct_import.__name__, 1),
        (deferred.module_alias.__name__, 1),
        (deferred.package_import.__name__, 1),
        (deferred.algebra_module.__name__, 1),
        (deferred.algebra_symbol.__name__, 1),
        (deferred.call_helper.__name__, 1),
        (deferred.no_markers.__name__, 0),
    ],
)
def test_deferred_marker_imports_are_rejected_when_reached(
    entry: str, status: int
) -> None:
    module = checker.Module(
        checker.ENGINE_MODULE, Path(deferred.__file__), is_package=False
    )

    assert checker.check_engine({module.name: module}, entry=entry) == status


def test_missing_engine_fails_the_check() -> None:
    assert checker.check_engine({}) == 1


def test_missing_entry_fails_the_check() -> None:
    module = checker.Module(
        checker.ENGINE_MODULE, Path(deferred.__file__), is_package=False
    )

    assert checker.check_engine({module.name: module}, entry="missing") == 1


def _check_with_helper(tmp_path: Path, source: str, helper_file: str) -> int:
    path = tmp_path / "engine.py"
    path.write_text(source, encoding="utf-8")
    engine = checker.Module(checker.ENGINE_MODULE, path, is_package=False)
    helper = checker.Module(
        "nab_project._resolve.helper", Path(helper_file), is_package=False
    )

    return checker.check_engine({engine.name: engine, helper.name: helper}, entry="run")


@pytest.mark.parametrize(
    ("source", "status"),
    [
        ("from .helper import no_markers as run", 0),
        ("from .helper import direct_import as run", 1),
        ("from .helper import missing as run", 1),
        ("from .engine import run", 1),
    ],
)
def test_reexported_entry_must_resolve_to_a_definition(
    tmp_path: Path, source: str, status: int
) -> None:
    assert _check_with_helper(tmp_path, source, deferred.__file__) == status


@pytest.mark.parametrize(
    ("setup", "statement", "status"),
    [
        ("from .helper import direct_import as read\nread()", "pass", 1),
        ("from .helper import direct_import as read", "pass", 0),
        ("if __name__:\n    from .helper import direct_import as read", "read()", 1),
        (
            (
                "from typing import TYPE_CHECKING\nif not TYPE_CHECKING:\n    pass\n"
                "else:\n    from nab_markersets import conversions"
            ),
            "pass",
            0,
        ),
        ("from . import helper as h", "h.direct_import()", 1),
        ("from . import helper as h", "h.no_markers()", 0),
        ("import nab_project._resolve.helper as h", "h.call_helper()", 1),
        (
            "import nab_project._resolve.helper",
            "nab_project._resolve.helper.call_helper()",
            1,
        ),
        ("", "from . import helper\n    helper.direct_import()", 1),
        (
            "from .helper import direct_import\ndef unused(value=direct_import()): pass",
            "pass",
            1,
        ),
        (
            (
                "from typing import TYPE_CHECKING\n"
                "if TYPE_CHECKING:\n    from nab_markersets import conversions"
            ),
            "pass",
            0,
        ),
        (
            (
                "import typing\nif typing.TYPE_CHECKING:\n    pass\n"
                "else:\n    from nab_markersets import conversions"
            ),
            "pass",
            1,
        ),
        ("if __name__:\n    from nab_markersets import conversions", "pass", 1),
        ("class Client:\n    from nab_markersets import conversions", "pass", 1),
        ("def unused():\n    from nab_markersets import conversions", "pass", 0),
    ],
)
def test_follow_references_from_the_module_and_entry_point(
    tmp_path: Path, setup: str, statement: str, status: int
) -> None:
    source = f"{setup}\n\ndef run():\n    {statement}\n"

    assert _check_with_helper(tmp_path, source, deferred.__file__) == status


def test_importing_an_unused_sibling_still_runs_its_module_body(tmp_path: Path) -> None:
    source = "from . import helper\n\ndef run(): pass\n"

    assert _check_with_helper(tmp_path, source, eager.__file__) == 1
