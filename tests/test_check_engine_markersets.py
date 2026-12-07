"""Check how the engine's import-boundary checker follows conversion imports."""

from pathlib import Path

import pytest
from tasks import check_engine_markersets as checker

FIXTURES = Path(__file__).resolve().parents[1] / "tasks" / "engine_markersets_fixtures"


@pytest.mark.parametrize(
    ("entry", "exempt", "status"),
    [
        ("_direct", True, 1),
        ("_through_package", True, 1),
        ("_unused", True, 0),
        ("_unused", False, 1),
    ],
)
def test_eager_conversion_imports_require_an_exemption(
    entry: str, *, exempt: bool, status: int
) -> None:
    module = checker.Module(
        checker.ENGINE_MODULE, FIXTURES / "eager.py", is_package=False
    )
    exemptions = {checker.ENGINE_MODULE: "Test import without use."} if exempt else {}

    assert (
        checker.check_engine({checker.ENGINE_MODULE: module}, exemptions, entry=entry)
        == status
    )


@pytest.mark.parametrize(
    ("entry", "status"),
    [
        ("_direct", 1),
        ("_dotted", 1),
        ("_through_package", 1),
        ("_algebra_module", 1),
        ("_algebra_symbol", 1),
        ("_dispatch_direct", 1),
        ("_unused", 0),
    ],
)
def test_deferred_marker_imports_are_rejected_when_reached(
    entry: str, status: int
) -> None:
    module = checker.Module(
        checker.ENGINE_MODULE, FIXTURES / "deferred.py", is_package=False
    )

    assert (
        checker.check_engine({checker.ENGINE_MODULE: module}, {}, entry=entry) == status
    )
