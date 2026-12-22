"""Traverse selected dependencies and trace the requests that need them."""

from collections.abc import Iterator

import pytest

from nab_resolver.result import (
    IncompleteSelectionError,
    dependency_origins,
    walk_selected,
)


@pytest.mark.parametrize("depth_first", [False, True])
def test_traversal_visits_selected_cycles_once_in_requested_order(
    *, depth_first: bool
) -> None:
    selected = {"root": 1, "left": 2, "right": 3, "leaf": 4, "unrelated": 5}
    dependencies = {
        "root": ("left", "right"),
        "left": ("leaf",),
        "right": ("leaf",),
        "leaf": ("root",),
    }
    reads: list[tuple[str, int]] = []

    def read(package: str, candidate: int) -> tuple[str, ...]:
        assert (package, candidate) not in reads
        reads.append((package, candidate))
        return dependencies[package]

    reached = list(
        walk_selected(("root",), selected.get, read, depth_first=depth_first)
    )

    order = (
        ["root", "right", "leaf", "left"]
        if depth_first
        else ["root", "left", "right", "leaf"]
    )
    assert [package for package, _, _ in reached] == order
    assert reads == [(package, selected[package]) for package in order]


def test_missing_selection_or_unread_metadata_remains_incomplete() -> None:
    selected = {"root": 1}

    with pytest.raises(IncompleteSelectionError) as missing:
        list(walk_selected(("missing",), selected.get, lambda _package, _candidate: ()))

    assert missing.value.package == "missing"

    with pytest.raises(IncompleteSelectionError) as unread:
        list(walk_selected(("root",), selected.get, lambda _package, _candidate: None))

    assert unread.value.package == "root"


def test_metadata_lookup_errors_propagate_without_becoming_incomplete() -> None:
    failure = ValueError("metadata lookup failed")
    selected: dict[str, int] = {"root": 1}

    def read(_package: str, _candidate: int) -> tuple[str, ...]:
        raise failure

    with pytest.raises(ValueError, match="metadata lookup failed") as caught:
        list(walk_selected(("root",), selected.get, read))

    assert caught.value is failure


def test_selected_lookup_stops_at_missing_dependency() -> None:
    reads: list[str] = []
    candidates = {"app": 0, "lib": 2}
    children = {"app": ["lib", "lib"], "lib": ["app", "missing"]}

    def lookup(name: str) -> int | None:
        reads.append(name)
        return candidates.get(name)

    with pytest.raises(IncompleteSelectionError) as caught:
        list(walk_selected(["app"], lookup, lambda name, _: children[name]))

    assert caught.value.package == "missing"
    assert reads == ["app", "lib", "missing"]


def test_selected_lookup_error_propagates() -> None:
    candidates: dict[str, int] = {}

    with pytest.raises(KeyError) as caught:
        list(walk_selected(["app"], candidates.__getitem__, lambda _name, _file: ()))

    assert caught.value.args == ("app",)


def test_origin_walk_shares_dependency_reads_and_preserves_request_order() -> None:
    roots = {"first": ("app", "cli", "app"), "second": ("cli",), "empty": ()}
    children = {"app": ("shared",), "cli": ("shared",), "shared": ("cli",)}
    reads: list[str] = []

    def dependencies(name: str) -> Iterator[str]:
        reads.append(name)
        return iter(children[name])

    origins = dependency_origins(roots, dependencies)

    assert origins == {
        "app": ["first"],
        "cli": ["first", "second"],
        "shared": ["first", "second"],
    }
    assert sorted(reads) == sorted(children)


def test_origin_lookup_errors_propagate() -> None:
    children: dict[str, tuple[str, ...]] = {}

    with pytest.raises(KeyError) as missing:
        dependency_origins({"group": ["missing"]}, children.__getitem__)

    assert missing.value.args == ("missing",)
