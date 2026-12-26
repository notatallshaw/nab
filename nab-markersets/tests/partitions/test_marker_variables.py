"""Joint construction preserves names from the original marker syntax."""

from __future__ import annotations

import inspect
import sys
from collections.abc import Sequence

import pytest
from packaging.markers import InvalidMarker, Marker, UndefinedComparison

from nab_markersets._algebra import formula
from nab_markersets._compat import override
from nab_markersets.errors import IntractableMarkerSet
from nab_markersets.marker_syntax import extra_equality_name, requires_named_extra
from nab_markersets.markersets import MarkerSet, variable_names


@pytest.mark.parametrize(
    ("source", "names"),
    [
        ("", frozenset()),
        ("   ", frozenset()),
        ('sys_platform == "linux"', frozenset({"sys_platform"})),
        ('python_version >= "3.9"', frozenset({"python_version"})),
        ('os.name == "posix"', frozenset({"os_name"})),
        (
            'python_implementation == "CPython"',
            frozenset({"platform_python_implementation"}),
        ),
        ('"3.9" == "python_version"', frozenset({"python_version"})),
        ('"linux" == sys_platform', frozenset({"sys_platform"})),
        ('"implementation_version" == "literal"', frozenset()),
        (
            '"a" == "b" and implementation_version == "3.13"',
            frozenset({"implementation_version"}),
        ),
        (
            'sys_platform == "linux" or (os_name == "posix" and python_version > "3.8")',
            frozenset({"sys_platform", "os_name", "python_version"}),
        ),
    ],
)
def test_joint_construction_preserves_raw_names(
    source: str, names: frozenset[str]
) -> None:
    converted, actual = MarkerSet.from_marker_with_variables(source)
    assert actual == names == variable_names(source)
    assert converted.equivalent(MarkerSet.from_marker(source))


def test_joint_construction_accepts_native_marker() -> None:
    converted, names = MarkerSet.from_marker_with_variables(
        Marker('sys_platform == "linux"')
    )
    assert names == frozenset({"sys_platform"})
    assert converted.evaluate({"sys_platform": "linux"})
    assert not converted.evaluate({"sys_platform": "win32"})


def test_joint_construction_accepts_string_subclass() -> None:
    class Source(str):
        __slots__ = ()

        @override
        def __str__(self) -> str:
            return 'os_name == "nt"'

    converted, names = MarkerSet.from_marker_with_variables(
        Source('sys_platform == "linux"')
    )
    assert names == frozenset({"sys_platform"})
    assert converted.evaluate({"sys_platform": "linux"})
    assert not converted.evaluate({"sys_platform": "win32"})


def test_joint_construction_uses_one_rendered_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Marker] = []

    def changing(marker: Marker) -> str:
        calls.append(marker)
        return 'sys_platform == "linux"' if len(calls) == 1 else 'os_name == "nt"'

    marker = Marker('sys_platform == "linux"')
    monkeypatch.setattr(Marker, "__str__", changing)
    converted, names = MarkerSet.from_marker_with_variables(marker)
    assert calls == [marker]
    assert names == frozenset({"sys_platform"})
    assert converted.evaluate({"sys_platform": "linux"})
    assert not converted.evaluate({"sys_platform": "win32"})


def test_joint_construction_rejects_marker_subclasses_like_ordinary_construction() -> (
    None
):
    class Derived(Marker):
        pass

    marker = Derived('sys_platform == "linux"')
    for constructor in (MarkerSet.from_marker, MarkerSet.from_marker_with_variables):
        with pytest.raises(
            TypeError, match=r"expected str or packaging\.markers\.Marker"
        ):
            constructor(marker)


def test_ordinary_construction_does_not_collect_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected(_node: Sequence[formula.MarkerNode], _names: set[str]) -> None:
        pytest.fail("ordinary construction collected variable names")

    monkeypatch.setattr(formula, "_collect_variables", unexpected)
    converted = MarkerSet.from_marker('sys_platform == "linux"')
    assert converted.evaluate({"sys_platform": "linux"})
    assert not converted.evaluate({"sys_platform": "win32"})


def test_joint_construction_parses_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def parse(source: str) -> Marker:
        calls.append(source)
        return Marker(source)

    monkeypatch.setattr(formula, "Marker", parse)
    converted, names = MarkerSet.from_marker_with_variables('python_version >= "3.9"')

    assert calls == ['python_version >= "3.9"']
    assert names == frozenset({"python_version"})
    assert converted.evaluate({"python_full_version": "3.10"})


def test_joint_constructor_failure_precedes_name_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = formula._collect_variables
    calls: list[Sequence[formula.MarkerNode]] = []

    def collect(node: Sequence[formula.MarkerNode], names: set[str]) -> None:
        calls.append(node)
        original(node, names)

    monkeypatch.setattr(formula, "_collect_variables", collect)
    with pytest.raises(UndefinedComparison):
        MarkerSet.from_marker_with_variables('sys_platform ~= "linux"')
    assert calls == []


def test_joint_constructor_translates_parser_stack_refusal() -> None:
    source = "(" * 100 + 'sys_platform == "linux"' + ")" * 100
    depth = len(inspect.stack(context=0))
    previous = sys.getrecursionlimit()

    try:
        # The parser enters two frames per group before its nesting cap.
        sys.setrecursionlimit(depth + 75)
        with pytest.raises(IntractableMarkerSet):
            MarkerSet.from_marker_with_variables(source)
    finally:
        sys.setrecursionlimit(previous)


@pytest.mark.parametrize("source", ["not a marker", 42])
def test_joint_constructor_rejects_invalid_input(source: str | int) -> None:
    with pytest.raises((InvalidMarker, TypeError)):
        MarkerSet.from_marker_with_variables(source)  # type: ignore[arg-type]


def test_joint_constructor_preserves_marker_error_location() -> None:
    source = "python_version =="

    with pytest.raises(InvalidMarker) as caught:
        MarkerSet.from_marker_with_variables(source)

    assert caught.value.source == source
    assert caught.value.span == (len(source), len(source))


@pytest.mark.parametrize(
    ("source", "required"),
    [
        ('extra == "dev"', True),
        ('"dev" == extra and python_full_version >= "3.12"', True),
        ('(extra == "a" or extra == "b") and sys_platform == "win32"', True),
        ('extra == "dev" or python_full_version >= "3.12"', False),
        ('extra == ""', False),
        ('extra in "dev"', False),
        ('os_name == "extra"', False),
        ('sys_platform == "win32" or extra == "dev"', False),
        ("""os_name == 'example" and extra == "dev'""", False),
        ("extra == os_name", False),
    ],
)
def test_requires_named_extra(source: str, required: bool) -> None:
    assert requires_named_extra(Marker(source)) is required


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('extra == "S3"', "s3"),
        ('"Google_Auth" == extra', "google-auth"),
        ('extra == ""', None),
        ('extra != "s3"', None),
        ('extra == "s3" or extra == "sqs"', None),
        ('extra == "s3" and python_version < "3.12"', None),
        ('os_name == "extra"', None),
        ("extra == os_name", None),
    ],
)
def test_extra_equality_name(source: str, expected: str | None) -> None:
    assert extra_equality_name(Marker(source)) == expected


def test_marker_syntax_keeps_custom_evaluators() -> None:
    class CustomMarker(Marker):
        pass

    marker = CustomMarker('extra == "dev"')
    assert not requires_named_extra(marker)
    assert extra_equality_name(marker) is None
