"""Value contracts owned by project resolution and conflict planning."""

from __future__ import annotations

import pickle

from nab_project.conflicts import (
    ConflictKind,
    ConflictMember,
    ConflictPolicy,
    ConflictSet,
)
from nab_project.inputs import ResolveInputs

_MEMBERS = (
    ConflictMember(ConflictKind.EXTRA, "cpu"),
    ConflictMember(ConflictKind.EXTRA, "gpu"),
)


def test_default_resolve_inputs_round_trip_through_pickle() -> None:
    inputs = ResolveInputs()
    assert pickle.loads(pickle.dumps(inputs)) == inputs  # noqa: S301
    assert inputs.index_overrides is not ResolveInputs().index_overrides


def test_a_conflict_set_renders_its_policy_and_members() -> None:
    """The form an error message and ``nab config list`` both print."""
    assert str(ConflictSet(_MEMBERS)) == "at-most-one (extra 'cpu', extra 'gpu')"


def test_a_conflict_set_holds_a_policy_of_its_own() -> None:
    """``policy`` is a field, so a set can carry one other than the default."""
    required = ConflictSet(_MEMBERS, policy=ConflictPolicy.EXACTLY_ONE)

    assert required.policy is ConflictPolicy.EXACTLY_ONE
    assert ConflictSet(_MEMBERS).policy is ConflictPolicy.AT_MOST_ONE


def test_equal_conflict_sets_hash_alike() -> None:
    """The base hashes every field, so two equal sets land in one bucket."""
    assert len({ConflictSet(_MEMBERS), ConflictSet(_MEMBERS)}) == 1
    assert hash(ConflictSet(_MEMBERS)) != hash(
        ConflictSet(_MEMBERS, policy=ConflictPolicy.EXACTLY_ONE)
    )
