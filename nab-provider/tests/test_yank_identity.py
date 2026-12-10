"""Solver identities retain version text, withdrawal state and subclass fields."""

from __future__ import annotations

import pickle
from typing import TYPE_CHECKING, Final

import pytest
from packaging.version import Version

from nab_candidates.file_search import FileMetadataKey, YankAdmissionKey
from nab_candidates.records import HashableRecord
from nab_provider.value import replace
from nab_provider.yanked.catalogue import Candidate

if TYPE_CHECKING:
    from collections.abc import Callable


class _CandidateWithOrigin(Candidate):
    """A candidate whose equality depends only on its origin."""

    __slots__ = ("origin",)
    __record_compare_fields__ = ("origin",)
    origin: Final[int]

    def __init__(self, origin: int) -> None:
        super().__init__("dep", Version("1"), yanked=False)
        self.origin = origin


class _MetadataWithOrigin(FileMetadataKey):
    """A metadata proxy whose equality depends only on its origin."""

    __slots__ = ("origin",)
    __record_compare_fields__ = ("origin",)
    origin: Final[int]

    def __init__(self, origin: int, *, candidate: int = 1) -> None:
        super().__init__(candidate)
        self.origin = origin


class _PermissionWithOrigin(YankAdmissionKey):
    """A permission proxy whose equality depends only on its origin."""

    __slots__ = ("origin",)
    __record_compare_fields__ = ("origin",)
    origin: Final[int]

    def __init__(self, origin: int) -> None:
        super().__init__(1)
        self.origin = origin


@pytest.mark.parametrize(
    ("left", "right", "equal"),
    [
        (
            Candidate("dep", Version("1"), yanked=False),
            Candidate("dep", Version("1"), yanked=False),
            True,
        ),
        (
            Candidate("dep", Version("1"), yanked=False),
            Candidate("other", Version("1"), yanked=False),
            False,
        ),
        (
            Candidate("dep", Version("1"), yanked=False),
            Candidate("dep", Version("1"), yanked=True),
            False,
        ),
        (
            Candidate("dep", Version("1"), yanked=False),
            Candidate("dep", Version("1.0"), yanked=False),
            False,
        ),
        (FileMetadataKey(1), FileMetadataKey(1), True),
        (FileMetadataKey(1), FileMetadataKey(2), False),
        (YankAdmissionKey(1), YankAdmissionKey(1), True),
        (YankAdmissionKey(1), YankAdmissionKey(2), False),
        (FileMetadataKey(1), YankAdmissionKey(1), False),
    ],
)
def test_identity_dictionary_lookup(
    left: HashableRecord, right: HashableRecord, *, equal: bool
) -> None:
    values = {left: "first", right: "second"}
    assert (left == right) is equal
    assert len(values) == (1 if equal else 2)
    assert values[right] == "second"
    assert values[left] == ("second" if equal else "first")


@pytest.mark.parametrize(
    "value",
    [
        Candidate("dep", Version("1.0"), yanked=True),
        FileMetadataKey(1),
        YankAdmissionKey(1),
    ],
)
def test_identity_reconstruction_retains_lookup(value: HashableRecord) -> None:
    restored = pickle.loads(pickle.dumps(value))  # noqa: S301 - the record is constructed locally
    copied = replace(value)

    values = {value: "original"}
    assert values[restored] == "original"
    assert values[copied] == "original"


@pytest.mark.parametrize(
    "factory", [_CandidateWithOrigin, _MetadataWithOrigin, _PermissionWithOrigin]
)
def test_subclasses_can_select_comparison_fields(
    factory: Callable[[int], HashableRecord],
) -> None:
    first, same, other = factory(1), factory(1), factory(2)

    assert first == same
    assert first != other
    assert {first: "first", same: "same", other: "other"} == {
        first: "same",
        other: "other",
    }


def test_metadata_subclass_hash_uses_selected_fields() -> None:
    first = _MetadataWithOrigin(1, candidate=1)
    same = _MetadataWithOrigin(1, candidate=2)

    assert first == same
    assert hash(first) == hash(same)
    assert {first: "original"}[same] == "original"
