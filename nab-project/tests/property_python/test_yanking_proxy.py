"""Check proxy resolution, preparation and conditional conflicts against a graph oracle."""

from __future__ import annotations

from dataclasses import replace

import pytest
from hypothesis import event, example, given
from hypothesis import strategies as st

from nab_candidates.admission import IncompleteAdmissionError
from nab_resolver.errors import ResolutionLimitError

from .strategies import PROPERTY_SETTINGS
from .yanking_harness import Harness
from .yanking_model import (
    Artifact,
    Case,
    Request,
    assert_preferred,
    cases,
    requests,
    solutions,
)

pytestmark = pytest.mark.property

LATE_PIN = Case(
    (
        Artifact("a", "2", yanked=False, dependencies=(Request("b", ">=1,<=1"),)),
        Artifact("a", "1", yanked=False, dependencies=(Request("b", "==1"),)),
        Artifact("b", "1", yanked=True),
    ),
    (Request("b"), Request("a")),
)

EXTRA_BACKTRACK = Case(
    (
        Artifact("a", "2rc1", yanked=False),
        Artifact(
            "a",
            "1",
            yanked=False,
            dependencies=(Request("a", ">=2", marker="extra"),),
        ),
    ),
    (Request("a", extra=True),),
)

INDEPENDENT_OFFLINE = Case(
    (
        Artifact("a", "1", yanked=False),
        Artifact("a", "1", yanked=True),
        Artifact("b", "1", yanked=False),
        Artifact("b", "1", yanked=True),
    ),
    (Request("a", "==1"), Request("b", "==1")),
)

MIXED_FILES = Case(
    (
        Artifact("a", "1", yanked=False, dependencies=(Request("missing"),)),
        Artifact("a", "1", yanked=True),
    ),
    (Request("a", "==1"),),
)
UNSEEDED_CYCLE = Case(
    (
        Artifact("a", "1", yanked=True, dependencies=(Request("b", "==1"),)),
        Artifact("b", "1", yanked=True, dependencies=(Request("a", "==1"),)),
    ),
    (Request("a"), Request("b")),
)
LATE_EXTRA = Case(
    (
        Artifact(
            "a",
            "1",
            yanked=False,
            dependencies=(Request("b", "==1", marker="extra"),),
        ),
        Artifact("b", "1", yanked=True),
        Artifact("c", "1", yanked=False, dependencies=(Request("a", extra=True),)),
    ),
    (Request("b"), Request("a"), Request("c")),
)
LATE_UNKNOWN = Case(
    (
        Artifact("a", "2", yanked=False, dependencies=(Request("c", "==1"),)),
        Artifact("a", "1", yanked=False, dependencies=(Request("b", "==1"),)),
        Artifact("b", "1", yanked=False, dependencies=(Request("c", "==1"),)),
        Artifact("b", "1", yanked=True),
        Artifact("c", "1", yanked=False),
    ),
    (Request("a"),),
)


@pytest.mark.parametrize("admission_only", [False, True])
def test_a_round_limit_cannot_count_as_a_rejected_graph(
    *, admission_only: bool
) -> None:
    harness = Harness(LATE_PIN)
    harness.search.admission.remaining = 0

    with pytest.raises(ResolutionLimitError):
        harness.resolve(admission_only=admission_only)


@pytest.mark.parametrize("admission_only", [False, True])
@given(case=cases())
@example(case=EXTRA_BACKTRACK)
@example(case=LATE_PIN)
@example(case=MIXED_FILES)
# Both roots have a live release. The release trial has to read a's pin on b.
@example(
    case=Case(
        (
            Artifact("a", "2", yanked=True),
            Artifact("a", "1", yanked=False, dependencies=(Request("b", "==1"),)),
            Artifact("b", "1", yanked=True),
            Artifact("b", "2", yanked=False, dependencies=(Request("missing"),)),
        ),
        (Request("a"), Request("b")),
    )
)
@example(
    case=Case(
        (
            Artifact("a", "1", yanked=False, dependencies=(Request("missing"),)),
            Artifact("a", "2", yanked=True),
        ),
        (Request("a"),),
    )
)
@example(case=UNSEEDED_CYCLE)
@example(case=replace(UNSEEDED_CYCLE, roots=(Request("a", "==1"),)))
@example(case=LATE_EXTRA)
@example(case=Case((Artifact("a", "1", yanked=True),), (Request("a", "==1.*"),)))
@PROPERTY_SETTINGS
def test_proxy_matches_exhaustive_preparation_oracle(
    case: Case, *, admission_only: bool
) -> None:
    valid = solutions(case)
    harness = Harness(case)
    actual = harness.resolve(admission_only=admission_only)
    event(f"prepared yanked={any(o.artifact.yanked for o in harness.observations)}")
    event(f"contextual conflict={bool(harness.clauses)}")
    event(f"backjump={bool(harness.search.stats.backjumps)}")
    live_solutions = {
        solution
        for solution in valid
        if not any(yanked for _, _, yanked in solution.files)
    }
    if admission_only or live_solutions:
        assert (actual is not None) == bool(valid), (case, valid, harness.error)
    if actual is not None:
        assert actual in valid
        assert_preferred(case, actual, valid)
    assert not isinstance(harness.error, IncompleteAdmissionError)
    harness.check_preparations(valid)
    harness.check_clauses(valid)


@given(case=cases())
@example(case=LATE_PIN)
@PROPERTY_SETTINGS
def test_admission_input_permutations_preserve_satisfiability(case: Case) -> None:
    valid = solutions(case)
    reordered = replace(
        case,
        roots=tuple(reversed(case.roots)),
        constraints=tuple(reversed(case.constraints)),
        artifacts=tuple(
            replace(item, dependencies=tuple(reversed(item.dependencies)))
            for item in reversed(case.artifacts)
        ),
    )
    for ordered in (case, reordered):
        harness = Harness(ordered)
        actual = harness.resolve(admission_only=True)
        assert (actual is not None) == bool(valid), (ordered, valid, harness.error)
        if actual is not None:
            assert actual in valid
            assert_preferred(ordered, actual, valid)
        harness.check_preparations(valid)
        harness.check_clauses(valid)


@given(case=cases(), choice=st.integers(min_value=0, max_value=100))
@example(case=INDEPENDENT_OFFLINE, choice=2)
@example(case=LATE_UNKNOWN, choice=4)
@PROPERTY_SETTINGS
def test_offline_data_does_not_authorize_a_yanked_fallback(
    case: Case, choice: int
) -> None:
    missing = case.artifacts[choice % len(case.artifacts)]
    valid = solutions(case)
    empty_completion = replace(
        case,
        artifacts=tuple(
            replace(item, dependencies=()) if item.key == missing.key else item
            for item in case.artifacts
        ),
    )
    possible = valid | solutions(empty_completion)
    harness = Harness(case, unavailable=frozenset({missing.key}))
    actual = harness.resolve(admission_only=True)
    if actual is not None:
        assert actual in valid
        assert missing.key not in actual.files
    elif possible:
        assert isinstance(harness.error, IncompleteAdmissionError)
    harness.check_preparations(possible)


@given(
    case=cases(),
    choices=st.sets(st.integers(min_value=0, max_value=100), min_size=1, max_size=3),
    completion=st.lists(requests(("a", "b", "c", "missing")), max_size=2),
)
@example(case=INDEPENDENT_OFFLINE, choices={0, 2}, completion=[])
@example(
    case=Case(
        (
            Artifact("a", "1", yanked=False),
            Artifact("a", "1", yanked=True),
            Artifact("b", "1", yanked=True),
        ),
        (Request("a", "==1"), Request("b")),
    ),
    choices={0},
    completion=[Request("b", "==1")],
)
@PROPERTY_SETTINGS
def test_missing_metadata_completions_cannot_justify_fallback(
    case: Case, choices: set[int], completion: list[Request]
) -> None:
    """Unknown files may add admitting declarations as well as remove conflicts."""
    unavailable = frozenset(
        case.artifacts[choice % len(case.artifacts)].key for choice in choices
    )
    completed = replace(
        case,
        artifacts=tuple(
            replace(item, dependencies=tuple(completion))
            if item.key in unavailable
            else item
            for item in case.artifacts
        ),
    )
    valid = solutions(case)
    possible = valid | solutions(completed)
    harness = Harness(case, unavailable=unavailable)
    actual = harness.resolve(admission_only=True)
    if actual is not None:
        assert actual in valid
        assert not actual.files & unavailable
    elif possible:
        assert isinstance(harness.error, IncompleteAdmissionError)
    harness.check_preparations(possible)
